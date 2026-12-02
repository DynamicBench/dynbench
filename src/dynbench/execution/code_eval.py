"""Small code-generation to container-grader pipeline."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..adapters.models.api import ModelError
from ..core.config import ModelEndpoint
from ..core.models import ModelResponse, TaskInput, TaskSpec
from .docker import DockerRunner, HarnessSpec
from .grading import ContainerScore, DeclaredPassGrader

if TYPE_CHECKING:
    from ..adapters.benchmarks.container import ContainerTaskRecord


@dataclass(frozen=True)
class CodeEvaluation:
    status: str
    model_id: str
    task_id: str
    response: ModelResponse | None
    code: str | None
    run: object | None
    score: ContainerScore | None


def extract_code(text: str) -> str:
    """Extract one fenced code block, or accept a plain code response."""
    blocks = re.findall(r"```(?:python|py)?\s*\n?(.*?)```", text, re.IGNORECASE | re.DOTALL)
    code = blocks[0] if len(blocks) == 1 else text
    code = code.strip()
    if not code or len(code.encode()) > 256 * 1024:
        raise ValueError("Code response is empty, ambiguous, or too large")
    if len(blocks) > 1:
        raise ValueError("Multiple code blocks are ambiguous")
    return code


def evaluate_code_task(model: ModelEndpoint, record: "ContainerTaskRecord", grader: HarnessSpec,
                       *, runner: DockerRunner | None = None, limiter=None,
                       run_id: str | None = None, state_dir: Path | None = None,
                       max_output_tokens: int = 1024, adapter=None) -> CodeEvaluation:
    """Generate answer-blind code, then grade it only inside a pinned image."""
    from ..adapters.models.api import APIModelAdapter
    prompt = record.task.payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Code task payload requires a prompt")
    task = TaskInput(record.task.task_id,
                     prompt + "\n\nReturn exactly one Python code block and no explanation.", (), "code")
    spec = TaskSpec(runner="code-generation/v1", prompt_template="{question}",
                    grader="container/declared-pass/v1", max_output_tokens=max_output_tokens)
    try:
        response = (adapter or APIModelAdapter(model, limiter=limiter)).generate(task, spec, 0)
    except ModelError as error:
        return CodeEvaluation(error.status, model.config_id, record.task.task_id, None, None, None, None)
    try:
        code = extract_code(response.text)
    except ValueError:
        return CodeEvaluation("response_error", model.config_id, record.task.task_id, response, None, None, None)
    payload = {"reference": record.reference or {}, "submission": {"code": code}}
    graded_task = type(record.task)(record.task.task_id, payload, record.task.benchmark_id, record.task.source_revision)
    evidence = (runner or DockerRunner()).run(grader, graded_task, run_id=run_id, state_dir=state_dir)
    score = DeclaredPassGrader().score(graded_task, evidence)
    return CodeEvaluation("completed" if score.status == "scored" else evidence.status,
                          model.config_id, record.task.task_id, response, code, evidence, score)
