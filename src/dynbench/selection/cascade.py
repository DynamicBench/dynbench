"""Small-model-first cascaded screening and post-screening candidate validity verification.

Two composable stages around ``dynbench sota screen``:

1. ``cascade_filter(rows, ...)``:
   Given journals from one or more cheap/small pre-screen models, drop tasks
   that any pre-screen model already solved cleanly, and keep unsolved, unscored, or truncated
   tasks in a machine-readable ``dynbench-cascade-plan/v1`` filter file. Passing that plan to
   ``dynbench bench run --task-filter plan.json`` runs frontier panel models
   only on the hard residual, cutting frontier API cost without silently losing flaky/hard tasks.

2. ``verify_candidates(rows, screened, ...)``:
   Audits screened SOTA-Fail candidates before human review / candidate collection freezing:
   - protocol & completeness check (zero unscored/truncated failures, grader controls ok);
   - universal extraction failure check (flags tasks where EVERY panel model failed answer
     extraction, which usually indicates a prompt/extractor mismatch rather than true hardness);
   - optional independent LLM judge validity audit (when ``--keep-answers`` rows and a ``judge``
     handle are supplied, checks whether the question is unambiguous and the gold answer valid).
"""
from __future__ import annotations

import json
import re
from collections import defaultdict

from .screen import independent_rows

CASCADE_SCHEMA = "dynbench-cascade-plan/v1"
VERIFY_SCHEMA = "dynbench-sota-verify/v1"


def cascade_filter(
    cheap_rows: list[dict],
    *,
    models: list[str] | None = None,
    min_solved: int = 1,
    keep_unscored: bool = True,
) -> dict:
    """Build a frontier task filter plan from cheap/small-model journals."""
    if min_solved < 1:
        raise ValueError("min_solved must be at least 1")
    rows = independent_rows(cheap_rows)
    used_models = sorted(models or {r["model_config_id"] for r in rows if r.get("model_config_id")})
    by_task: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        if row.get("model_config_id") in used_models:
            by_task[(row["benchmark_id"], row["task_id"])].append(row)

    only_tasks: dict[str, list[str]] = defaultdict(list)
    per_benchmark: dict[str, dict] = defaultdict(lambda: {
        "total": 0, "dropped_easy": 0, "kept_hard": 0, "kept_unscored": 0,
    })

    for (bid, tid), attempts in sorted(by_task.items()):
        stat = per_benchmark[bid]
        stat["total"] += 1
        solved_models = {r["model_config_id"] for r in attempts if r.get("passed") is True}
        has_unscored = any(r.get("passed") is None for r in attempts)
        has_trunc_fail = any(r.get("passed") is False and r.get("output_truncated") for r in attempts)
        if len(solved_models) >= min_solved:
            stat["dropped_easy"] += 1
        elif has_unscored or has_trunc_fail:
            if keep_unscored:
                stat["kept_unscored"] += 1
                only_tasks[bid].append(tid)
            else:
                stat["dropped_unscored"] = stat.get("dropped_unscored", 0) + 1
        else:
            stat["kept_hard"] += 1
            only_tasks[bid].append(tid)

    total = sum(s["total"] for s in per_benchmark.values())
    dropped_easy = sum(s["dropped_easy"] for s in per_benchmark.values())
    dropped_unscored = sum(s.get("dropped_unscored", 0) for s in per_benchmark.values())
    dropped = dropped_easy + dropped_unscored
    kept = sum(s["kept_hard"] + s["kept_unscored"] for s in per_benchmark.values())
    savings = round(dropped / total, 4) if total else 0.0

    return {
        "schema": CASCADE_SCHEMA,
        "cheap_models": used_models,
        "min_solved": min_solved,
        "keep_unscored": keep_unscored,
        "summary": {
            "total_tasks": total,
            "dropped_easy": dropped_easy,
            "dropped_unscored": dropped_unscored,
            "kept_for_frontier": kept,
            "estimated_frontier_call_savings": savings,
        },
        "per_benchmark": dict(sorted(per_benchmark.items())),
        "only_tasks": {bid: tids for bid, tids in sorted(only_tasks.items()) if tids},
    }


_AUDIT_PROMPT = """\
You are a benchmark quality-assurance auditor verifying whether a candidate SOTA-Fail task is genuinely hard \
(valid) or failed due to an invalid/ambiguous task or broken formatting/grading.

Benchmark: {benchmark_id}
Task ID: {task_id}
Panel models tested: {models}
Observed extracted answers (from panel models):
{answers}

Decide strictly:
- VALID: answers show substantive reasoning attempts that disagreed or missed the target without obvious \
formatting/extraction bugs.
- SUSPECT: all answers look like formatting/extractor bugs, refusals due to missing attachments, or identical \
alternative phrasing that might actually be equivalent.

Respond with JSON only: {{"verdict": "VALID" | "SUSPECT", "reason": "<one short sentence>"}}"""


def _judge_audit_one(judge, benchmark_id: str, task_id: str, task_rows: list[dict]) -> dict | None:
    answers = []
    for r in task_rows:
        ext = r.get("answer_extracted") if r.get("answer_extracted") is not None else r.get("extracted_answer")
        if ext is not None:
            answers.append(f"- {r.get('model_config_id')} (attempt {r.get('attempt', 0)}): {str(ext)[:400]}")
    if not answers:
        return None
    from ..adapters.models.api import ModelError
    from ..benchmarks.base import TRUNCATED
    from ..core.models import TaskSpec
    prompt = _AUDIT_PROMPT.format(
        benchmark_id=benchmark_id,
        task_id=task_id,
        models=", ".join(sorted({str(r.get("model_config_id")) for r in task_rows})),
        answers="\n".join(answers[:8]),
    )
    reasoning = getattr(getattr(judge, "endpoint", None), "reasoning_effort", None)
    try:
        resp = judge.adapter.chat([{"role": "user", "content": prompt}],
                                  TaskSpec(max_output_tokens=2048, reasoning_effort=reasoning))
    except ModelError as err:
        return {"verdict": "UNSCORED", "reason": f"judge_error:{err.status}"}
    if getattr(resp, "finish_reason", None) in TRUNCATED:
        return {"verdict": "UNSCORED", "reason": "judge_truncated"}
    text = (resp.text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    parsed = None
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            parsed = obj
    except ValueError:
        pass
    if parsed is None:
        m = re.search(r"\{[\s\S]*\}", cleaned)
        if not m:
            return {"verdict": "SUSPECT", "reason": f"unparseable audit reply: {text[:120]}"}
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            pass
    if parsed is None:
        return {"verdict": "SUSPECT", "reason": "invalid JSON from validity auditor"}
    verdict = str(parsed.get("verdict") or "").upper()
    if verdict not in ("VALID", "SUSPECT"):
        verdict = "SUSPECT"
    return {"verdict": verdict, "reason": str(parsed.get("reason") or "")[:240]}


def verify_candidates(
    rows: list[dict],
    screened: dict,
    *,
    judge=None,
    max_judge_audits: int = 20,
) -> dict:
    """Verify screened SOTA-Fail candidates for extraction/protocol/validity issues before review."""
    dedup = independent_rows(rows)
    panel = set(screened.get("panel") or [])
    by_task: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in dedup:
        if not panel or row.get("model_config_id") in panel:
            by_task[(row["benchmark_id"], row["task_id"])].append(row)

    verified, flagged = [], []
    judge_used = 0
    for cand in screened.get("candidates") or []:
        bid, tid = cand["benchmark_id"], cand["task_id"]
        trows = by_task.get((bid, tid), [])
        reasons: list[str] = []

        # 1) Check for universal extraction failures (classic false SOTA-Fail from bad prompt/extractor)
        ext_statuses = [r.get("extraction_status") for r in trows if r.get("extraction_status") is not None]
        if ext_statuses and all(s != "ok" for s in ext_statuses):
            reasons.append("all_models_extraction_failed")

        # 2) Check for any unscored / model / protocol / transport error rows alongside failures
        err_statuses = {"model_error", "environment_error", "harness_error", "api_error", "rate_limited", "transport_error", "judge_unparsed"}
        if any(r.get("passed") is None or r.get("status") in err_statuses for r in trows):
            reasons.append("protocol_error_present")

        # 3) Check for grader errors (top-level or nested under grading)
        if any(
            r.get("grader_status") == "grader_error"
            or (r.get("grading") or {}).get("grader_status") == "grader_error"
            for r in trows
        ):
            reasons.append("grader_error_present")

        # 4) Optional judge semantic validity check (only when --keep-answers was recorded and within budget)
        audit = None
        if not reasons and judge is not None and judge_used < max_judge_audits:
            audit = _judge_audit_one(judge, bid, tid, trows)
            if audit is not None:
                judge_used += 1
                if audit["verdict"] != "VALID":
                    reasons.append(f"judge_audit_suspect: {audit['reason']}")

        entry = {
            **cand,
            "rows_checked": len(trows),
            "checks": {
                "extraction_statuses": sorted(set(ext_statuses)) if ext_statuses else ["n/a"],
                "judge_audit": audit,
            },
        }
        if reasons:
            flagged.append({**entry, "flag_reasons": reasons})
        else:
            verified.append(entry)

    return {
        "schema": VERIFY_SCHEMA,
        "panel": screened.get("panel") or [],
        "min_attempts": screened.get("min_attempts", 1),
        "summary": {
            "screened_candidates": len(screened.get("candidates") or []),
            "verified_candidates": len(verified),
            "flagged_for_audit": len(flagged),
            "judge_audits_run": judge_used,
        },
        "verified_candidates": verified,
        "flagged_for_audit": flagged,
    }
