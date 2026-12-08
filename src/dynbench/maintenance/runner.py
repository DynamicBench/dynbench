from __future__ import annotations

import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from ..adapters.benchmarks.mmlu_pro import load_suite
from ..adapters.models.api import APIModelAdapter, ModelError
from ..core.config import ModelEndpoint, doctor, routing_policy
from ..core.io import digest, now, write_json
from ..core.models import ModelResponse, TaskSpec
from ..graders.rule import MultipleChoiceGrader
from .state import Ledger
from .budget import BudgetAccount, Price, SharedRateLimiter, plan_calls


class DirectTaskRunner:
    """Object adapter for the public TaskRunner contract."""
    def run_suite(self, state_dir, suite_path, models, spec, attempts, run_id, **limits):
        return run_suite(state_dir, suite_path, models, spec, attempts, run_id, **limits)


@contextmanager
def run_lock(state_dir: Path, run_id: str):
    from ..core.contracts import identifier
    identifier(run_id)
    try:
        import fcntl
    except ImportError:
        from ..core.contracts import DependencyUnavailable
        raise DependencyUnavailable("Register a run-lock adapter on platforms without POSIX file locking") from None
    path = state_dir / "locks" / (run_id + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("This run is already active in another process") from None
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def score_attempt(ledger: Ledger, task, attempt: dict) -> None:
    response = ModelResponse(**attempt["response"])
    score = MultipleChoiceGrader().score(task, response)
    ledger.add_score(uuid.uuid4().hex, attempt["attempt_id"],
                     {**asdict(score), "created_at": now(), "attempt_id": attempt["attempt_id"]})


def run_suite(state_dir: Path, suite_path: Path, models: list[ModelEndpoint], spec: TaskSpec,
              attempts: int, run_id: str, *, max_calls: int = 100, retry_errors: bool = False,
              budget_usd: str | None = None, prices: dict[str, Price] | None = None) -> dict:
    with run_lock(state_dir, run_id):
        return _run_suite(state_dir, suite_path, models, spec, attempts, run_id, max_calls=max_calls,
                          retry_errors=retry_errors, budget_usd=budget_usd, prices=prices)


def _run_suite(state_dir: Path, suite_path: Path, models: list[ModelEndpoint], spec: TaskSpec,
               attempts: int, run_id: str, *, max_calls: int, retry_errors: bool,
               budget_usd: str | None, prices: dict[str, Price] | None) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}", run_id):
        raise ValueError("Invalid run ID")
    if spec.grader != MultipleChoiceGrader.evaluator_id:
        raise ValueError("This runner uses the choice rule grader; use judge rescore or a dedicated runner")
    if spec.runner != "direct_multiple_choice/v1" or spec.tools or spec.environment != "remote-text-api/no-tools/v1":
        raise ValueError("Use agent run or a registered dedicated runner for this execution contract")
    if not 1 <= attempts <= 20 or not 1 <= spec.max_output_tokens <= 100000:
        raise ValueError("Invalid attempts or output token budget")
    if spec.temperature is not None and not 0 <= spec.temperature <= 2:
        raise ValueError("temperature must be between 0 and 2")
    if not 1 <= max_calls <= 100000:
        raise ValueError("max_calls must be positive and at most 100000")
    check = doctor(models)
    if not check["ready"]:
        raise ValueError("Missing credentials; run doctor for the selected models before evaluation")
    suite, tasks = load_suite(suite_path)
    plan = plan_calls(tasks, models, spec, prices or {}, attempts) if budget_usd is not None else None
    protocol = asdict(spec)
    if policy := routing_policy(models):
        protocol["routing_policy"] = policy
    protocol_hash = digest(protocol)
    fingerprint = digest({"suite": suite["content_hash"], "protocol": protocol, "attempts": attempts,
                          "models": [model.local_fingerprint() for model in models]})
    if budget_usd is not None:
        fingerprint = digest([fingerprint, budget_usd, {key: asdict(value) for key, value in (prices or {}).items()}])
    manifest = {"schema_version": 1, "run_id": run_id, "fingerprint": fingerprint,
                "created_at": now(), "snapshot_id": suite["snapshot_id"],
                "suite_content_hash": suite["content_hash"], "protocol_hash": protocol_hash,
                "protocol": protocol, "models": [model.identity() for model in models],
                "attempts_per_model": attempts, "synthetic": all(model.is_mock for model in models),
                "task_count": len(tasks), "verification_level": "local_unverified"}
    manifest["local_model_config_hashes"] = {model.config_id: digest(model.local_fingerprint()) for model in models}
    ledger = Ledger(state_dir / "state.sqlite")
    budget = None
    try:
        manifest = ledger.create_run(run_id, manifest)
        if budget_usd is not None:
            budget = BudgetAccount(state_dir, run_id, budget_usd, prices or {})
        run_dir = state_dir / "runs" / run_id
        write_json(run_dir / "manifest.json", manifest, immutable=True)
        # A private immutable copy allows later rescore without re-fetching source data.
        write_json(run_dir / "suite.json", suite, immutable=True)
        previous = ledger.latest(run_id)
        scores = ledger.latest_scores(run_id)
        calls = 0
        blocked = set()
        budget_blocked = 0
        limiter = SharedRateLimiter(state_dir)
        costs = {(row["model_id"], row["task_id"]): row["reservation_micros_per_generation"] for row in plan["calls"]} if plan else {}
        for model in models:
            adapter = APIModelAdapter(model, limiter=limiter)
            for task in tasks:
                for slot in range(attempts):
                    key = (model.config_id, task.problem_id, slot)
                    old = previous.get(key)
                    if old and old["status"] == "completed":
                        if old["attempt_id"] not in scores:
                            score_attempt(ledger, task, old)
                        continue
                    if old and not retry_errors:
                        continue
                    if calls >= max_calls or model.config_id in blocked:
                        continue  # Missing slots remain visible as not_run in the report.
                    start = time.monotonic()
                    attempt_id = uuid.uuid4().hex
                    reserved = costs.get((model.config_id, task.problem_id), 0)
                    if budget and not budget.reserve(attempt_id, reserved):
                        budget_blocked += 1
                        continue
                    record = {"attempt_id": attempt_id, "run_id": run_id, "model_id": model.config_id,
                              "task_id": task.problem_id, "task_revision": task.revision_hash,
                              "protocol_hash": protocol_hash, "slot": slot,
                              "sequence": old["sequence"] + 1 if old else 0, "started_at": now(),
                              "synthetic": model.is_mock}
                    calls += 1
                    try:
                        response = adapter.generate(task.model_input(), spec, slot)
                        record.update(status="completed", response=asdict(response))
                    except ModelError as error:
                        record.update(status=error.status, response=None)
                        if error.status in {"auth_error", "configuration_error", "fallback_error", "gateway_refused", "budget_exhausted"}:
                            blocked.add(model.config_id)
                    record["duration_seconds"] = round(time.monotonic() - start, 4)
                    if budget:
                        accounted = reserved
                        if record["status"] == "completed":
                            usage = response.usage
                            if model.is_mock:
                                accounted = 0
                            elif isinstance(usage, dict) and all(type(usage.get(key)) is int and usage[key] >= 0 for key in ("input_tokens", "output_tokens")):
                                accounted = prices[model.config_id].cost(usage["input_tokens"], usage["output_tokens"])
                                accounted += reserved // 3 * max(0, response.http_requests - 1)
                        budget.settle(attempt_id, accounted)
                        record["cost_accounting_micros"] = accounted
                    ledger.add_attempt(record)
                    previous[key] = record
                    if record["status"] == "completed":
                        score_attempt(ledger, task, record)
        result = {"run_id": run_id, "model_calls_this_invocation": calls,
                "maximum_http_requests_this_invocation": 0 if manifest["synthetic"] else calls * 3,
                "synthetic": manifest["synthetic"], "manifest": str(run_dir / "manifest.json")}
        if budget:
            result.update(budget=budget.summary(), budget_blocked_slots=budget_blocked)
        return result
    finally:
        ledger.close()
        if budget:
            budget.close()


def rescore(state_dir: Path, run_id: str) -> dict:
    ledger = Ledger(state_dir / "state.sqlite")
    try:
        manifest = ledger.run(run_id)
        if manifest["protocol"]["grader"] != MultipleChoiceGrader.evaluator_id:
            raise ValueError("Rescore requires the same evaluator; evaluator changes need a new protocol")
        suite, tasks = load_suite(state_dir / "runs" / run_id / "suite.json")
        by_id = {task.problem_id: task for task in tasks}
        count = 0
        for attempt in ledger.latest(run_id).values():
            if attempt["status"] == "completed":
                score_attempt(ledger, by_id[attempt["task_id"]], attempt)
                count += 1
        return {"run_id": run_id, "new_score_records": count, "model_calls": 0}
    finally:
        ledger.close()

