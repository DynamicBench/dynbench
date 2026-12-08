#!/usr/bin/env python3
"""Calibrate the Docker code grader on complete upstream benchmarks.

For every task in HumanEval (164) and MBPP sanitized test (257), the upstream
reference solution must pass and a trivial wrong solution must fail. This is
the check that the container can grade someone else's task set correctly; it
uses no model and is not a model score.

    PYTHONPATH=src python3 scripts/acceptance/run_grader_calibration.py \
        --humaneval .local/upstream/HumanEval.jsonl.gz \
        --mbpp .local/upstream/mbpp-sanitized-test.parquet --output FILE

MBPP needs pyarrow (e.g. .local/venv-data/bin/python).
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.benchmarks import pilot  # noqa: E402
from dynbench.adapters.benchmarks.container import ContainerTaskRecord  # noqa: E402
from dynbench.core.io import file_digest  # noqa: E402
from dynbench.execution.docker import DockerRunner, DockerTask  # noqa: E402

HUMANEVAL_SHA = "b796127e635a67f93fb35c04f4cb03cf06f38c8072ee7cee8833d7bee06979ef"
MBPP_SHA = "e9e9efa2c0d59ef5e55537a9d126b8f875d5ac010a8d75628d76824884e15850"
ENTRY = re.compile(r"assert\s+(?:not\s+)?\(?\s*(?:set\()?(?:math\.isclose\()?([A-Za-z_][A-Za-z0-9_]*)\(")


def humaneval(path: Path):
    if file_digest(path) != HUMANEVAL_SHA:
        raise ValueError("HumanEval file does not match pinned sha256")
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            task = DockerTask(row["task_id"], {"prompt": row["prompt"], "entry_point": row["entry_point"]},
                              "humaneval", "openai-human-eval-master")
            record = ContainerTaskRecord(task, {"test": row["test"], "entry_point": row["entry_point"]})
            yield record, row["canonical_solution"], "    return None\n"


def mbpp(path: Path):
    if file_digest(path) != MBPP_SHA:
        raise ValueError("MBPP file does not match pinned sha256")
    import pyarrow.parquet as pq
    for row in pq.read_table(path).to_pylist():
        tests = list(row["test_list"])
        imports = list(row["test_imports"])
        match = ENTRY.search(tests[0])
        fn = match.group(1) if match else None
        task = DockerTask(f"mbpp:sanitized:{row['task_id']}", {"prompt": row["prompt"], "entry_point": fn},
                          "mbpp", "4bb6404fdc6cacfda99d4ac4205087b89d32030c")
        record = ContainerTaskRecord(task, {"tests": imports + tests})
        wrong = f"def {fn}(*args, **kwargs):\n    return None\n" if fn else "pass\n"
        yield record, row["code"], wrong


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--humaneval", type=Path)
    parser.add_argument("--mbpp", type=Path)
    parser.add_argument("--image")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--limit", type=int, default=0, help="tasks per benchmark (0 = all)")
    parser.add_argument("--state-dir", type=Path, default=ROOT / ".local")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    image, source = ((args.image, "explicit") if args.image
                     else pilot.resolve_image(pilot.DEFAULT_GRADER, ROOT, args.state_dir))
    jobs = []
    for name, loader, path in (("humaneval", humaneval, args.humaneval), ("mbpp", mbpp, args.mbpp)):
        if path:
            items = list(loader(path))
            jobs += [(name, *item) for item in (items[:args.limit] if args.limit else items)]
    runner, stamp = DockerRunner(), pilot._stamp()

    def grade(job):
        name, record, good, bad = job
        out = {"benchmark": name, "task_id": record.task.task_id}
        for label, code in (("reference", good), ("wrong", bad)):
            g = pilot.grade_code(runner, image, record, code,
                                 pilot.run_id("cal", stamp, record.task.task_id, label), args.state_dir)
            out[label] = {"passed": g["passed"], "status": g["grader_status"], "failed_tests": g["failed_tests"]}
        out["ok"] = out["reference"]["passed"] is True and out["wrong"]["passed"] is False
        return out

    started, rows = time.time(), []
    with ThreadPoolExecutor(args.workers) as pool:
        for row in pool.map(grade, jobs):
            rows.append(row)
            if not row["ok"]:
                print(json.dumps(row), flush=True)
    summary = {}
    for name in sorted({r["benchmark"] for r in rows}):
        part = [r for r in rows if r["benchmark"] == name]
        summary[name] = {"tasks": len(part),
                         "reference_passed": sum(r["reference"]["passed"] is True for r in part),
                         "wrong_rejected": sum(r["wrong"]["passed"] is False for r in part),
                         "reference_failed_ids": [r["task_id"] for r in part if not r["reference"]["passed"]],
                         "wrong_accepted_ids": [r["task_id"] for r in part if r["wrong"]["passed"]]}
    report = {"kind": "grader-calibration", "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "note": "upstream reference solutions vs trivial wrong solutions; no model involved",
              "grader_image": image, "grader_image_source": source,
              "sources": {"humaneval_gz_sha256": HUMANEVAL_SHA if args.humaneval else None,
                          "mbpp_parquet_sha256": MBPP_SHA if args.mbpp else None},
              "seconds": round(time.time() - started, 1), "summary": summary,
              "status": "passed" if all(r["ok"] for r in rows) else "failed", "rows": rows}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "seconds": report["seconds"], "summary": summary}))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
