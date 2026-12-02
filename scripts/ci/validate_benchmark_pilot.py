"""Validate the three-benchmark pilot catalog without making model requests."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.adapters.benchmarks.container import ContainerBenchmarkAdapter
from dynbench.execution.docker import HarnessSpec
from dynbench.core.io import file_digest


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    catalog_path = ROOT / "configs/examples/benchmarks.pilot.json"
    catalog = load_json(catalog_path)
    entries = catalog.get("benchmarks", [])
    if len(entries) != 3 or len({e.get("benchmark_id") for e in entries}) != 3:
        raise ValueError("pilot catalog must contain three distinct benchmarks")
    if len({e.get("harness") for e in entries}) != 3:
        raise ValueError("each pilot benchmark must declare its own harness config")
    adapter = ContainerBenchmarkAdapter()
    report = []
    for entry in entries:
        harness_config = load_json(ROOT / entry["harness"])
        harness = HarnessSpec(**{**harness_config,
                                 "command": tuple(harness_config["command"]),
                                 "env_passthrough": tuple(harness_config.get("env_passthrough", [])),
                                 "network_allowlist": tuple(harness_config.get("network_allowlist", []))})
        if entry["kind"] == "container-jsonl":
            tasks = ROOT / entry["tasks"]
            revision = entry.get("revision")
            if not revision:
                revision = load_json(ROOT / entry["source"])["revision"]
            records = adapter.load(tasks, benchmark_id=entry["benchmark_id"], revision=revision,
                                   limit=entry.get("pilot_limit", 2))
            if any("reference" in record.task.payload for record in records):
                raise ValueError(f"reference leaked into {entry['benchmark_id']} task payload")
            report.append({"benchmark_id": entry["benchmark_id"], "tasks": len(records),
                           "harness_id": harness.harness_id, "protocol_hash": harness.protocol_hash,
                           "task_sha256": file_digest(tasks)})
        else:
            source = load_json(ROOT / entry["source"])
            if source.get("benchmark_id") != entry["benchmark_id"] or not source.get("revision"):
                raise ValueError(f"invalid registry source for {entry['benchmark_id']}")
            report.append({"benchmark_id": entry["benchmark_id"], "tasks": entry["pilot_limit"],
                           "harness_id": harness.harness_id, "protocol_hash": harness.protocol_hash,
                           "revision": source["revision"]})
    print(json.dumps({"catalog_id": catalog["catalog_id"], "benchmarks": report}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
