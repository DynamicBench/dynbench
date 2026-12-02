"""Reproducible task execution and user supplied harness contracts."""

from .docker import (
    DockerRunner,
    DockerTask,
    HarnessSpec,
    RunEvidence,
    antigravity_harness,
    claude_code_harness,
    codex_harness,
    cursor_harness,
)
from .grading import ContainerScore, DeclaredPassGrader
from .backends import BackendRegistry, DockerContextBackend, ExecutionBackend
from .code_eval import CodeEvaluation, evaluate_code_task, extract_code

__all__ = [
    "DockerRunner", "DockerTask", "HarnessSpec", "RunEvidence",
    "codex_harness", "claude_code_harness", "cursor_harness", "antigravity_harness",
    "ContainerScore", "DeclaredPassGrader",
    "BackendRegistry", "DockerContextBackend", "ExecutionBackend",
    "CodeEvaluation", "evaluate_code_task", "extract_code",
]
