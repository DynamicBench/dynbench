"""Build hash-pinned task files for the v2 catalog's new upstream sources.

* SimpleQA (openai/simple-evals, MIT): a seeded sample of the pinned CSV and
  the upstream ``GRADER_TEMPLATE`` copied verbatim into a template file.
* Terminal-Bench (laude-institute/terminal-bench, Apache-2.0): instructions of
  selected tasks; the reference stores only the upstream task path and the
  hashes of its tests and solution. Tests stay in the upstream checkout.

Usage (on the host holding the pinned upstream copies):
  python3 scripts/data/build_catalog_sources.py --simpleqa .local/upstream/simple_qa_test_set.csv \\
      --simple-evals .local/upstream/simple-evals --terminal-bench .local/upstream/terminal-bench
"""
from __future__ import annotations

import argparse
import ast
import csv
import json
import random
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.benchmarks.images import context_digest  # noqa: E402
from dynbench.core.io import file_digest  # noqa: E402

SIMPLEQA = {"dataset": "https://openaipublic.blob.core.windows.net/simple-evals/simple_qa_test_set.csv",
            "sha256": "feee3f7e7db3617e94e8fcf1977b756ec420ef8568f4e0fcbbe0e92e9d5fc032",
            "grader_repo": "https://github.com/openai/simple-evals",
            "grader_commit": "652c89d0ca9df547706735883097e9537d40dc47", "license": "MIT"}
TERMINAL_BENCH = {"repo": "https://github.com/laude-institute/terminal-bench",
                  "commit": "d28711d0da2675d0bb1d56de45ae5df6082438a3", "license": "Apache-2.0"}
# Easy, single-container tasks on the two pinned base images whose tests need only the standard
# library and pytest and whose oracle solution runs offline; kept only if both controls pass.
# Dropped: fix-git (its image build clones a GitHub repository that no longer exists) and
# catch-me-if-you-can (its compose command starts a server; our containers only run sleep infinity).
TB_TASKS = ("hello-world", "fix-permissions", "log-summary", "analyze-access-logs", "processing-pipeline",
            "countdown-game", "heterogeneous-dates",
            "jsonl-aggregator", "count-call-stack", "recover-accuracy-log", "schedule-vacation",
            "assign-seats", "new-encrypt-command", "aimo-airline-departures", "blind-maze-explorer-5x5",
            "cpp-compatibility", "gomoku-planner", "git-workflow-hack", "recover-obfuscated-files",
            "prove-plus-comm", "vimscript-vim-quine", "ilp-solver")


def write(name: str, records: list[dict], source: dict) -> None:
    out = ROOT / "benchmarks" / name
    out.mkdir(parents=True, exist_ok=True)
    (out / "tasks.jsonl").write_text("".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in records),
                                     encoding="utf-8")
    (out / "source.json").write_text(json.dumps({**source, "tasks_sha256": file_digest(out / "tasks.jsonl"),
                                                 "task_count": len(records)}, indent=2, sort_keys=True) + "\n",
                                     encoding="utf-8")


def git_head(path: Path) -> str:
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def simpleqa(csv_path: Path, evals: Path, limit: int, seed: int) -> int:
    if file_digest(csv_path) != SIMPLEQA["sha256"]:
        raise ValueError("SimpleQA CSV does not match the pinned sha256")
    if git_head(evals) != SIMPLEQA["grader_commit"]:
        raise ValueError("simple-evals checkout is not at the pinned commit")
    tree = ast.parse((evals / "simpleqa_eval.py").read_text(encoding="utf-8"))
    node = next(node.value for node in tree.body if isinstance(node, ast.Assign)
                and getattr(node.targets[0], "id", "") == "GRADER_TEMPLATE")
    # Upstream writes GRADER_TEMPLATE = """...""".strip(); apply the same strip.
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "strip":
        template = node.func.value.value.strip()
    else:
        template = node.value
    with csv_path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    picked = sorted(random.Random(seed).sample(range(len(rows)), limit))
    out = ROOT / "benchmarks" / "simpleqa-upstream"
    out.mkdir(parents=True, exist_ok=True)
    (out / "grader_template.txt").write_text(template, encoding="utf-8")
    records = []
    for index in picked:
        row = rows[index]
        meta = ast.literal_eval(row["metadata"])
        records.append({"task_id": f"simpleqa:{index}", "benchmark_id": "simpleqa-upstream",
                        "source_revision": SIMPLEQA["sha256"][:16],
                        "payload": {"question": row["problem"]},
                        "reference": {"answer": row["answer"], "topic": meta.get("topic"), "answer_type": meta.get("answer_type")}})
    write("simpleqa-upstream", records, {"benchmark_id": "simpleqa-upstream", **SIMPLEQA, "revision": SIMPLEQA["sha256"][:16],
                                         "rows_total": len(rows), "selection": {"strategy": "seeded_sample", "seed": seed, "rows": limit},
                                         "grader_template": "benchmarks/simpleqa-upstream/grader_template.txt",
                                         "grader_template_sha256": file_digest(out / "grader_template.txt")})
    return len(records)


def terminal_bench(checkout: Path) -> int:
    import yaml
    if git_head(checkout) != TERMINAL_BENCH["commit"]:
        raise ValueError("terminal-bench checkout is not at the pinned commit")
    records = []
    for name in TB_TASKS:
        task_dir = checkout / "original-tasks" / name
        meta = yaml.safe_load((task_dir / "task.yaml").read_text(encoding="utf-8"))
        solution = next(p for p in (task_dir / "solution.sh", task_dir / "solution.yaml") if p.exists())
        records.append({"task_id": f"terminal-bench:{name}", "benchmark_id": "terminal-bench-upstream",
                        "source_revision": TERMINAL_BENCH["commit"],
                        "payload": {"instruction": meta["instruction"]},
                        "reference": {"upstream_task": f"original-tasks/{name}", "tests_sha256": context_digest(task_dir / "tests"),
                                      "solution_file": solution.name, "solution_sha256": file_digest(solution),
                                      "dockerfile_sha256": file_digest(task_dir / "Dockerfile"),
                                      "max_test_timeout_sec": meta.get("max_test_timeout_sec"),
                                      "difficulty": meta.get("difficulty"), "category": meta.get("category"),
                                      "parser": meta.get("parser_name")}})
    write("terminal-bench-upstream", records, {"benchmark_id": "terminal-bench-upstream", **TERMINAL_BENCH,
                                               "revision": TERMINAL_BENCH["commit"],
                                               "selection": {"strategy": "listed", "tasks": list(TB_TASKS),
                                                             "rule": "single container on a pinned base image whose compose "
                                                                     "command only sleeps, tests need only stdlib + pytest, "
                                                                     "image builds offline, no_op fails and the upstream "
                                                                     "solution passes"}})
    return len(records)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--simpleqa", type=Path)
    parser.add_argument("--simple-evals", type=Path)
    parser.add_argument("--simpleqa-limit", type=int, default=10)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--terminal-bench", type=Path)
    args = parser.parse_args()
    counts = {}
    if args.simpleqa:
        counts["simpleqa-upstream"] = simpleqa(args.simpleqa, args.simple_evals, args.simpleqa_limit, args.seed)
    if args.terminal_bench:
        counts["terminal-bench-upstream"] = terminal_bench(args.terminal_bench)
    print(json.dumps(counts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
