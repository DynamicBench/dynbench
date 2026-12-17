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

from .quarantine import BenchmarkCircuitBreaker, CascadeHardHaltError, QuarantinePolicy
from .screen import independent_rows

CASCADE_SCHEMA = "dynbench-cascade-plan/v1"
VERIFY_SCHEMA = "dynbench-sota-verify/v1"
ALIGN_SAMPLE_SCHEMA = "dynbench-fail-alignment-sample/v1"
ALIGN_COMPARE_SCHEMA = "dynbench-fail-alignment-report/v1"


def cascade_filter(
    cheap_rows: list[dict],
    *,
    models: list[str] | None = None,
    min_solved: int = 1,
    keep_unscored: bool = True,
    quarantine_policy: QuarantinePolicy | None = None,
) -> dict:
    """Build a frontier task filter plan from cheap/small-model journals."""
    if min_solved < 1:
        raise ValueError("min_solved must be at least 1")
    raw_non_resumed = [row for row in cheap_rows if not row.get("resumed")]
    used_models = sorted(models or {r["model_config_id"] for r in raw_non_resumed if r.get("model_config_id")})
    raw_filtered_rows = [row for row in raw_non_resumed if row.get("model_config_id") in used_models]

    quarantine_report: dict | None = None
    quarantined_bids: set[str] = set()
    breaker = BenchmarkCircuitBreaker(quarantine_policy) if quarantine_policy is not None else None
    if breaker is not None:
        # 1) Check raw non-resumed rows BEFORE independent_rows() deduplication so hard global-halt
        # statuses (forbidden_account_used, auth_error, budget_exhausted, upstream_policy_refusal,
        # policy_violation) can never be erased by retries.
        by_bench_raw: dict[str, list[dict]] = defaultdict(list)
        for row in raw_filtered_rows:
            by_bench_raw[row["benchmark_id"]].append(row)
        for bid in sorted(by_bench_raw):
            halt = breaker.check_hard_halt(bid, by_bench_raw[bid])
            if halt is not None:
                raise CascadeHardHaltError(halt["reason"], halt["exit_code"], breaker.report())

    filtered_rows = independent_rows(raw_filtered_rows)

    if breaker is not None:
        # 2) Evaluate transient error-rate & consecutive-error quarantine on deduplicated rows so
        # benchmarks recovered via --resume are not permanently quarantined by already-retried bursts.
        by_bench_dedup: dict[str, list[dict]] = defaultdict(list)
        for row in filtered_rows:
            by_bench_dedup[row["benchmark_id"]].append(row)
        for bid in sorted(by_bench_dedup):
            decision = breaker.evaluate_benchmark(bid, by_bench_dedup[bid])
            if decision["action"] == "halt":
                raise CascadeHardHaltError(decision["reason"], decision["exit_code"], breaker.report())
        quarantine_report = breaker.report()
        quarantined_bids = set(breaker.quarantined_ids())

    by_task: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in filtered_rows:
        by_task[(row["benchmark_id"], row["task_id"])].append(row)

    only_tasks: dict[str, list[str]] = defaultdict(list)
    per_benchmark: dict[str, dict] = defaultdict(lambda: {
        "total": 0, "dropped_easy": 0, "kept_hard": 0, "kept_unscored": 0,
    })

    for (bid, tid), attempts in sorted(by_task.items()):
        stat = per_benchmark[bid]
        stat["total"] += 1
        if bid in quarantined_bids:
            stat["quarantined"] = True
            stat["dropped_quarantined"] = stat.get("dropped_quarantined", 0) + 1
            continue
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
    dropped_quarantined = sum(s.get("dropped_quarantined", 0) for s in per_benchmark.values())
    dropped = dropped_easy + dropped_unscored + dropped_quarantined
    kept = sum(s["kept_hard"] + s["kept_unscored"] for s in per_benchmark.values())
    savings = round(dropped / total, 4) if total else 0.0

    summary: dict = {
        "total_tasks": total,
        "dropped_easy": dropped_easy,
        "dropped_unscored": dropped_unscored,
        "kept_for_frontier": kept,
        "estimated_frontier_call_savings": savings,
    }
    if quarantine_report is not None:
        summary["quarantined_benchmarks"] = len(quarantined_bids)
        summary["dropped_quarantined"] = dropped_quarantined

    plan: dict = {
        "schema": CASCADE_SCHEMA,
        "cheap_models": used_models,
        "min_solved": min_solved,
        "keep_unscored": keep_unscored,
        "summary": summary,
        "per_benchmark": dict(sorted(per_benchmark.items())),
        "only_tasks": {bid: tids for bid, tids in sorted(only_tasks.items()) if tids},
    }
    if quarantine_report is not None:
        plan["quarantine"] = quarantine_report
    return plan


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


_CONTRADICTORY_FAIL_REASON_RE = re.compile(
    r"(?:"
    r"\b(?:thus|therefore|so)\s+(?:the\s+)?(?:final\s+)?answer\s+is\s+correct\b"
    r"|\b(?:verdict|it)\s+should\s+be\s+correct\b"
    r"|\b(?:the\s+)?final\s+(?:boxed\s+)?(?:answer|expression)\s+(?:is|\*is\*)\s+(?:mathematically\s+)?(?:equivalent|identical|correct)\b"
    r"|\byes,\s*identity\s+holds\b"
    r"|\boff\s+by\s+a\s+factor\s+of\s+1\b"
    r")",
    re.I,
)


def _extract_judge_reason(judge_response: str) -> str:
    """Extract the ``reason`` text from a JSON judge response (falling back to the raw string)."""
    from ..compose.judges import repair_json_backslashes

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", judge_response.strip(), flags=re.I).strip()
    for variant in (cleaned, repair_json_backslashes(cleaned)):
        try:
            obj = json.loads(variant)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("reason"), str):
            return obj["reason"]
    return judge_response


def _judge_reason_contradicts_fail(row: dict) -> bool:
    """Detect failed rows whose LLM judge ``reason`` explicitly concludes equivalence/correctness."""
    if row.get("passed") is not False:
        return False
    raw = row.get("judge_response")
    if not isinstance(raw, str) or not raw.strip():
        return False
    reason = _extract_judge_reason(raw)
    return bool(_CONTRADICTORY_FAIL_REASON_RE.search(reason))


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

        if not trows:
            reasons.append("no_journal_rows_found")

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

        # 3b) Offline judge self-contradiction check (verdict=INCORRECT while reason concludes equivalence/CORRECT)
        if any(_judge_reason_contradicts_fail(r) for r in trows):
            reasons.append("judge_reason_contradicts_fail")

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


def fail_alignment_sample(
    rows: list[dict],
    *,
    models: list[str] | None = None,
    fail_per_benchmark: int = 25,
    pass_per_benchmark: int = 5,
    seed: int = 42,
) -> dict:
    """Sample tasks marked FAIL (plus a small PASS sanity slice) for upstream differential alignment.

    Verifies that DynBench's FAIL verdicts agree with the upstream official evaluator
    (measuring false-negative rate directly on the failed residual without re-running easy passes).
    """
    import random

    rng = random.Random(seed)
    ind = independent_rows(rows)
    used_models = sorted(models or {r["model_config_id"] for r in ind if r.get("model_config_id")})
    by_bench_task: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for r in ind:
        if r.get("model_config_id") in used_models:
            by_bench_task[r["benchmark_id"]][r["task_id"]].append(r)

    only_tasks: dict[str, list[str]] = {}
    per_benchmark: dict[str, dict] = {}
    total_fail_pool = 0
    total_fail_sampled = 0
    total_pass_sampled = 0

    for bid in sorted(by_bench_task):
        failed_ids: list[str] = []
        passed_ids: list[str] = []
        for tid, attempts in sorted(by_bench_task[bid].items()):
            if any(a.get("passed") is True for a in attempts):
                passed_ids.append(tid)
            elif any(a.get("passed") is False for a in attempts):
                failed_ids.append(tid)
        total_fail_pool += len(failed_ids)
        f_pick = list(failed_ids)
        p_pick = list(passed_ids)
        if fail_per_benchmark > 0 and len(f_pick) > fail_per_benchmark:
            f_pick = sorted(rng.sample(f_pick, fail_per_benchmark))
        elif fail_per_benchmark == 0:
            f_pick = []
        if pass_per_benchmark > 0 and len(p_pick) > pass_per_benchmark:
            p_pick = sorted(rng.sample(p_pick, pass_per_benchmark))
        elif pass_per_benchmark == 0:
            p_pick = []
        combined = sorted(set(f_pick) | set(p_pick))
        if combined:
            only_tasks[bid] = combined
        total_fail_sampled += len(f_pick)
        total_pass_sampled += len(p_pick)
        per_benchmark[bid] = {
            "total_failed": len(failed_ids),
            "total_passed": len(passed_ids),
            "sampled_failed": f_pick,
            "sampled_passed": p_pick,
        }

    return {
        "schema": ALIGN_SAMPLE_SCHEMA,
        "models": used_models,
        "seed": seed,
        "fail_per_benchmark": fail_per_benchmark,
        "pass_per_benchmark": pass_per_benchmark,
        "summary": {
            "benchmarks": len(per_benchmark),
            "total_failed_pool": total_fail_pool,
            "sampled_failed": total_fail_sampled,
            "sampled_passed": total_pass_sampled,
            "total_sampled": total_fail_sampled + total_pass_sampled,
        },
        "per_benchmark": per_benchmark,
        "only_tasks": only_tasks,
    }


def compare_fail_alignment(
    dynbench_rows: list[dict],
    upstream_rows: list[dict],
    *,
    models: list[str] | None = None,
) -> dict:
    """Compare DynBench verdicts against upstream official verdicts on overlapping (benchmark, task) pairs.

    Reports exact False-Negative Disagreement Rate ``P(upstream=PASS | dynbench=FAIL)`` and
    False-Positive Disagreement Rate ``P(upstream=FAIL | dynbench=PASS)``.
    """
    def _collapse(rows_in: list[dict]) -> dict[tuple[str, str], bool]:
        ind = independent_rows(rows_in)
        used = set(models) if models else None
        grouped: dict[tuple[str, str], list[bool]] = defaultdict(list)
        for r in ind:
            if used is not None and r.get("model_config_id") not in used:
                continue
            val = r.get("passed")
            if isinstance(val, bool):
                grouped[(r["benchmark_id"], r["task_id"])].append(val)
        return {k: any(vs) for k, vs in grouped.items()}

    dyn = _collapse(dynbench_rows)
    up = _collapse(upstream_rows)
    overlap = sorted(set(dyn) & set(up))

    dyn_fail_total = 0
    false_negatives: list[dict] = []
    dyn_pass_total = 0
    false_positives: list[dict] = []
    agreed = 0
    per_bench: dict[str, dict] = defaultdict(lambda: {
        "overlap": 0, "agreed": 0, "dyn_fail": 0, "false_negatives": 0, "dyn_pass": 0, "false_positives": 0,
    })

    for bid, tid in overlap:
        d_ok, u_ok = dyn[(bid, tid)], up[(bid, tid)]
        st = per_bench[bid]
        st["overlap"] += 1
        if d_ok == u_ok:
            agreed += 1
            st["agreed"] += 1
        if not d_ok:
            dyn_fail_total += 1
            st["dyn_fail"] += 1
            if u_ok:
                st["false_negatives"] += 1
                false_negatives.append({"benchmark_id": bid, "task_id": tid})
        else:
            dyn_pass_total += 1
            st["dyn_pass"] += 1
            if not u_ok:
                st["false_positives"] += 1
                false_positives.append({"benchmark_id": bid, "task_id": tid})

    fn_rate = round(len(false_negatives) / dyn_fail_total, 4) if dyn_fail_total else 0.0
    fp_rate = round(len(false_positives) / dyn_pass_total, 4) if dyn_pass_total else 0.0
    agree_rate = round(agreed / len(overlap), 4) if overlap else 0.0

    return {
        "schema": ALIGN_COMPARE_SCHEMA,
        "summary": {
            "overlap_tasks": len(overlap),
            "agreed_tasks": agreed,
            "agreement_rate": agree_rate,
            "dynbench_fail_checked": dyn_fail_total,
            "false_negatives": len(false_negatives),
            "false_negative_rate": fn_rate,
            "dynbench_pass_checked": dyn_pass_total,
            "false_positives": len(false_positives),
            "false_positive_rate": fp_rate,
        },
        "per_benchmark": dict(sorted(per_bench.items())),
        "false_negative_tasks": false_negatives,
        "false_positive_tasks": false_positives,
    }
