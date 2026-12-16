"""Benchmark plugin base: one ``TaskKind`` per way of asking and grading.

A catalog entry names a ``task_kind``; the kind supplies everything that is
specific to that family of benchmarks:

* ``load``      - answer-blind tasks plus a separate grading reference
* ``render``    - the exact model input (hashed into every record)
* ``run_task``  - single-shot by default; interactive kinds override it
* ``grade``     - rule, Docker test container, model judge or desktop verifier
* ``controls``  - model-free checks that the grader rejects bad answers and
                  (where an oracle exists) accepts a known-good one
* ``prepare``   - optional one-time setup (images, upstream checkout, toolchain)

Every kind emits the same result row (``ROW_FIELDS``) so aggregation, cost
accounting and audits do not depend on the benchmark. Rows store hashes only:
no prompt, raw response, extracted answer or credential.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..adapters.benchmarks.container import ContainerBenchmarkAdapter, ContainerTaskRecord
from ..core.io import file_digest, utc_now
from ..core.layer_contracts import GradeContractError, GradeResult
from ..core.models import TaskInput, TaskSpec

# Fields every result row carries, whatever the kind (values may be None).
ROW_FIELDS = ("benchmark_id", "provenance", "task_kind", "task_id", "source_revision", "tasks_file_sha256",
              "model_config_id", "requested_model", "returned_model", "served_model", "model_config_fingerprint",
              "prompt_sha256", "task_protocol_hash", "max_output_tokens", "grader",
              "reference_in_model_input", "status", "finish_reason", "usage", "output_truncated",
              "response_sha256", "latency_s", "passed")
TRUNCATED = {"length", "max_tokens", "incomplete"}


def sha(value: str | bytes) -> str:
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode("utf-8")).hexdigest()


def stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%S")


def run_id(*parts: str) -> str:
    """Docker-run IDs allow only [A-Za-z0-9_.-]; upstream task IDs contain ':' and '/'."""
    value = re.sub(r"[^A-Za-z0-9.-]+", "-", "-".join(parts)).strip("-")
    if len(value) > 120:
        value = value[:100] + "-" + sha(value)[:16]
    return value


def revision(root: Path, entry: dict) -> str:
    if entry.get("revision"):
        return entry["revision"]
    return json.loads((root / entry["source"]).read_text(encoding="utf-8"))["revision"]


@dataclass
class ModelHandle:
    """A configured endpoint plus its adapter; the key stays in the environment."""
    endpoint: object
    adapter: object
    fingerprint: str

    @classmethod
    def from_endpoint(cls, endpoint) -> "ModelHandle":
        from ..adapters.models.api import APIModelAdapter
        return cls(endpoint, APIModelAdapter(endpoint), sha(json.dumps(endpoint.local_fingerprint(), sort_keys=True)))

    def describe(self) -> dict:
        return {"model_config_id": self.endpoint.config_id, "requested_model": self.endpoint.model_name,
                "model_config_fingerprint": self.fingerprint}


@dataclass
class RunContext:
    root: Path
    state_dir: Path
    stamp: str = field(default_factory=stamp)
    max_output_tokens: int = 2048
    judge: ModelHandle | None = None
    options: dict = field(default_factory=dict)
    # Extra model roles by name (judge is kept in ``judge`` for compatibility); see capabilities.ROLES.
    roles: dict = field(default_factory=dict)

    def role(self, name: str) -> ModelHandle | None:
        return self.judge if name == "judge" else self.roles.get(name)
    _runner: object = None
    _cache: dict = field(default_factory=dict)
    _locks: dict = field(default_factory=dict)
    _locks_guard: object = field(default_factory=threading.Lock)

    @property
    def runner(self):
        if self._runner is None:
            from ..execution.docker import DockerRunner
            self._runner = DockerRunner()
        return self._runner

    def cached(self, key: str, factory: Callable):
        """Compute once per key, also when parallel tasks ask at the same time (one clone, one build)."""
        if key in self._cache:
            return self._cache[key]
        with self._locks_guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            if key not in self._cache:
                self._cache[key] = factory()
        return self._cache[key]


class TaskKind:
    """Base class; subclasses register with ``@register``."""

    name = ""
    grader_id = ""
    # none | docker-grader | docker-task | model-judge | desktop-vm
    environment = "none"
    prompt_template = "{question}"
    interactive = False
    # The loop that drives the model (a key of capabilities.HARNESSES), the
    # inputs it must send the model (ModelEndpoint vocabulary) and the actions
    # it must let the model take. A catalog entry can ask for more with ``requires``.
    harness = "direct-api"
    needs_model: tuple[str, ...] = ("text",)
    needs_actions: tuple[str, ...] = ()
    # Model roles every entry of this kind needs (catalog entries can add more with ``roles``).
    roles: tuple[str, ...] = ("subject",)

    # ---- catalog
    def check_entry(self, root: Path, entry: dict) -> None:
        if not entry.get("tasks"):
            raise ValueError(f"{entry.get('benchmark_id')}: tasks file required")

    def tasks_digest(self, root: Path, entry: dict, *, state_dir: Path | None = None) -> str | None:
        if not entry.get("tasks"):
            return None
        from ..core.data import resolve_tasks_path
        path = resolve_tasks_path(root, entry, state_dir=state_dir)
        return file_digest(path) if path.is_file() else None

    def load(self, root: Path, entry: dict, limit: int, *, state_dir: Path | None = None,
             auto_pull: bool = False) -> tuple[ContainerTaskRecord, ...]:
        from ..core.data import ensure_tasks, resolve_tasks_path
        from ..core.resources import default_state_dir
        sd = state_dir if state_dir is not None else default_state_dir()
        path = ensure_tasks(root, sd, entry) if auto_pull else resolve_tasks_path(root, entry, state_dir=sd)
        if not path.is_file():
            raise FileNotFoundError(
                f"{entry['benchmark_id']}: tasks file missing at {path} "
                f"(run `dynbench data pull --select {entry['benchmark_id']}`)"
            )
        return ContainerBenchmarkAdapter().load(path, benchmark_id=entry["benchmark_id"],
                                                revision=revision(root, entry), limit=limit)

    def requirements(self, root: Path, entry: dict) -> dict:
        """What a run needs besides a model: images, judge, VM ... (for doctor/plan)."""
        return {"environment": self.environment}

    def prepare(self, ctx: RunContext, entry: dict, records) -> dict:
        return {"benchmark_id": entry["benchmark_id"], "prepared": False, "note": "nothing to prepare"}

    # ---- model input
    def question(self, payload: dict) -> str:
        return payload.get("question") or payload.get("prompt") or payload.get("instruction") or ""

    def task_spec(self, max_output_tokens: int, reasoning_effort: str | None = None) -> TaskSpec:
        return TaskSpec(prompt_template=self.prompt_template, max_output_tokens=max_output_tokens,
                        reasoning_effort=reasoning_effort, grader=self.grader_id)

    def effective_reasoning_effort(self, ctx: RunContext, model: ModelHandle | None = None) -> str | None:
        return ctx.options.get("reasoning_effort") or (getattr(model.endpoint, "reasoning_effort", None) if model else None)

    def task_input(self, record: ContainerTaskRecord) -> TaskInput:
        return TaskInput(record.task.task_id, self.question(record.task.payload), (), self.name)

    def leaks(self, record: ContainerTaskRecord, prompt: str) -> bool:
        """True when any long reference string appears in the model input."""
        if "reference" in record.task.payload:
            return True
        ref = record.reference or {}
        secrets = [t for t in ref.get("tests", []) if isinstance(t, str) and len(t) > 12]
        for key in ("test", "canonical_solution", "solution"):
            if isinstance(ref.get(key), str) and len(ref[key]) > 12:
                secrets.append(ref[key])
        return any(s in prompt for s in secrets)

    # ---- execution
    def base_row(self, ctx: RunContext, entry: dict, record, model: ModelHandle, spec: TaskSpec, prompt: str) -> dict:
        from ..execution.harness_v2 import ProtocolFingerprint
        from ..environments.agent import agent_fields, protocol_environment
        from .capabilities import effective_harness
        harness_obj = ctx.options.get("harness")
        harness_id = getattr(harness_obj, "harness_id", None) or effective_harness(self, entry)
        harness_version = getattr(harness_obj, "version", None) or getattr(harness_obj, "config_sha256", None) or "builtin"
        fp = ProtocolFingerprint(
            model_id=model.endpoint.model_name,
            harness_id=harness_id,
            harness_version=str(harness_version)[:32],
            env_profile=protocol_environment(ctx, entry),
            reasoning_effort=spec.reasoning_effort,
            tool_budget=ctx.options.get("max_steps"),
        )
        return {**agent_fields(ctx, entry), "benchmark_id": entry["benchmark_id"],
                "provenance": entry["provenance"], "task_kind": self.name,
                "task_id": record.task.task_id, "source_revision": record.task.source_revision,
                "tasks_file_sha256": ctx.cached(
                    f"tasks-digest:{entry['benchmark_id']}:{entry.get('tasks')}",
                    lambda: self.tasks_digest(ctx.root, entry, state_dir=ctx.state_dir),
                ),
                "model_config_id": model.endpoint.config_id, "requested_model": model.endpoint.model_name,
                "model_config_fingerprint": model.fingerprint, "prompt_sha256": sha(prompt),
                "task_protocol_hash": spec.protocol_hash, "protocol_fingerprint_sha256": fp.sha256,
                "max_output_tokens": spec.max_output_tokens,
                "grader": self.grader_id, "reference_in_model_input": self.leaks(record, prompt),
                "timestamp": utc_now()}

    def run_task(self, ctx: RunContext, entry: dict, record, model: ModelHandle) -> dict:
        """Single-shot: one request, then ``grade``. A failed call is kept as a row."""
        from ..adapters.models.api import ModelError
        spec = self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model))
        task = self.task_input(record)
        prompt = spec.render(task)
        row = self.base_row(ctx, entry, record, model, spec, prompt)
        if row["reference_in_model_input"]:
            raise ValueError(f"reference leaked into model input for {entry['benchmark_id']}")
        started = time.time()
        try:
            response = self.send(ctx, record, task, spec, model)
        except ModelError as error:
            return {**row, "status": error.status, "passed": None, "latency_s": round(time.time() - started, 2)}
        row.update({"status": "model_response", "returned_model": response.returned_model,
                    "served_model": response.served_model,
                    "finish_reason": response.finish_reason, "usage": response.usage,
                    "output_truncated": response.finish_reason in TRUNCATED,
                    "http_requests": response.http_requests, "response_sha256": sha(response.text),
                    "cache_hit": response.cache_hit,
                    "latency_s": round(time.time() - started, 2),
                    **({"answer_raw": response.text} if ctx.options.get("keep_answers") else {})})
        try:
            grade = self.grade(ctx, entry, record, response.text, model=model)
            if isinstance(grade, GradeResult):
                grade = grade.to_dict()
            if not isinstance(grade, dict):
                raise GradeContractError("grade must return a dict or GradeResult")
            row.update(grade)
        except GradeContractError as exc:
            row.update(status="protocol_error", passed=None, verdict_error=str(exc))
        return row

    def send(self, ctx: RunContext, record, task: TaskInput, spec: TaskSpec, model: ModelHandle):
        """The one request of a single-shot task; kinds that send more than text override it."""
        return model.adapter.generate(task, spec, 0)

    def grade(self, ctx: RunContext, entry: dict, record, text: str, *, model: ModelHandle | None = None) -> dict | GradeResult:
        raise NotImplementedError

    def controls(self, ctx: RunContext, entry: dict, records) -> list[dict]:
        """Model-free grader checks. Each row: control, expected_pass, observed_pass, ok."""
        return []


KINDS: dict[str, TaskKind] = {}
_BUILTINS_LOADED = False


def _ensure_builtins() -> None:
    global _BUILTINS_LOADED
    if not _BUILTINS_LOADED:
        from . import kinds  # noqa: F401  (registers the built-in kinds)
        _BUILTINS_LOADED = True


def register(cls):
    if not cls.name or cls.name in KINDS:
        raise ValueError(f"task kind {cls.name!r} is empty or already registered")
    KINDS[cls.name] = cls()
    return cls


def get_kind(name: str) -> TaskKind:
    if name not in KINDS:
        _ensure_builtins()
    if name not in KINDS:
        raise ValueError(f"unknown task_kind {name!r}; known: {sorted(KINDS)}")
    return KINDS[name]


def all_kinds() -> dict[str, TaskKind]:
    _ensure_builtins()
    return dict(KINDS)
