from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Protocol

from .io import digest


@dataclass(frozen=True)
class TaskInput:
    """The only task information available to a target model adapter."""

    task_id: str
    question: str
    options: tuple[str, ...]
    category: str


@dataclass(frozen=True)
class ProblemRevision:
    problem_id: str
    upstream_id: str
    benchmark_id: str
    source_revision: str
    question: str
    options: tuple[str, ...]
    answer: str
    category: str
    original_source: str
    language: str = "en"
    modality: str = "text"
    review_status: str = "unreviewed"

    def __post_init__(self) -> None:
        if not self.question.strip() or not 2 <= len(self.options) <= 26:
            raise ValueError("Invalid question or option count")
        if len(self.answer) != 1 or self.answer not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[:len(self.options)]:
            raise ValueError("Invalid reference answer")
        if not self.upstream_id or not self.problem_id.startswith(self.benchmark_id + ":"):
            raise ValueError("A namespaced upstream ID is required")

    @property
    def revision_hash(self) -> str:
        return digest(asdict(self))

    @property
    def content_hash(self) -> str:
        return digest({"question": self.question, "options": self.options})

    def model_input(self) -> TaskInput:
        return TaskInput(self.problem_id, self.question, self.options, self.category)


PROMPT_TEMPLATE = (
    "Answer this multiple-choice question. You may reason before answering.\n"
    "End your response with exactly: FINAL: <one option letter>.\n\n"
    "Subject: {category}\nQuestion: {question}\n{options}"
)


@dataclass(frozen=True)
class TaskSpec:
    runner: str = "direct_multiple_choice/v1"
    prompt_template: str = PROMPT_TEMPLATE
    grader: str = "rule/multiple_choice/v1"
    pass_rule: str = "one valid final option equals the reference answer"
    max_output_tokens: int = 2048
    temperature: float | None = None
    reasoning_effort: str | None = None
    tools: tuple[str, ...] = ()
    environment: str = "remote-text-api/no-tools/v1"
    grader_config: dict = field(default_factory=dict)

    @property
    def protocol_hash(self) -> str:
        return digest(asdict(self))

    def render(self, task: TaskInput) -> str:
        return self.prompt_template.format(
            question=task.question,
            category=task.category,
            options="\n".join(f"{chr(65 + i)}. {value}" for i, value in enumerate(task.options)),
        )


@dataclass(frozen=True)
class ModelResponse:
    text: str
    returned_model: str
    usage: dict
    finish_reason: str = "unknown"
    routed_model: str | None = None
    http_requests: int = 1
    # The model that actually answered, as the gateway reports it (magpie: X-Magpie-Model).
    served_model: str | None = None
    # True when the reply came from the opt-in response cache (no request was sent).
    cache_hit: bool = False
    # Function calls the model asked for: ({"id", "name", "arguments": dict | None, "raw_arguments": str}, ...).
    # ``arguments`` is None when the model's argument text was not a JSON object (kept in raw_arguments).
    tool_calls: tuple = ()


@dataclass(frozen=True)
class ScoreRecord:
    status: str
    passed: bool | None
    native_metrics: dict
    evaluator_id: str
    pass_rule: str
    evidence: dict


class ModelAdapter(Protocol):
    def generate(self, task: TaskInput, spec: TaskSpec, slot: int) -> ModelResponse: ...


class Grader(Protocol):
    def score(self, task: ProblemRevision, response: ModelResponse) -> ScoreRecord: ...

