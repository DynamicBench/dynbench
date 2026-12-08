"""On-demand upstream fetcher for audiobench-upstream (AudioBench DREAM-TTS MCQ, 1,913 tasks).

Invoked by ``dynbench data pull --select audiobench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/audiobench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id audiobench-upstream [--limit N]

Downloads the 5 SHA-256-pinned Parquet shards (~674.6 MB total) of
``hf://datasets/AudioLLMs/dream_tts_mcq_test@a495d7c2a1facf4eb27af6dfc4c3878de8828cf8``,
verifies every shard's exact SHA-256 digest, validates every row's RIFF/WAVE audio header,
instruction, choices, and gold answer letter, and materializes all 1,913 tasks into gitignored
``<out>/tasks.jsonl``.

Zero raw audio or question text is committed to git. At evaluation time, ``Composed`` loads
each task's audio clip lazily from its pinned Parquet shard row group and checks the clip's
exact ``audio_sha256`` before encoding it as an OpenAI ``input_audio`` block.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HF_REPO = "AudioLLMs/dream_tts_mcq_test"
HF_REVISION = "a495d7c2a1facf4eb27af6dfc4c3878de8828cf8"
UPSTREAM_ORIGIN_REPO = "https://github.com/AudioLLMs/AudioBench"
EXPECTED_TOTAL_ROWS = 1913

SHARDS: tuple[dict[str, Any], ...] = (
    {
        "index": 0,
        "relpath": "data/test-00000-of-00005.parquet",
        "filename": "test-00000-of-00005.parquet",
        "sha256": "82d5ae6e7f185960b2c2d83d68bd3da0a5892be83ec6abcff522306e028b8eae",
        "expected_rows": 383,
    },
    {
        "index": 1,
        "relpath": "data/test-00001-of-00005.parquet",
        "filename": "test-00001-of-00005.parquet",
        "sha256": "fdded6f440be45108c1949115dc4464b97e49b2eb4cff565f34f295c428f436b",
        "expected_rows": 383,
    },
    {
        "index": 2,
        "relpath": "data/test-00002-of-00005.parquet",
        "filename": "test-00002-of-00005.parquet",
        "sha256": "e3c18a138b9c9d0b31e1a3a52d75ed70cc5fcc9813a3f690c28fcfbd47a065f3",
        "expected_rows": 383,
    },
    {
        "index": 3,
        "relpath": "data/test-00003-of-00005.parquet",
        "filename": "test-00003-of-00005.parquet",
        "sha256": "44fed2bb5126a3a9eb3711555feb42c866fd946461bab8845c5a36b2af7d296f",
        "expected_rows": 382,
    },
    {
        "index": 4,
        "relpath": "data/test-00004-of-00005.parquet",
        "filename": "test-00004-of-00005.parquet",
        "sha256": "8dde7759bce43db948c83c2fce905defe58840eefad2481cbb4d6b4f1db2f840",
        "expected_rows": 382,
    },
)

_ANSWER_RE = re.compile(r"^\(([A-J])\)\s*(.*)$", re.S)
_CHOICE_LETTER_RE = re.compile(r"(?:^|\n)\(([A-J])\)\s")


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization on cross-host redirects and forbid HTTPS downgrades."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and (new_p.netloc or "").lower() != (old_p.netloc or "").lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _write_atomic_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _find_cached_shard(raw_dir: Path, filename: str, expected_sha256: str, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / filename,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / filename,
        repo_root / "data" / "benchmarks" / "_assets" / expected_sha256,
        repo_root / ".local" / "state" / "assets" / expected_sha256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([
            base / benchmark_id / "raw" / filename,
            base / "_assets" / expected_sha256,
        ])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == expected_sha256:
            return cand
    return None


def _ensure_shard(
    spec: dict[str, Any],
    raw_dir: Path,
    *,
    benchmark_id: str,
    env: dict[str, str],
    proxy: str | None,
) -> Path:
    filename = spec["filename"]
    expected_sha256 = spec["sha256"]
    cached = _find_cached_shard(raw_dir, filename, expected_sha256, benchmark_id, env)
    if cached is not None:
        return cached

    url = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{spec['relpath']}"
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": "DynBench/1.0"}
    token = (env.get("HF_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    raw_dir.mkdir(parents=True, exist_ok=True)
    dest = raw_dir / filename
    last_err: Exception | None = None
    for attempt in range(1, 4):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(raw_dir))
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            digest = hashlib.sha256()
            req = urllib.request.Request(url, headers=headers)
            with opener.open(req, timeout=300) as resp, tmp.open("wb") as handle:
                while chunk := resp.read(1 << 20):
                    digest.update(chunk)
                    handle.write(chunk)
            got = digest.hexdigest()
            if got != expected_sha256:
                raise RuntimeError(f"SHA-256 mismatch for {filename}: expected {expected_sha256}, got {got}")
            os.replace(tmp, dest)
            return dest
        except Exception as err:
            tmp.unlink(missing_ok=True)
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    raise RuntimeError(f"failed to fetch {filename} after 3 attempts: {last_err}") from last_err


def _extract_audio_bytes(context: Any) -> bytes:
    if isinstance(context, (bytes, bytearray)):
        raw = bytes(context)
    elif isinstance(context, dict) and isinstance(context.get("bytes"), (bytes, bytearray)):
        raw = bytes(context["bytes"])
    else:
        raise ValueError(f"unexpected audio context type: {type(context).__name__}")
    if len(raw) < 12 or not (raw.startswith(b"RIFF") and raw[8:12] == b"WAVE"):
        raise ValueError(f"expected RIFF/WAVE audio bytes, got {raw[:12]!r} (len={len(raw)})")
    return raw


def _build_controls(gold: str, valid_letters: list[str]) -> list[dict[str, Any]]:
    """Non-tautological positive, hedged, malformed, and overlong controls (paired with composed's auto controls)."""
    return [
        {"name": "gold_parens", "answer": f"({gold})", "expected": True},
        {"name": "hedged_multi", "answer": ", ".join(f"({c})" for c in valid_letters), "expected": False},
        {"name": "malformed", "answer": "???", "expected": False},
        {"name": "overlong", "answer": f"{gold} " + ("x" * 2500), "expected": False},
    ]


def build_rows(
    shard_paths: list[tuple[dict[str, Any], Path]],
    *,
    benchmark_id: str = "audiobench-upstream",
    limit: int | None = None,
    check_expected_counts: bool = True,
) -> list[dict[str, Any]]:
    """Read pinned DREAM-TTS MCQ Parquet shards and materialize all DynBench composed audio tasks."""
    import pyarrow.parquet as pq

    rows: list[dict[str, Any]] = []
    global_row = 0

    for spec, path in shard_paths:
        pf = pq.ParquetFile(path)
        shard_rows = pf.metadata.num_rows
        if check_expected_counts and shard_rows != int(spec["expected_rows"]):
            raise ValueError(
                f"{spec['filename']}: expected {spec['expected_rows']} rows, got {shard_rows}"
            )
        asset_uri = f"hf://datasets/{HF_REPO}@{HF_REVISION}/{spec['relpath']}"
        shard_sha256 = spec["sha256"]

        for rg in range(pf.num_row_groups):
            tbl = pf.read_row_group(rg, columns=["context", "instruction", "choices", "answer"])
            rg_rows = tbl.to_pylist()
            for row_in_rg, rec in enumerate(rg_rows):
                question = str(rec["instruction"] or "").strip()
                choices = str(rec["choices"] or "").strip()
                answer_raw = str(rec["answer"] or "").strip()
                if not question or not choices or not answer_raw:
                    raise ValueError(f"shard {spec['index']} rg {rg} row {row_in_rg}: empty field")

                m = _ANSWER_RE.match(answer_raw)
                if not m:
                    raise ValueError(f"shard {spec['index']} rg {rg} row {row_in_rg}: unexpected answer {answer_raw!r}")
                gold = m.group(1).upper()

                found_letters = _CHOICE_LETTER_RE.findall(choices)
                valid_letters = sorted(set(found_letters))
                if len(valid_letters) < 2 or gold not in valid_letters:
                    raise ValueError(
                        f"shard {spec['index']} rg {rg} row {row_in_rg}: gold {gold!r} not in choices {valid_letters!r}"
                    )

                audio_bytes = _extract_audio_bytes(rec["context"])
                audio_sha256 = _sha256_bytes(audio_bytes)
                task_id = f"audiobench:dream-{global_row:04d}"

                payload: dict[str, Any] = {
                    "global_row": global_row,
                    "shard_index": int(spec["index"]),
                    "row_group": rg,
                    "row_in_rg": row_in_rg,
                    "question": question,
                    "choices": choices,
                    "question_sha256": _sha256_text(question),
                    "choices_sha256": _sha256_text(choices),
                    "audio_sha256": audio_sha256,
                    "audio_bytes": len(audio_bytes),
                    "_assets": {
                        "shard": {
                            "source": asset_uri,
                            "sha256": shard_sha256,
                            "columns": ["context"],
                            "row_groups": [rg],
                        }
                    },
                }
                reference: dict[str, Any] = {
                    "answer": gold,
                    "valid_letters": valid_letters,
                    "answer_text_sha256": _sha256_text(answer_raw),
                    "controls": _build_controls(gold, valid_letters),
                }
                rows.append({
                    "task_id": task_id,
                    "benchmark_id": benchmark_id,
                    "source_revision": HF_REVISION,
                    "payload": payload,
                    "reference": reference,
                })
                global_row += 1
                if limit is not None and limit > 0 and len(rows) >= limit:
                    return rows

    if check_expected_counts and limit is None and len(rows) != EXPECTED_TOTAL_ROWS:
        raise ValueError(f"expected {EXPECTED_TOTAL_ROWS} AudioBench DREAM-TTS rows, got {len(rows)}")
    return rows


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    # ensure_ascii=True escapes U+2028/U+2029 so str.splitlines() never splits a JSONL row.
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=True) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "audiobench-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    shards_to_fetch = list(SHARDS)
    if limit is not None and limit > 0:
        needed: list[dict[str, Any]] = []
        acc = 0
        for s in SHARDS:
            needed.append(s)
            acc += int(s["expected_rows"])
            if acc >= limit:
                break
        shards_to_fetch = needed

    with ThreadPoolExecutor(max_workers=min(5, len(shards_to_fetch))) as pool:
        futures = [
            (spec, pool.submit(_ensure_shard, spec, raw_dir, benchmark_id=benchmark_id, env=env, proxy=proxy))
            for spec in shards_to_fetch
        ]
        shard_paths = [(spec, fut.result()) for spec, fut in futures]

    rows = build_rows(shard_paths, benchmark_id=benchmark_id, limit=limit)
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_bytes(target, text.encode("utf-8"))

    by_answer: dict[str, int] = {}
    for r in rows:
        ans = r["reference"]["answer"]
        by_answer[ans] = by_answer.get(ans, 0) + 1

    return {
        "rows": len(rows),
        "shards": len(shard_paths),
        "by_answer": dict(sorted(by_answer.items())),
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize audiobench-upstream (1,913 DREAM-TTS MCQ tasks)")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="audiobench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        env=env,
        proxy=proxy,
        limit=args.limit,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
