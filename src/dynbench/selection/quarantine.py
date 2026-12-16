"""Per-benchmark circuit-breaker quarantine for multi-benchmark cascade and batch screening runs.

Distinguishes two strictly separate failure classes:

1. **Hard global halt (NEVER quarantined)**:
   - Forbidden account usage (``forbidden_account_used``, exit code 42)
   - Hard credential / billing / policy boundary violations
     (``auth_error``, ``gateway_refused``, ``budget_exhausted``, ``upstream_policy_refusal``,
     ``policy_violation``; exit code 44)
   These immediately halt the entire screening lane so billing/policy boundaries are never crossed.

2. **Per-benchmark quarantine (isolates unhealthy benchmark, healthy peers proceed)**:
   - Single-benchmark rapid quota drop (``rapid_quota_drop``, source exit code 43) when
     ``quarantine_on_quota_drop=True`` (default)
   - Excessive transient / unscored error rate (``error_rate > max_error_rate`` with
     ``rows >= min_tasks``) or repeated consecutive transient errors
     (``consecutive_errors >= max_consecutive_errors``) on statuses like ``model_error``,
     ``api_error``, ``rate_limited``, ``transport_error``, ``timeout``, ``environment_error``,
     ``harness_error``, ``grader_error``, ``judge_unparsed``, ``judge_truncated``.

An optional lane-wide escalation cap (``max_quarantined_benchmarks`` or ``max_quarantine_share``)
still halts the lane if an upstream outage hits multiple benchmarks simultaneously.
"""
from __future__ import annotations

import threading
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Mapping, Sequence

from ..core.io import utc_now

QUARANTINE_SCHEMA = "dynbench-benchmark-quarantine/v1"
FORBIDDEN_ACCOUNT_EXIT_CODE = 42
QUOTA_DROP_EXIT_CODE = 43
POLICY_HALT_EXIT_CODE = 44

# Hard global-halt statuses: NEVER quarantined; ALWAYS stop the entire run immediately.
HARD_HALT_STATUSES = frozenset({
    "forbidden_account_used",
    "auth_error",
    "gateway_refused",
    "budget_exhausted",
    "upstream_policy_refusal",
    "policy_violation",
})

# Transient / benchmark-local statuses eligible for per-benchmark quarantine.
QUARANTINABLE_STATUSES = frozenset({
    "rapid_quota_drop",
    "model_error",
    "api_error",
    "rate_limited",
    "transport_error",
    "timeout",
    "environment_error",
    "harness_error",
    "grader_error",
    "judge_unparsed",
    "judge_truncated",
})


class CascadeHardHaltError(RuntimeError):
    """Raised when a hard global halt (forbidden account or policy/auth failure) trips."""

    def __init__(self, reason: str, exit_code: int, halt_report: dict[str, Any]) -> None:
        self.reason = reason
        self.exit_code = int(exit_code)
        self.halt_report = halt_report
        super().__init__(f"Cascade hard halt ({reason}, exit_code={exit_code})")


@dataclass(frozen=True)
class QuarantinePolicy:
    """Configurable thresholds separating hard global halts from per-benchmark quarantine."""

    max_error_rate: float = 0.5
    min_tasks: int = 3
    max_consecutive_errors: int = 5
    quarantine_on_quota_drop: bool = True
    max_quarantined_benchmarks: int | None = None
    max_quarantine_share: float | None = None
    min_benchmarks_for_share_halt: int = 3

    def __post_init__(self) -> None:
        if not 0.0 <= float(self.max_error_rate) <= 1.0:
            raise ValueError("max_error_rate must be in [0.0, 1.0]")
        if type(self.min_tasks) is not int or self.min_tasks < 1:
            raise ValueError("min_tasks must be an integer >= 1")
        if type(self.max_consecutive_errors) is not int or self.max_consecutive_errors < 1:
            raise ValueError("max_consecutive_errors must be an integer >= 1")
        if self.max_quarantined_benchmarks is not None and (
            type(self.max_quarantined_benchmarks) is not int or self.max_quarantined_benchmarks < 1
        ):
            raise ValueError("max_quarantined_benchmarks must be an integer >= 1")
        if self.max_quarantine_share is not None and not 0.0 < float(self.max_quarantine_share) <= 1.0:
            raise ValueError("max_quarantine_share must be in (0.0, 1.0]")
        if type(self.min_benchmarks_for_share_halt) is not int or self.min_benchmarks_for_share_halt < 1:
            raise ValueError("min_benchmarks_for_share_halt must be an integer >= 1")


@dataclass(frozen=True)
class BenchmarkOutcome:
    """Structured result returned by one benchmark step in a multi-benchmark screening lane."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    exit_code: int = 0
    quota_drop_alerts: list[dict[str, Any]] = field(default_factory=list)
    policy_violations: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""


def _row_statuses(row: Mapping[str, Any]) -> tuple[str, ...]:
    found: list[str] = []
    for key in ("status", "judge_status", "grader_status"):
        val = row.get(key)
        if isinstance(val, str) and val:
            found.append(val)
    grading = row.get("grading")
    if isinstance(grading, Mapping):
        gs = grading.get("grader_status")
        if isinstance(gs, str) and gs:
            found.append(gs)
    return tuple(found)


def _find_hard_halt_status(rows: Sequence[Mapping[str, Any]]) -> str | None:
    for row in rows:
        for st in _row_statuses(row):
            if st in HARD_HALT_STATUSES:
                return st
    return None


def _is_transient_error_row(row: Mapping[str, Any]) -> str | None:
    """Return the transient error status label if ``row`` is an unscored transient error, else None."""
    statuses = _row_statuses(row)
    if row.get("passed") is not None:
        return None
    for st in statuses:
        if st in QUARANTINABLE_STATUSES:
            return st
    if row.get("judge_truncated") is True:
        return "judge_truncated"
    return None


class BenchmarkCircuitBreaker:
    """Thread-safe per-benchmark circuit breaker for multi-benchmark cascade runs."""

    def __init__(self, policy: QuarantinePolicy | None = None) -> None:
        self.policy = policy or QuarantinePolicy()
        self._lock = threading.Lock()
        self._evaluated: list[str] = []
        self._healthy: list[str] = []
        self._quarantined: dict[str, dict[str, Any]] = {}
        self._halted = False
        self._halt_info: dict[str, Any] | None = None

    @property
    def halted(self) -> bool:
        with self._lock:
            return self._halted

    @property
    def halt_info(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._halt_info) if self._halt_info is not None else None

    def is_quarantined(self, benchmark_id: str) -> bool:
        with self._lock:
            return benchmark_id in self._quarantined

    def quarantined_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._quarantined)

    def healthy_ids(self) -> list[str]:
        with self._lock:
            return list(self._healthy)

    def check_hard_halt(
        self,
        benchmark_id: str,
        rows: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any] | None:
        """Check raw non-resumed rows for hard global-halt statuses before deduplication."""
        hard_status = _find_hard_halt_status(rows)
        if hard_status is None:
            return None
        with self._lock:
            if benchmark_id not in self._evaluated:
                self._evaluated.append(benchmark_id)
            code = FORBIDDEN_ACCOUNT_EXIT_CODE if hard_status == "forbidden_account_used" else POLICY_HALT_EXIT_CODE
            decision = {
                "action": "halt",
                "benchmark_id": benchmark_id,
                "reason": hard_status,
                "exit_code": code,
                "rows_observed": len(rows),
                "tripped_at": utc_now(),
            }
            self._halted = True
            self._halt_info = decision
            return dict(decision)

    def evaluate_benchmark(
        self,
        benchmark_id: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        exit_code: int = 0,
        quota_drop_alerts: Sequence[Mapping[str, Any]] | None = None,
        policy_violations: Sequence[Mapping[str, Any]] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Evaluate one benchmark's rows and circuit-breaker signals.

        Returns a decision dict with ``action`` in ``{"proceed", "quarantine", "halt"}``.
        """
        q_alerts = [dict(a) for a in (quota_drop_alerts or ())]
        p_viols = [dict(v) for v in (policy_violations or ())]

        with self._lock:
            if benchmark_id not in self._evaluated:
                self._evaluated.append(benchmark_id)

            # 1) Hard global halts: forbidden account (rc=42) or policy/auth/budget violations.
            if exit_code == FORBIDDEN_ACCOUNT_EXIT_CODE or p_viols:
                decision = {
                    "action": "halt",
                    "benchmark_id": benchmark_id,
                    "reason": "forbidden_account_used",
                    "exit_code": FORBIDDEN_ACCOUNT_EXIT_CODE,
                    "violations": p_viols,
                    "tripped_at": utc_now(),
                }
                self._halted = True
                self._halt_info = decision
                return dict(decision)

            hard_status = _find_hard_halt_status(rows)
            if hard_status is not None:
                code = FORBIDDEN_ACCOUNT_EXIT_CODE if hard_status == "forbidden_account_used" else POLICY_HALT_EXIT_CODE
                decision = {
                    "action": "halt",
                    "benchmark_id": benchmark_id,
                    "reason": hard_status,
                    "exit_code": code,
                    "rows_observed": len(rows),
                    "tripped_at": utc_now(),
                }
                self._halted = True
                self._halt_info = decision
                return dict(decision)

            if exit_code == POLICY_HALT_EXIT_CODE:
                decision = {
                    "action": "halt",
                    "benchmark_id": benchmark_id,
                    "reason": "policy_violation",
                    "exit_code": POLICY_HALT_EXIT_CODE,
                    "rows_observed": len(rows),
                    "tripped_at": utc_now(),
                }
                self._halted = True
                self._halt_info = decision
                return dict(decision)

            # 2) Rapid quota drop (rc=43 or post-stage quota alerts).
            is_quota_drop = (exit_code == QUOTA_DROP_EXIT_CODE) or bool(q_alerts)
            if is_quota_drop:
                if not self.policy.quarantine_on_quota_drop:
                    decision = {
                        "action": "halt",
                        "benchmark_id": benchmark_id,
                        "reason": "rapid_quota_drop",
                        "exit_code": QUOTA_DROP_EXIT_CODE,
                        "alerts": q_alerts,
                        "tripped_at": utc_now(),
                    }
                    self._halted = True
                    self._halt_info = decision
                    return dict(decision)
                record = {
                    "benchmark_id": benchmark_id,
                    "reason": "rapid_quota_drop",
                    "source_exit_code": QUOTA_DROP_EXIT_CODE,
                    "rows_observed": len(rows),
                    "alerts": q_alerts,
                    "note": note,
                    "quarantined_at": utc_now(),
                }
                return self._record_quarantine_locked(benchmark_id, record)

            # 3) Per-benchmark transient / unscored error rate or consecutive error burst.
            status_counts: Counter[str] = Counter()
            error_rows = 0
            cur_consec = 0
            max_consec = 0
            for row in rows:
                err_st = _is_transient_error_row(row)
                if err_st is not None:
                    error_rows += 1
                    status_counts[err_st] += 1
                    cur_consec += 1
                    if cur_consec > max_consec:
                        max_consec = cur_consec
                else:
                    cur_consec = 0

            total_rows = len(rows)
            error_rate = round(error_rows / total_rows, 4) if total_rows else 0.0
            hit_consec = max_consec >= self.policy.max_consecutive_errors
            hit_rate = total_rows >= self.policy.min_tasks and error_rate > self.policy.max_error_rate
            if hit_consec or hit_rate:
                reason = "consecutive_transient_errors" if hit_consec else "excessive_transient_error_rate"
                record = {
                    "benchmark_id": benchmark_id,
                    "reason": reason,
                    "source_exit_code": exit_code,
                    "rows_observed": total_rows,
                    "error_rows": error_rows,
                    "error_rate": error_rate,
                    "max_consecutive_errors": max_consec,
                    "status_counts": dict(sorted(status_counts.items())),
                    "note": note,
                    "quarantined_at": utc_now(),
                }
                return self._record_quarantine_locked(benchmark_id, record)

            if benchmark_id not in self._healthy and benchmark_id not in self._quarantined:
                self._healthy.append(benchmark_id)
            return {
                "action": "proceed",
                "benchmark_id": benchmark_id,
                "rows_observed": total_rows,
                "error_rows": error_rows,
                "error_rate": error_rate,
            }

    def _record_quarantine_locked(self, benchmark_id: str, record: dict[str, Any]) -> dict[str, Any]:
        self._quarantined[benchmark_id] = record
        if benchmark_id in self._healthy:
            self._healthy.remove(benchmark_id)

        q_count = len(self._quarantined)
        eval_count = len(self._evaluated)
        cap = self.policy.max_quarantined_benchmarks
        share_cap = self.policy.max_quarantine_share

        escalate_reason: str | None = None
        if cap is not None and q_count >= cap:
            escalate_reason = f"lane_wide_quarantine_cap_reached ({q_count}/{cap})"
        elif (
            share_cap is not None
            and eval_count >= self.policy.min_benchmarks_for_share_halt
            and (q_count / eval_count) > share_cap
        ):
            escalate_reason = f"lane_wide_quarantine_share_exceeded ({q_count}/{eval_count})"

        if escalate_reason is not None:
            decision = {
                "action": "halt",
                "benchmark_id": benchmark_id,
                "reason": "lane_wide_outage",
                "detail": escalate_reason,
                "exit_code": QUOTA_DROP_EXIT_CODE,
                "quarantined_benchmarks": sorted(self._quarantined),
                "tripped_at": utc_now(),
            }
            self._halted = True
            self._halt_info = decision
            return dict(decision)

        return {"action": "quarantine", **record}

    def report(self) -> dict[str, Any]:
        with self._lock:
            quarantined_list = [dict(self._quarantined[bid]) for bid in sorted(self._quarantined)]
            healthy_list = list(self._healthy)
            halt = dict(self._halt_info) if self._halt_info is not None else None
            return {
                "schema": QUARANTINE_SCHEMA,
                "halted": self._halted,
                "halt_reason": halt.get("reason") if halt else None,
                "halt_exit_code": halt.get("exit_code") if halt else None,
                "halt_details": halt,
                "policy": asdict(self.policy),
                "summary": {
                    "evaluated_benchmarks": len(self._evaluated),
                    "healthy_benchmarks": len(healthy_list),
                    "quarantined_benchmarks": len(quarantined_list),
                    "halted": self._halted,
                },
                "healthy_benchmarks": healthy_list,
                "quarantined": quarantined_list,
            }


def run_multi_benchmark_batch(
    benchmark_ids: Sequence[str],
    run_benchmark_fn: Callable[[str], BenchmarkOutcome | Mapping[str, Any]],
    *,
    policy: QuarantinePolicy | None = None,
    on_quarantine: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run a multi-benchmark screening lane with per-benchmark circuit-breaker quarantine.

    Unhealthy benchmarks (single-benchmark ``rapid_quota_drop`` / ``rc=43`` or excessive
    transient ``model_error``/``timeout`` bursts) are quarantined into a structured
    ``dynbench-benchmark-quarantine/v1`` report while remaining healthy benchmarks proceed.
    Hard policy / forbidden-account violations (``rc=42``, ``auth_error``,
    ``upstream_policy_refusal``, ``budget_exhausted``) still halt the lane immediately.
    """
    breaker = BenchmarkCircuitBreaker(policy)
    healthy_rows: list[dict[str, Any]] = []
    quarantined_rows: dict[str, list[dict[str, Any]]] = {}
    skipped_due_to_halt: list[str] = []
    decisions: list[dict[str, Any]] = []

    for idx, bid in enumerate(benchmark_ids):
        raw = run_benchmark_fn(bid)
        if isinstance(raw, BenchmarkOutcome):
            outcome = raw
        elif isinstance(raw, Mapping):
            outcome = BenchmarkOutcome(
                rows=list(raw.get("rows") or ()),
                exit_code=int(raw.get("exit_code", 0)),
                quota_drop_alerts=list(raw.get("quota_drop_alerts") or ()),
                policy_violations=list(raw.get("policy_violations") or ()),
                note=str(raw.get("note") or ""),
            )
        else:
            raise TypeError(f"run_benchmark_fn({bid!r}) must return BenchmarkOutcome or dict, got {type(raw).__name__}")

        decision = breaker.evaluate_benchmark(
            bid,
            outcome.rows,
            exit_code=outcome.exit_code,
            quota_drop_alerts=outcome.quota_drop_alerts,
            policy_violations=outcome.policy_violations,
            note=outcome.note,
        )
        decisions.append(decision)
        action = decision["action"]
        if action == "halt":
            skipped_due_to_halt = list(benchmark_ids[idx + 1 :])
            break
        if action == "quarantine":
            quarantined_rows[bid] = list(outcome.rows)
            if on_quarantine is not None:
                on_quarantine(decision)
            continue
        healthy_rows.extend(outcome.rows)

    q_report = breaker.report()
    exit_code = int(q_report["halt_exit_code"]) if q_report["halted"] and q_report["halt_exit_code"] is not None else 0
    return {
        "schema": QUARANTINE_SCHEMA,
        "exit_code": exit_code,
        "halted": q_report["halted"],
        "halt_reason": q_report["halt_reason"],
        "quarantine_report": q_report,
        "healthy_rows": healthy_rows,
        "quarantined_rows": quarantined_rows,
        "skipped_due_to_halt": skipped_due_to_halt,
        "decisions": decisions,
    }


__all__ = [
    "FORBIDDEN_ACCOUNT_EXIT_CODE",
    "HARD_HALT_STATUSES",
    "POLICY_HALT_EXIT_CODE",
    "QUARANTINABLE_STATUSES",
    "QUARANTINE_SCHEMA",
    "QUOTA_DROP_EXIT_CODE",
    "BenchmarkCircuitBreaker",
    "BenchmarkOutcome",
    "CascadeHardHaltError",
    "QuarantinePolicy",
    "run_multi_benchmark_batch",
]
