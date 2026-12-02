"""Answer-blind result grading contracts for container tasks."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Protocol

from .docker import DockerTask, RunEvidence


@dataclass(frozen=True)
class ContainerScore:
    status: str
    passed: bool | None
    evaluator_id: str
    evidence: Mapping


class ContainerGrader(Protocol):
    def score(self, task: DockerTask, run: RunEvidence) -> ContainerScore: ...


class DeclaredPassGrader:
    """Minimal generic grader for harnesses that declare a boolean pass value.

    Benchmark-specific graders should replace this with a reviewed implementation
    (for example, a test runner inside a pinned grading image). Missing or
    malformed declarations remain unscored and never become model failures.
    """

    evaluator_id = "container-declared-pass/v1"

    def score(self, task: DockerTask, run: RunEvidence) -> ContainerScore:
        if run.status != "completed" or not isinstance(run.result, dict):
            return ContainerScore("unscored", None, self.evaluator_id,
                                 {"run_status": run.status, "task_id": task.task_id})
        value = run.result.get("passed")
        if type(value) is not bool:
            return ContainerScore("unscored", None, self.evaluator_id,
                                 {"reason": "result.passed must be boolean", "task_id": task.task_id})
        return ContainerScore("scored", value, self.evaluator_id,
                             {"task_id": task.task_id, "declared": value})
