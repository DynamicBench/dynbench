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
from .nondocker import NonDockerSandboxBackend, probe_nondocker_capabilities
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
from .judge_cache import (
    JUDGE_CACHE_SCHEMA,
    AnswerHashJudgeCache,
    JudgeCacheKey,
    compute_composed_judge_prompt_sha256,
    hash_answer,
    is_cacheable_verdict,
    is_deterministic_judge,
    normalize_answer,
    resolve_judge_cache,
)
from .scheduler import (
    AdaptiveAIMDController,
    AdaptiveAIMDRegistry,
    DecoupledEvalPipeline,
    StragglerGuard,
    StragglerTimeoutError,
)

__all__ = [
    "NonDockerSandboxBackend", "probe_nondocker_capabilities",
    "DockerRunner", "DockerTask", "HarnessSpec", "RunEvidence",
    "codex_harness", "claude_code_harness", "cursor_harness", "antigravity_harness",
    "ContainerScore", "DeclaredPassGrader",
    "BackendRegistry", "DockerContextBackend", "ExecutionBackend",
    "CodeEvaluation", "evaluate_code_task", "extract_code",
    "GPUAllocator", "GradeLimiter", "default_gpu_allocator",
    "detect_cuda_arch_list", "detect_gpu_ids", "gpu_docker_flags",
    "JUDGE_CACHE_SCHEMA", "AnswerHashJudgeCache", "JudgeCacheKey",
    "compute_composed_judge_prompt_sha256", "hash_answer",
    "is_cacheable_verdict", "is_deterministic_judge", "normalize_answer", "resolve_judge_cache",
    "AdaptiveAIMDController", "AdaptiveAIMDRegistry", "DecoupledEvalPipeline",
    "StragglerGuard", "StragglerTimeoutError",
]
