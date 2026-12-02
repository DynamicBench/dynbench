"""Public extension contracts. No plugin is imported from untrusted submissions."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .config import SAFE_ID
from .io import digest
from .models import ModelResponse, ProblemRevision, ScoreRecord, TaskInput, TaskSpec


def identifier(value: str) -> str:
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value):
        raise ValueError("Invalid identifier")
    return value


class DependencyUnavailable(ValueError):
    """A declared capability needs a registered implementation or dependency."""


@dataclass(frozen=True)
class BenchmarkSource:
    benchmark_id: str
    family: str
    location: str
    observer: str = "manifest"
    adapter: str = "jsonl"
    license: str = "unknown"
    tracking_status: str = "active"
    check_interval_seconds: int = 86400

    def __post_init__(self):
        identifier(self.benchmark_id)
        identifier(self.family)
        if self.tracking_status not in {"active", "paused", "retired"}:
            raise ValueError("Invalid tracking status")
        if type(self.check_interval_seconds) is not int or self.check_interval_seconds < 1:
            raise ValueError("Invalid check interval")


@dataclass(frozen=True)
class BenchmarkVersion:
    benchmark_id: str
    revision: str
    assets: dict
    components: dict = field(default_factory=dict)
    source_status: str = "released"

    def __post_init__(self):
        identifier(self.benchmark_id)
        if not self.revision or self.source_status not in {"reported", "released", "others"}:
            raise ValueError("Invalid benchmark revision/status")

    @property
    def version_id(self) -> str:
        body = asdict(self)
        body["assets"] = {k: v for k, v in self.assets.items() if k != "local_path"}
        return digest(body)


@dataclass(frozen=True)
class EnvironmentSpec:
    environment_id: str = "remote-text-api/no-tools/v1"
    platform: str = "remote"
    capabilities: tuple[str, ...] = ("text",)
    network: str = "model-api-only"
    max_seconds: int = 120
    max_steps: int = 1
    implementation_revision: str = "builtin/v1"

    def __post_init__(self):
        if type(self.max_steps) is not int or not 1 <= self.max_steps <= 100 or type(self.max_seconds) is not int or self.max_seconds < 1:
            raise ValueError("Invalid environment step/time budget")


@dataclass(frozen=True)
class GraderSpec:
    kind: str
    implementation: str
    rubric: str = ""
    judges: tuple[dict, ...] = ()
    max_output_tokens: int = 512
    aggregation: str = "unanimous"

    def __post_init__(self):
        if self.kind not in {"rule", "judge_model"}:
            raise ValueError("Grader kind must be rule or judge_model")
        if self.aggregation != "unanimous" or not 1 <= self.max_output_tokens <= 100000:
            raise ValueError("Unsupported grader policy")

    @property
    def evaluator_id(self) -> str:
        return self.kind + "/" + digest(asdict(self))


@dataclass(frozen=True)
class PanelSpec:
    panel_id: str
    models: tuple[dict, ...]
    attempts_per_model: int = 2
    success_rule: str = "at-least-one-valid-pass"
    confirmation_runs: int = 2

    def __post_init__(self):
        identifier(self.panel_id)
        if not self.models or self.attempts_per_model < 1 or self.confirmation_runs < 2:
            raise ValueError("Invalid panel coverage or confirmation policy")

    @property
    def panel_hash(self) -> str:
        return digest(asdict(self))


@dataclass(frozen=True)
class Asset:
    """Generic multimodal input; hidden references never enter TaskInput or AgentInput."""
    asset_id: str
    media_type: str
    sha256: str
    local_path: str


@dataclass(frozen=True)
class GenericInput:
    task_id: str
    payload: dict
    assets: tuple[Asset, ...] = ()


@dataclass(frozen=True)
class GenericTask:
    """Dedicated backends can use this contract instead of choice-only ProblemRevision."""
    problem_id: str
    benchmark_id: str
    source_revision: str
    input: GenericInput
    reference: dict
    category: str = "unknown"
    review_status: str = "unreviewed"

    @property
    def revision_hash(self) -> str:
        return digest(asdict(self))

    def model_input(self) -> GenericInput:
        return self.input


@dataclass(frozen=True)
class AgentInput:
    task: TaskInput | GenericInput
    assets: tuple[Asset, ...] = ()


@dataclass(frozen=True)
class AgentResult:
    response: ModelResponse | None
    status: str
    trace: tuple[dict, ...] = ()
    artifacts: tuple[Asset, ...] = ()
    protocol_hash: str | None = None


@dataclass(frozen=True)
class Problem:
    problem_id: str
    benchmark_id: str
    upstream_id: str


@dataclass(frozen=True)
class ModelSnapshot:
    config_id: str
    requested_model: str
    family: str = "unknown"
    declared_revision: str = "unknown"
    identity_status: str = "unverified"
    returned_model: str | None = None
    released_at: str | None = None
    first_available_at: str | None = None


@dataclass(frozen=True)
class EvalRun:
    run_id: str
    snapshot_id: str
    protocol_hash: str
    models: tuple[dict, ...]
    attempts_per_model: int
    task_count: int
    synthetic: bool
    protocol: dict


@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    run_id: str
    task_id: str
    model_id: str
    task_revision: str
    protocol_hash: str
    slot: int
    sequence: int
    status: str
    started_at: str
    response: dict | None


@dataclass(frozen=True)
class CollectionSnapshot:
    snapshot_id: str
    content_hash: str
    track: str
    protocol_hash: str
    target_size: int
    actual_size: int
    members: tuple[dict, ...]


@dataclass(frozen=True)
class EvolutionEvent:
    event_id: str
    problem_id: str
    revision_hash: str
    protocol_hash: str
    baseline_run: str
    model: dict
    confirmations: tuple[dict, ...]
    first_observed_success_at: str
    confirmed_at: str
    capability_acquired_at: str | None = None


@dataclass(frozen=True)
class Submission:
    submission_id: str
    snapshot_id: str
    protocol_hash: str
    bundle_sha256: str
    model: dict
    verification_level: str = "self_reported"


@dataclass(frozen=True)
class RoleBindings:
    target: str | None = None
    judges: dict = field(default_factory=dict)


class BenchmarkAdapter(Protocol):
    def import_suite(self, state_dir: Path, version: BenchmarkVersion, limit: int, seed: int = 42) -> Path: ...


class SourceObserver(Protocol):
    def observe(self, source: BenchmarkSource, previous: dict | None) -> tuple[BenchmarkVersion | None, dict]: ...


class EnvironmentAdapter(Protocol):
    def check(self, spec: EnvironmentSpec) -> dict: ...
    def create(self, spec: EnvironmentSpec) -> str: ...
    def reset(self, session_id: str) -> None: ...
    def close(self, session_id: str) -> None: ...


class TaskRunner(Protocol):
    def run_suite(self, state_dir: Path, suite_path: Path, models: list, spec: TaskSpec,
                  attempts: int, run_id: str, **limits) -> dict: ...


class AgentAdapter(Protocol):
    def run(self, task: AgentInput, spec: TaskSpec, environment: EnvironmentSpec) -> AgentResult: ...
    def cancel(self) -> None: ...


class ToolTransport(Protocol):
    """Supply an initialized MCP SDK transport, or another reviewed tool bridge."""
    def call(self, method: str, params: dict) -> dict: ...
    def close(self) -> None: ...


class IssueTransport(Protocol):
    """External GitHub metadata access; implementations never execute submitted code."""
    def list_issues(self, repository: str, cursor: str | None = None) -> tuple[list[dict], str | None]: ...
    def fetch_artifact(self, url: str, expected_sha256: str, destination: Path) -> Path: ...


class ReleaseTransport(Protocol):
    """Remote delivery is separate from creating and reviewing local artifacts."""
    def upload(self, artifact: Path, expected_sha256: str, destination: str) -> dict: ...


class ContextGrader(Protocol):
    def score(self, task: ProblemRevision | GenericTask, response: ModelResponse, context: dict | None = None) -> ScoreRecord: ...


class SimilarityIndex(Protocol):
    def analyze(self, tasks: list[ProblemRevision], threshold: float = .85) -> dict: ...


class SubmissionVerifier(Protocol):
    def validate(self, bundle: dict, snapshot: dict) -> dict: ...


class Publisher(Protocol):
    def build(self, summaries: list[dict], destination: Path) -> Path: ...


class Registry:
    """Explicit, in-process registration by trusted maintainer code only."""
    def __init__(self):
        self._items: dict[str, Any] = {}

    def register(self, name: str, implementation: Any) -> None:
        identifier(name)
        if name in self._items:
            raise ValueError("Implementation already registered")
        self._items[name] = implementation

    def require(self, name: str) -> Any:
        if name not in self._items:
            raise DependencyUnavailable(f"Register a reviewed implementation for {name}")
        return self._items[name]

    def names(self) -> list[str]:
        return sorted(self._items)
