"""On-demand upstream fetcher for mmsi-bench-upstream (MMSI-Bench, 1,000 multi-image spatial reasoning tasks).

Invoked by ``dynbench data pull --select mmsi-bench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/mmsi-bench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id mmsi-bench-upstream [--limit N]

Downloads the pinned official Parquet file of
``hf://datasets/RunsenXu/MMSI-Bench@ec7c92bfaf7728fcca1d61e3e224e190af309436`` (``MMSI_Bench.parquet``,
CC-BY-4.0), verifies its exact SHA-256 digest, validates all 1,000 multi-image multiple-choice rows
(question, options, A–D answer, and JPEG/PNG image headers), and materializes all 1,000 tasks into
gitignored ``data/benchmarks/mmsi-bench-upstream/tasks.jsonl``.

Images (2–10 per task, 2,550 total) are resolved lazily on demand from the pinned Parquet asset by row
index via ``Composed``; zero raw images, questions, or dataset payloads are committed to git.
The ground-truth ``thought`` column is never placed into task payloads.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HF_REPO = "RunsenXu/MMSI-Bench"
HF_REVISION = "ec7c92bfaf7728fcca1d61e3e224e190af309436"
ASSET_RELPATH = "MMSI_Bench.parquet"
ASSET_FILENAME = "MMSI_Bench.parquet"
PARQUET_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{ASSET_RELPATH}"
PARQUET_SHA256 = "72a9c94699ca88f3eba79f330ab28965ee537bccd7cbf563265982a6ff8b74b4"

UPSTREAM_ORIGIN_REPO = "https://github.com/OpenRobotLab/MMSI-Bench"
EXPECTED_TOTAL_ROWS = 1000
VALID_ANSWERS = ("A", "B", "C", "D")
VALID_ANSWER_SET = frozenset(VALID_ANSWERS)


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
            with opener.open(req, timeout=300) as resp, tmp.open("wb") as handle:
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


def _unwrap_image_bytes(raw: Any) -> bytes:
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
    elif isinstance(raw, dict) and isinstance(raw.get("bytes"), (bytes, bytearray)):
        data = bytes(raw["bytes"])
    else:
        raise ValueError(f"unexpected image element type: {type(raw).__name__}")
    is_valid = (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG")
        or data.startswith(b"GIF8")
        or (len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP")
    )
    if not is_valid:
        raise ValueError(f"unexpected image magic bytes: {data[:12]!r} (len={len(data)})")
    return data


def _build_controls(gold: str) -> list[dict[str, Any]]:
    """Non-tautological positive, hedged, malformed, and overlong controls."""
    return [
        {"name": "gold_parens", "answer": f"({gold})", "expected": True},
        {"name": "hedged_multi", "answer": ", ".join(f"({c})" for c in VALID_ANSWERS), "expected": False},
        {"name": "malformed", "answer": "???", "expected": False},
        {"name": "overlong", "answer": f"{gold} " + ("x" * 2500), "expected": False},
    ]


def build_rows(
    parquet_path: Path,
    *,
    benchmark_id: str = "mmsi-bench-upstream",
    limit: int | None = None,
    check_expected_counts: bool = True,
) -> list[dict[str, Any]]:
    """Read pinned MMSI-Bench Parquet and materialize all 1,000 DynBench composed multi-image MCQ tasks."""
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(parquet_path)
    total = pf.metadata.num_rows
    if check_expected_counts and limit is None and total != EXPECTED_TOTAL_ROWS:
        raise ValueError(f"expected {EXPECTED_TOTAL_ROWS} MMSI-Bench rows, got {total}")

    available_cols = set(pf.schema_arrow.names)
    required_cols = ["id", "images", "question_type", "question", "answer"]
    missing = [c for c in required_cols if c not in available_cols]
    if missing:
        raise ValueError(f"MMSI-Bench parquet missing required columns: {missing}")

    read_cols = list(required_cols)
    for opt_col in ("difficulty", "mean_normed_duration_seconds"):
        if opt_col in available_cols:
            read_cols.append(opt_col)

    rows: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    row_idx = 0

    for batch in pf.iter_batches(batch_size=32, columns=read_cols):
        for rec in batch.to_pylist():
            raw_id = rec["id"]
            if raw_id is None:
                raise ValueError(f"row {row_idx}: missing id")
            item_id = int(raw_id)
            if item_id in seen_ids:
                raise ValueError(f"row {row_idx}: duplicate id {item_id}")
            seen_ids.add(item_id)

            question = str(rec["question"] or "").strip()
            if not question:
                raise ValueError(f"row {row_idx} (id={item_id}): empty question")

            answer = str(rec["answer"] or "").strip().upper()
            if answer not in VALID_ANSWER_SET:
                raise ValueError(
                    f"row {row_idx} (id={item_id}): unexpected answer {answer!r}; expected one of {VALID_ANSWERS}"
                )

            qtype = str(rec["question_type"] or "Unknown").strip()
            difficulty = str(rec.get("difficulty") or "").strip() or None
            raw_imgs = rec["images"]
            if not isinstance(raw_imgs, list) or len(raw_imgs) < 1:
                raise ValueError(f"row {row_idx} (id={item_id}): expected at least 1 image")

            image_hashes = [_sha256_bytes(_unwrap_image_bytes(img)) for img in raw_imgs]
            payload: dict[str, Any] = {
                "row": row_idx,
                "id": item_id,
                "question_type": qtype,
                "num_images": len(image_hashes),
                "question": question,
                "question_sha256": _sha256_text(question),
                "images_sha256": image_hashes,
            }
            if difficulty is not None:
                payload["difficulty"] = difficulty

            reference: dict[str, Any] = {
                "answer": answer,
                "valid_letters": list(VALID_ANSWERS),
                "question_type": qtype,
                "controls": _build_controls(answer),
            }
            if difficulty is not None:
                reference["difficulty"] = difficulty

            rows.append({
                "task_id": f"mmsi-bench:{item_id}",
                "benchmark_id": benchmark_id,
                "source_revision": HF_REVISION,
                "payload": payload,
                "reference": reference,
            })
            row_idx += 1
            if limit is not None and limit > 0 and len(rows) >= limit:
                return rows

    if check_expected_counts and limit is None and len(rows) != EXPECTED_TOTAL_ROWS:
        raise ValueError(f"expected {EXPECTED_TOTAL_ROWS} MMSI-Bench rows, got {len(rows)}")
    return rows


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    # ensure_ascii=True escapes U+2028/U+2029 so str.splitlines() never splits a JSONL row.
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=True) + "\n" for r in rows)


def materialize(
    parquet_path: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "mmsi-bench-upstream",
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
        raise RuntimeError(f"no upstream MMSI-Bench tasks found in {parquet_path}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_bytes(target, text.encode("utf-8"))

    by_answer: dict[str, int] = {}
    by_question_type: dict[str, int] = {}
    by_difficulty: dict[str, int] = {}
    total_images = 0
    for r in rows:
        ans = r["reference"]["answer"]
        by_answer[ans] = by_answer.get(ans, 0) + 1
        qt = r["payload"]["question_type"]
        by_question_type[qt] = by_question_type.get(qt, 0) + 1
        diff = r["payload"].get("difficulty")
        if diff:
            by_difficulty[diff] = by_difficulty.get(diff, 0) + 1
        total_images += int(r["payload"]["num_images"])

    return {
        "rows": len(rows),
        "total_images": total_images,
        "by_answer": dict(sorted(by_answer.items())),
        "by_question_type": dict(sorted(by_question_type.items())),
        "by_difficulty": dict(sorted(by_difficulty.items())),
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize mmsi-bench-upstream (1,000 multi-image spatial reasoning tasks)"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="mmsi-bench-upstream")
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
