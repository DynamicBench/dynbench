"""Unified 6-layer pluggable architecture contracts (v2).

Defines clean, orthogonal, strong-typed Protocols and frozen dataclasses for every
layer of the DynBench evaluation pipeline so benchmarks, models, external harnesses,
static container bases, dynamic per-task environments, and graders compose cleanly
without leaking internal implementation details across layer boundaries:

  01 Data            -> ``DataRecipe``, ``DataProvider``
  02 Model           -> ``ModelAdapter``, ``ModelResponse`` (re-exported from ``core.models``)
  03 Harness         -> ``HarnessBudget``, ``HarnessAdapter``
  04 Container Base  -> ``ContainerBaseSpec``, ``ContainerRuntime`` (static read-only base + isolation + pooling)
  05 Task Environment-> ``EnvironmentState``, ``TaskEnvironment`` (dynamic per-task files/state/services/overlay)
  06 Grader / Judge  -> ``GradeResult``, ``GraderAdapter`` (hard invariant: infra errors never score as False)
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
from pathlib import Path
import re
from typing import Any, Mapping, Protocol, Sequence

from .io import digest
from .models import ModelAdapter, ModelResponse, TaskSpec

VALID_LICENSE_POLICIES = frozenset({"permissive", "copyleft", "pointer_only", "gated"})
VALID_DATA_PROVIDERS = frozenset({"hf-dataset", "asset", "script"})
ALLOWED_POOL_CAPS = frozenset({"SETUID", "SETGID", "DAC_READ_SEARCH"})
_DIGEST_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:=-]{0,200}@sha256:[0-9a-f]{64}\Z")
VALID_GRADER_STATUSES = frozenset({
    "completed",
    "grader_error",
    "harness_error",
    "environment_timeout_error",
    "runtime_unavailable",
    "protocol_error",
    "syntax-only-no-gpu",
    "abstained",
})


# ---- Layer 01: Data & On-Demand Recipes ---------------------------------------------------------------------

@dataclass(frozen=True)
class DataRecipe:
    """Declarative on-demand dataset materialization recipe (GitHub recipe -> local ``data/benchmarks/``).

    Enforces license-safe distribution boundaries between GitHub (lightweight recipes) and
    HuggingFace / upstream hosts (raw slices & assets):
      - ``permissive``: raw slice may be hosted on a HuggingFace mirror or pulled directly from upstream.
      - ``pointer_only``: non-commercial or license-undeclared upstream; repo/HF snapshots store only
        task IDs + SHA-256 pointers and hydrate locally on demand.
      - ``gated``: requires local user authentication (e.g. ``HF_TOKEN``, ``KAGGLE_KEY``).
    """

    provider: str
    uri: str
    revision: str
    license_policy: str = "permissive"
    sha256: str | None = None
    split: str | None = None
    limit: int | None = None
    script: str | None = None
    mapping: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.provider not in VALID_DATA_PROVIDERS:
            raise ValueError(f"Unsupported data provider: {self.provider!r}")
        if not self.uri or any(c.isspace() for c in self.uri):
            raise ValueError(f"Invalid data recipe uri: {self.uri!r}")
        if not self.revision:
            raise ValueError("Data recipe requires a pinned revision")
        if self.license_policy not in VALID_LICENSE_POLICIES:
            raise ValueError(f"Unsupported license_policy: {self.license_policy!r}")
        if self.limit is not None and (type(self.limit) is not int or self.limit < 1):
            raise ValueError("Data recipe limit must be a positive integer")

    @property
    def recipe_sha256(self) -> str:
        return digest(asdict(self))


class DataProvider(Protocol):
    """Layer 01 extension contract: resolve, materialize on demand, and hash-verify benchmark data."""

    def resolve(self, root: Path, state_dir: Path, entry: Mapping[str, Any]) -> Path: ...
    def pull(self, root: Path, state_dir: Path, entry: Mapping[str, Any], *, force: bool = False,
             limit: int | None = None) -> dict[str, Any]: ...
    def verify(self, path: Path, expected_sha256: str | None) -> bool: ...


# ---- Layer 03: Unified Harness Protocol ---------------------------------------------------------------------

@dataclass(frozen=True)
class HarnessBudget:
    """Uniform resource and turn budget shared by built-in loops, container bundles, and stdio/MCP agents."""

    max_turns: int = 16
    max_seconds: int = 300
    max_output_tokens: int = 2048
    max_tool_calls: int | None = None

    def __post_init__(self) -> None:
        if type(self.max_turns) is not int or self.max_turns < 1:
            raise ValueError("max_turns must be >= 1")
        if type(self.max_seconds) is not int or self.max_seconds < 1:
            raise ValueError("max_seconds must be >= 1")
        if type(self.max_output_tokens) is not int or self.max_output_tokens < 1:
            raise ValueError("max_output_tokens must be >= 1")
        if self.max_tool_calls is not None and (type(self.max_tool_calls) is not int or self.max_tool_calls < 1):
            raise ValueError("max_tool_calls must be >= 1 when set")


class HarnessAdapter(Protocol):
    """Layer 03 extension contract: decouples agent execution loop from benchmarks and environments."""

    harness_id: str

    def healthcheck(self) -> dict[str, Any]: ...
    def run_episode(self, task: Mapping[str, Any], *, env: Any | None, model: Any | None,
                    budget: HarnessBudget) -> Any: ...


# ---- Layer 04: Static Container Base & Runtime Isolation ----------------------------------------------------

@dataclass(frozen=True)
class ContainerBaseSpec:
    """Layer 04 contract: static, read-only, cross-task runtime base + system dependencies + isolation."""

    image: str
    network: str = "none"
    cpus: float = 1.0
    memory_mb: int = 2048
    pids_limit: int = 128
    read_only_root: bool = True
    gpus: bool = False
    tmpfs_mb: int = 128
    tmp_exec: bool = False
    cap_add: tuple[str, ...] = ("SETUID", "SETGID", "DAC_READ_SEARCH")
    entrypoint: tuple[str, ...] = ("python", "/opt/script_grader.py")

    def __post_init__(self) -> None:
        if not isinstance(self.image, str) or not _DIGEST_IMAGE.fullmatch(self.image):
            raise ValueError(f"ContainerBaseSpec image must be digest-pinned (<name>@sha256:...): {self.image!r}")
        if self.network not in {"none", "model-api-only", "gateway-only", "internal"}:
            raise ValueError(f"Unsupported container base network: {self.network!r}")
        if (
            isinstance(self.cpus, bool) or not isinstance(self.cpus, (int, float))
            or not math.isfinite(float(self.cpus)) or float(self.cpus) <= 0
            or type(self.memory_mb) is not int or self.memory_mb < 128
            or type(self.pids_limit) is not int or self.pids_limit < 16
            or type(self.tmpfs_mb) is not int or self.tmpfs_mb < 16
        ):
            raise ValueError("Invalid container resource limits")
        if any(cap not in ALLOWED_POOL_CAPS for cap in self.cap_add):
            raise ValueError(f"Unsupported cap_add entries: {sorted(set(self.cap_add) - ALLOWED_POOL_CAPS)}")
        if (
            isinstance(self.entrypoint, (str, bytes))
            or not self.entrypoint
            or any(not isinstance(a, str) or not a for a in self.entrypoint)
        ):
            raise ValueError("ContainerBaseSpec entrypoint must be a non-empty sequence of strings")

    @property
    def pool_key(self) -> tuple[Any, ...]:
        return (
            self.image,
            self.network,
            round(float(self.cpus), 2),
            int(self.memory_mb),
            int(self.pids_limit),
            bool(self.read_only_root),
            bool(self.gpus),
            int(self.tmpfs_mb),
            bool(self.tmp_exec),
            tuple(self.cap_add),
        )


class ContainerRuntime(Protocol):
    """Layer 04 extension contract: execute stateless workloads inside isolated read-only base containers."""

    def execute_stateless(self, spec: ContainerBaseSpec, payload: Mapping[str, Any], *,
                          task_id: str, timeout: int, max_output_bytes: int = 2_000_000) -> dict[str, Any]: ...
    def close(self) -> None: ...


# ---- Layer 05: Dynamic Per-Task Environment -----------------------------------------------------------------

@dataclass(frozen=True)
class EnvironmentState:
    """Serializable snapshot of a Layer 05 per-task environment handed to Layer 06 graders."""

    session_id: str
    state: dict[str, Any] = field(default_factory=dict)
    artifacts: tuple[str, ...] = ()
    torn_down: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TaskEnvironment(Protocol):
    """Layer 05 extension contract: dynamic per-task files, repo checkout, env.py, sidecars, or desktop overlay."""

    def setup(self, task: Mapping[str, Any]) -> dict[str, Any]: ...
    def tools(self) -> Sequence[dict[str, Any]]: ...
    def step(self, action: Mapping[str, Any]) -> dict[str, Any]: ...
    def capture_state(self) -> EnvironmentState: ...
    def teardown(self) -> dict[str, Any]: ...


# ---- Layer 06: Strong-Typed Grader Result & Adapter ---------------------------------------------------------

@dataclass(frozen=True)
class GradeResult:
    """Layer 06 immutable grading outcome enforcing the hard unscored-vs-failed scientific invariant.

    Any infrastructure, timeout, protocol, or hardware-unavailable status MUST carry ``passed=None``
    so benchmark pass rates and SOTA-Fail screening are never corrupted by grader or host outages.
    """

    passed: bool | None
    grader_status: str = "completed"
    grader_id: str = ""
    score: float | None = None
    metrics: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def __post_init__(self) -> None:
        if self.grader_status not in VALID_GRADER_STATUSES:
            raise ValueError(f"Unsupported grader_status: {self.grader_status!r}")
        if self.passed is not None and type(self.passed) is not bool:
            raise ValueError("passed must be bool or None")
        if self.grader_status != "completed" and self.passed is not None:
            raise ValueError(f"Non-completed grader_status {self.grader_status!r} must have passed=None")
        if self.grader_status == "completed" and self.passed is None:
            raise ValueError("grader_status='completed' requires a boolean passed value")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class GraderAdapter(Protocol):
    """Layer 06 extension contract: deterministic rule, sandbox execution, kernel-opt, or LLM/MLLM judge."""

    grader_id: str

    def grade(self, task: Mapping[str, Any], output: Mapping[str, Any],
              state: EnvironmentState | None = None) -> GradeResult: ...


__all__ = [
    "ContainerBaseSpec",
    "ContainerRuntime",
    "DataProvider",
    "DataRecipe",
    "EnvironmentState",
    "GradeResult",
    "GraderAdapter",
    "HarnessAdapter",
    "HarnessBudget",
    "ModelAdapter",
    "ModelResponse",
    "TaskEnvironment",
    "TaskSpec",
]
