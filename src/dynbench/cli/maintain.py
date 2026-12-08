"""CLI subcommands for ``dynbench maintain`` (periodic zero-cost maintenance auditing)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.io import write_json
from ..core.resources import data_root
from ..maintenance.periodic import (
    audit_certified_records,
    audit_sota_state,
    audit_upstream_pins,
    build_maintenance_plan,
)

__all__ = [
    "add_audit_parser",
    "run_audit",
    "audit_certified_records",
    "audit_sota_state",
    "audit_upstream_pins",
    "build_maintenance_plan",
]


def add_audit_parser(maint_subparsers) -> None:
    """Register the ``dynbench maintain audit`` subcommand."""
    audit = maint_subparsers.add_parser(
        "audit",
        help="Zero-cost periodic audit of upstream pins, certified fingerprints, and SOTA-Fail state",
    )
    scope = audit.add_mutually_exclusive_group()
    scope.add_argument(
        "--only-certified",
        dest="only_certified",
        action="store_true",
        help="Audit only certified benchmarks (default)",
    )
    scope.add_argument(
        "--all-catalog",
        dest="only_certified",
        action="store_false",
        help="Audit all catalog benchmarks instead of only certified ones",
    )
    audit.set_defaults(only_certified=True)
    audit.add_argument(
        "--sota-state-dir",
        type=Path,
        default=None,
        help="Optional sharded SOTA-Fail dynamic state directory (default: <state-dir>/sota-state)",
    )
    audit.add_argument(
        "--stale-days",
        type=int,
        default=90,
        help="Certified record age threshold in days before flagging aging (default: 90)",
    )
    audit.add_argument(
        "--sota-recheck-days",
        type=int,
        default=30,
        help="Active SOTA-Fail task recheck threshold in days (default: 30)",
    )
    audit.add_argument(
        "--fail-on-issues",
        action="store_true",
        help="Exit non-zero (1) if any audit check fails or P0/P1 action item is present",
    )
    audit.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write the JSON audit report",
    )


def run_audit(args, *, root: Path | None = None) -> dict[str, Any]:
    """Run ``dynbench maintain audit`` strictly read-only with ``paid_model_calls == 0``."""
    repo_root = root if root is not None else data_root()
    plan = build_maintenance_plan(
        repo_root,
        args.state_dir,
        only_certified=bool(args.only_certified),
        max_certify_age_days=int(args.stale_days),
        sota_recheck_days=int(args.sota_recheck_days),
        sota_state_dir=args.sota_state_dir,
    )
    actions = plan.get("actions") or []
    p0_actions = [a for a in actions if a.get("priority") == "P0"]
    p1_actions = [a for a in actions if a.get("priority") == "P1"]
    p2_actions = [a for a in actions if a.get("priority") == "P2"]
    obs_health = (plan.get("observer_queue") or {}).get("health")
    obs_ok = obs_health.get("ok", True) if isinstance(obs_health, dict) else True

    ok = bool(
        plan["upstream_pins"]["ok"]
        and plan["certified_records"]["ok"]
        and obs_ok
        and not p0_actions
        and not p1_actions
    )
    result: dict[str, Any] = {
        "schema": plan["schema"],
        "ok": ok,
        "paid_model_calls": 0,
        "human_review_required": plan["human_review_required"],
        "summary": {
            "scope": plan["upstream_pins"]["scope"],
            "upstream_pins_covered": plan["upstream_pins"]["covered_schema_aware"],
            "upstream_pins_total": plan["upstream_pins"]["total"],
            "certified_total": plan["certified_records"]["total_certified"],
            "p0_count": len(p0_actions),
            "p1_count": len(p1_actions),
            "p2_count": len(p2_actions),
            "total_actions": len(actions),
        },
        "upstream_pins": plan["upstream_pins"],
        "certified_records": plan["certified_records"],
        "observer_queue": plan["observer_queue"],
        "sota_state": plan["sota_state"],
        "actions": actions,
    }
    if getattr(args, "output", None):
        write_json(args.output, result)
    return result
