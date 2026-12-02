"""Build benchmarks/livebench-reasoning-upstream from the pinned LiveBench reasoning parquet.

The dataset card declares no license, so the tasks file holds question ids, metadata and sha256 hashes only;
the `livebench-reasoning` kind reads the question and ground truth from the same pinned parquet at run time.

    PYTHONPATH=src python scripts/data/build_livebench_reasoning.py [--parquet <already downloaded file>]

Selection: every row of the pinned file (tasks zebra_puzzle, web_of_lies_v2, spatial), ordered by
sha256(question_id), minus rows whose own gold answer the upstream scorer does not accept or whose long
ground truth appears in the question (listed in source.json).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from pathlib import Path

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks.kinds.livebench import (UPSTREAM_COMMIT, LiveBenchReasoning, control_answers, evaluator_for,
                                                 score_answer)
from dynbench.benchmarks.kinds.vision import _download
from dynbench.core.io import file_digest
from dynbench.execution.docker import DockerTask

BENCHMARK_ID = "livebench-reasoning-upstream"
DATASET = "https://huggingface.co/datasets/livebench/reasoning"
REVISION = "6fc6498a5dfba553f69f4413feabade1f1a2d384"
FILE = "data/test-00000-of-00001.parquet"
SHA256 = "4204bb94c812690ef8ba5f4c1f10b5b1082ca0b7bc532166834f798aa56e2a3c"
LICENSE = ("none declared on the dataset card; only question ids and sha256 hashes are committed, upstream text is "
           "read from the pinned parquet at run time (scorers ported from LiveBench code, Apache-2.0)")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--parquet", type=Path)
    parser.add_argument("--out", type=Path, default=Path("benchmarks") / BENCHMARK_ID)
    args = parser.parse_args()
    path = args.parquet
    if path is None:
        path = Path(tempfile.mkdtemp()) / "test.parquet"
        _download(f"{DATASET}/resolve/{REVISION}/{FILE}", path, SHA256)
    if file_digest(path) != SHA256:
        raise SystemExit(f"{path} does not match the pinned sha256")

    import pyarrow.parquet as pq
    rows = sorted(pq.read_table(path).to_pylist(), key=lambda r: sha(r["question_id"]))
    tasks, dropped = [], []
    for row in rows:
        question, gold, task = row["turns"][0], row["ground_truth"], row["task"]
        release = row["livebench_release_date"].strftime("%Y-%m-%d")
        evaluator = evaluator_for(task, release)
        gold_ok = all((score_answer(evaluator, gold, text)[0] == 1) is expected
                      for _, text, expected in control_answers(evaluator, gold))
        if not gold_ok:
            dropped.append({"question_id": row["question_id"], "evaluator": evaluator,
                            "reason": "the upstream scorer rejects the gold answer in the requested format "
                                      "(the old zebra scorer reads ***\\w+***, so hyphenated or '&' answers never score)"})
            continue
        probe = ContainerTaskRecord(DockerTask("probe", {}), {"evaluator": evaluator, "ground_truth": gold})
        if LiveBenchReasoning().leaks(probe, question):
            dropped.append({"question_id": row["question_id"], "evaluator": evaluator,
                            "reason": "a composite ground truth (> 12 characters) appears verbatim in the question; "
                                      "the leak check would refuse to send it"})
            continue
        tasks.append({"task_id": f"{task}/{row['question_id'][:16]}", "benchmark_id": BENCHMARK_ID,
                      "source_revision": REVISION,
                      "payload": {"question_id": row["question_id"], "task": task, "category": row["category"],
                                  "livebench_release_date": release,
                                  "livebench_removal_date": row["livebench_removal_date"] or None,
                                  "level": None if row["level"] is None or row["level"] != row["level"] else int(row["level"])},
                      "reference": {"evaluator": evaluator,
                                    "sha256": {"question": sha(question), "ground_truth": sha(gold)}}})
    if len({t["task_id"] for t in tasks}) != len(tasks):
        raise SystemExit("task ids are not unique")
    args.out.mkdir(parents=True, exist_ok=True)
    tasks_path = args.out / "tasks.jsonl"
    tasks_path.write_text("".join(json.dumps(t, sort_keys=True) + "\n" for t in tasks), encoding="utf-8")
    counts = {}
    for t in tasks:
        counts[t["reference"]["evaluator"]] = counts.get(t["reference"]["evaluator"], 0) + 1
    source = {"benchmark_id": BENCHMARK_ID, "dataset": DATASET, "revision": REVISION, "file": FILE, "sha256": SHA256,
              "split": "test", "license": LICENSE,
              "scorer_reference": f"LiveBench/LiveBench@{UPSTREAM_COMMIT} livebench/process_results/reasoning/"
                                  "{zebra_puzzle,web_of_lies_v2,spatial}/utils.py, livebench/process_results/util.py, "
                                  "livebench/gen_ground_truth_judgment.py",
              "selection": {"strategy": "every row of the pinned file, sha256(question_id) order",
                            "tasks": ["zebra_puzzle", "web_of_lies_v2", "spatial"], "per_evaluator": counts,
                            "dropped": dropped,
                            "note": "rows past livebench_removal_date are kept; the date is in each payload"},
              "task_count": len(tasks), "tasks_sha256": file_digest(tasks_path)}
    (args.out / "source.json").write_text(json.dumps(source, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"tasks": len(tasks), "dropped": len(dropped), "per_evaluator": counts}))


if __name__ == "__main__":
    main()
