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
from .gpu import (
    GPUAllocator,
    GradeLimiter,
    default_gpu_allocator,
    detect_cuda_arch_list,
    detect_gpu_ids,
    gpu_docker_flags,
)

__all__ = [
    "DockerRunner", "DockerTask", "HarnessSpec", "RunEvidence",
    "codex_harness", "claude_code_harness", "cursor_harness", "antigravity_harness",
    "ContainerScore", "DeclaredPassGrader",
    "BackendRegistry", "DockerContextBackend", "ExecutionBackend",
    "CodeEvaluation", "evaluate_code_task", "extract_code",
    "GPUAllocator", "GradeLimiter", "default_gpu_allocator",
    "detect_cuda_arch_list", "detect_gpu_ids", "gpu_docker_flags",
]
