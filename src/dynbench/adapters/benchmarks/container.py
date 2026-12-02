"""Verified task manifests for container and tool-use benchmarks.

The loader keeps grading references separate from the payload sent to a user
harness. It is intentionally format-oriented: benchmark-specific graders can
interpret ``reference`` after the run without the runner seeing it.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from ...core.io import digest, file_digest
from ...execution.docker import DockerTask


@dataclass(frozen=True)
class ContainerTaskRecord:
    task: DockerTask
    reference: Mapping | None = None

    def model_task(self) -> DockerTask:
        """Return the answer-blind task passed to a harness."""
        return self.task


class ContainerBenchmarkAdapter:
    """Load a deterministic JSONL task set without executing upstream code."""

    def load(self, path: Path, *, benchmark_id: str, revision: str,
             expected_sha256: str | None = None, limit: int = 1000) -> tuple[ContainerTaskRecord, ...]:
        if not 1 <= limit <= 100000 or not benchmark_id or not revision:
            raise ValueError("Invalid container benchmark selection")
        if expected_sha256 and file_digest(path) != expected_sha256:
            raise ValueError("Container task manifest hash mismatch")
        records, seen = [], set()
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"Invalid task JSON on line {line_number}") from error
            if not isinstance(row, dict) or row.get("benchmark_id", benchmark_id) != benchmark_id:
                raise ValueError("Task benchmark identity mismatch")
            if row.get("source_revision", revision) != revision:
                raise ValueError("Task source revision mismatch")
            task_id, payload = row.get("task_id"), row.get("payload")
            if not isinstance(task_id, str) or not task_id or task_id in seen or not isinstance(payload, dict):
                raise ValueError("Invalid or duplicate container task")
            seen.add(task_id)
            records.append(ContainerTaskRecord(DockerTask(task_id, payload, benchmark_id, revision), row.get("reference")))
            if len(records) >= limit:
                break
        if not records:
            raise ValueError("No container tasks in manifest")
        return tuple(records)

    @staticmethod
    def suite_identity(records: tuple[ContainerTaskRecord, ...], *, benchmark_id: str, revision: str) -> str:
        return digest({"benchmark_id": benchmark_id, "revision": revision,
                       "tasks": [{"task": record.task.__dict__, "reference": record.reference} for record in records]})
