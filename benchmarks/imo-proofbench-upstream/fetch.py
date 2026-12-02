"""On-demand upstream fetcher for imo-proofbench-upstream (IMO-ProofBench v2, Apache-2.0 / CC-BY-4.0).

Invoked by ``dynbench data pull --select imo-proofbench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/imo-proofbench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id imo-proofbench-upstream [--limit N]

Downloads the pinned ``imobench/proofbench_v2.csv`` (60 IMO-level proof problems: 30 Basic + 30 Advanced)
directly from ``google-deepmind/superhuman`` at commit ``9b620a92886b3a7655b30ddcfe36e725e9596509``,
verifies its SHA-256 digest, and materializes ``tasks.jsonl`` with strict separation between model
inputs (``payload``) and grading references (``reference``: official ``Solution`` and ``Grading guidelines``).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import tempfile
import urllib.request
from pathlib import Path

REPO = "https://github.com/google-deepmind/superhuman"
COMMIT = "9b620a92886b3a7655b30ddcfe36e725e9596509"
ASSET_PATH = "imobench/proofbench_v2.csv"
CSV_URL = f"https://raw.githubusercontent.com/google-deepmind/superhuman/{COMMIT}/{ASSET_PATH}"
CSV_SHA256 = "aa8b813dbd4068137e3d165e5da228f6e0e1cc85a91c37883e1791b954e43af0"
EXPECTED_TOTAL_ROWS = 60


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _download_csv(raw_dir: Path, *, proxy: str | None = None) -> bytes:
    cached = raw_dir / "proofbench_v2.csv"
    if cached.is_file():
        data = cached.read_bytes()
        if _sha256_bytes(data) == CSV_SHA256:
            return data

    handlers: list[urllib.request.BaseHandler] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(CSV_URL, headers={"User-Agent": "DynBench/1.0"})
    with opener.open(req, timeout=60) as resp:
        data = resp.read()

    actual = _sha256_bytes(data)
    if actual != CSV_SHA256:
        raise RuntimeError(
            f"upstream {ASSET_PATH} sha256 mismatch: expected {CSV_SHA256}, got {actual}"
        )

    raw_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".proofbench_v2.", suffix=".tmp", dir=str(raw_dir))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, cached)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return data


def build_rows(csv_bytes: bytes, *, benchmark_id: str = "imo-proofbench-upstream",
               limit: int | None = None) -> list[dict]:
    """Convert pinned ``proofbench_v2.csv`` into DynBench task rows."""
    reader = csv.DictReader(csv_bytes.decode("utf-8-sig").splitlines())
    rows: list[dict] = []
    for raw in reader:
        problem_id = (raw.get("Problem ID") or "").strip()
        problem = (raw.get("Problem") or "").strip()
        solution = (raw.get("Solution") or "").strip()
        guidelines = (raw.get("Grading guidelines") or "").strip()
        category = (raw.get("Category") or "").strip()
        level = (raw.get("Level") or "").strip()
        short_answer = (raw.get("Short Answer") or "").strip()
        source = (raw.get("Source") or "").strip()
        if not problem_id or not problem or not solution or not guidelines:
            raise RuntimeError(f"incomplete upstream IMO-ProofBench row: {problem_id!r}")
        rows.append(
            {
                "task_id": f"imo-proofbench:{problem_id}",
                "benchmark_id": benchmark_id,
                "source_revision": COMMIT,
                "payload": {
                    "problem_id": problem_id,
                    "category": category,
                    "level": level,
                    "question": problem,
                },
                "reference": {
                    "answer": solution,
                    "grading_guidelines": guidelines,
                    "short_answer": short_answer,
                    "source": source,
                    "controls": [
                        {
                            "name": "gold_answer",
                            "answer": solution,
                            "expected": True,
                        },
                        {
                            "name": "wrong_answer",
                            "answer": (
                                "By testing a few small cases and assuming without proof that all objects are "
                                "linear and symmetric, the desired claim holds trivially. Q.E.D."
                            ),
                            "expected": False,
                        },
                        {
                            "name": "hedged_answer",
                            "answer": (
                                "The statement might hold by a simple induction, or alternatively there could be "
                                "a counterexample depending on the boundary cases; either way, a complete proof "
                                "is omitted here."
                            ),
                            "expected": False,
                        },
                    ],
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            return rows
    if limit is None and len(rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_TOTAL_ROWS} upstream IMO-ProofBench problems, got {len(rows)}"
        )
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def _write_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def materialize(raw_dir: Path, out_dir: Path, *, benchmark_id: str = "imo-proofbench-upstream",
                limit: int | None = None, proxy: str | None = None) -> dict:
    csv_bytes = _download_csv(raw_dir, proxy=proxy)
    rows = build_rows(csv_bytes, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no upstream IMO-ProofBench tasks materialized")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize imo-proofbench-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="imo-proofbench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = (
        args.proxy
        or os.environ.get("DYNBENCH_DATA_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
    )
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        limit=args.limit,
        proxy=proxy,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
