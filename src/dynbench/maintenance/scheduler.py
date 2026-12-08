"""Incremental/cascade planning. Executing callbacks is explicitly opt-in."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict
from datetime import datetime, timezone

from ..core.config import routing_policy
from ..core.io import digest
from ..maintenance.state import Ledger


@dataclass(frozen=True)
class EvaluationJob:
    job_id: str
    task_id: str
    task_revision: str
    protocol_hash: str
    model_id: str
    slot: int
    reason: str
    priority: int


def _parse_iso_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class IncrementalScheduler:
    def plan(self, state_dir, tasks, models, spec, previous_runs: list[str], *, attempts: int = 1,
             max_age_days: int = 30, stages: list[list[str]] | None = None) -> dict:
        if not 1 <= attempts <= 20 or max_age_days < 1:
            raise ValueError("Invalid scheduling policy")
        stages = stages or [[model.config_id for model in models]]
        declared = [key for stage in stages for key in stage]
        if len(set(declared)) != len(declared) or set(declared) != {model.config_id for model in models}:
            raise ValueError("Cascade stages must partition the selected model panel")
        protocol = asdict(spec)
        if policy := routing_policy(models):
            protocol["routing_policy"] = policy
        protocol_hash = digest(protocol)
        configs = {model.config_id: digest(model.local_fingerprint()) for model in models}
        observed = {}
        ledger = Ledger(state_dir / "state.sqlite")
        try:
            for run_id in previous_runs:
                manifest = ledger.run(run_id)
                if manifest["protocol_hash"] != protocol_hash:
                    continue
                scores = ledger.latest_scores(run_id)
                for key, attempt in ledger.latest(run_id).items():
                    if key[0] not in configs or manifest.get("local_model_config_hashes", {}).get(key[0]) != configs[key[0]]:
                        continue
                    if key not in observed or _parse_iso_utc(attempt["started_at"]) > _parse_iso_utc(observed[key][0]["started_at"]):
                        observed[key] = (attempt, scores.get(attempt["attempt_id"]))
        finally:
            ledger.close()
        jobs, skipped_success, skipped_complete = [], [], []
        for task in tasks:
            solved = False
            for stage in stages:
                stage_pending = False
                stage_jobs = []
                for model_id in stage:
                    for slot in range(attempts):
                        old = observed.get((model_id, task.problem_id, slot))
                        reason = "missing"
                        if old:
                            attempt, score = old
                            age = (datetime.now(timezone.utc) - _parse_iso_utc(attempt["started_at"])).total_seconds() / 86400
                            if attempt["task_revision"] != task.revision_hash:
                                reason = "revision_changed"
                            elif age < 0 or age > max_age_days:
                                reason = "stale"
                            elif attempt["status"] != "completed" or not score or score.get("status") != "scored" or type(score.get("passed")) is not bool:
                                reason = "retry_or_unscored"
                            elif score["evaluator_id"] == spec.grader:
                                if score["passed"]:
                                    solved = True
                                continue
                            else:
                                reason = "evaluator_changed"
                        stage_pending = True
                        key = digest([task.revision_hash, protocol_hash, configs[model_id], slot])
                        stage_jobs.append(EvaluationJob(key, task.problem_id, task.revision_hash, protocol_hash, model_id, slot, reason,
                                                        0 if reason in {"revision_changed", "stale"} else 1))
                if solved:
                    skipped_success.append(task.problem_id)
                    break
                if stage_pending:
                    jobs.extend(stage_jobs)
                    break  # Later cascade stages await this stage's valid failures.
            else:
                skipped_complete.append(task.problem_id)
        return {"protocol_hash": protocol_hash, "jobs": [asdict(job) for job in sorted(jobs, key=lambda j: (j.priority, j.job_id))],
                "already_solved": skipped_success, "complete_panel_failure_evidence": skipped_complete,
                "paid_model_calls": 0, "execution": "explicit-reviewed-callback-required"}

    def execute(self, jobs: list[dict], handler, *, max_jobs: int = 10, workers: int = 1) -> list:
        if not callable(handler) or not 1 <= workers <= 32 or max_jobs < 1:
            raise ValueError("Invalid scheduler executor")
        # Handlers create their own DB connections and use shared rate/budget guards.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(handler, jobs[:max_jobs]))
