from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from ...core.contracts import BenchmarkVersion, DependencyUnavailable
from ...core.io import digest, file_digest, write_json
from ...core.models import ProblemRevision


class JSONLBenchmarkAdapter:
    """Reviewed local canonical choice tasks; never import or execute upstream code."""
    def import_suite(self, state_dir: Path, version: BenchmarkVersion, limit: int, seed: int = 42) -> Path:
        if not 1 <= limit <= 100000:
            raise ValueError("Invalid task limit")
        source = version.assets
        if not {"local_path", "sha256"} <= source.keys():
            raise DependencyUnavailable("Stage a verified local JSONL asset or register a source-specific adapter")
        path = Path(source["local_path"])
        if path.stat().st_size > 32 * 1024 * 1024 or file_digest(path) != source["sha256"]:
            raise ValueError("JSONL asset size/hash mismatch")
        tasks, ids = [], set()
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            task = ProblemRevision(**{**row, "options": tuple(row["options"])})
            if task.benchmark_id != version.benchmark_id or task.source_revision != version.revision:
                raise ValueError("Task source/version mismatch")
            if task.problem_id in ids:
                raise ValueError("Duplicate task identity")
            ids.add(task.problem_id)
            tasks.append(task)
        tasks.sort(key=lambda task: digest([seed, task.problem_id]))
        # Keep source identities; duplicate analysis is a separate reviewable operation.
        selected = tasks[:limit]
        if not selected:
            raise ValueError("No tasks in JSONL asset")
        body = {"schema_version": 1, "source": {
            "benchmark_id": version.benchmark_id, "dataset": source.get("dataset", "local-canonical-jsonl"),
            "revision": version.revision, "file": source.get("file", "tasks.jsonl"),
            "sha256": source["sha256"], "license": source.get("license", "unknown"), "split": source.get("split", "test")},
            "extractor_version": "canonical-jsonl/v1", "tasks": [asdict(task) for task in selected],
            "selection": {"strategy": "sha256-id/v1", "seed": seed, "requested_size": limit,
                          "actual_size": len(selected), "category_counts": dict(Counter(task.category for task in selected)),
                          "near_duplicate_review": "pending"}}
        value = digest(body)
        destination = state_dir / "suites" / (version.benchmark_id + "-" + value[:16]) / "suite.json"
        write_json(destination, {"snapshot_id": version.benchmark_id + "-" + value[:16], "content_hash": value, **body}, immutable=True)
        return destination
