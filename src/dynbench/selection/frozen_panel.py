"""Frozen model panels: which models, under which exact protocol, decide SOTA-Fail.

A panel is frozen from journals once its models have run: for each model config id it
records the config fingerprint and output budget seen in the rows, plus the attempts each
model must have per task. Screening against a frozen panel keeps only rows recorded under
that protocol; rows from the same config id with another fingerprint or budget (a changed
endpoint, a new token limit) are dropped and counted, so results under different protocols
are never compared. The manifest carries a content hash that collections record.
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

from ..core.io import digest

SCHEMA = "dynbench-frozen-panel/v1"
MODEL_PROTOCOL_FIELDS = ("model_config_fingerprint", "max_output_tokens")
BENCHMARK_PROTOCOL_FIELDS = (
    "protocol_fingerprint_sha256",
    "composition_sha256",
    "judge_model_config_fingerprint",
)
# Model-independent benchmark protocol fields for non-panel challenger graduation:
# ``protocol_fingerprint_sha256`` embeds ``model_id``, so a challenger model cannot match a panel member's value.
GRADUATION_BENCHMARK_PROTOCOL_FIELDS = (
    "composition_sha256",
    "judge_model_config_fingerprint",
)
PROTOCOL_FIELDS = MODEL_PROTOCOL_FIELDS + BENCHMARK_PROTOCOL_FIELDS


PRE_JUDGE_ERROR_STATUSES = frozenset({
    "environment_error", "model_error", "harness_error", "rate_limited",
    "transport_error", "api_error", "timeout", "auth_error", "configuration_error",
})


def _panel_environment(row: dict) -> tuple:
    """Official and aligned runs share a scope. Unverified runs require an exact fingerprint."""
    if row.get("env_profile") == "lite-unverified":
        return "lite-unverified", row.get("env_fingerprint")
    return None, None


def check_environment_profiles(rows):
    """An unverified agent run needs its own panel, even across different model IDs."""
    environments = {}
    for row in rows:
        bid = row.get("benchmark_id") or "_default"
        identity = _panel_environment(row)
        previous = environments.setdefault(bid, identity)
        if previous != identity:
            raise ValueError(f"{bid}: keep lite-unverified results in a separate panel")
    return environments


def freeze_panel(rows: list[dict], models: list[str], *, min_attempts: int, note: str = "") -> dict:
    if min_attempts < 1 or not models:
        raise ValueError("a panel needs at least one model and min_attempts >= 1")
    environments = check_environment_profiles(r for r in rows if r.get("model_config_id") in models)
    seen_model = defaultdict(set)
    seen_bench: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for row in rows:
        model = row.get("model_config_id")
        if model not in models or row.get("cache_hit"):
            continue
        # Pre-execution environment errors may omit max_output_tokens & benchmark protocol hashes; skip before freezing.
        if row.get("passed") is None and row.get("status") == "environment_error":
            continue
        seen_model[model].add(tuple(row.get(f) for f in MODEL_PROTOCOL_FIELDS))
        if row.get("passed") is None and row.get("status") in PRE_JUDGE_ERROR_STATUSES:
            continue
        bid = row.get("benchmark_id") or "_default"
        seen_bench[model][bid].add(tuple(row.get(f) for f in BENCHMARK_PROTOCOL_FIELDS))
    members = []
    for model in sorted(set(models)):
        model_protocols = seen_model.get(model)
        if not model_protocols:
            raise ValueError(f"no rows for panel model {model}")
        if len(model_protocols) > 1:
            raise ValueError(f"{model} ran under {len(model_protocols)} protocols in these journals; "
                             "freeze from journals of one protocol")
        (mvals,) = model_protocols
        if mvals[0] is None:
            raise ValueError(f"rows for {model} carry no model_config_fingerprint")
        bench_protocols = {}
        for bid, bset in sorted(seen_bench[model].items()):
            # If judge_model_config_fingerprint was None only on no_final_answer rows while another row had the
            # same (protocol, composition) with a judge fingerprint, collapse to the non-None judge fingerprint.
            if len(bset) > 1:
                non_null_judge = {b for b in bset if b[2] is not None}
                if len(non_null_judge) == 1:
                    (ref,) = non_null_judge
                    if all(b[:2] == ref[:2] and b[2] in (None, ref[2]) for b in bset):
                        bset = non_null_judge
            if len(bset) > 1:
                raise ValueError(f"{model} ran under {len(bset)} protocols on {bid} in these journals; "
                                 "freeze from journals of one protocol")
            (bvals,) = bset
            bench_protocols[bid] = dict(zip(BENCHMARK_PROTOCOL_FIELDS, bvals))
            status, identity = environments.get(bid, (None, None))
            if status == "lite-unverified":
                bench_protocols[bid].update(env_profile=status, env_fingerprint=identity)
        member = {"model_config_id": model, **dict(zip(MODEL_PROTOCOL_FIELDS, mvals))}
        if list(bench_protocols) == ["_default"]:
            member.update(bench_protocols["_default"])
        elif bench_protocols:
            member["benchmarks"] = bench_protocols
        members.append(member)
    body = {"schema": SCHEMA, "members": members, "min_attempts": min_attempts, "note": note}
    return {**body, "panel_hash": digest(body)}


def load_panel(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    body = {k: v for k, v in data.items() if k != "panel_hash"}
    if data.get("schema") != SCHEMA or digest(body) != data.get("panel_hash"):
        raise ValueError(f"{path} is not an unmodified frozen panel")
    return data


def _bench_protocol_matches(row: dict, got: tuple, want: tuple) -> bool:
    if got == want:
        return True
    # Rows that never reached the judge (extraction failed, empty answer, or unscored pre-judge error) have
    # judge_model_config_fingerprint == None; retain them so unscored_rate and audit flags are never masked.
    no_judge_call = (
        row.get("extraction_status") == "no_final_answer"
        or row.get("judge_status") == "empty_answer"
        or row.get("passed") is None
    )
    return got[:2] == want[:2] and got[2] is None and no_judge_call


def rows_for_panel(rows: list[dict], panel: dict) -> tuple[list[dict], dict]:
    """Rows of panel models recorded under the frozen protocol, and counts of what was dropped."""
    by_model = {m["model_config_id"]: m for m in panel["members"]}
    kept, dropped = [], defaultdict(int)
    for row in rows:
        model = row.get("model_config_id")
        member = by_model.get(model)
        if member is None:
            dropped["not_in_panel"] += 1
            continue
        bid = row.get("benchmark_id")
        bench_map = member.get("benchmarks")
        # Pre-execution errors may lack the budget and benchmark hashes, but still need
        # the same model, frozen benchmark and environment as a scored row.
        env_error = row.get("status") == "environment_error" and row.get("passed") is None
        if env_error:
            matches_model = (
                row.get("model_config_fingerprint") == member.get("model_config_fingerprint")
                and row.get("max_output_tokens") in (None, member.get("max_output_tokens"))
            )
        else:
            matches_model = all(row.get(f) == member.get(f) for f in MODEL_PROTOCOL_FIELDS)
        if not matches_model:
            dropped["protocol_mismatch"] += 1
            continue
        if isinstance(bench_map, dict) and (bid is None or bid not in bench_map):
            dropped["benchmark_not_in_panel"] += 1
            continue
        expected = bench_map[bid] if isinstance(bench_map, dict) else member
        if _panel_environment(row) != _panel_environment(expected):
            dropped["protocol_mismatch"] += 1
            continue
        if not env_error and (isinstance(bench_map, dict) or any(f in member for f in BENCHMARK_PROTOCOL_FIELDS)):
            got = tuple(row.get(f) for f in BENCHMARK_PROTOCOL_FIELDS)
            want = tuple(expected.get(f) for f in BENCHMARK_PROTOCOL_FIELDS)
            if not _bench_protocol_matches(row, got, want):
                dropped["protocol_mismatch"] += 1
                continue
        kept.append(row)
    return kept, dict(dropped)


def _graduation_protocol(row: dict) -> tuple:
    # Replace the model-specific fingerprint while retaining the composition and judge checks.
    return (_panel_environment(row), *(row.get(f) for f in GRADUATION_BENCHMARK_PROTOCOL_FIELDS))


def graduation_rows_for_panel(raw_rows: list[dict], panel_rows: list[dict], panel: dict) -> list[dict]:
    """Build the graduation row pool for ``sota sync-state --frozen-panel``.

    Includes:
    1. All protocol-verified frozen-panel rows already accepted by ``rows_for_panel()``.
    2. Non-panel challenger rows whose model-independent benchmark protocol
       (environment, ``composition_sha256``, ``judge_model_config_fingerprint``) matches the
       frozen panel's protocol for that benchmark. Rows missing ``benchmark_id``/``task_id`` or
       targeting an unfrozen benchmark (when the panel locks per-benchmark protocols) are
       dropped fail-closed.
    """
    panel_models = {m["model_config_id"] for m in panel.get("members") or []}
    by_bench: dict[str, set[tuple]] = {}
    default_wants: set[tuple] = set()
    for member in panel.get("members") or []:
        bench_map = member.get("benchmarks")
        if isinstance(bench_map, dict):
            for bid, expected in bench_map.items():
                if isinstance(expected, dict):
                    by_bench.setdefault(bid, set()).add(_graduation_protocol(expected))
        elif any(f in member for f in GRADUATION_BENCHMARK_PROTOCOL_FIELDS):
            default_wants.add(_graduation_protocol(member))

    grad_rows = list(panel_rows)
    for row in raw_rows:
        if row.get("model_config_id") in panel_models:
            continue
        bid = row.get("benchmark_id")
        if not bid or not row.get("task_id"):
            continue
        wants = by_bench.get(bid) if by_bench else None
        if wants is None and default_wants:
            wants = default_wants
        if wants is None:
            if by_bench or row.get("env_profile") == "lite-unverified":
                continue
        else:
            got = _graduation_protocol(row)
            if not any(_bench_protocol_matches(row, got, want) for want in wants):
                continue
        grad_rows.append(row)
    return grad_rows
