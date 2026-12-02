"""Rebuild the ARC-Challenge test split from the local parquet pinned in source.json."""
import argparse
import hashlib
import json
from pathlib import Path
from string import ascii_uppercase

import pyarrow.parquet as parquet


BENCHMARK = "arc-challenge-upstream"
FOLDER = Path(__file__).resolve().parents[2] / "benchmarks" / BENCHMARK


def convert(row, revision):
    labels = row["choices"]["label"]
    options = row["choices"]["text"]
    if not (2 <= len(labels) == len(options) <= 10 and len(set(labels)) == len(labels)
            and len(set(options)) == len(options) and row["answerKey"] in labels):
        raise ValueError(f"Ambiguous choices or answer key for {row['id']}")
    return {"benchmark_id": BENCHMARK, "task_id": f"{BENCHMARK}:{row['id']}", "source_revision": revision,
            "payload": {"question": row["question"], "options": options},
            "reference": {"answer": ascii_uppercase[labels.index(row["answerKey"])]}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parquet", type=Path, help="local copy of the pinned ARC-Challenge test parquet")
    args = parser.parse_args()
    source_path = FOLDER / "source.json"
    source = json.loads(source_path.read_text(encoding="utf-8"))
    if hashlib.sha256(args.parquet.read_bytes()).hexdigest() != source["sha256"]:
        raise ValueError("ARC-Challenge upstream file sha256 mismatch")
    tasks = [convert(row, source["revision"]) for row in parquet.read_table(args.parquet).to_pylist()]
    if len({task["task_id"] for task in tasks}) != len(tasks):
        raise ValueError("Duplicate ARC-Challenge id")
    data = "".join(json.dumps(task, ensure_ascii=False, sort_keys=True) + "\n" for task in tasks)
    (FOLDER / "tasks.jsonl").write_text(data, encoding="utf-8")
    source["mapping"] = {"adapter": "label-position", "answer_label": "choices.label", "answer_key": "answerKey"}
    source["selection"] = {"rows": len(tasks), "strategy": "all", "rule": "all test rows; convert each answer label to its option position", "dropped": {"count": 0, "reason": "none"}}
    source["task_count"] = len(tasks)
    source["tasks_sha256"] = hashlib.sha256(data.encode()).hexdigest()
    source["converted_by"] = "scripts/data/build_arc_challenge.py"
    source_path.write_text(json.dumps(source, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
