"""Run one or two real Docker tasks for every entry in the pilot catalog."""
from __future__ import annotations

import json
import argparse
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.adapters.benchmarks.container import ContainerBenchmarkAdapter
from dynbench.execution import DockerContextBackend
from dynbench.benchmarks import pilot
from dynbench.execution.docker import DockerRunner, DockerTask, HarnessSpec


GRADER_IMAGE = pilot.DEFAULT_GRADER


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def spec(path: Path) -> HarnessSpec:
    data = read_json(path)
    return HarnessSpec(**{**data, "command": tuple(data["command"]),
                          "env_passthrough": tuple(data.get("env_passthrough", [])),
                          "network_allowlist": tuple(data.get("network_allowlist", []))})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--platform", choices=["linux-container", "windows-host", "macos-host"],
                        default="linux-container")
    parser.add_argument("--docker-context", default=None,
                        help="Named Docker context; required for Docker Desktop runs")
    args = parser.parse_args()
    catalog = read_json(ROOT / "configs/examples/benchmarks.pilot.json")
    adapter = ContainerBenchmarkAdapter()
    if args.platform != "linux-container" and not args.docker_context:
        raise SystemExit("--docker-context is required for Docker Desktop platforms")
    runner = DockerContextBackend(args.platform, args.docker_context) if args.docker_context else DockerRunner()
    state_dir = ROOT / ".local"
    report = {"catalog_id": catalog["catalog_id"], "real_docker": True,
              "platform": args.platform, "docker_context": args.docker_context, "benchmarks": []}
    for entry in catalog["benchmarks"]:
        revision = entry.get("revision") or read_json(ROOT / entry["source"])["revision"]
        records = adapter.load(ROOT / entry["tasks"], benchmark_id=entry["benchmark_id"],
                               revision=revision, limit=entry["pilot_limit"])
        harness = spec(ROOT / entry["harness"])
        rows = []
        for record in records:
            context_tag = (args.platform + "-" + (args.docker_context or "local")).replace("_", "-")
            run_id = "pilot-v3-" + context_tag + "-" + entry["benchmark_id"].replace("_", "-") + "-" + record.task.task_id.replace("/", "-")
            evidence = runner.run(harness, record.task, run_id=run_id, state_dir=state_dir)
            row = {"task_id": record.task.task_id, "harness_id": harness.harness_id,
                   "image": evidence.image, "image_digest": evidence.image_digest,
                   "status": evidence.status, "result": evidence.result,
                   "trace": list(evidence.trace), "network": harness.network,
                   "result_mode": harness.result_mode,
                   "reference_exposed_to_harness": any(
                       event.get("reference_present") is True for event in evidence.trace
                   )}
            if row["reference_exposed_to_harness"]:
                raise ValueError(f"reference leaked to harness for {record.task.task_id}")
            if entry["benchmark_id"] in {"mmlu_pro", "gsm8k-mini"}:
                row["passed"] = evidence.status == "completed" and evidence.result and evidence.result.get("answer") == record.reference.get("answer")
            else:
                code = (evidence.result or {}).get("code") if evidence.result else None
                graded = DockerTask(record.task.task_id,
                                    {"prompt": record.task.payload.get("prompt", ""),
                                     "reference": record.reference, "submission": {"code": code or ""}},
                                    record.task.benchmark_id, record.task.source_revision)
                grader = pilot.grader_spec(GRADER_IMAGE)
                grade = runner.run(grader, graded, run_id=run_id + "-grader", state_dir=state_dir)
                row["grader"] = {"status": grade.status, "image_digest": grade.image_digest,
                                  "result": grade.result}
                row["passed"] = grade.status == "completed" and bool((grade.result or {}).get("passed"))
            rows.append(row)
        report["benchmarks"].append({"benchmark_id": entry["benchmark_id"], "tasks": rows,
                                     "all_passed": all(row["passed"] for row in rows)})
    output = ROOT / "results/smoke/benchmark-pilot-real.json"
    output.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps({"output": str(output), "benchmarks": len(report["benchmarks"]),
                      "all_passed": all(item["all_passed"] for item in report["benchmarks"])}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
