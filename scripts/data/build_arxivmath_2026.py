"""Build the hash-pinned MathArena ArXivMath August 2026 slice."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from dynbench.core.io import file_digest

DATASET = "https://huggingface.co/datasets/MathArena/arxivmath-0826"
REVISION = "977a3a0083198e11ac4f20fe79288351cebd6281"
FILE = "data/train-00000-of-00001.parquet"
FILE_SHA256 = "a635931866406bbe7eb5cee8a4e47e188634b3c25b0b0b83dc06d36435e75609"
BENCHMARK_ID = "arxivmath-2026-08-upstream"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--parquet", type=Path, required=True)
    args = parser.parse_args()
    if file_digest(args.parquet) != FILE_SHA256:
        raise SystemExit("parquet does not match the pinned MathArena revision")
    import pyarrow.parquet as pq

    rows = sorted(pq.read_table(args.parquet).to_pylist(), key=lambda row: int(row["problem_idx"]))
    records = [{"task_id": f"arxivmath-2026-08:{row['problem_idx']}", "benchmark_id": BENCHMARK_ID,
                "source_revision": REVISION, "payload": {"question": row["problem"]},
                "reference": {"answer": row["answer"]}} for row in rows if int(row["problem_idx"]) not in {6, 8}]
    output = ROOT / "benchmarks" / BENCHMARK_ID
    output.mkdir(parents=True, exist_ok=True)
    tasks = output / "tasks.jsonl"
    tasks.write_text("".join(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n" for record in records), encoding="utf-8")
    source = {"benchmark_id": BENCHMARK_ID, "dataset": DATASET, "file": FILE, "revision": REVISION,
              "sha256": FILE_SHA256, "license": "CC-BY-SA-4.0", "split": "train (the only split)",
              "license_url": "https://creativecommons.org/licenses/by-sa/4.0/",
              "attribution": "MathArena, ArXivMath August 2026. Selected problems and answers reproduced unchanged.",
              "papers": {row["problem_idx"]: {field: row[field] for field in ("source", "title", "authors")}
                         for row in rows if row["problem_idx"] not in {6, 8}},
              "protocol": "Single text response graded by math-expr; not the official tool-enabled MathArena run with an LLM judge.",
              "selection": {"strategy": "all rows with math-expr-compatible golds", "rows_total": len(rows),
                            "rows": len(records), "dropped_rows": [6, 8],
                            "dropped_reason": "math-expr controls did not reject wrong answers"},
              "task_count": len(records), "tasks_sha256": file_digest(tasks)}
    (output / "source.json").write_text(json.dumps(source, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"benchmark_id": BENCHMARK_ID, "tasks": len(records)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
