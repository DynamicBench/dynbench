"""Negative controls for the Docker code grader on the test host's ``default`` context.

Wrong logic and empty submissions must be rejected by the same pinned grader
image used in acceptance. Proves the verifier can fail; not a model score.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_acceptance as acc  # noqa: E402

CONTROLS = {
    "wrong_logic": "from typing import List\n\ndef has_close_elements(numbers: List[float], threshold: float) -> bool:\n    return False\n",
    "empty": "",
}


def main() -> int:
    record = acc.ContainerBenchmarkAdapter().load(acc.ROOT / "registry/benchmarks/data/humaneval.jsonl", benchmark_id="humaneval",
                                                  revision=acc.revision_of("registry/benchmarks/humaneval.json"), limit=1)[0]
    backend = acc.DockerContextBackend("linux-container", "default")
    results = []
    for name, code in CONTROLS.items():
        g = acc.grade(backend, record, code, f"negctl-{name.replace('_', '-')}-{int(time.time())}")
        results.append({"control": name, "submission_sha256": acc.sha(code), **g})
    report = {"schema": "dynbench-grader-negative-control/v2", "task_id": record.task.task_id,
              "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "results": results,
              "all_rejected": all(r["passed"] is False and r["grader_executed_in_docker"] for r in results)}
    out = acc.ROOT / "results/acceptance/grader-negative-control.json"
    out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"all_rejected": report["all_rejected"], "results": [(r["control"], r["passed"], r["failed_tests"]) for r in results]}))
    return 0 if report["all_rejected"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
