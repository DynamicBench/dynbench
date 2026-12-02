"""Statistical evaluation, non-binary metrics, agent reliability, Pareto frontier, and temporal slicing.

Provides publication-grade analysis over ``dynbench bench run`` JSONL journals without external
scientific packages (pure Python standard library):

* **Agent Reliability**: exact unbiased ``pass@k`` (Chen et al.) alongside ``pass^k``
  (k-consecutive consistency reliability, as in τ²-bench).
* **Continuous / Non-Binary Metrics**: aggregates numeric ``score`` and ``metric_kind``
  (``rubric``, ``pairwise``, ``speedup``, ``efficiency``, ``partial_reward``) alongside binary ``passed``.
* **Paired Significance Testing**: exact two-sided McNemar test + deterministic seeded paired
  bootstrap 95% confidence interval for A-vs-B model comparisons on shared tasks.
* **Cost / Latency Pareto Frontier**: identifies non-dominated models trading off accuracy/score vs
  token or latency cost.
* **Temporal Contamination Slicing**: splits pass rates into ``pre_cutoff`` vs ``post_cutoff``
  using task/benchmark ``release_date`` metadata.
* **Judge Position-Bias Audit**: reports pairwise consistency and position-flip rates.
"""
from __future__ import annotations

import math
import random
from collections import defaultdict
from statistics import median

from ..benchmarks.runner import wilson_interval
from .screen import independent_rows

STATS_SCHEMA = "dynbench-experiment-stats/v1"
COMPARE_SCHEMA = "dynbench-model-compare/v1"


def pass_at_k(n: int, c: int, k: int) -> float | None:
    """Exact unbiased estimator of pass@k: 1 - C(n - c, k) / C(n, k)."""
    if n < k or k < 1 or c < 0 or c > n:
        return None
    if n - c < k:
        return 1.0
    return round(1.0 - (math.comb(n - c, k) / math.comb(n, k)), 6)


def pass_pow_k(n: int, c: int, k: int) -> float | None:
    """Consistency reliability pass^k = (c / n)^k (requires at least k trials)."""
    if n < k or k < 1 or c < 0 or c > n:
        return None
    return round((c / n) ** k, 6)


def mcnemar_exact_pvalue(b: int, c: int) -> float:
    """Exact two-sided McNemar p-value from discordant pairs (A pass/B fail = b, A fail/B pass = c).

    Computed in log-space via ``math.lgamma`` so large paired evaluations (n > 1000) never overflow float.
    """
    n = b + c
    if n == 0:
        return 1.0
    lo = min(b, c)
    log2 = math.log(2.0)
    lg_n1 = math.lgamma(n + 1)
    n_log2 = n * log2
    tail = sum(
        math.exp(lg_n1 - math.lgamma(i + 1) - math.lgamma(n - i + 1) - n_log2)
        for i in range(lo + 1)
    )
    return round(min(1.0, 2.0 * tail), 6)


def paired_bootstrap_ci(
    deltas: list[float],
    *,
    samples: int = 2000,
    seed: int = 42,
) -> list[float] | None:
    """Deterministic paired bootstrap 95% CI [low, high] for mean(model_a - model_b)."""
    n = len(deltas)
    if n == 0 or samples < 1:
        return None
    if n == 1:
        v = round(deltas[0], 4)
        return [v, v]
    rng = random.Random(seed)
    means = []
    for _ in range(samples):
        total = 0.0
        for _ in range(n):
            total += deltas[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    lo_idx = max(0, int(0.025 * samples))
    hi_idx = min(samples - 1, int(0.975 * samples))
    return [round(means[lo_idx], 4), round(means[hi_idx], 4)]


def _percentile(sorted_vals: list[float], q: float) -> float:
    idx = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return round(sorted_vals[idx], 6)


def _row_tokens(row: dict) -> int:
    usage = row.get("usage") or {}
    return sum(int(usage.get(k) or 0) for k in ("input_tokens", "output_tokens", "reasoning_tokens"))


def pareto_frontier(points: list[dict], *, x_key: str = "mean_tokens", y_key: str = "pass_rate") -> list[dict]:
    """Mark non-dominated models (lower x_key and higher y_key is better)."""
    valid = [p for p in points if p.get(x_key) is not None and p.get(y_key) is not None]
    out = []
    for p in points:
        x, y = p.get(x_key), p.get(y_key)
        if x is None or y is None:
            out.append({**p, "pareto_optimal": False})
            continue
        dominated = any(
            q is not p and q[x_key] <= x and q[y_key] >= y and (q[x_key] < x or q[y_key] > y)
            for q in valid
        )
        out.append({**p, "pareto_optimal": not dominated})
    return out


def judge_audit(rows: list[dict]) -> dict:
    """Audit LLM-judge rows for pairwise position consistency and parse reliability."""
    judge_rows = [r for r in rows if r.get("judge_status") is not None]
    pairwise = [r for r in judge_rows if "position_consistent" in r]
    consistent = sum(1 for r in pairwise if r.get("position_consistent") is True)
    biased = sum(1 for r in pairwise if r.get("position_bias_detected") is True)
    unparsed = sum(1 for r in judge_rows if r.get("judge_status") == "judge_unparsed")
    return {
        "judge_rows": len(judge_rows),
        "judge_unparsed": unparsed,
        "judge_unparsed_rate": round(unparsed / len(judge_rows), 4) if judge_rows else 0.0,
        "pairwise_rows": len(pairwise),
        "position_consistent": consistent,
        "position_bias_detected": biased,
        "position_consistency_rate": round(consistent / len(pairwise), 4) if pairwise else None,
    }


def temporal_split(rows: list[dict], *, cutoff: str, release_dates: dict[str, str] | None = None) -> dict:
    """Split scored rows into pre-cutoff, post-cutoff, and unknown-date buckets (YYYY-MM-DD)."""
    dates = release_dates or {}
    buckets: dict[str, list[dict]] = {"pre_cutoff": [], "post_cutoff": [], "unknown_date": []}
    for row in rows:
        if row.get("passed") is None:
            continue
        date = row.get("release_date") or dates.get(row.get("benchmark_id", ""))
        if not date or not isinstance(date, str):
            buckets["unknown_date"].append(row)
        elif date[:10] <= cutoff[:10]:
            buckets["pre_cutoff"].append(row)
        else:
            buckets["post_cutoff"].append(row)
    summary = {}
    for name, items in buckets.items():
        passed = sum(1 for r in items if r.get("passed") is True)
        n = len(items)
        summary[name] = {
            "scored": n,
            "passed": passed,
            "pass_rate": round(passed / n, 4) if n else None,
            "ci95": wilson_interval(passed, n),
        }
    return {"cutoff": cutoff, "buckets": summary}


def summarize_experiment(
    rows: list[dict],
    *,
    k_values: tuple[int, ...] = (1, 3, 5),
    cutoff: str | None = None,
    release_dates: dict[str, str] | None = None,
) -> dict:
    """Compute per-model binary, continuous, pass@k/pass^k, Pareto, judge-bias, and temporal statistics."""
    clean = independent_rows(rows)
    by_model: dict[str, list[dict]] = defaultdict(list)
    for row in clean:
        mid = row.get("model_config_id") or "unknown"
        by_model[mid].append(row)

    model_summaries = []
    for mid, mrows in sorted(by_model.items()):
        scored = [r for r in mrows if r.get("passed") is not None]
        passed = sum(1 for r in scored if r["passed"] is True)
        n_scored = len(scored)

        # Continuous score stats (rubric, pairwise, speedup, efficiency, partial_reward)
        scores = sorted(
            float(r["score"])
            for r in mrows
            if isinstance(r.get("score"), (int, float)) and not isinstance(r.get("score"), bool)
        )
        metric_kinds = sorted({str(r["metric_kind"]) for r in mrows if r.get("metric_kind")})

        # Per-task pass@k and pass^k across attempts
        by_task: dict[tuple, list[dict]] = defaultdict(list)
        for r in scored:
            by_task[(r.get("benchmark_id"), r.get("task_id"))].append(r)
        reliability = {}
        for k in k_values:
            patk = [v for trows in by_task.values()
                    if (v := pass_at_k(len(trows), sum(1 for r in trows if r["passed"] is True), k)) is not None]
            ppow = [v for trows in by_task.values()
                    if (v := pass_pow_k(len(trows), sum(1 for r in trows if r["passed"] is True), k)) is not None]
            if patk:
                reliability[f"pass@{k}"] = round(sum(patk) / len(patk), 4)
            if ppow:
                reliability[f"pass^{k}"] = round(sum(ppow) / len(ppow), 4)

        tok_vals = [_row_tokens(r) for r in mrows if r.get("usage")]
        lat_vals = [float(r["latency_s"]) for r in mrows if isinstance(r.get("latency_s"), (int, float))]
        fingerprints = sorted({str(r["protocol_fingerprint_sha256"]) for r in mrows if r.get("protocol_fingerprint_sha256")})

        entry = {
            "model_config_id": mid,
            "rows": len(mrows),
            "scored": n_scored,
            "passed": passed,
            "pass_rate": round(passed / n_scored, 4) if n_scored else None,
            "pass_rate_ci95": wilson_interval(passed, n_scored),
            "reliability": reliability,
            "mean_tokens": round(sum(tok_vals) / len(tok_vals)) if tok_vals else None,
            "mean_latency_s": round(sum(lat_vals) / len(lat_vals), 3) if lat_vals else None,
            "protocol_fingerprints": fingerprints,
        }
        if scores:
            entry["continuous"] = {
                "count": len(scores),
                "mean_score": round(sum(scores) / len(scores), 6),
                "median_score": round(median(scores), 6),
                "p25_score": _percentile(scores, 0.25),
                "p75_score": _percentile(scores, 0.75),
                "metric_kinds": metric_kinds or ["continuous"],
            }
        if cutoff:
            entry["temporal"] = temporal_split(mrows, cutoff=cutoff, release_dates=release_dates)
        model_summaries.append(entry)

    model_summaries = pareto_frontier(model_summaries, x_key="mean_tokens", y_key="pass_rate")
    return {
        "schema": STATS_SCHEMA,
        "models": model_summaries,
        "judge_audit": judge_audit(clean),
    }


def compare_models(
    rows: list[dict],
    model_a: str,
    model_b: str,
    *,
    bootstrap_samples: int = 2000,
    seed: int = 42,
) -> dict:
    """Paired statistical comparison of ``model_a`` vs ``model_b`` on shared scored tasks."""
    clean = independent_rows(rows)
    by_key: dict[tuple, dict[str, dict]] = defaultdict(dict)
    for r in clean:
        mid = r.get("model_config_id")
        if mid in (model_a, model_b) and r.get("passed") is not None:
            key = (r.get("benchmark_id"), r.get("task_id"), r.get("attempt", 0))
            by_key[key][mid] = r

    both_pass = both_fail = a_only = b_only = 0
    deltas: list[float] = []
    score_deltas: list[float] = []
    for pair in by_key.values():
        if model_a not in pair or model_b not in pair:
            continue
        ra, rb = pair[model_a], pair[model_b]
        pa, pb = ra["passed"] is True, rb["passed"] is True
        if pa and pb:
            both_pass += 1
        elif not pa and not pb:
            both_fail += 1
        elif pa and not pb:
            a_only += 1
        else:
            b_only += 1
        deltas.append((1.0 if pa else 0.0) - (1.0 if pb else 0.0))
        if (
            isinstance(ra.get("score"), (int, float))
            and not isinstance(ra.get("score"), bool)
            and isinstance(rb.get("score"), (int, float))
            and not isinstance(rb.get("score"), bool)
        ):
            score_deltas.append(float(ra["score"]) - float(rb["score"]))

    shared = len(deltas)
    rate_a = round((both_pass + a_only) / shared, 4) if shared else None
    rate_b = round((both_pass + b_only) / shared, 4) if shared else None
    delta = round((rate_a - rate_b), 4) if rate_a is not None and rate_b is not None else None
    pval = mcnemar_exact_pvalue(a_only, b_only)
    ci = paired_bootstrap_ci(deltas, samples=bootstrap_samples, seed=seed)
    out = {
        "schema": COMPARE_SCHEMA,
        "model_a": model_a,
        "model_b": model_b,
        "shared_pairs": shared,
        "contingency": {"both_pass": both_pass, "a_only": a_only, "b_only": b_only, "both_fail": both_fail},
        "pass_rate_a": rate_a,
        "pass_rate_b": rate_b,
        "delta": delta,
        "delta_bootstrap_ci95": ci,
        "mcnemar_p_value": pval,
        "significant_at_0_05": bool(shared > 0 and pval < 0.05),
    }
    if score_deltas:
        out["continuous_delta"] = {
            "shared_scored": len(score_deltas),
            "mean_delta": round(sum(score_deltas) / len(score_deltas), 6),
            "bootstrap_ci95": paired_bootstrap_ci(score_deltas, samples=bootstrap_samples, seed=seed),
        }
    return out
