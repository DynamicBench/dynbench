"""Build small, hash-pinned task slices from real upstream benchmark files.

Each slice keeps grading references outside ``payload``. Requires pyarrow and
the pinned parquet files; hashes are checked before any row is read.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.adapters.benchmarks.mmlu_pro import MMLUProAdapter
from dynbench.core.io import file_digest

SOURCES = {
    "gsm8k": {"dataset": "https://huggingface.co/datasets/openai/gsm8k",
              "revision": "740312add88f781978c0658806c59bc2815b9866",
              "file": "main/test-00000-of-00001.parquet",
              "sha256": "ee7b8da9e381df27b9e3f7758a159ab2bdaa4dbaa910546cbbc47e0cb44e4f59",
              "license": "MIT", "split": "test"},
    "mbpp": {"dataset": "https://huggingface.co/datasets/google-research-datasets/mbpp",
             "revision": "4bb6404fdc6cacfda99d4ac4205087b89d32030c",
             "file": "sanitized/test-00000-of-00001.parquet",
             "sha256": "e9e9efa2c0d59ef5e55537a9d126b8f875d5ac010a8d75628d76824884e15850",
             "license": "CC-BY-4.0", "split": "test (sanitized)"},
}


def rows(path: Path, expected: str):
    if file_digest(path) != expected:
        raise ValueError(f"{path} does not match pinned sha256")
    import pyarrow.parquet as pq
    return pq.read_table(path).to_pylist()


def write(name: str, records: list[dict], source: dict) -> None:
    out = ROOT / "benchmarks" / name
    out.mkdir(parents=True, exist_ok=True)
    (out / "tasks.jsonl").write_text("".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n"
                                             for r in records), encoding="utf-8")
    (out / "source.json").write_text(json.dumps({**source, "tasks_sha256": file_digest(out / "tasks.jsonl"),
                                                 "task_count": len(records)}, indent=2, sort_keys=True) + "\n",
                                     encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--gsm8k", type=Path, required=True)
    parser.add_argument("--mbpp", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=2)
    args = parser.parse_args()

    adapter = MMLUProAdapter(ROOT / "registry/benchmarks/mmlu_pro.json")
    parquet = adapter.fetch(ROOT / ".local/cache/mmlu_pro")
    tasks, selection = adapter.extract(parquet, args.limit, seed=42)
    mmlu = [{"task_id": t.problem_id, "benchmark_id": "mmlu_pro-upstream", "source_revision": t.source_revision,
             "payload": {"question": t.question, "options": list(t.options), "category": t.category},
             "reference": {"answer": t.answer}} for t in tasks]
    src = adapter.source
    write("mmlu-pro-upstream", mmlu, {"benchmark_id": "mmlu_pro-upstream", "dataset": src["dataset"],
                                      "revision": src["revision"], "file": src["file"], "sha256": src["sha256"],
                                      "license": src["license"], "split": src["split"], "selection": selection})

    gsm = []
    for index, row in enumerate(rows(args.gsm8k, SOURCES["gsm8k"]["sha256"])[:args.limit]):
        answer = row["answer"].rsplit("####", 1)[1].strip().replace(",", "")
        gsm.append({"task_id": f"gsm8k:test:{index}", "benchmark_id": "gsm8k-upstream",
                    "source_revision": SOURCES["gsm8k"]["revision"], "payload": {"question": row["question"]},
                    "reference": {"answer": answer}})
    write("gsm8k-upstream", gsm, {"benchmark_id": "gsm8k-upstream", **SOURCES["gsm8k"],
                                  "selection": {"strategy": "first_rows", "rows": args.limit}})

    mbpp = []
    for row in rows(args.mbpp, SOURCES["mbpp"]["sha256"])[:args.limit]:
        tests = list(ast.literal_eval(row["test_list"]) if isinstance(row["test_list"], str) else row["test_list"])
        imports = list(ast.literal_eval(row["test_imports"]) if isinstance(row["test_imports"], str) else row["test_imports"])
        match = re.search(r"assert\s+(?:not\s+)?\(?\s*(?:set\()?(?:math\.isclose\()?([A-Za-z_][A-Za-z0-9_]*)\s*\(", tests[0])
        if not match:
            raise ValueError(f"cannot infer entry point for MBPP {row['task_id']}")
        # Only the function name is exposed; every assertion stays private.
        mbpp.append({"task_id": f"mbpp:sanitized:{row['task_id']}", "benchmark_id": "mbpp-upstream",
                     "source_revision": SOURCES["mbpp"]["revision"],
                     "payload": {"prompt": f"{row['prompt']}\nName the function `{match.group(1)}`.",
                                 "entry_point": match.group(1)},
                     "reference": {"tests": imports + tests}})
    write("mbpp-upstream", mbpp, {"benchmark_id": "mbpp-upstream", **SOURCES["mbpp"],
                                  "selection": {"strategy": "first_rows", "rows": args.limit},
                                  "prompt_protocol": "task text + function name; upstream tests withheld"})
    print(json.dumps({"mmlu_pro-upstream": len(mmlu), "gsm8k-upstream": len(gsm), "mbpp-upstream": len(mbpp)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
