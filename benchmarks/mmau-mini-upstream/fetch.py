"""On-demand upstream fetcher for mmau-mini-upstream (MMAU test-mini, 1,000 audio reasoning tasks).

Invoked by ``dynbench data pull --select mmau-mini-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/mmau-mini-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id mmau-mini-upstream [--limit N]

Downloads the SHA-256-pinned Parquet file of
``hf://datasets/gamma-lab-umd/MMAU-test-mini@ccd9696c0111ea7060827598f310558df0b71b0a``
(``test_mini.parquet``, CC-BY-NC-4.0, 1,000 tasks balanced across sound=333, speech=333, music=334),
verifies its exact SHA-256 digest, validates every row's audio header (WAV/MP3), question, choices,
and gold answer letter, and materializes all 1,000 tasks into gitignored
``data/benchmarks/mmau-mini-upstream/tasks.jsonl``.

Zero raw audio, question text, or answer text is committed to git (pointer-only compliance for
CC-BY-NC-4.0). At evaluation time, ``Composed`` loads each task's audio clip lazily from the pinned
Parquet asset by row index and verifies ``audio_sha256`` before encoding it as ``input_audio``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HF_REPO = "gamma-lab-umd/MMAU-test-mini"
HF_REVISION = "ccd9696c0111ea7060827598f310558df0b71b0a"
ASSET_RELPATH = "test_mini.parquet"
ASSET_FILENAME = "test_mini.parquet"
PARQUET_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{ASSET_RELPATH}"
PARQUET_SHA256 = "54b76f440db843546f9ad49a1518cc22371f63a266f034ba6bd4343b7b6fde86"

UPSTREAM_ORIGIN_REPO = "https://github.com/Sakshi113/MMAU"
EXPECTED_TOTAL_ROWS = 1000
MAX_AUDIO_BYTES = 24 * 1024 * 1024
VALID_DOMAINS = frozenset({"sound", "speech", "music"})

_CHOICE_RE = re.compile(r"^\(([A-J])\)\s*(.*)$", re.S)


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


def _find_cached_parquet(raw_dir: Path, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / ASSET_FILENAME,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / ASSET_FILENAME,
        repo_root / "data" / "benchmarks" / "_assets" / PARQUET_SHA256,
        repo_root / ".local" / "state" / "assets" / PARQUET_SHA256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([
            base / benchmark_id / "raw" / ASSET_FILENAME,
            base / "_assets" / PARQUET_SHA256,
        ])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == PARQUET_SHA256:
            return cand
    return None


def _ensure_parquet(
    raw_dir: Path,
    *,
    benchmark_id: str,
    env: dict[str, str],
    proxy: str | None = None,
) -> Path:
    cached = _find_cached_parquet(raw_dir, benchmark_id, env)
    if cached is not None:
        return cached

    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": "DynBench/1.0"}
    token = (env.get("HF_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    raw_dir.mkdir(parents=True, exist_ok=True)
    dest = raw_dir / ASSET_FILENAME
    last_err: Exception | None = None
    for attempt in range(1, 4):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{ASSET_FILENAME}.", suffix=".tmp", dir=str(raw_dir))
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            digest = hashlib.sha256()
            req = urllib.request.Request(PARQUET_URL, headers=headers)
            with opener.open(req, timeout=600) as resp, tmp.open("wb") as handle:
                while chunk := resp.read(1 << 20):
                    digest.update(chunk)
                    handle.write(chunk)
            actual = digest.hexdigest()
            if actual != PARQUET_SHA256:
                raise RuntimeError(
                    f"SHA-256 mismatch for {ASSET_FILENAME}: expected {PARQUET_SHA256}, got {actual}"
                )
            os.replace(tmp, dest)
            return dest
        except Exception as err:
            tmp.unlink(missing_ok=True)
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    raise RuntimeError(f"failed to fetch {ASSET_FILENAME} after 3 attempts: {last_err}") from last_err


def _extract_audio_bytes(context: Any) -> tuple[bytes, str]:
    if isinstance(context, (bytes, bytearray)):
        raw = bytes(context)
    elif isinstance(context, dict) and isinstance(context.get("bytes"), (bytes, bytearray)):
        raw = bytes(context["bytes"])
    else:
        raise ValueError(f"unexpected audio context type: {type(context).__name__}")
    if not raw:
        raise ValueError("empty audio bytes")
    if len(raw) > MAX_AUDIO_BYTES:
        raise ValueError(f"audio clip ({len(raw)} bytes) exceeds MAX_AUDIO_BYTES={MAX_AUDIO_BYTES}")
    if len(raw) >= 12 and raw.startswith(b"RIFF") and raw[8:12] == b"WAVE":
        return raw, "wav"
    if raw.startswith(b"ID3") or (len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0):
        return raw, "mp3"
    if raw.startswith(b"fLaC"):
        return raw, "flac"
    if raw.startswith(b"OggS"):
        return raw, "ogg"
    raise ValueError(f"unsupported audio header bytes: {raw[:12]!r} (len={len(raw)})")


def _parse_choices(raw_choices: Any) -> tuple[str, list[str], list[str]]:
    if isinstance(raw_choices, list):
        items = [str(c or "").strip() for c in raw_choices if str(c or "").strip()]
    elif isinstance(raw_choices, str):
        items = [line.strip() for line in raw_choices.splitlines() if line.strip()]
    else:
        raise ValueError(f"unexpected choices type: {type(raw_choices).__name__}")
    if len(items) < 2:
        raise ValueError(f"expected at least 2 choices, got {len(items)}")

    valid_letters: list[str] = []
    for item in items:
        m = _CHOICE_RE.match(item)
        if not m:
            raise ValueError(f"choice does not match '(X) text' format: {item!r}")
        letter = m.group(1).upper()
        if letter in valid_letters:
            raise ValueError(f"duplicate choice letter {letter!r} in {items!r}")
        valid_letters.append(letter)
    return "\n".join(items), valid_letters, items


def _build_controls(gold: str, valid_letters: list[str]) -> list[dict[str, Any]]:
    """Non-tautological positive, hedged, malformed, and overlong controls."""
    return [
        {"name": "gold_parens", "answer": f"({gold})", "expected": True},
        {"name": "hedged_multi", "answer": ", ".join(f"({c})" for c in valid_letters), "expected": False},
        {"name": "malformed", "answer": "???", "expected": False},
        {"name": "overlong", "answer": f"{gold} " + ("x" * 2500), "expected": False},
    ]


def build_rows(
    parquet_path: Path,
    *,
    benchmark_id: str = "mmau-mini-upstream",
    limit: int | None = None,
    check_expected_counts: bool = True,
) -> list[dict[str, Any]]:
    """Read pinned MMAU test-mini Parquet and materialize all 1,000 DynBench composed audio MCQ tasks."""
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(parquet_path)
    total = pf.metadata.num_rows
    if check_expected_counts and limit is None and total != EXPECTED_TOTAL_ROWS:
        raise ValueError(f"expected {EXPECTED_TOTAL_ROWS} MMAU test-mini rows, got {total}")

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    global_row = 0

    for rg in range(pf.num_row_groups):
        tbl = pf.read_row_group(rg, columns=["context", "instruction", "choices", "answer", "other_attributes"])
        for row_in_rg, rec in enumerate(tbl.to_pylist()):
            question = str(rec["instruction"] or "").strip()
            answer_raw = str(rec["answer"] or "").strip()
            if not question or not answer_raw:
                raise ValueError(f"rg {rg} row {row_in_rg}: empty question or answer")

            choices_text, valid_letters, choice_items = _parse_choices(rec["choices"])
            am = _CHOICE_RE.match(answer_raw)
            if not am:
                raise ValueError(f"rg {rg} row {row_in_rg}: unexpected answer format {answer_raw!r}")
            gold = am.group(1).upper()
            if gold not in valid_letters or answer_raw not in choice_items:
                raise ValueError(
                    f"rg {rg} row {row_in_rg}: answer {answer_raw!r} not aligned with choices {choice_items!r}"
                )

            raw_attrs = rec.get("other_attributes")
            attrs = json.loads(raw_attrs) if isinstance(raw_attrs, str) else (raw_attrs or {})
            if not isinstance(attrs, dict):
                raise ValueError(f"rg {rg} row {row_in_rg}: malformed other_attributes")

            mmau_id = str(attrs.get("id") or f"row-{global_row:04d}").strip()
            if not mmau_id or mmau_id in seen_ids:
                raise ValueError(f"rg {rg} row {row_in_rg}: missing or duplicate MMAU id {mmau_id!r}")
            seen_ids.add(mmau_id)

            domain = str(attrs.get("task") or "").strip().lower()
            if domain not in VALID_DOMAINS:
                raise ValueError(f"rg {rg} row {row_in_rg} ({mmau_id}): unexpected task domain {domain!r}")

            difficulty = str(attrs.get("difficulty") or "").strip().lower() or None
            source_dataset = str(attrs.get("dataset") or "").strip() or None
            category = attrs.get("category")
            sub_category = attrs.get("sub-category")

            audio_bytes, audio_fmt = _extract_audio_bytes(rec["context"])
            audio_sha256 = _sha256_bytes(audio_bytes)

            payload: dict[str, Any] = {
                "row": global_row,
                "row_group": rg,
                "row_in_rg": row_in_rg,
                "mmau_id": mmau_id,
                "task": domain,
                "question": question,
                "choices": choices_text,
                "question_sha256": _sha256_text(question),
                "choices_sha256": _sha256_text(choices_text),
                "audio_sha256": audio_sha256,
                "audio_bytes": len(audio_bytes),
                "audio_format": audio_fmt,
            }
            if difficulty:
                payload["difficulty"] = difficulty
            if source_dataset:
                payload["dataset"] = source_dataset
            if category is not None:
                payload["category"] = category
            if sub_category is not None:
                payload["sub_category"] = sub_category

            reference: dict[str, Any] = {
                "answer": gold,
                "valid_letters": valid_letters,
                "answer_text_sha256": _sha256_text(answer_raw),
                "task": domain,
                "controls": _build_controls(gold, valid_letters),
            }
            if difficulty:
                reference["difficulty"] = difficulty

            rows.append({
                "task_id": f"mmau-mini:{mmau_id}",
                "benchmark_id": benchmark_id,
                "source_revision": HF_REVISION,
                "payload": payload,
                "reference": reference,
            })
            global_row += 1
            if limit is not None and limit > 0 and len(rows) >= limit:
                return rows

    if check_expected_counts and limit is None and len(rows) != EXPECTED_TOTAL_ROWS:
        raise ValueError(f"expected {EXPECTED_TOTAL_ROWS} MMAU test-mini rows, got {len(rows)}")
    return rows


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    # ensure_ascii=True escapes U+2028/U+2029 so str.splitlines() never splits a JSONL row.
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=True) + "\n" for r in rows)


def materialize(
    parquet_path: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "mmau-mini-upstream",
    limit: int | None = None,
    check_expected_counts: bool = True,
) -> dict[str, Any]:
    rows = build_rows(
        parquet_path,
        benchmark_id=benchmark_id,
        limit=limit,
        check_expected_counts=check_expected_counts,
    )
    if not rows:
        raise RuntimeError(f"no upstream MMAU test-mini tasks found in {parquet_path}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_bytes(target, text.encode("utf-8"))

    by_answer: dict[str, int] = {}
    by_task: dict[str, int] = {}
    by_difficulty: dict[str, int] = {}
    by_audio_format: dict[str, int] = {}
    for r in rows:
        ans = r["reference"]["answer"]
        by_answer[ans] = by_answer.get(ans, 0) + 1
        dom = r["payload"]["task"]
        by_task[dom] = by_task.get(dom, 0) + 1
        diff = r["payload"].get("difficulty")
        if diff:
            by_difficulty[diff] = by_difficulty.get(diff, 0) + 1
        fmt = r["payload"]["audio_format"]
        by_audio_format[fmt] = by_audio_format.get(fmt, 0) + 1

    return {
        "rows": len(rows),
        "by_task": dict(sorted(by_task.items())),
        "by_answer": dict(sorted(by_answer.items())),
        "by_difficulty": dict(sorted(by_difficulty.items())),
        "by_audio_format": dict(sorted(by_audio_format.items())),
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize mmau-mini-upstream (1,000 MMAU test-mini audio reasoning tasks)"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="mmau-mini-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    parquet_path = _ensure_parquet(args.raw_dir, benchmark_id=args.benchmark_id, env=env, proxy=proxy)
    summary = materialize(parquet_path, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
