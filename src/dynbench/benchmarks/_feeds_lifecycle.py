"""Six-stage lifecycle cells, Kaplan-Meier survival curve, outcome taxonomy, QA showcase, and pipeline feed."""
from __future__ import annotations

import statistics
from collections import Counter
from typing import Any, Iterable

try:
    from . import _feeds_common as _c
except ImportError:
    import sys as _sys

    _c = _sys.modules["dynbench_benchmarks__feeds_common"]

_proto = _c.load_sibling("_feeds_protocol")
board = _c.board
ledgers = _c.ledgers

LIFECYCLE_STAGES = _c.LIFECYCLE_STAGES
LIFECYCLE_OPTIONAL = _c.LIFECYCLE_OPTIONAL
PIPELINE_SCHEMA = _c.PIPELINE_SCHEMA
PUBLIC_SOTA_STATES = _c.PUBLIC_SOTA_STATES
TIER_ORDER = _c.TIER_ORDER
_clip = _c._clip
_days_between = _c._days_between
_earliest = _c._earliest
_family_entry_ids = _c._family_entry_ids
_fmt_speedup = _c._fmt_speedup
_latest = _c._latest
_parse_iso = _c._parse_iso
_parse_speedup = _c._parse_speedup
_public_model_label = _c._public_model_label
_sota_entry = _c._sota_entry
_protocol_leak_scan = _proto._protocol_leak_scan
has_token_overlap = _proto.has_token_overlap


def _stage_cell(reached: bool, at: Any = None, tasks: int = 0, *, sub: str | None = None,
                optional: bool = False) -> dict:
    """One ``StageCell``: ``{reached, at, tasks[, optional][, sub]}``; unreached cells carry no time or tasks."""
    cell: dict[str, Any] = {
        "reached": bool(reached),
        "at": at if reached and isinstance(at, str) and at else None,
        "tasks": max(0, int(tasks or 0)) if reached else 0,
    }
    if optional:
        cell["optional"] = True
    if reached and sub:
        cell["sub"] = sub
    return cell

def _empty_lifecycle() -> dict[str, dict]:
    return {s: _stage_cell(False, optional=s in LIFECYCLE_OPTIONAL) for s in LIFECYCLE_STAGES}

def entry_lifecycle(
    status_row: dict,
    accel_recs: Iterable[dict] | None = None,
    sota_entry: dict | None = None,
    cov_row: dict | None = None,
) -> dict[str, dict]:
    """The six lifecycle ``StageCell``s of one catalog entry; every stage is judged independently.

    1 onboarded  certified (fingerprint matches the files)            tasks = entry tasks, at = certified_at
    2 optimized  >= 1 per-entry acceleration record with zero_leak_verified and an equivalence proof;
                 global ``"*"`` records never count                   tasks = entry tasks, at = earliest verified_at
    3 evaluated  certified and tasks_tested > 0 (coverage, or public screening.scored); sub "screened" when panel-screened
    4 audited    public audit.audited_at                              tasks = audit.audited_tasks (fallback: audit.verified)
    5 archived   public archive.archived_at                           tasks = public non-candidate task rows
    6 sota_fail  >= 1 public active/graduated task                    tasks = active + graduated, at = earliest activation
    """
    row = status_row or {}
    snap = sota_entry or {}
    bid = row.get("benchmark_id")
    tasks = int(row.get("tasks") or 0)
    cells: dict[str, dict] = {}

    is_certified = row.get("state") == "certified"
    cells["onboarded"] = _stage_cell(is_certified, row.get("certified_at"), tasks)

    recs = [
        r for r in (accel_recs or [])
        if bid and bid in (r.get("benchmark_ids") or []) and ledgers.accel_counts_for_entry(r)
    ]
    best = max((x for x in (ledgers.speedup_x(r) for r in recs) if x is not None), default=None)
    cells["optimized"] = _stage_cell(
        bool(recs), _earliest(r.get("verified_at") for r in recs), tasks, sub=_fmt_speedup(best), optional=True
    )

    cov = cov_row if cov_row is not None else row
    screening = snap.get("screening") or {}
    scored = max(int(cov.get("tasks_tested") or 0), int(screening.get("scored") or 0))
    if tasks:
        scored = min(scored, tasks)
    screened = int(screening.get("panel_screened") or 0) > 0
    cells["evaluated"] = _stage_cell(is_certified and scored > 0, screening.get("screened_at"), scored,
                                     sub="screened" if screened else None)

    audit = snap.get("audit") or {}
    audited_tasks = (
        int(audit["audited_tasks"])
        if isinstance(audit.get("audited_tasks"), int) and audit["audited_tasks"] > 0
        else int(audit.get("verified") or 0)
    )
    cells["audited"] = _stage_cell(bool(audit.get("audited_at")), audit.get("audited_at"), audited_tasks)

    archive = snap.get("archive") or {}
    rows = [r for r in snap.get("tasks") or [] if r.get("status") in PUBLIC_SOTA_STATES]
    cells["archived"] = _stage_cell(bool(archive.get("archived_at")), archive.get("archived_at"), len(rows))

    live = [r for r in rows if r.get("status") in ("active", "graduated")]
    cells["sota_fail"] = _stage_cell(bool(live), _earliest(r.get("activated_at") for r in live), len(live))
    return cells

def family_lifecycle(entry_cells: list[dict[str, dict]]) -> dict[str, dict]:
    """Family stages: reached if any entry reached; tasks summed over reached entries; earliest ``at``."""
    out: dict[str, dict] = {}
    for stage in LIFECYCLE_STAGES:
        reached = [c[stage] for c in entry_cells if (c.get(stage) or {}).get("reached")]
        sub = None
        if stage == "optimized":
            sub = _fmt_speedup(max((x for x in (_parse_speedup(c.get("sub")) for c in reached) if x is not None),
                                   default=None))
        else:
            sub = next((c.get("sub") for c in reached if c.get("sub")), None)
        out[stage] = _stage_cell(
            bool(reached),
            _earliest(c.get("at") for c in reached),
            sum(int(c.get("tasks") or 0) for c in reached),
            sub=sub,
            optional=stage in LIFECYCLE_OPTIONAL,
        )
    return out

def lifecycle_mask(cells: dict[str, dict] | None) -> int:
    """Bit ``i`` set when ``LIFECYCLE_STAGES[i]`` is reached (the index ``lc`` field)."""
    cells = cells or {}
    return sum(1 << i for i, stage in enumerate(LIFECYCLE_STAGES) if (cells.get(stage) or {}).get("reached"))

def lifecycle_furthest(cells: dict[str, dict] | None) -> str | None:
    cells = cells or {}
    reached = [stage for stage in LIFECYCLE_STAGES if (cells.get(stage) or {}).get("reached")]
    return reached[-1] if reached else None

def _entry_lifecycles(
    status: list[dict],
    accel: list[dict] | None,
    sota: dict | None,
    coverage: dict | None = None,
) -> dict[str, dict[str, dict]]:
    cov_rows = (coverage or {}).get("benchmarks") if isinstance(coverage, dict) else None
    out: dict[str, dict[str, dict]] = {}
    for row in status:
        cid = row["benchmark_id"]
        cov_row = cov_rows.get(cid) if isinstance(cov_rows, dict) else None
        out[cid] = entry_lifecycle(row, accel or [], _sota_entry(sota, cid), cov_row if isinstance(cov_row, dict) else None)
    return out

def km_survival(rows: list[dict], *, now: str, max_points: int = 64) -> dict:
    """Kaplan–Meier survival of public SOTA-Fail tasks until a model solves them (graduation).

    A graduated task is an event at ``graduated_at - activated_at`` days; an active task is right-censored at
    ``now - activated_at`` (``now`` is the build time, so builds are reproducible); disputed, retired and
    candidate tasks are left out. ``S(t) = prod_{t_j <= t} (1 - d_j / n_j)`` with ``n_j`` the tasks still at
    risk at ``t_j`` (censored-at-``t_j`` tasks count as at risk). The median is the smallest event time with
    ``S <= 0.5``, or None when the curve never drops that far (show "not reached, > max_days").
    """
    obs: list[tuple[float, bool]] = []
    for row in rows or []:
        status = row.get("status")
        if status not in ("active", "graduated"):
            continue
        event = status == "graduated" and _parse_iso(row.get("graduated_at")) is not None
        days = _days_between(row.get("activated_at"), row.get("graduated_at") if event else now)
        if days is None:
            continue
        obs.append((round(days, 4), event))
    events = sum(1 for _, e in obs if e)
    result: dict[str, Any] = {
        "points": [],
        "median_days": None,
        "censored": len(obs) - events,
        "events": events,
        "max_days": round(max(d for d, _ in obs), 1) if obs else None,
    }
    if not obs:
        return result
    surv = 1.0
    points: list[list[float]] = [[0.0, 1.0]]
    median = None
    for t in sorted({d for d, e in obs if e}):
        at_risk = sum(1 for d, _ in obs if d >= t)
        died = sum(1 for d, e in obs if e and d == t)
        surv *= 1.0 - died / at_risk
        points.append([round(t, 1), round(surv, 4)])
        if median is None and surv <= 0.5 + 1e-12:
            median = round(t, 1)
    if result["max_days"] is not None and result["max_days"] > points[-1][0]:
        points.append([result["max_days"], round(surv, 4)])
    if len(points) > max_points >= 2:
        keep = sorted({round(i * (len(points) - 1) / (max_points - 1)) for i in range(max_points)})
        points = [points[i] for i in keep]
    result["points"] = points
    result["median_days"] = median
    return result

def _compute_family_taxonomy(
    *,
    stage: str,
    rung: str,
    blocker_reason: dict | None,
    tasks: int | None,
    tested: int,
    entry_ids: list[str],
    own_status: list[dict],
    raw_own: list[dict],
    errata: list[dict],
    sota: dict | None,
) -> dict[str, Any]:
    """Compute the 4-bucket problem/solution taxonomy for a single benchmark family."""
    is_onboarded = stage == "onboarded"
    own_ids = entry_ids if is_onboarded else []
    sota_map = (sota or {}).get("benchmarks") or {}
    sota_tasks_map = (sota or {}).get("tasks") or {}
    sota_rows = [r for cid in own_ids for r in (sota_tasks_map.get(cid) or [])]
    audits = [
        (sota_map.get(cid) or {}).get("audit")
        for cid in own_ids
        if isinstance((sota_map.get(cid) or {}).get("audit"), dict)
    ]

    # 1. unsolved_capability (genuine 0%-FN SOTA-Fail: active + pending_review)
    active = sum(1 for r in sota_rows if r.get("status") == "active")
    pending_review = sum(int(a.get("pending_candidates") or 0) for a in audits)
    cap_tasks = active + pending_review

    # Separate audit exclusions cleanly by root cause:
    # - truncation + environment exclusions belong strictly to unsolved_blocked (deduped against unscored_retry)
    # - extraction + grader + upstream_defect exclusions belong strictly to unsolved_task_defect
    unscored_retry_total = 0
    trunc_excl_total = 0
    env_excl_total = 0
    audit_infra_blocked_total = 0
    audited_defect_excluded = 0
    for a in audits:
        a_excl = int(a.get("excluded") or 0)
        a_unsc = int(a.get("unscored_retry") or 0)
        a_cls = a.get("excluded_by_class") if isinstance(a.get("excluded_by_class"), dict) else None
        unscored_retry_total += a_unsc
        if a_cls:
            a_trunc = int(a_cls.get("truncation") or 0)
            a_env = int(a_cls.get("environment") or 0)
            a_infra_excl = a_trunc + a_env
            a_defect_excl = (
                int(a_cls.get("extraction") or 0)
                + int(a_cls.get("grader") or 0)
                + int(a_cls.get("upstream_defect") or 0)
            )
            trunc_excl_total += a_trunc
            env_excl_total += a_env
            audit_infra_blocked_total += max(a_unsc, a_infra_excl)
            audited_defect_excluded += a_defect_excl
        else:
            audit_infra_blocked_total += a_unsc
            audited_defect_excluded += a_excl

    # 2. unsolved_task_defect (verified upstream dataset/GT defects & grader errata only)
    disputed = sum(1 for r in sota_rows if r.get("status") == "disputed")
    id_set = set(own_ids)
    own_errata = [r for r in errata if id_set & set(r.get("benchmark_ids") or [])] if is_onboarded else []
    own_defect_errata = [r for r in own_errata if ledgers.errata_kind(r.get("defect_category")) != "environment"]
    errata_defect_task_ids = {
        str(ref.get("task_id") or "")
        for r in own_defect_errata
        for ref in (r.get("task_refs") or [])
        if ref.get("task_id")
    }
    errata_defect_refs = len(errata_defect_task_ids)
    defect_tasks = max(disputed, audited_defect_excluded, errata_defect_refs)

    # 3. unsolved_blocked (un-onboardable / gated / missing modality / truncation + env / unscored infra)
    reasons: list[str] = []
    is_blocked = False
    blocked_tasks = 0
    unscored_or_infra = 0
    if rung == "blocked":
        is_blocked = True
        cat = (blocker_reason or {}).get("category") if isinstance(blocker_reason, dict) else None
        reasons.append(str(cat or "blocked"))
        blocked_tasks = int(tasks or 0)
    elif is_onboarded:
        needs_audio = any("audio" in ((e.get("requires") or {}).get("model") or []) for e in raw_own)
        if tested == 0 and needs_audio:
            is_blocked = True
            reasons.append("missing_audio_api")
            blocked_tasks = int(tasks or 0)
        env_errata_task_ids = {
            str(ref.get("task_id") or "")
            for r in own_errata
            if ledgers.errata_kind(r.get("defect_category")) == "environment"
            for ref in (r.get("task_refs") or [])
            if ref.get("task_id")
        }
        env_errata_refs = len(env_errata_task_ids)
        # Deduplicate env_errata_refs against unscored_retry_total / audit_infra_blocked_total
        infra_tasks = max(audit_infra_blocked_total, env_errata_refs)
        if unscored_retry_total > 0 or trunc_excl_total > 0:
            reasons.append("unscored_infra_retry")
        if env_excl_total > 0 or env_errata_refs > 0:
            reasons.append("environment_blocked")
        if infra_tasks > 0:
            unscored_or_infra = infra_tasks
            blocked_tasks = max(blocked_tasks, infra_tasks) if is_blocked else infra_tasks

    # 4. solved (cleanly solved in real model coverage/screening + graduated SOTA-Fail)
    grad_rows = [r for r in sota_rows if r.get("status") == "graduated"]
    graduated = len(grad_rows)
    first_solvers = sorted({
        _public_model_label(r.get("first_solver"))
        for r in grad_rows
        if _public_model_label(r.get("first_solver"))
    })
    grad_days = [
        d for d in (_days_between(r.get("activated_at"), r.get("graduated_at")) for r in grad_rows)
        if d is not None
    ]
    median_res = round(statistics.median(grad_days), 1) if grad_days else None
    solved_tasks = 0
    if is_onboarded:
        per_entry_solved = 0
        for st in own_status:
            cid = str(st.get("benchmark_id") or "")
            ent_tasks = int(st.get("tasks") or 0)
            cov_best = max((int(m.get("passed") or 0) for m in (st.get("tested_models") or [])), default=0)
            a_doc = (sota_map.get(cid) or {}).get("audit") or {}
            a_total = int(a_doc.get("audited_tasks") or 0)
            a_fails = int(a_doc.get("strict_dual_gate_fails") or 0)
            a_unsc = int(a_doc.get("unscored_retry") or 0)
            a_excl = int(a_doc.get("excluded") or 0)
            a_cls = a_doc.get("excluded_by_class") if isinstance(a_doc.get("excluded_by_class"), dict) else {}
            a_infra = int(a_cls.get("truncation") or 0) + int(a_cls.get("environment") or 0)
            a_overlap = min(a_unsc, a_infra, a_excl)
            a_disjoint_unsc = max(0, a_unsc - a_overlap)
            audit_solved = max(0, a_total - a_fails - a_disjoint_unsc) if a_total > 0 else 0
            ent_solved = max(cov_best, audit_solved)
            if ent_tasks > 0:
                ent_solved = min(ent_solved, ent_tasks)
            per_entry_solved += ent_solved
        solved_tasks = max(graduated, per_entry_solved)

    # Enforce per-family conservation: solved + blocked + capability + defect <= dataset_tasks
    dataset_tasks = int(tasks or 0)
    if dataset_tasks > 0:
        cap_tasks = min(cap_tasks, dataset_tasks)
        blocked_tasks = min(blocked_tasks, max(0, dataset_tasks - cap_tasks))
        defect_tasks = min(defect_tasks, max(0, dataset_tasks - cap_tasks - blocked_tasks))
        solved_tasks = min(solved_tasks, max(0, dataset_tasks - cap_tasks - blocked_tasks - defect_tasks))

    return {
        "solved": {
            "tasks": solved_tasks,
            "graduated": graduated,
            "first_solvers": first_solvers,
            "median_resolution_days": median_res,
        },
        "unsolved_blocked": {
            "tasks": blocked_tasks,
            "is_blocked": is_blocked,
            "reasons": sorted(set(reasons)),
            "unscored_or_infra_tasks": unscored_or_infra,
        },
        "unsolved_capability": {
            "tasks": cap_tasks,
            "active": active,
            "pending_review": pending_review,
        },
        "unsolved_task_defect": {
            "tasks": defect_tasks,
            "disputed": disputed,
            "audited_excluded": audited_defect_excluded,
            "errata_count": len(own_defect_errata),
        },
        "dataset_tasks": dataset_tasks,
    }

def _outcome_bucket_mask(ftax: dict[str, Any]) -> int:
    """4-bit outcome bucket bitmask matching ``pipeline.outcome_taxonomy`` membership 1:1.

    bit 0 (1): solved
    bit 1 (2): unsolved_blocked
    bit 2 (4): unsolved_capability
    bit 3 (8): unsolved_task_defect
    """
    mask = 0
    if ftax["solved"]["tasks"] > 0:
        mask |= 1
    b_info = ftax["unsolved_blocked"]
    if b_info["is_blocked"] or b_info["tasks"] > 0:
        mask |= 2
    if ftax["unsolved_capability"]["tasks"] > 0:
        mask |= 4
    d_info = ftax["unsolved_task_defect"]
    if d_info["tasks"] > 0 or d_info["errata_count"] > 0:
        mask |= 8
    return mask

def _make_trace_trio(
    pass_spec: tuple[str, str | None, str],
    fail_spec: tuple[str, str | None, str],
    hedge_spec: tuple[str, str | None, str],
) -> dict[str, dict[str, Any]]:
    def _one(label: str, spec: tuple[str, str | None, str], passed: bool) -> dict[str, Any]:
        return {
            "label": label,
            "model_reply": spec[0],
            "extracted": spec[1],
            "verdict": {"passed": passed, "reason": spec[2]},
            "synthetic": True,
        }

    return {
        "pass_example": _one("pass", pass_spec, True),
        "fail_example": _one("fail", fail_spec, False),
        "hedge_example": _one("hedge", hedge_spec, False),
    }


def _synthetic_traces_for(extract_kind: str, grader_type: str, task_kind: str) -> dict[str, dict[str, Any]]:
    """Build 3 DynBench-authored synthetic control traces (pass / fail / hedge); never reads tasks.jsonl."""
    g = grader_type or task_kind
    e = extract_kind or "whole"
    if g in ("choice", "mcq", "mcq-image"):
        return _make_trace_trio(
            ("Reasoning: Option B satisfies the condition.\nFINAL: B", "B", "exact_choice_match"),
            ("FINAL: D", "D", "wrong_option"),
            ("It could be A or B, maybe C.", None, "ambiguous_hedged_choice"),
        )
    if g in ("expr", "math-expr", "number") or e == "boxed":
        return _make_trace_trio(
            ("Simplifying the expression gives \\boxed{42}.", "42", "symbolic_or_numeric_equivalent"),
            ("Therefore the value is \\boxed{41}.", "41", "value_mismatch"),
            ("Either \\boxed{41} or \\boxed{42} depending on rounding.", None, "hedged_multiple_answers"),
        )
    if g in ("kernel-opt",):
        return _make_trace_trio(
            ("```python\nclass ModelNew(nn.Module):\n    def forward(self, x): return fused_op(x)\n```", "class ModelNew(nn.Module): ...", "allclose_and_speedup_verified"),
            ("```python\nclass ModelNew(nn.Module):\n    def forward(self, x): return x * 0\n```", "class ModelNew(nn.Module): ...", "numerical_mismatch"),
            ("Here is an outline of a CUDA kernel (not runnable pseudocode).", None, "no_compilable_code_block"),
        )
    if g in ("program", "script", "code") or e == "code":
        return _make_trace_trio(
            ("```python\ndef solve(xs):\n    return sum(xs)\n```", "def solve(xs):\n    return sum(xs)", "all_hidden_tests_passed"),
            ("```python\ndef solve(xs):\n    return 0\n```", "def solve(xs):\n    return 0", "assertion_error_in_sandbox"),
            ("Try `return sum(xs)` or `return len(xs)` depending on the input.", None, "missing_or_hedged_solution"),
        )
    if g in ("swe-patch", "repo-patch", "featurebench", "livecve") or e == "patch":
        return _make_trace_trio(
            ("```diff\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-return None\n+return result\n```", "unified git diff (1 file)", "fail_to_pass_and_pass_to_pass_green"),
            ("```diff\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-return None\n+pass\n```", "unified git diff (1 file)", "regression_test_failed"),
            ("I recommend checking app.py around line 1; no patch applied.", None, "empty_patch_no_op"),
        )
    if g in ("env-state", "desktop", "terminal", "harbor", "webarena", "phibench") or e == "env-state":
        return _make_trace_trio(
            ("[tool/container actions executed -> target artifact & state verified]", "final_env_state", "end_state_assertion_passed"),
            ("[tool/container actions modified wrong path]", "final_env_state", "end_state_assertion_failed"),
            ("[no-op episode: described steps without mutating environment]", "unchanged_env_state", "noop_negative_control_rejected"),
        )
    if g in ("bbox", "grid"):
        sample_ok = "[120, 240]" if g == "bbox" else "[[1, 0], [0, 1]]"
        sample_bad = "[0, 0]" if g == "bbox" else "[[0, 0], [0, 0]]"
        return _make_trace_trio(
            (f"FINAL: {sample_ok}", sample_ok, "geometry_or_grid_match"),
            (f"FINAL: {sample_bad}", sample_bad, "outside_target_region"),
            ("The target appears somewhere near the center of the view.", None, "unparseable_structured_output"),
        )
    if g in ("judge", "rubric-judge", "judge-qa", "instruction-following"):
        return _make_trace_trio(
            ("Complete, directly grounded answer satisfying every rubric criterion.", "full_response", "rubric_or_constraints_satisfied"),
            ("Incomplete answer missing required constraint and key claim.", "full_response", "missed_required_criteria"),
            ("Both interpretations might be valid; I cannot commit to one format.", "full_response", "hedged_non_committal_reply"),
        )
    return _make_trace_trio(
        ("FINAL: 42", "42", "normalized_exact_match"),
        ("FINAL: 0", "0", "answer_mismatch"),
        ("FINAL: 42 or 0 (not sure)", "42 or 0 (not sure)", "hedged_answer_rejected"),
    )

def _safe_diagnosis(
    text: str | None,
    fallback: str,
    *,
    payload_index: set[int] | None = None,
    leak_scan: Any = None,
) -> str:
    """Clip and G3/leak-check a concise pointer-only diagnosis string."""
    clipped = _clip(str(text or "").strip(), 200)
    if not clipped:
        return fallback
    scanner = leak_scan if callable(leak_scan) else _protocol_leak_scan
    if scanner(clipped) or _protocol_leak_scan(clipped):
        return fallback
    if payload_index and has_token_overlap(clipped, payload_index):
        return fallback
    return clipped

def _build_qa_showcase(
    *,
    integrated: bool,
    protocols: list[dict[str, Any]],
    own_ids: list[str],
    errata: list[dict],
    sota: dict | None,
    now: str,
    payload_index: set[int] | None = None,
    leak_scan: Any = None,
) -> dict[str, Any] | None:
    """Build leak-free static QA showcase (G1–G8 safe) for an integrated benchmark detail page."""
    if not integrated:
        return None

    walkthrough: dict[str, Any] | None = None
    if protocols:
        proto = protocols[0]
        tpl = proto.get("template") if isinstance(proto.get("template"), dict) else None
        if tpl and tpl.get("shown") is True and isinstance(tpl.get("text"), str) and tpl["text"].strip():
            input_shape = _clip(tpl["text"].strip(), 420)
            shape_source = "gated_template"
        else:
            mods = ", ".join(proto.get("modalities") or ["text"])
            fnames = [f.get("name") for f in (proto.get("fields") or []) if isinstance(f, dict) and f.get("name")]
            fields_desc = ", ".join(f"{{{n}}}" for n in fnames[:6]) or "{task_payload}"
            itype = (proto.get("interaction") or {}).get("type") or proto.get("task_kind") or "single"
            input_shape = f"[{itype} · {mods}] structured input fields: {fields_desc}"
            shape_source = "protocol_schema"

        ans = proto.get("answer") if isinstance(proto.get("answer"), dict) else {}
        grd = proto.get("grader") if isinstance(proto.get("grader"), dict) else {}
        extract_kind = str(ans.get("extract") or "whole")
        grader_type = str(grd.get("type") or proto.get("task_kind") or "exact")
        task_kind = str(proto.get("task_kind") or "")
        walkthrough = {
            "catalog_id": proto.get("catalog_id"),
            "input_shape": input_shape,
            "shape_source": shape_source,
            "modalities": list(proto.get("modalities") or ["text"]),
            "expected_format": {
                "extract": extract_kind,
                "pattern": ans.get("pattern"),
                "doc": ans.get("doc"),
            },
            "grading_rule": {
                "type": grader_type,
                "doc": grd.get("doc"),
                "params": grd.get("params") or {},
            },
            "synthetic_traces": _synthetic_traces_for(extract_kind, grader_type, task_kind),
        }

    # Pointer-only notable_tasks across the 4 buckets (NEVER includes status == "candidate", G4)
    id_set = set(own_ids)
    own_errata = [r for r in errata if id_set & set(r.get("benchmark_ids") or [])]
    errata_summary_by_cid: dict[str, tuple[str, str]] = {}
    for rec in own_errata:
        diag = _safe_diagnosis(
            rec.get("resolution") or rec.get("root_cause"),
            "Verified errata recorded during 0%-FN audit.",
            payload_index=payload_index,
            leak_scan=leak_scan,
        )
        for cid in rec.get("benchmark_ids") or []:
            if cid in id_set and cid not in errata_summary_by_cid:
                errata_summary_by_cid[cid] = (str(rec.get("id") or ""), diag)

    notable: list[dict[str, Any]] = []
    seen_ids: set[tuple[str, str]] = set()
    sota_tasks_map = (sota or {}).get("tasks") or {}
    for cid in own_ids:
        for row in sota_tasks_map.get(cid) or []:
            st = str(row.get("status") or "")
            if st not in ("graduated", "active", "disputed"):
                continue
            tid = str(row.get("task_id") or "")
            key = (cid, tid)
            if not tid or key in seen_ids:
                continue
            seen_ids.add(key)
            if st == "graduated":
                bucket = "solved"
                days = _days_between(row.get("activated_at"), row.get("graduated_at"))
                res_days = round(days, 1) if days is not None else None
                solver = _public_model_label(row.get("first_solver")) or None
                diag = "Graduated from SOTA-Fail after independent confirmed passes."
                err_id = None
            elif st == "active":
                bucket = "capability"
                days = _days_between(row.get("activated_at"), now)
                res_days = round(days, 1) if days is not None else None
                solver = None
                diag = "Verified 0%-FN SOTA-Fail task currently unsolved by frozen frontier panel."
                err_id = None
            else:
                bucket = "defect"
                res_days = None
                solver = None
                err_id, diag = errata_summary_by_cid.get(
                    cid,
                    (None, "Disputed during 0%-FN audit (upstream defect or grader false negative)."),
                )
            item: dict[str, Any] = {
                "task_id": tid,
                "catalog_id": cid,
                "bucket": bucket,
                "status": st,
                "diagnosis": diag,
                "resolution_days": res_days,
                "first_solver": solver,
            }
            if err_id:
                item["errata_id"] = err_id
            notable.append(item)
            if len(notable) >= 12:
                break
        if len(notable) >= 12:
            break

    if len(notable) < 12:
        for rec in own_errata:
            kind = ledgers.errata_kind(rec.get("defect_category"))
            bucket = "blocked" if kind == "environment" else "defect"
            diag = _safe_diagnosis(
                rec.get("resolution") or rec.get("root_cause"),
                "Recorded in DynBench pointer-only errata ledger.",
                payload_index=payload_index,
                leak_scan=leak_scan,
            )
            cids = [c for c in (rec.get("benchmark_ids") or []) if c in id_set]
            primary_cid = cids[0] if cids else (own_ids[0] if own_ids else "")
            for ref in rec.get("task_refs") or []:
                tid = str(ref.get("task_id") or "")
                key = (primary_cid, tid)
                if not tid or key in seen_ids:
                    continue
                seen_ids.add(key)
                disp = str(ref.get("disposition") or "excluded")
                notable.append({
                    "task_id": tid,
                    "catalog_id": primary_cid,
                    "bucket": bucket,
                    "status": disp,
                    "disposition": disp,
                    "diagnosis": diag,
                    "resolution_days": None,
                    "first_solver": None,
                    "errata_id": str(rec.get("id") or ""),
                })
                if len(notable) >= 12:
                    break
            if len(notable) >= 12:
                break

    return {
        "walkthrough": walkthrough,
        "notable_tasks": notable,
    }

def build_pipeline(
    status: list[dict],
    index_items: list[dict],
    accel: list[dict],
    errata: list[dict],
    sota: dict | None,
    coverage: dict | None = None,
    *,
    generated_at: str,
    entries: list[dict] | None = None,
) -> dict:
    """Language-independent lifecycle summary (``pipeline.json``, <= 20 KB); labels come from the site's ui.ts."""
    entry_cells = _entry_lifecycles(status, accel, sota, coverage)
    status_by_id = {r["benchmark_id"]: r for r in status}
    raw_by_id = {e["benchmark_id"]: e for e in (entries or []) if isinstance(e, dict) and e.get("benchmark_id")}
    fam_cells: dict[str, dict[str, dict]] = {}
    fam_meta: dict[str, dict] = {}
    family_of: dict[str, str] = {}
    for item in index_items:
        ids = _family_entry_ids(item, entry_cells)
        if not ids:
            continue
        fam_cells[item["id"]] = family_lifecycle([entry_cells[i] for i in ids])
        fam_meta[item["id"]] = item
        for cid in ids:
            family_of.setdefault(cid, item["id"])

    sota = sota or {}
    sota_benches = sota.get("benchmarks") or {}
    all_rows = [r for rows in (sota.get("tasks") or {}).values() for r in rows]
    by_status = Counter(str(r.get("status")) for r in all_rows)
    global_accel = [r for r in accel if ledgers.GLOBAL_TARGET in (r.get("benchmark_ids") or [])]

    pending_candidates = int(sota.get("pending_candidates") or 0)
    pending_benchmarks = int(sota.get("pending_benchmarks") or 0)
    if pending_candidates == 0 and sota_benches:
        pending_candidates = sum(
            int((bm.get("audit") or {}).get("pending_candidates") or 0)
            for bm in sota_benches.values()
            if isinstance(bm, dict)
        )
        pending_benchmarks = sum(
            1
            for bm in sota_benches.values()
            if isinstance(bm, dict) and int((bm.get("audit") or {}).get("pending_candidates") or 0) > 0
        )

    audited_strict_fails = sum(
        int((bm.get("audit") or {}).get("strict_dual_gate_fails") or 0)
        for bm in sota_benches.values()
        if isinstance(bm, dict)
    )
    audited_verified = sum(
        int((bm.get("audit") or {}).get("verified") or 0)
        for bm in sota_benches.values()
        if isinstance(bm, dict)
    )
    audited_excluded = sum(
        int((bm.get("audit") or {}).get("excluded") or 0)
        for bm in sota_benches.values()
        if isinstance(bm, dict)
    )

    stages: list[dict] = []
    for stage in LIFECYCLE_STAGES:
        reached = [cid for cid, cells in entry_cells.items() if cells[stage]["reached"]]
        row: dict[str, Any] = {
            "id": stage,
            "benchmarks": sum(1 for cells in fam_cells.values() if cells[stage]["reached"]),
            "entries": len(reached),
            "tasks": sum(entry_cells[cid][stage]["tasks"] for cid in reached),
        }
        if stage in LIFECYCLE_OPTIONAL:
            row["optional"] = True
        sub: dict[str, int] = {}
        if stage == "onboarded":
            sub = {"onboarded_total": len(status), "families_total": len(fam_cells)}
        elif stage == "optimized":
            sub = {"global_accel": len(global_accel)}
        elif stage == "evaluated":
            sub = {"screened": sum(1 for cid in reached if entry_cells[cid][stage].get("sub") == "screened")}
            cov_benches = (coverage or {}).get("benchmarks") if isinstance(coverage, dict) else None
            uncertified_eval = 0
            for st_row in status:
                if st_row.get("state") == "certified":
                    continue
                cid = st_row["benchmark_id"]
                cov_r = cov_benches.get(cid) if isinstance(cov_benches, dict) else None
                cov_src = cov_r if isinstance(cov_r, dict) else st_row
                scr = ((sota_benches.get(cid) or {}).get("screening") or {}) if isinstance(sota_benches.get(cid), dict) else {}
                if max(int(cov_src.get("tasks_tested") or 0), int(scr.get("scored") or 0)) > 0:
                    uncertified_eval += 1
            if uncertified_eval > 0:
                sub["uncertified_evaluated"] = uncertified_eval
        elif stage == "audited" and (audited_strict_fails or audited_excluded or audited_verified):
            sub = {
                "strict_dual_gate_fails": audited_strict_fails,
                "verified_0fn": audited_verified,
                "excluded": audited_excluded,
                "disputed": by_status.get("disputed", 0),
            }
        elif stage == "archived" and reached:
            sub = {
                "disputed": by_status.get("disputed", 0),
                "errata_records": len(errata),
                "accel_records": len(accel),
            }
        elif stage == "sota_fail":
            sub = {"open": by_status.get("active", 0), "graduated": by_status.get("graduated", 0)}
            if pending_candidates > 0:
                sub["pending_candidates"] = pending_candidates
                sub["pending_benchmarks"] = pending_benchmarks
        if sub:
            row["sub"] = sub
        stages.append(row)

    def tally(key_of) -> dict[str, list[int]]:
        out: dict[str, list[int]] = {}
        for fid, cells in fam_cells.items():
            key = key_of(fam_meta[fid])
            counts = out.setdefault(key, [0] * len(LIFECYCLE_STAGES))
            for i, stage in enumerate(LIFECYCLE_STAGES):
                counts[i] += 1 if cells[stage]["reached"] else 0
        return out

    by_tier = {t: [0] * len(LIFECYCLE_STAGES) for t in TIER_ORDER}
    by_tier.update(tally(lambda it: it.get("tier") or "T2"))
    by_area = dict(sorted(tally(lambda it: it.get("area") or "knowledge").items()))

    def days_of(r: dict) -> float:
        end = r.get("graduated_at") if r.get("status") == "graduated" else generated_at
        return round(_days_between(r.get("activated_at"), end) or 0.0, 1)

    open_rows = [r for r in all_rows if r.get("status") == "active"]
    longest = max(open_rows, key=days_of, default=None)
    graduated = [r for r in all_rows if r.get("status") == "graduated" and _parse_iso(r.get("graduated_at"))]
    graduated.sort(key=lambda r: (_parse_iso(r["graduated_at"]), str(r.get("task_id"))), reverse=True)
    solvers = Counter(
        label for r in graduated if (label := _public_model_label(r.get("first_solver")))
    )
    km = km_survival(all_rows, now=generated_at)

    # Aggregate 4-bucket problem/solution taxonomy across all tracked + onboarded benchmark families
    tax_solved_b, tax_solved_t, tax_grad_t = 0, 0, 0
    tax_blocked_b, tax_blocked_t = 0, 0
    tax_blocked_onboarded_t, tax_blocked_tracked_t = 0, 0
    tax_blocked_tracked, tax_blocked_onboarded, tax_unscored_infra = 0, 0, 0
    tax_cap_b, tax_cap_t, tax_cap_active, tax_cap_pending = 0, 0, 0, 0
    tax_defect_b, tax_defect_t, tax_defect_disputed, tax_defect_excluded = 0, 0, 0, 0
    for item in index_items:
        ids = _family_entry_ids(item, entry_cells)
        own_st = [status_by_id[cid] for cid in ids if cid in status_by_id]
        raw_own = [raw_by_id[cid] for cid in ids if cid in raw_by_id]
        ftax = _compute_family_taxonomy(
            stage=str(item.get("stage") or ""),
            rung=str(item.get("rung") or ""),
            blocker_reason=item.get("blocker_reason") if isinstance(item.get("blocker_reason"), dict) else None,
            tasks=item.get("tasks") if isinstance(item.get("tasks"), int) else None,
            tested=int(item.get("tested") or 0),
            entry_ids=ids,
            own_status=own_st,
            raw_own=raw_own,
            errata=errata,
            sota=sota,
        )
        ob_mask = _outcome_bucket_mask(ftax)
        if ob_mask & 1:
            tax_solved_b += 1
            tax_solved_t += ftax["solved"]["tasks"]
        tax_grad_t += ftax["solved"]["graduated"]

        b_info = ftax["unsolved_blocked"]
        if ob_mask & 2:
            tax_blocked_b += 1
            tax_blocked_t += b_info["tasks"]
            if item.get("stage") == "onboarded":
                tax_blocked_onboarded_t += b_info["tasks"]
            else:
                tax_blocked_tracked_t += b_info["tasks"]
            if b_info["is_blocked"]:
                if item.get("stage") == "onboarded":
                    tax_blocked_onboarded += 1
                else:
                    tax_blocked_tracked += 1
            tax_unscored_infra += b_info["unscored_or_infra_tasks"]

        c_info = ftax["unsolved_capability"]
        if ob_mask & 4:
            tax_cap_b += 1
            tax_cap_t += c_info["tasks"]
            tax_cap_active += c_info["active"]
            tax_cap_pending += c_info["pending_review"]

        d_info = ftax["unsolved_task_defect"]
        if ob_mask & 8:
            tax_defect_b += 1
            tax_defect_t += d_info["tasks"]
            tax_defect_disputed += d_info["disputed"]
            tax_defect_excluded += d_info["audited_excluded"]

    errata_kinds = Counter(ledgers.errata_kind(r.get("defect_category")) for r in errata)
    speedups = [x for x in (ledgers.speedup_x(r) for r in accel) if x is not None]
    hf_bundle = (sota.get("source") or {}).get("hf_bundle") if isinstance(sota.get("source"), dict) else None
    return {
        "schema": PIPELINE_SCHEMA,
        "generated_at": generated_at,
        "sota_published": bool(sota.get("published")),
        "hf_bundle": hf_bundle,
        "stages": stages,
        "outcome_taxonomy": {
            "solved": {
                "benchmarks": tax_solved_b,
                "tasks": tax_solved_t,
                "graduated": tax_grad_t,
                "median_resolution_days": km.get("median_days"),
            },
            "unsolved_blocked": {
                "benchmarks": tax_blocked_b,
                "tasks": tax_blocked_t,
                "onboarded_blocked_tasks": tax_blocked_onboarded_t,
                "tracked_blocked_tasks": tax_blocked_tracked_t,
                "blocked_benchmarks_tracked": tax_blocked_tracked,
                "blocked_benchmarks_onboarded": tax_blocked_onboarded,
                "unscored_or_infra_tasks": tax_unscored_infra,
            },
            "unsolved_capability": {
                "benchmarks": tax_cap_b,
                "tasks": tax_cap_t,
                "active": tax_cap_active,
                "pending_review": tax_cap_pending,
            },
            "unsolved_task_defect": {
                "benchmarks": tax_defect_b,
                "tasks": tax_defect_t,
                "disputed": tax_defect_disputed,
                "audited_excluded": tax_defect_excluded,
                "errata_records": len(errata),
            },
        },
        "by_tier": by_tier,
        "by_area": by_area,
        "evolution": {
            "open": by_status.get("active", 0),
            "graduated": by_status.get("graduated", 0),
            "disputed": by_status.get("disputed", 0),
            "retired": by_status.get("retired", 0),
            "pending_candidates": pending_candidates,
            "pending_benchmarks": pending_benchmarks,
            "km": km,
            "longest_open": {
                "family": family_of.get(str(longest.get("benchmark_id")), str(longest.get("benchmark_id"))),
                "task_id": str(longest.get("task_id") or ""),
                "days": days_of(longest),
            } if longest else None,
            "recent_graduations": [
                {
                    "family": family_of.get(str(r.get("benchmark_id")), str(r.get("benchmark_id"))),
                    "task_id": str(r.get("task_id") or ""),
                    "at": r.get("graduated_at"),
                    "days": days_of(r),
                    "solver": _public_model_label(r.get("first_solver")),
                }
                for r in graduated[:5]
            ],
            "first_solvers": [
                {"model": m, "count": n} for m, n in sorted(solvers.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
            ],
        },
        "ledger": {
            "errata": {
                "total": len(errata),
                "dynbench_fix": errata_kinds.get("dynbench_fix", 0),
                "upstream_defect": errata_kinds.get("upstream_defect", 0),
                "environment": errata_kinds.get("environment", 0),
                "latest_at": _latest(r.get("fixed_at") for r in errata),
            },
            "acceleration": {
                "total": len(accel),
                "global": len(global_accel),
                "max_speedup_x": max(speedups) if speedups else None,
                "latest_at": _latest(r.get("verified_at") for r in accel),
            },
        },
    }

def pipeline_lifecycle_counts(pipeline: dict) -> dict:
    """``manifest.counts.lifecycle``: per-stage family and task counts in ``LIFECYCLE_STAGES`` order."""
    stages = {s["id"]: s for s in pipeline.get("stages") or []}
    return {
        "benchmarks": [int((stages.get(s) or {}).get("benchmarks") or 0) for s in LIFECYCLE_STAGES],
        "tasks": [int((stages.get(s) or {}).get("tasks") or 0) for s in LIFECYCLE_STAGES],
    }
