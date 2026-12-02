"""Artificial Analysis-inspired Pareto-curve cost-optimal SOTA-Fail workflow.

Models candidate screening endpoints along the Capability (pass rate) vs. Cost
(per-task USD when prices cover every model, weighted token proxy when all models
report tokens, or wall-clock latency proxy otherwise — strictly unified across the
entire frontier so units are never mixed), eliminates strictly dominated models,
and plans a 5-stage cost-minimizing SOTA-Fail discovery, verification, and archival
pipeline:

1. **Check (Pareto Anchor Pre-Screen)**: cheapest Pareto-optimal model filters out easy tasks.
2. **Analyze (Mid-Tier Pareto Knee Escalation)**: optional mid-frontier model filters medium tasks.
3. **Confirm (Flagship SOTA Panel)**: frozen frontier panel runs multi-attempt confirmation on
   hard residuals only (``--task-filter`` + ``--frozen-panel``).
4. **Judge / Audit (Validity Gate)**: automated ``sota verify --judge`` rejects extractor bugs,
   truncation artifacts, and ambiguous questions before spending human review time.
5. **Archive (Maintainer Review Bundle)**: exports a reproducible, hash-pinned
   ``dynbench-sota-archive/v1`` review package (never auto-approving human review).
"""
from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from pathlib import Path

from ..benchmarks.base import sha
from ..benchmarks.runner import wilson_interval
from .cascade import cascade_filter
from .screen import independent_rows

PARETO_SCHEMA = "dynbench-pareto-plan/v1"
ARCHIVE_SCHEMA = "dynbench-sota-archive/v1"


def _finite_nonneg(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    if not math.isfinite(f) or f < 0.0:
        return None
    return f


def load_prices(path: Path | None) -> dict[str, dict[str, float]]:
    """Read per-model USD per 1M input/output tokens from a TOML or JSON price sheet.

    Supports either ``[models.<config_id>]`` tables with ``input_per_1m`` / ``output_per_1m``
    (or ``input_usd_per_1m`` / ``output_usd_per_1m``) or a flat JSON mapping.
    """
    if path is None:
        return {}
    raw_text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(raw_text)
    else:
        import tomllib
        data = tomllib.loads(raw_text)
    table = data.get("models", data) if isinstance(data, dict) else {}
    out: dict[str, dict[str, float]] = {}
    if isinstance(table, dict):
        for mid, entry in table.items():
            if not isinstance(entry, dict):
                continue
            inp_raw = entry.get("input_per_1m", entry.get("input_usd_per_1m", entry.get("input")))
            outp_raw = entry.get("output_per_1m", entry.get("output_usd_per_1m", entry.get("output")))
            if inp_raw is None and outp_raw is None:
                continue
            inp = _finite_nonneg(inp_raw if inp_raw is not None else 0.0)
            outp = _finite_nonneg(outp_raw if outp_raw is not None else 0.0)
            if inp is None or outp is None:
                raise ValueError(f"invalid negative or non-finite price for model {mid!r}")
            out[str(mid)] = {"input_per_1m": inp, "output_per_1m": outp}
    return out


def _usage_tokens(usage: dict | None) -> tuple[int, int]:
    if not isinstance(usage, dict):
        return 0, 0
    inp = _finite_nonneg(usage.get("input_tokens", usage.get("prompt_tokens", 0)))
    outp = _finite_nonneg(usage.get("output_tokens", usage.get("completion_tokens", 0)))
    return int(inp or 0), int(outp or 0)


def profile_models(rows: list[dict], *, prices: dict[str, dict[str, float]] | None = None) -> list[dict]:
    """Compute per-model capability, latency, token usage, and unified per-task cost metric."""
    prices = prices or {}
    clean = independent_rows(rows)
    by_model: dict[str, list[dict]] = defaultdict(list)
    for row in clean:
        mid = row.get("model_config_id")
        if mid:
            by_model[str(mid)].append(row)

    raw_profiles: list[dict] = []
    for mid, mrows in sorted(by_model.items()):
        scored = [r for r in mrows if r.get("passed") is not None]
        passed = sum(1 for r in scored if r.get("passed") is True)
        pass_rate = round(passed / len(scored), 4) if scored else 0.0
        unscored = len(mrows) - len(scored)
        truncated = sum(1 for r in mrows if r.get("output_truncated") is True)
        latencies = [v for r in mrows if (v := _finite_nonneg(r.get("latency_s"))) is not None]
        mean_latency = round(sum(latencies) / len(latencies), 3) if latencies else 0.0

        # Prefer paid (non-cached) rows for token accounting; fall back to cached rows if all rows
        # were cache replays so future fresh-run cost is never falsely modeled as $0.
        paid_toks, all_toks = [], []
        for r in mrows:
            i_tok, o_tok = _usage_tokens(r.get("usage"))
            if i_tok or o_tok:
                all_toks.append((i_tok, o_tok))
                if not r.get("cache_hit"):
                    paid_toks.append((i_tok, o_tok))
        tok_sample = paid_toks or all_toks
        mean_inp = round(sum(x[0] for x in tok_sample) / len(tok_sample), 1) if tok_sample else 0.0
        mean_out = round(sum(x[1] for x in tok_sample) / len(tok_sample), 1) if tok_sample else 0.0
        weighted_tokens = mean_inp + 3.0 * mean_out

        price = prices.get(mid)
        usd_per_task = (
            round(((mean_inp * price["input_per_1m"]) + (mean_out * price["output_per_1m"])) / 1_000_000.0, 8)
            if (price is not None and tok_sample)
            else None
        )
        raw_profiles.append({
            "model_config_id": mid,
            "requested_model": next((r.get("requested_model") for r in mrows if r.get("requested_model")), mid),
            "calls": len(mrows),
            "scored": len(scored),
            "passed": passed,
            "pass_rate": pass_rate,
            "pass_rate_ci95": wilson_interval(passed, len(scored)),
            "unscored_rate": round(unscored / len(mrows), 4) if mrows else 0.0,
            "truncation_rate": round(truncated / len(mrows), 4) if mrows else 0.0,
            "mean_input_tokens": mean_inp,
            "mean_output_tokens": mean_out,
            "mean_latency_s": mean_latency,
            "usd_per_1k_tasks": round(usd_per_task * 1000.0, 6) if usd_per_task is not None else None,
            "_usd_per_task": usd_per_task,
            "_weighted_k_tokens": round(weighted_tokens / 1000.0, 6) if weighted_tokens > 0 else None,
        })

    # Choose ONE consistent cost_basis across all scored models so Pareto comparisons never mix units.
    scored_profiles = [p for p in raw_profiles if p["scored"] > 0]
    if scored_profiles and all(p["_usd_per_task"] is not None for p in scored_profiles):
        cost_basis = "usd_per_task"
    elif scored_profiles and all(p["_weighted_k_tokens"] is not None for p in scored_profiles):
        cost_basis = "weighted_k_tokens_per_task"
    else:
        cost_basis = "latency_s_proxy"

    profiles: list[dict] = []
    for p in raw_profiles:
        usd_pt = p.pop("_usd_per_task")
        wkt = p.pop("_weighted_k_tokens")
        if cost_basis == "usd_per_task" and usd_pt is not None:
            cost_metric = usd_pt
        elif cost_basis == "weighted_k_tokens_per_task" and wkt is not None:
            cost_metric = wkt
        else:
            cost_metric = max(p["mean_latency_s"], 0.001)
        eff = round(p["pass_rate"] / cost_metric, 6) if cost_metric > 0 else None
        profiles.append({
            **p,
            "cost_basis": cost_basis,
            "cost_metric": cost_metric,
            "intelligence_per_cost": eff,
        })
    return profiles


def compute_pareto_frontier(profiles: list[dict]) -> dict:
    """Partition model profiles into the non-dominated AA Pareto frontier vs. dominated models.

    A model ``a`` strictly dominates ``b`` when ``a`` achieves ``pass_rate >= b.pass_rate``
    AND ``cost_metric <= b.cost_metric`` with at least one strict inequality (ties broken by
    lower latency).
    """
    valid = [p for p in profiles if p.get("scored", 0) > 0]
    bases = {p.get("cost_basis") for p in valid}
    if len(bases) > 1:
        raise ValueError(f"cannot compute Pareto frontier across mixed cost bases: {sorted(bases)}")

    frontier: list[dict] = []
    dominated: list[dict] = []

    for candidate in valid:
        dominators = []
        for other in valid:
            if other["model_config_id"] == candidate["model_config_id"]:
                continue
            better_or_eq_cap = other["pass_rate"] >= candidate["pass_rate"]
            cheaper_or_eq = other["cost_metric"] <= candidate["cost_metric"]
            strictly_better = (
                other["pass_rate"] > candidate["pass_rate"]
                or other["cost_metric"] < candidate["cost_metric"]
                or (
                    other["pass_rate"] == candidate["pass_rate"]
                    and other["cost_metric"] == candidate["cost_metric"]
                    and other["mean_latency_s"] < candidate["mean_latency_s"]
                )
            )
            if better_or_eq_cap and cheaper_or_eq and strictly_better:
                dominators.append(other["model_config_id"])
        if dominators:
            dominated.append({**candidate, "pareto_optimal": False, "dominated_by": sorted(dominators)})
        else:
            frontier.append({**candidate, "pareto_optimal": True})

    frontier.sort(key=lambda p: (p["cost_metric"], -p["pass_rate"], p["mean_latency_s"]))
    for i, node in enumerate(frontier):
        if i == 0:
            node["marginal_cost_per_point"] = 0.0
            node["pareto_role"] = "anchor_cheapest" if len(frontier) > 1 else "single_frontier"
        else:
            prev = frontier[i - 1]
            d_cost = node["cost_metric"] - prev["cost_metric"]
            d_cap = node["pass_rate"] - prev["pass_rate"]
            node["marginal_cost_per_point"] = round(d_cost / (d_cap * 100.0), 6) if d_cap > 0 else None
            node["pareto_role"] = "frontier_apex" if i == len(frontier) - 1 else "frontier_knee"

    dominated.sort(key=lambda p: (-p["pass_rate"], p["cost_metric"]))
    return {"frontier": frontier, "dominated": dominated}


def plan_pareto_sota_fail(
    rows: list[dict],
    *,
    prices: dict[str, dict[str, float]] | None = None,
    target_tasks: int | None = None,
    panel_attempts: int = 3,
    judge_model: str = "judge-model",
    min_anchor_pass_rate: float = 0.05,
) -> dict:
    """Build a cost-optimal 5-stage SOTA-Fail check -> analyze -> judge -> archive plan."""
    if panel_attempts < 1:
        raise ValueError("panel_attempts must be at least 1")
    if target_tasks is not None and target_tasks < 1:
        raise ValueError("target_tasks must be at least 1")
    clean = independent_rows(rows)
    profiles = profile_models(clean, prices=prices)
    pareto = compute_pareto_frontier(profiles)
    frontier = pareto["frontier"]

    unique_tasks = sorted({(r.get("benchmark_id"), r.get("task_id")) for r in clean if r.get("benchmark_id") and r.get("task_id")})
    n_tasks = int(target_tasks) if target_tasks is not None else max(len(unique_tasks), 1)

    if not frontier:
        return {
            "schema": PARETO_SCHEMA,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "tasks_observed": len(unique_tasks),
            "target_tasks": n_tasks,
            "pareto": pareto,
            "stages": [],
            "cost_model": None,
            "note": "no scored rows found; run a small 1-task pilot first",
        }

    # Select monotonically stronger tiers strictly along the Pareto frontier: anchor < knee(s) < apex.
    anchor_idx = next((i for i, m in enumerate(frontier) if m["pass_rate"] >= min_anchor_pass_rate), 0)
    stage1_model = frontier[anchor_idx]
    apex_model = frontier[-1]
    strictly_between = frontier[anchor_idx + 1 : -1] if anchor_idx < len(frontier) - 1 else []
    flagship_panel = [apex_model] + ([strictly_between[-1]] if len(strictly_between) >= 2 else [])
    flagship_set = {m["model_config_id"] for m in flagship_panel}
    knee_models = [m for m in strictly_between if m["model_config_id"] not in flagship_set]

    cascade = cascade_filter(clean, models=[stage1_model["model_config_id"]], min_solved=1, keep_unscored=True)
    observed_total = cascade["summary"]["total_tasks"]
    stage1_keep_rate = (
        round(cascade["summary"]["kept_for_frontier"] / observed_total, 4)
        if observed_total > 0
        else round(max(0.0, 1.0 - stage1_model["pass_rate"]), 4)
    )
    stage1_residual = max(1, round(n_tasks * stage1_keep_rate)) if stage1_keep_rate > 0 else 0

    stages: list[dict] = []
    stages.append({
        "stage": 1,
        "name": "pareto_anchor_prescreen",
        "goal": "Drop easy tasks cheaply with the lowest-cost Pareto-frontier model (attempts=1)",
        "models": [stage1_model["model_config_id"]],
        "attempts": 1,
        "estimated_tasks_in": n_tasks,
        "estimated_keep_rate": stage1_keep_rate,
        "estimated_tasks_out": stage1_residual,
        "command": (
            f"dynbench bench run --select <benchmarks> --config <models.toml> "
            f"--models {stage1_model['model_config_id']} --attempts 1 --jobs 4 "
            f"--journal .local/stage1_anchor.jsonl && "
            f"dynbench sota cascade --journal .local/stage1_anchor.jsonl "
            f"--models {stage1_model['model_config_id']} --output .local/stage1_filter.json"
        ),
    })

    current_residual = stage1_residual
    stage_cost_units = n_tasks * stage1_model["cost_metric"]

    if knee_models:
        knee = knee_models[0]
        knee_drop_frac = max(0.0, min(0.85, (knee["pass_rate"] - stage1_model["pass_rate"]) / max(stage1_keep_rate, 0.05)))
        knee_keep_rate = round(1.0 - knee_drop_frac, 4)
        next_residual = round(current_residual * knee_keep_rate)
        stage_cost_units += current_residual * knee["cost_metric"]
        stages.append({
            "stage": 2,
            "name": "pareto_knee_escalation",
            "goal": "Filter medium-difficulty residuals with mid-curve Pareto knee model before flagship panel",
            "models": [knee["model_config_id"]],
            "attempts": 1,
            "estimated_tasks_in": current_residual,
            "estimated_keep_rate": knee_keep_rate,
            "estimated_tasks_out": next_residual,
            "command": (
                f"dynbench bench run --select <benchmarks> --config <models.toml> "
                f"--models {knee['model_config_id']} --task-filter .local/stage1_filter.json --attempts 1 --jobs 4 "
                f"--journal .local/stage2_knee.jsonl && "
                f"dynbench sota cascade --journal .local/stage1_anchor.jsonl --journal .local/stage2_knee.jsonl "
                f"--output .local/stage2_filter.json"
            ),
        })
        current_residual = next_residual
        filter_for_stage3 = ".local/stage2_filter.json"
    else:
        filter_for_stage3 = ".local/stage1_filter.json"

    flagship_ids = [m["model_config_id"] for m in flagship_panel]
    stage3_cost = 0.0
    for m in flagship_panel:
        # Avoid double-charging attempt 1 if this flagship model already ran as the Stage 1 anchor.
        rem_attempts = max(panel_attempts - 1, 0) if m["model_config_id"] == stage1_model["model_config_id"] else panel_attempts
        stage3_cost += current_residual * m["cost_metric"] * rem_attempts
    stage_cost_units += stage3_cost

    best_cap = max(m["pass_rate"] for m in flagship_panel)
    est_sota_fail = min(current_residual, round(n_tasks * max(0.0, (1.0 - best_cap) ** max(1, len(flagship_panel)))))
    stages.append({
        "stage": len(stages) + 1,
        "name": "flagship_panel_confirmation",
        "goal": f"Run frozen frontier SOTA panel ({panel_attempts} independent attempts) ONLY on hard residuals",
        "models": flagship_ids,
        "attempts": panel_attempts,
        "estimated_tasks_in": current_residual,
        "estimated_sota_fail_candidates": est_sota_fail,
        "command": (
            f"dynbench bench run --select <benchmarks> --config <models.toml> "
            f"--models {' '.join(flagship_ids)} --task-filter {filter_for_stage3} "
            f"--attempts {panel_attempts} --keep-answers --jobs 4 --journal .local/stage3_panel.jsonl && "
            f"dynbench sota panel --journal .local/stage3_panel.jsonl --panel {' '.join(flagship_ids)} "
            f"--min-attempts {panel_attempts} --output .local/frozen_panel.json"
        ),
    })

    judge_cost_per_task = apex_model["cost_metric"] * 0.25
    stage_cost_units += est_sota_fail * judge_cost_per_task
    stages.append({
        "stage": len(stages) + 1,
        "name": "validity_judge_audit",
        "goal": "Audit 0%-pass candidates for extractor/truncation/ambiguity bugs using unified judge",
        "judge": judge_model,
        "estimated_audits": est_sota_fail,
        "command": (
            f"dynbench sota verify --journal .local/stage3_panel.jsonl --frozen-panel .local/frozen_panel.json "
            f"--config <models.toml> --judge {judge_model} --output .local/stage4_verify.json"
        ),
    })

    stages.append({
        "stage": len(stages) + 1,
        "name": "maintainer_review_archive",
        "goal": "Export license-safe review candidates for human maintainer approval and collection freezing",
        "automated_approval": False,
        "command": (
            "dynbench sota candidates --journal .local/stage3_panel.jsonl --frozen-panel .local/frozen_panel.json && "
            "dynbench sota collect --journal .local/stage3_panel.jsonl --frozen-panel .local/frozen_panel.json"
        ),
    })

    # Naive baseline: running the flagship confirmation panel x panel_attempts on ALL n_tasks without cascading.
    naive_cost_units = n_tasks * sum(m["cost_metric"] for m in flagship_panel) * panel_attempts
    savings_pct = round(max(0.0, 1.0 - (stage_cost_units / naive_cost_units)) * 100.0, 2) if naive_cost_units > 0 else 0.0
    reduction_factor = round(naive_cost_units / stage_cost_units, 2) if stage_cost_units > 0 else 1.0

    return {
        "schema": PARETO_SCHEMA,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tasks_observed": len(unique_tasks),
        "target_tasks": n_tasks,
        "cost_basis": frontier[0]["cost_basis"],
        "pareto": pareto,
        "cascade_observed": cascade["summary"],
        "stages": stages,
        "cost_model": {
            "panel_attempts": panel_attempts,
            "naive_full_panel_cost_units": round(naive_cost_units, 4),
            "pareto_cascade_cost_units": round(stage_cost_units, 4),
            "estimated_cost_savings_pct": savings_pct,
            "cost_reduction_factor": reduction_factor,
            "dominated_models_pruned": [m["model_config_id"] for m in pareto["dominated"]],
        },
    }


def build_archive_manifest(
    journal_paths: list[Path],
    pareto_plan: dict,
    *,
    screened: dict | None = None,
    verified: dict | None = None,
) -> dict:
    """Create a reproducible, hash-pinned, license-safe archive manifest for maintainer review."""
    sources = []
    for p in journal_paths:
        raw = Path(p).read_bytes()
        sources.append({"path": str(p), "sha256": sha(raw), "bytes": len(raw)})
    manifest = {
        "schema": ARCHIVE_SCHEMA,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "human_review_required": True,
        "journals": sources,
        "cost_model": pareto_plan.get("cost_model"),
        "frontier_models": [m["model_config_id"] for m in (pareto_plan.get("pareto") or {}).get("frontier", [])],
        "screen_summary": {
            "candidates": len((screened or {}).get("candidates", [])),
            "suspect": len((screened or {}).get("suspect", [])),
        } if screened is not None else None,
        "verify_summary": (verified or {}).get("summary") if verified is not None else None,
        "candidates": [
            {
                "benchmark_id": c["benchmark_id"],
                "task_id": c["task_id"],
                "panel_attempts": (
                    c["attempts"]
                    if c.get("attempts") is not None
                    else {m: int(info.get("attempts", 0)) for m, info in (c.get("models") or {}).items()}
                ),
            }
            for c in (screened or {}).get("candidates", [])
        ],
    }
    manifest["manifest_sha256"] = sha(json.dumps(manifest, sort_keys=True, ensure_ascii=False))
    return manifest
