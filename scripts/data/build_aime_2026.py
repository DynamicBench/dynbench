"""Build the hash-only pointer slice for aime-2026-upstream (MathArena/aime_2026 on Hugging Face).

AIME 2026 is published under CC-BY-NC-SA-4.0 (non-commercial). To comply with DynBench's
pointer-only policy, this script writes only task IDs, row indices, and SHA-256 digests of the
problem and answer fields into ``benchmarks/aime-2026-upstream/tasks.jsonl`` — never raw question
or answer text. At runtime, DynBench fetches the pinned parquet asset on demand and checks every
row's SHA-256 pin before rendering or grading.

Usage::

    PYTHONPATH=src python scripts/data/build_aime_2026.py --file .local/aime_2026.parquet
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.benchmarks.base import sha  # noqa: E402
from dynbench.compose import assets as asset_store  # noqa: E402
from dynbench.core.io import file_digest  # noqa: E402

BENCHMARK_ID = "aime-2026-upstream"
REVISION = "d61f486805306e6e6b5913504c07763a99e1b112"
ASSET_FILE = "data/train-00000-of-00001.parquet"
ASSET_SHA256 = "ae72853349a46c5f08666feb42db2d09fb4ac4fd4768c726b29702df21c7768e"
UPSTREAM_ROWS = 30
LOCATION = "hf://datasets/MathArena/aime_2026"
LICENSE = "CC-BY-NC-SA-4.0"


def _field_sha(value) -> str:
    """Match ``Composed._field`` SHA-256 pin calculation exactly."""
    if isinstance(value, bytes):
        return sha(value)
    if isinstance(value, str):
        return sha(value)
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--file", type=Path, required=True, help="local copy of pinned train-00000-of-00001.parquet")
    args = parser.parse_args()

    actual_sha = file_digest(args.file)
    if actual_sha != ASSET_SHA256:
        raise SystemExit(f"{args.file}: sha256 mismatch (expected {ASSET_SHA256}, got {actual_sha})")

    rows = asset_store.value(args.file, {"source": ASSET_FILE, "sha256": ASSET_SHA256})
    if len(rows) != UPSTREAM_ROWS:
        raise SystemExit(f"expected {UPSTREAM_ROWS} rows, found {len(rows)}")

    records: list[dict] = []
    seen_indices: set[int] = set()
    for row_idx, row in enumerate(rows):
        problem_idx = row.get("problem_idx")
        problem = row.get("problem")
        answer = row.get("answer")
        if not isinstance(problem_idx, int) or problem_idx in seen_indices:
            raise SystemExit(f"row {row_idx}: invalid or duplicate problem_idx={problem_idx!r}")
        if not isinstance(problem, str) or not problem.strip():
            raise SystemExit(f"row {row_idx}: empty or non-string problem")
        if not isinstance(answer, int) or not (0 <= answer <= 999):
            raise SystemExit(f"row {row_idx}: AIME answer must be int in 0..999, got {answer!r}")
        seen_indices.add(problem_idx)

        records.append({
            "task_id": f"aime-2026:{problem_idx}",
            "benchmark_id": BENCHMARK_ID,
            "source_revision": REVISION,
            "payload": {
                "row": row_idx,
                "problem_idx": problem_idx,
                "question_sha256": _field_sha(problem),
            },
            "reference": {
                "answer": {
                    "from": {
                        "asset": "dataset",
                        "row": "payload.row",
                        "column": "answer",
                        "sha256": "reference.sha256.answer",
                    }
                },
                "sha256": {
                    "answer": _field_sha(answer),
                },
            },
        })

    out_dir = ROOT / "benchmarks" / BENCHMARK_ID
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks_path = out_dir / "tasks.jsonl"
    tasks_path.write_text(
        "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in records),
        encoding="utf-8",
    )
    tasks_sha = file_digest(tasks_path)

    source = {
        "benchmark_id": BENCHMARK_ID,
        "location": LOCATION,
        "revision": REVISION,
        "license": LICENSE,
        "license_policy": "pointer_only",
        "split": "train",
        "asset_file": ASSET_FILE,
        "asset_sha256": ASSET_SHA256,
        "upstream_rows": UPSTREAM_ROWS,
        "task_count": len(records),
        "tasks_count": len(records),
        "tasks_sha256": tasks_sha,
        "selection": {
            "strategy": "full upstream train split (all 30 AIME 2026 problems, problem_idx 1..30; all answers verified clean integers in 0..999)",
            "rows": len(records),
            "rows_scanned": len(rows),
            "dropped": {},
        },
        "built_by": "scripts/data/build_aime_2026.py",
    }
    (out_dir / "source.json").write_text(
        json.dumps(source, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"benchmark_id": BENCHMARK_ID, "tasks": len(records), "tasks_sha256": tasks_sha}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
