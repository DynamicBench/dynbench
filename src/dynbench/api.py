"""Supported Python entry points for maintainers and reviewed extensions."""
from .core.contracts import (
    AgentAdapter, AgentInput, AgentResult, Asset, BenchmarkAdapter, BenchmarkSource,
    BenchmarkVersion, ContextGrader, DependencyUnavailable, EnvironmentAdapter,
    EnvironmentSpec, GraderSpec, PanelSpec, Publisher, Registry, SimilarityIndex,
    SourceObserver, SubmissionVerifier, ToolTransport,
    IssueTransport, ReleaseTransport,
    GenericInput, GenericTask, RoleBindings,
    TaskRunner, Problem, ModelSnapshot, EvalRun, Attempt, CollectionSnapshot, EvolutionEvent, Submission,
)
from .core.models import ModelAdapter, Grader, ModelResponse, ProblemRevision, ScoreRecord, TaskInput, TaskSpec
from .core.layer_contracts import (
    ContainerBaseSpec, ContainerRuntime, DataProvider, DataRecipe,
    EnvironmentState, GradeResult, GraderAdapter, HarnessAdapter,
    HarnessBudget, TaskEnvironment,
)
from .execution.pool import ContainerPool
from .platforms.composable_env import (
    ComposableEnvSpec, LocalImageBuilder, OverlaySpec, resolve_host_execution_plan,
)
from .adapters.agents import DirectAgent, MCPToolProvider, RemoteTextEnvironment, ToolRegistry
from .discovery.service import ManifestObserver, WorkQueue, daily, source_registry, work
from .discovery.diff import version_diff
from .graders.model import JudgeModelGrader, rescore_with_judges
from .maintenance.budget import BudgetAccount, Price, SharedRateLimiter, plan_calls
from .maintenance.runner import DirectTaskRunner, run_suite
from .maintenance.scheduler import EvaluationJob, IncrementalScheduler
from .selection.dynamic_state import SotaDynamicState, canonical_task_key, upsert_leaderboard_release
from .selection.governance import (
    TokenSimilarityIndex, build_control, build_fail_collection, check_control,
    compare_runs, confirm_evolution, evolution_view, freeze, load_collection, review,
)
from .submissions.validation import LocalSubmissionVerifier, validate_submission
from .publishing.hf_export import export_hf_bundle
from .publishing.releases import StaticPublisher, build_site, release

__all__ = [
    "AgentAdapter", "AgentInput", "AgentResult", "Asset", "Attempt", "BenchmarkAdapter",
    "BenchmarkSource", "BenchmarkVersion", "BudgetAccount", "CollectionSnapshot",
    "ComposableEnvSpec", "ContainerBaseSpec", "ContainerPool", "ContainerRuntime",
    "ContextGrader", "DataProvider", "DataRecipe", "DependencyUnavailable", "DirectAgent",
    "DirectTaskRunner", "EnvironmentAdapter", "EnvironmentSpec", "EnvironmentState",
    "EvalRun", "EvolutionEvent", "EvaluationJob", "GenericInput", "GenericTask",
    "GradeResult", "Grader", "GraderAdapter", "GraderSpec", "HarnessAdapter",
    "HarnessBudget", "IncrementalScheduler", "IssueTransport", "JudgeModelGrader",
    "LocalImageBuilder", "LocalSubmissionVerifier", "MCPToolProvider", "ManifestObserver",
    "ModelAdapter", "ModelResponse", "ModelSnapshot", "OverlaySpec", "PanelSpec", "Price",
    "Problem", "ProblemRevision", "Publisher", "Registry", "ReleaseTransport",
    "RemoteTextEnvironment", "RoleBindings", "ScoreRecord", "SharedRateLimiter",
    "SimilarityIndex", "SotaDynamicState", "SourceObserver", "StaticPublisher",
    "Submission", "SubmissionVerifier", "TaskEnvironment", "TaskInput", "TaskRunner",
    "TaskSpec", "TokenSimilarityIndex", "ToolRegistry", "ToolTransport", "WorkQueue",
    "build_control", "build_fail_collection", "build_site", "canonical_task_key",
    "capabilities", "check_control", "compare_runs", "confirm_evolution", "daily",
    "evolution_view", "export_hf_bundle", "freeze", "load_collection", "plan_calls", "release",
    "rescore_with_judges", "resolve_host_execution_plan", "review", "run_suite",
    "source_registry", "upsert_leaderboard_release", "validate_submission", "version_diff",
    "work",
]


def capabilities() -> dict:
    return {"schema_version": 1, "features": [
        {"name": "sources", "status": "implemented", "cli": "maintain daily/work/status", "python": "SourceObserver, BenchmarkAdapter",
         "scope": "manifest, Hugging Face dataset, git remote, HTTPS file and folder observers; immutable versions; leased extraction; catalog slices checked against their pins"},
        {"name": "models", "status": "implemented", "cli": "doctor/run", "python": "ModelAdapter",
         "scope": "three text protocols and ModelRouter; live model availability requires credentials"},
        {"name": "grading", "status": "implemented", "cli": "judge rescore", "python": "ContextGrader, JudgeModelGrader",
         "scope": "rule and unanimous multi-judge JSON grading; other task graders are extensions"},
        {"name": "budget", "status": "implemented", "cli": "budget plan; run --budget-usd --prices", "python": "BudgetAccount, SharedRateLimiter",
         "scope": "atomic conservative reservations and shared pacing; provider billing is not guaranteed"},
        {"name": "scheduling", "status": "partial", "cli": "schedule plan", "python": "IncrementalScheduler, EvaluationJob",
         "scope": "revision/protocol/config/freshness-aware cascade plans; execution requires an explicit reviewed callback"},
        {"name": "selection", "status": "implemented", "cli": "dedupe/review/collection build", "python": "SimilarityIndex, build_fail_collection",
         "scope": "reviewed, fresh, complete-panel selection; token similarity limited to 2000 tasks"},
        {"name": "control", "status": "implemented", "cli": "collection control/drift", "python": "build_control, check_control"},
        {"name": "evolution", "status": "implemented", "cli": "evolve confirm/list; collection monthly", "python": "confirm_evolution, compare_runs"},
        {"name": "agents", "status": "partial", "cli": "agent run", "python": "AgentAdapter, DirectAgent, ToolRegistry",
         "scope": "API-only sessions and allowlisted JSON tool loop; dedicated execution plugins required"},
        {"name": "mcp", "status": "extension", "python": "ToolTransport, MCPToolProvider",
         "scope": "tools/list and tools/call bridge; supply an initialized authenticated SDK transport"},
        {"name": "multimodal", "status": "implemented", "python": "Asset, AgentInput, AgentAdapter, EnvironmentAdapter",
         "scope": "typed image/audio/document asset injection and multimodal model adapters; audio/video scoring depends on model capability"},
        {"name": "submissions", "status": "implemented", "cli": "submission validate; review --kind submission", "python": "SubmissionVerifier",
         "scope": "local structural/hash/coverage checks; untrusted results remain self-reported and trigger no model calls"},
        {"name": "publishing", "status": "implemented", "cli": "publish site/release/package/export-hf", "python": "Publisher, export_hf_bundle",
         "scope": "local static site, reviewed immutable collection files, source ZIP, and 4-table pointer-only Hugging Face data plane bundle; remote upload remains maintainer-triggered"},
        {"name": "schemas", "status": "implemented", "cli": "schema list/export/validate", "python": "dynbench.core.schema"},
        {"name": "docker", "status": "implemented", "cli": "env pull; bench prepare/controls/run", "python": "DockerRunner, LayeredImageSpec",
         "scope": "isolated container graders, sidecar services, agent sandboxes, and non-intrusive base-image layer injection"},
        {"name": "cross_platform", "status": "implemented", "cli": "env profiles/align; bench run --env-profile", "python": "LayeredImageSpec, host_adapt_plan",
         "scope": "x86_64 emulation scaling on ARM hosts, SWE native arm64 rebuilds, Linux container desktop, macOS Tart, and Windows VM dispatch planning"},
        {"name": "composable_env", "status": "implemented", "cli": "env compose",
         "python": "ComposableEnvSpec, OverlaySpec, LocalImageBuilder, resolve_host_execution_plan",
         "scope": "local-first 4-layer BuildKit image composition (base, capability packs, benchmark/task overlays) and unified multi-OS execution planning"},
    ]}
