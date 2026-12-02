"""Fast SOTA-Fail screening and benchmark scorecards over ``bench run`` journals.

The full SOTA-Fail path (``evaluate_panel`` -> review -> ``build_fail_collection``) needs a
frozen panel with complete attempts. Screening is the cheap step before it: from whatever
rows exist, find tasks that no panel model has solved, and only keep them when the evidence
is trustworthy:

* only scored rows count (``passed`` is True/False); unscored rows (model errors, harness
  errors, grader timeouts) are neither failures nor successes;
* a task is a candidate when every panel model has at least ``min_attempts`` scored attempts
  and none passed;
* a failure caused by truncation is suspect (budget, not ability) and is kept apart;
* attempts are counted per (model, task, attempt index): a cache-hit replay or a resumed
  retry never adds an attempt, it only supplies that attempt's verdict;
* the benchmark's grader controls must have passed when a controls report is given.

The scorecard rates each benchmark on what the rows can show: panel pass rate (difficulty /
headroom), unscored and truncation rates (how reliable the protocol is here), grader controls,
and how many candidates it yields. It is evidence for a maintainer, not an automatic verdict.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

from ..benchmarks.runner import wilson_interval


def load_rows(paths) -> list[dict]:
    rows = []
    for path in paths:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue  # skip truncated/corrupt tail lines from an interrupted run
    return rows


def controls_status(report: dict | None) -> dict[str, bool]:
    if not report:
        return {}
    return {b["benchmark_id"]: bool(b.get("ok")) for b in report.get("benchmarks", [])}


def benchmark_facts(sources_path) -> dict[str, dict]:
    """License and source family per benchmark from ``configs/sources.json`` (for scorecards)."""
    from ..discovery.service import source_rows
    return {s["benchmark_id"]: {"license": s.get("license"), "family": s.get("family"),
                                "license_class": license_class(s.get("license"))}
            for s, _ in source_rows(Path(sources_path))}


def license_class(license_: str | None) -> str:
    """permissive | non-commercial | none-declared | project | unknown: what a release may do with the tasks."""
    if not license_:
        return "unknown"
    text = license_.lower()
    if "none declared" in text or text == "none-declared":
        return "none-declared"  # we may ship ids and hashes only
    if text.startswith("dynbench"):
        return "project"
    if re.search(r"(^|-)nc(-|$)", text) or re.search(r"(^|-)nd(-|$)", text):
        return "non-commercial"  # NC or NoDerivatives: ship ids and hashes only
    if re.match(r"(mit|apache|bsd|cc-by(-sa)?-\d|cc0|odc-by|odbl|cdla-permissive|gpl|lgpl|mpl|isc|unlicense|zlib)", text):
        return "permissive"
    return "unknown"


def _cost(rows: list[dict]) -> dict:
    """Mean tokens per scored row, from rows that paid (cache hits excluded upstream)."""
    totals, n = {}, 0
    for row in rows:
        usage = row.get("usage") or {}
        if not usage:
            continue
        n += 1
        for key in ("input_tokens", "output_tokens", "reasoning_tokens"):
            if isinstance(usage.get(key), int):
                totals[key] = totals.get(key, 0) + usage[key]
    return {f"mean_{k}": round(v / n) for k, v in totals.items()} if n else {}


def independent_rows(rows: list[dict]) -> list[dict]:
    """One row per (model, benchmark, task, attempt): its last recorded outcome.

    A cache hit is a replay of a reply already paid for. It is not a new attempt, but when
    the paid row for the same attempt was left unscored (say its judge request was throttled
    and ``--resume`` asked the judge again), the replay is that attempt's only verdict.
    So rows collapse by attempt key, and an attempt counts once whatever mix of paid and
    replayed rows it has. Resumed copies are dropped.
    """
    last: dict[tuple, dict] = {}
    for row in rows:
        if row.get("resumed"):
            continue
        key = (row.get("model_config_id"), row.get("benchmark_id"), row.get("task_id"), row.get("attempt", 0))
        previous = last.get(key)
        # A scored row is never replaced by an unscored one.
        if previous is None or row.get("passed") is not None or previous.get("passed") is None:
            last[key] = row
    return list(last.values())


def screen(rows: list[dict], *, panel: list[str] | None = None, min_attempts: int = 1,
           controls: dict[str, bool] | None = None, facts: dict[str, dict] | None = None) -> dict:
    if min_attempts < 1:
        raise ValueError("min_attempts must be at least 1")
    controls = controls or {}
    rows = independent_rows(rows)
    panel = sorted(set(panel) if panel else {r["model_config_id"] for r in rows})
    tasks = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if row.get("model_config_id") in panel:
            tasks[(row["benchmark_id"], row["task_id"])][row["model_config_id"]].append(row)
    candidates, suspect, cards = [], [], defaultdict(lambda: {
        "tasks": 0, "rows": 0, "scored": 0, "passed": 0, "unscored": 0, "truncated_failures": 0,
        "candidates": 0, "solved_by_some": 0, "incomplete_panel": 0})
    for (benchmark, task_id), by_model in sorted(tasks.items()):
        card = cards[benchmark]
        card["tasks"] += 1
        summary, complete, any_pass, truncated = {}, True, False, False
        for model in panel:
            attempts = by_model.get(model, [])
            scored = [r for r in attempts if r.get("passed") is not None]
            passed = sum(r["passed"] is True for r in scored)
            trunc = sum(r["passed"] is False and r.get("output_truncated") is True for r in scored)
            card["rows"] += len(attempts)
            card["scored"] += len(scored)
            card["passed"] += passed
            card["unscored"] += len(attempts) - len(scored)
            card["truncated_failures"] += trunc
            summary[model] = {"attempts": len(attempts), "scored": len(scored), "passed": passed, "truncated_failures": trunc}
            complete = complete and len(scored) >= min_attempts
            any_pass = any_pass or passed > 0
            truncated = truncated or trunc > 0
        if any_pass:
            card["solved_by_some"] += 1
            continue
        if not complete:
            card["incomplete_panel"] += 1
            continue
        item = {"benchmark_id": benchmark, "task_id": task_id, "models": summary}
        if controls.get(benchmark) is False:
            item["excluded"] = "grader_controls_failed"
            suspect.append(item)
        elif truncated:
            item["excluded"] = "truncated_failure"
            suspect.append(item)
        else:
            card["candidates"] += 1
            candidates.append(item)
    scorecards = []
    for benchmark, card in sorted(cards.items()):
        scored = card["scored"]
        scorecards.append({
            "benchmark_id": benchmark, **card,
            "panel_pass_rate": round(card["passed"] / scored, 3) if scored else None,
            "panel_pass_rate_ci95": wilson_interval(card["passed"], scored),
            "unscored_rate": round(card["unscored"] / card["rows"], 3) if card["rows"] else None,
            "grader_controls": controls.get(benchmark),
            "candidate_yield": round(card["candidates"] / card["tasks"], 3) if card["tasks"] else 0.0,
            "cost": _cost([
                r for r in rows
                if r.get("benchmark_id") == benchmark
                and r.get("model_config_id") in panel
                and r.get("passed") is not None
                and not r.get("cache_hit")
            ]),
            **({"license": facts[benchmark]["license"], "family": facts[benchmark]["family"],
                "license_class": facts[benchmark]["license_class"]} if facts and benchmark in facts else {}),
            "rating": _rating(card, controls.get(benchmark))})
    return {"schema": "dynbench-sota-screen/v1", "panel": panel, "min_attempts": min_attempts,
            "candidates": candidates, "suspect": suspect, "scorecards": scorecards,
            "note": "screening only: candidates still need a frozen panel, full attempts and review"}


# Fewer scored rows than this and a pass rate says little; the rating says so instead of guessing.
MIN_SCORED_FOR_RATING = 20


def _rating(card: dict, controls_ok: bool | None) -> str:
    """A coarse label for maintainers: is this benchmark worth a full SOTA-Fail pass right now?"""
    if controls_ok is False:
        return "unreliable-grader"
    if card["rows"] and card["unscored"] / card["rows"] > 0.2:
        return "unreliable-protocol"
    if not card["scored"]:
        return "no-evidence"
    if card["scored"] < MIN_SCORED_FOR_RATING:
        return "has-headroom (small sample)" if card["candidates"] else "too-few-tasks"
    rate = card["passed"] / card["scored"]
    if rate >= 0.95 and not card["candidates"]:
        return "saturated"
    if card["candidates"]:
        return "has-headroom"
    return "solved-by-panel"
