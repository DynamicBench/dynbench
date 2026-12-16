#!/usr/bin/env python3
"""Run a multi-stage fail-fast SOTA-Fail cascade with Dual-Gate admission and Dynamic Quota Circuit Breaker.

Target 6-stage Dual-Gate architecture:
  Stage 1: muse-spark:3       (cheap pre-filter)
  Stage 2: gpt-6.1-terra:3    (fail-align checkpoint)
  Stage 3: gemini-4-hydrogen:1
  Stage 4: kimi-k3.1-pro:1    (auto-skipped when exhausted via --skip-exhausted)
  Gate 1 : gemini-4-neon:1    (mandatory dual gate 1)
  Gate 2 : gpt-6.3-astra:1    (mandatory dual gate 2)

Each stage runs up to its configured attempts (``model_id[:attempts]``, defaulting to ``--attempts``)
with ``--stop-on-pass`` so any task solved on attempt 1 stops immediately. Only tasks failing ALL
attempts in stage k (0/k) or unscored advance to stage k+1 via ``dynbench sota cascade`` -> ``--task-filter``.

When ``--gates`` is active (auto-enabled for ``gemini-4-neon,gpt-6.3-astra`` — or legacy ``gemini-4-neon,gpt-6.2-astra`` — when both appear in
``--stages``), final SOTA-Fail admission requires every candidate to have scored ``passed=False``
(never ``passed=True``, never ``unscored``, never truncated, never skipped) across ALL declared gates.

Dynamic Quota Circuit Breaker:
- Records a per-provider, per-account baseline from Magpie ``GET <base_url>/magpie/quotas`` at start.
- Re-fetches quotas before and after every stage.
- ``--forbid-accounts`` (e.g. ``codex:user@example.com``): HALTS immediately with exit code 42
  and structured alert JSON if any forbidden account's usage increases or remaining decreases (>0%)
  or its ``lastServedAt`` advances.
- ``--max-quota-drop-pct`` (default 15.0% for 5h windows) and ``--max-quota-drop-7d-pct`` (default
  5.0% for 7d windows): HALTS cleanly with exit code 43 before launching the next stage if any
  non-free provider drops faster than threshold within a single stage, recording a structured
  ``quota_circuit_breaker`` alert in ``cascade-summary.json``.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

DEFAULT_DUAL_GATES = ("gemini-4-neon", "gpt-6.3-astra")
LEGACY_DUAL_GATES = ("gemini-4-neon", "gpt-6.2-astra")
DEFAULT_FREE_PROVIDERS = ("muse-web",)
FORBIDDEN_ACCOUNT_EXIT_CODE = 42
QUOTA_DROP_EXIT_CODE = 43


def _run(
    cmd: list[str],
    *,
    allow_exit_codes: tuple[int, ...] = (0,),
    env: dict[str, str] | None = None,
) -> int:
    print("+", " ".join(cmd), file=sys.stderr, flush=True)
    proc = subprocess.run(cmd, check=False, env=env)
    if proc.returncode not in allow_exit_codes:
        raise subprocess.CalledProcessError(proc.returncode, cmd)
    return proc.returncode


def _build_bench_run_cmd(
    *,
    config: Path,
    model_id: str,
    stage_attempts: int,
    jobs: int,
    max_output_tokens: int,
    journal: Path,
    select: list[str],
    limit: int | None = None,
    judge: str | None = None,
    task_filter: Path | None = None,
    grade_jobs: int | None = None,
    prefetch_images: bool = False,
) -> list[str]:
    """Construct the ``dynbench bench run`` invocation for one cascade stage."""
    cmd = [
        sys.executable, "-m", "dynbench", "bench", "run",
        "--config", str(config),
        "--models", model_id,
        "--attempts", str(stage_attempts),
        "--stop-on-pass",
        "--resume",
        "--keep-answers",
        "--jobs", str(jobs),
        "--max-output-tokens", str(max_output_tokens),
        "--journal", str(journal),
    ]
    if grade_jobs is not None:
        cmd += ["--grade-jobs", str(grade_jobs)]
    if prefetch_images:
        cmd += ["--prefetch-images"]
    for sel in select:
        cmd += ["--select", sel]
    if limit is not None:
        cmd += ["--limit", str(limit)]
    if judge:
        cmd += ["--judge", judge]
    if task_filter is not None:
        cmd += ["--task-filter", str(task_filter)]
    return cmd


def _parse_stages(spec: str, default_attempts: int) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for raw in spec.split(","):
        item = raw.strip()
        if not item:
            continue
        if ":" in item:
            mid, att_s = item.rsplit(":", 1)
            att = max(1, int(att_s.strip()))
            out.append((mid.strip(), att))
        else:
            out.append((item, max(1, int(default_attempts))))
    return out


def _parse_csv(spec: str | None) -> list[str]:
    if not spec:
        return []
    return [item.strip() for item in spec.split(",") if item.strip()]


def _parse_forbid_accounts(specs: list[str] | str | None) -> list[tuple[str, str]]:
    """Parse ``provider:account`` (or bare ``account``) specs into normalized ``(provider, account)`` tuples."""
    if not specs:
        return []
    raw_items = [specs] if isinstance(specs, str) else list(specs)
    out: list[tuple[str, str]] = []
    for raw in raw_items:
        for part in str(raw).split(","):
            item = part.strip()
            if not item:
                continue
            if ":" in item:
                prov, acct = item.split(":", 1)
                out.append((prov.strip().lower(), acct.strip().lower()))
            else:
                out.append(("", item.lower()))
    return out


def _is_forbidden_row(row: dict[str, Any], forbidden: list[tuple[str, str]]) -> bool:
    if not forbidden:
        return False
    prov = str(row.get("provider") or "").strip().lower()
    identifiers = {
        str(row.get(field) or "").strip().lower()
        for field in ("user", "alias", "account", "email")
        if row.get(field)
    }
    for f_prov, f_acct in forbidden:
        if f_prov and f_prov != prov:
            continue
        if f_acct in identifiers:
            return True
    return False


def _load_models_meta(config_path: Path) -> dict[str, dict[str, Any]]:
    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    return {str(m["config_id"]): dict(m) for m in data.get("models", []) if isinstance(m, dict) and m.get("config_id")}


def _fetch_magpie_quotas(base_url: str, key_env: str) -> list[dict[str, Any]] | None:
    key = os.environ.get(key_env, "") if key_env else ""
    if not base_url or not key:
        return None
    url = base_url.rstrip("/") + "/magpie/quotas"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {key}", "User-Agent": "dynbench/0.4"},
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        rows = payload.get("data")
        return rows if isinstance(rows, list) else None
    except Exception as exc:
        print(f"[quota] unable to read {url}: {type(exc).__name__}", file=sys.stderr, flush=True)
        return None


def _parse_balance(raw: Any) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    negative = text.startswith("-") or text.startswith("−") or (text.startswith("(") and text.endswith(")"))
    digits = "".join(ch for ch in text if ch.isdigit() or ch == ".")
    if not digits:
        return None
    try:
        val = float(digits)
        return -val if negative else val
    except ValueError:
        return None


def _window_bucket(name: str) -> str:
    low = name.lower()
    if "5 hour" in low or "5h" in low:
        return "5h"
    if "7 day" in low or "7d" in low or "week" in low:
        return "7d"
    return "other"


def _is_ignored_window(win: dict[str, Any]) -> bool:
    if win.get("text"):
        return True
    if str(win.get("lane") or "").lower() == "images":
        return True
    if "image" in str(win.get("name") or "").lower():
        return True
    return False


def _snapshot_quotas(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Normalize Magpie quota rows into a per-provider, per-account snapshot map."""
    snap: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = defaultdict(int)
    for row in rows:
        if not isinstance(row, dict):
            continue
        provider = str(row.get("provider") or "unknown").strip()
        raw_acct = str(row.get("user") or row.get("account") or row.get("email") or row.get("alias") or "").strip()
        if not raw_acct:
            counts[provider] += 1
            raw_acct = f"default#{counts[provider]}" if counts[provider] > 1 else "default"
        key = f"{provider}:{raw_acct}"
        windows: dict[str, dict[str, Any]] = {}
        for idx, win in enumerate(row.get("windows") or []):
            if not isinstance(win, dict) or _is_ignored_window(win):
                continue
            wname = str(win.get("name") or f"window_{idx}").strip()
            if wname in windows:
                wname = f"{wname}#{idx}"
            used = float(win["used"]) if win.get("used") is not None else None
            rem = float(win["remaining"]) if win.get("remaining") is not None else None
            if used is None and rem is None:
                continue
            windows[wname] = {
                "used": used,
                "remaining": rem,
                "bucket": _window_bucket(wname),
            }
        identifiers = sorted({
            str(row.get(field) or "").strip().lower()
            for field in ("user", "alias", "account", "email")
            if row.get(field) and str(row.get(field)).strip()
        })
        snap[key] = {
            "provider": provider,
            "account": raw_acct,
            "user": str(row.get("user") or "").strip() or None,
            "email": str(row.get("email") or "").strip() or None,
            "alias": str(row.get("alias") or "").strip() or None,
            "identifiers": identifiers,
            "error": str(row.get("error") or "").strip() or None,
            "last_served_at": str(row.get("lastServedAt") or "").strip() or None,
            "has_last_served_key": "lastServedAt" in row,
            "balance": _parse_balance(row.get("balance")),
            "windows": windows,
        }
    return snap


def _matches_forbidden_entry(entry: dict[str, Any], forbidden: list[tuple[str, str]]) -> bool:
    prov = str(entry.get("provider") or "").strip().lower()
    identifiers = {
        str(entry.get(field) or "").strip().lower()
        for field in ("account", "alias", "user", "email")
        if entry.get(field)
    }
    for val in entry.get("identifiers") or ():
        if val:
            identifiers.add(str(val).strip().lower())
    for f_prov, f_acct in forbidden:
        if f_prov and f_prov != prov:
            continue
        if f_acct in identifiers:
            return True
    return False


def _check_forbidden_accounts(
    baseline: dict[str, dict[str, Any]],
    current: dict[str, dict[str, Any]],
    forbidden: list[tuple[str, str]],
    *,
    active_providers: set[str] | None = None,
    served_only: bool = False,
) -> list[dict[str, Any]]:
    """Detect forbidden account activity.

    Always trips on ``lastServedAt`` changes (including ``None -> timestamp``).
    Trips on external ``used``/``remaining``/``balance`` deltas when ``active_providers``
    is ``None`` or includes the forbidden account's provider (preventing false trips from
    personal non-Magpie usage on providers not targeted by the active cascade stages).
    When ``served_only=True`` and ``last_served_at`` is tracked by the gateway, ignores
    external quota ticks while ``last_served_at`` remains unchanged.
    """
    if not forbidden or not baseline or not current:
        return []
    eps = 1e-9
    active = {p.lower() for p in active_providers} if active_providers is not None else None
    violations: list[dict[str, Any]] = []
    snapshot_tracks_served = any(
        e.get("has_last_served_key") or e.get("last_served_at") is not None
        for snap in (baseline, current)
        for e in snap.values()
    )
    for key, cur in sorted(current.items()):
        if not _matches_forbidden_entry(cur, forbidden):
            continue
        base = baseline.get(key)
        if not base:
            continue
        reasons: list[dict[str, Any]] = []
        prov = str(cur.get("provider") or "").strip().lower()
        has_served_field = (
            snapshot_tracks_served
            or base.get("last_served_at") is not None
            or cur.get("last_served_at") is not None
        )
        check_usage = (active is None or prov in active) and not (served_only and has_served_field)
        if check_usage:
            for wname, cwin in sorted((cur.get("windows") or {}).items()):
                bwin = (base.get("windows") or {}).get(wname)
                if not bwin:
                    continue
                b_used, c_used = bwin.get("used"), cwin.get("used")
                b_rem, c_rem = bwin.get("remaining"), cwin.get("remaining")
                if b_used is not None and c_used is not None and (c_used - b_used) > eps:
                    reasons.append({
                        "metric": "used_increased",
                        "window": wname,
                        "baseline": b_used,
                        "current": c_used,
                        "delta": round(c_used - b_used, 6),
                    })
                if b_rem is not None and c_rem is not None and (b_rem - c_rem) > eps:
                    reasons.append({
                        "metric": "remaining_decreased",
                        "window": wname,
                        "baseline": b_rem,
                        "current": c_rem,
                        "delta": round(b_rem - c_rem, 6),
                    })
            b_bal, c_bal = base.get("balance"), cur.get("balance")
            if b_bal is not None and c_bal is not None and (b_bal - c_bal) > eps:
                reasons.append({
                    "metric": "balance_decreased",
                    "baseline": b_bal,
                    "current": c_bal,
                    "delta": round(b_bal - c_bal, 6),
                })
        b_served, c_served = base.get("last_served_at"), cur.get("last_served_at")
        if c_served and c_served != b_served:
            reasons.append({
                "metric": "last_served_at_changed",
                "baseline": b_served,
                "current": c_served,
            })
        if reasons:
            violations.append({
                "key": key,
                "provider": cur["provider"],
                "account": cur["account"],
                "alias": cur.get("alias"),
                "reasons": reasons,
            })
    return violations


def _check_rapid_quota_drop(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
    *,
    max_drop_5h_pct: float = 15.0,
    max_drop_7d_pct: float = 5.0,
    free_providers: set[str] | None = None,
    max_balance_drop: float | None = None,
    active_providers: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Detect any non-free provider account dropping faster than threshold within a single stage."""
    if not before or not after:
        return []
    free = {p.lower() for p in (free_providers if free_providers is not None else DEFAULT_FREE_PROVIDERS)}
    active = {p.lower() for p in active_providers} if active_providers is not None else None
    eff_7d = min(max_drop_7d_pct, max_drop_5h_pct)
    alerts: list[dict[str, Any]] = []
    for key, cur in sorted(after.items()):
        prov = str(cur.get("provider") or "").lower()
        if prov in free:
            continue
        if active is not None and prov not in active:
            continue
        prev = before.get(key)
        if not prev:
            continue
        for wname, cwin in sorted((cur.get("windows") or {}).items()):
            pwin = (prev.get("windows") or {}).get(wname)
            if not pwin:
                continue
            bucket = cwin.get("bucket") or _window_bucket(wname)
            threshold = eff_7d if bucket == "7d" else max_drop_5h_pct
            drop_pct: float | None = None
            p_rem, c_rem = pwin.get("remaining"), cwin.get("remaining")
            p_used, c_used = pwin.get("used"), cwin.get("used")
            if p_rem is not None and c_rem is not None:
                drop_pct = p_rem - c_rem
            elif p_used is not None and c_used is not None:
                drop_pct = c_used - p_used
            if drop_pct is not None and drop_pct > threshold:
                alerts.append({
                    "key": key,
                    "provider": cur["provider"],
                    "account": cur["account"],
                    "window": wname,
                    "bucket": bucket,
                    "before_remaining": p_rem,
                    "after_remaining": c_rem,
                    "drop_pct": round(drop_pct, 4),
                    "threshold_pct": threshold,
                })
        if max_balance_drop is not None:
            p_bal, c_bal = prev.get("balance"), cur.get("balance")
            if p_bal is not None and c_bal is not None and (p_bal - c_bal) > max_balance_drop:
                alerts.append({
                    "key": key,
                    "provider": cur["provider"],
                    "account": cur["account"],
                    "window": "balance",
                    "bucket": "balance",
                    "before_balance": p_bal,
                    "after_balance": c_bal,
                    "drop_amount": round(p_bal - c_bal, 4),
                    "threshold_amount": max_balance_drop,
                })
    return alerts


def _account_remaining(row: dict[str, Any], provider: str, model_name: str) -> float | None:
    """Return conservative remaining percentage (0-100) for one account row, or None if unavailable/errored."""
    if row.get("error"):
        return 0.0
    provider = str(provider or "").strip().lower()
    wins = [w for w in (row.get("windows") or []) if isinstance(w, dict) and not w.get("text")]
    if provider == "deepseek":
        bal = _parse_balance(row.get("balance"))
        if bal is None:
            return None
        return 100.0 if bal > 0.2 else 0.0
    if not wins:
        return None
    if provider == "agy-cli":
        family = "gemini" if "gemini" in model_name.lower() else "claude"
        relevant = [w for w in wins if family in str(w.get("name", "")).lower()]
        wins = relevant or wins
    elif provider == "codex":
        relevant = [w for w in wins if "image" not in str(w.get("name", "")).lower()]
        wins = relevant or wins
    elif provider == "muse-web":
        # muse-web accounts have both free tier + extra token pool; account is usable if ANY window has remaining > 0.
        vals = [float(w["remaining"]) for w in wins if w.get("remaining") is not None]
        return max(vals) if vals else None
    vals = [float(w["remaining"]) for w in wins if w.get("remaining") is not None]
    return min(vals) if vals else None


def _provider_has_quota(
    quotas: list[dict[str, Any]],
    provider: str,
    model_name: str,
    min_remaining: float = 1.0,
    forbidden: list[tuple[str, str]] | None = None,
) -> tuple[bool, str]:
    prov_low = str(provider or "").strip().lower()
    matches = [
        r for r in quotas
        if str(r.get("provider") or "").strip().lower() == prov_low and not _is_forbidden_row(r, forbidden or [])
    ]
    if not matches:
        all_matches = [r for r in quotas if str(r.get("provider") or "").strip().lower() == prov_low]
        if all_matches and forbidden:
            return False, f"{provider}: 0/{len(all_matches)} allowed acct(s) (all forbidden)"
        return True, f"{provider}: no quota rows (assuming available)"
    rems: list[float] = []
    for row in matches:
        rem = _account_remaining(row, prov_low, model_name)
        if rem is not None:
            rems.append(rem)
    if not rems:
        return True, f"{provider}: {len(matches)} acct(s) (no numeric windows)"
    best = max(rems)
    active = sum(1 for v in rems if v > min_remaining)
    summary = f"{provider}: {active}/{len(matches)} acct(s) >{min_remaining:.0f}% (best remaining {best:.1f}%)"
    return best > min_remaining, summary


def _classify_gate_journal(journal_path: Path, model_id: str) -> dict[tuple[str, str], str]:
    """Classify each (benchmark_id, task_id) in a gate journal.

    Outcomes:
      - ``passed``: any attempt had ``passed is True``
      - ``unscored``: no pass, and any attempt had ``passed is None`` (or no scored fail)
      - ``truncated_fail``: no pass/unscored, and any attempt failed with ``output_truncated=True``
      - ``scored_fail``: all attempts scored ``passed is False`` cleanly (not truncated)
    """
    by_task_attempt: dict[tuple[str, str], dict[int, dict[str, Any]]] = defaultdict(dict)
    if not journal_path.is_file():
        return {}
    for raw in journal_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("resumed"):
            continue
        row_model = row.get("model_config_id") or row.get("model")
        if row_model and str(row_model) != model_id:
            continue
        bid = str(row.get("benchmark_id") or row.get("benchmark") or "")
        tid = str(row.get("task_id") or row.get("task") or "")
        if bid and tid:
            attempt = int(row.get("attempt", 0) or 0)
            previous = by_task_attempt[(bid, tid)].get(attempt)
            if previous is None or row.get("passed") is not None or previous.get("passed") is None:
                by_task_attempt[(bid, tid)][attempt] = row

    outcomes: dict[tuple[str, str], str] = {}
    for key, attempt_map in sorted(by_task_attempt.items()):
        rows = list(attempt_map.values())
        if any(r.get("passed") is True for r in rows):
            outcomes[key] = "passed"
        elif any(r.get("passed") is None for r in rows) or not any(r.get("passed") is False for r in rows):
            outcomes[key] = "unscored"
        elif any(r.get("passed") is False and bool(r.get("output_truncated") or r.get("truncated")) for r in rows):
            outcomes[key] = "truncated_fail"
        else:
            outcomes[key] = "scored_fail"
    return outcomes


def _tasks_from_filter(filter_path: Path | None) -> set[tuple[str, str]]:
    if not filter_path or not filter_path.is_file():
        return set()
    try:
        data = json.loads(filter_path.read_text(encoding="utf-8"))
    except ValueError:
        return set()
    only = data.get("only_tasks") if isinstance(data, dict) else None
    if not isinstance(only, dict):
        return set()
    out: set[tuple[str, str]] = set()
    for bid, tids in only.items():
        if isinstance(tids, list):
            for tid in tids:
                out.add((str(bid), str(tid)))
    return out


def _evaluate_dual_gates(
    declared_gates: list[str],
    stage_records: list[dict[str, Any]],
    *,
    fallback_filter_path: Path | None = None,
) -> dict[str, Any]:
    """Require every final candidate to have scored ``passed=False`` across ALL declared gates."""
    by_model: dict[str, dict[str, Any]] = {}
    for rec in stage_records:
        m = str(rec.get("model") or "")
        if m:
            by_model[m] = rec

    completed_gates: list[str] = []
    skipped_gates: list[str] = []
    missing_gates: list[str] = []
    per_gate: dict[str, dict[str, Any]] = {}
    gate_outcomes_by_model: dict[str, dict[tuple[str, str], str]] = {}
    universe: set[tuple[str, str]] = set()

    for gate in declared_gates:
        rec = by_model.get(gate)
        if rec is None:
            missing_gates.append(gate)
            per_gate[gate] = {
                "status": "missing",
                "total_tasks": 0,
                "scored_fail": 0,
                "passed": 0,
                "unscored": 0,
                "truncated_fail": 0,
            }
            gate_outcomes_by_model[gate] = {}
            continue
        if rec.get("skipped"):
            skipped_gates.append(gate)
            per_gate[gate] = {
                "status": "skipped",
                "skip_reason": rec.get("skip_reason"),
                "total_tasks": 0,
                "scored_fail": 0,
                "passed": 0,
                "unscored": 0,
                "truncated_fail": 0,
            }
            gate_outcomes_by_model[gate] = {}
            continue
        jpath = Path(str(rec.get("journal") or ""))
        outcomes = _classify_gate_journal(jpath, gate)
        gate_outcomes_by_model[gate] = outcomes
        universe.update(outcomes.keys())
        completed_gates.append(gate)
        per_gate[gate] = {
            "status": "completed",
            "journal": str(jpath),
            "total_tasks": len(outcomes),
            "scored_fail": sum(1 for v in outcomes.values() if v == "scored_fail"),
            "passed": sum(1 for v in outcomes.values() if v == "passed"),
            "unscored": sum(1 for v in outcomes.values() if v == "unscored"),
            "truncated_fail": sum(1 for v in outcomes.values() if v == "truncated_fail"),
        }

    # Include any tasks queued into the gates from the last pre-gate filter if a gate was skipped/missing
    if (skipped_gates or missing_gates) and fallback_filter_path is not None:
        universe.update(_tasks_from_filter(fallback_filter_path))

    admitted_candidates: list[dict[str, str]] = []
    admitted_only_tasks: dict[str, list[str]] = defaultdict(list)
    rejected_tasks: list[dict[str, Any]] = []
    rejected_passed = 0
    rejected_unscored = 0
    rejected_missing_or_skipped = 0

    for bid, tid in sorted(universe):
        per_task: dict[str, str] = {}
        for gate in declared_gates:
            if gate in skipped_gates:
                per_task[gate] = "skipped"
            elif gate in missing_gates:
                per_task[gate] = "missing"
            else:
                per_task[gate] = gate_outcomes_by_model[gate].get((bid, tid), "missing")

        vals = list(per_task.values())
        if all(v == "scored_fail" for v in vals):
            admitted_candidates.append({"benchmark_id": bid, "task_id": tid})
            admitted_only_tasks[bid].append(tid)
        else:
            if any(v == "passed" for v in vals):
                reason = "gate_passed"
                rejected_passed += 1
            elif any(v in ("unscored", "truncated_fail") for v in vals):
                reason = "gate_unscored_or_truncated"
                rejected_unscored += 1
            else:
                reason = "gate_missing_or_skipped"
                rejected_missing_or_skipped += 1
            rejected_tasks.append({
                "benchmark_id": bid,
                "task_id": tid,
                "reason": reason,
                "gate_outcomes": per_task,
            })

    return {
        "declared_gates": list(declared_gates),
        "completed_gates": completed_gates,
        "skipped_gates": skipped_gates,
        "missing_gates": missing_gates,
        "all_gates_completed": not skipped_gates and not missing_gates,
        "evaluated_tasks": len(universe),
        "admitted_count": len(admitted_candidates),
        "rejected_passed": rejected_passed,
        "rejected_unscored_or_truncated": rejected_unscored,
        "rejected_missing_or_skipped": rejected_missing_or_skipped,
        "per_gate": per_gate,
        "admitted_only_tasks": {bid: tids for bid, tids in sorted(admitted_only_tasks.items())},
        "admitted_candidates": admitted_candidates,
        "rejected_tasks": rejected_tasks,
    }


def _resolve_quota_endpoint(
    stages: list[tuple[str, int]],
    models_meta: dict[str, dict[str, Any]],
) -> tuple[str, str]:
    for model_id, _ in stages:
        meta = models_meta.get(model_id, {})
        url = str(meta.get("url") or "")
        key_env = str(meta.get("key_env") or "")
        if url and key_env:
            return url, key_env
    for meta in models_meta.values():
        url = str(meta.get("url") or "")
        key_env = str(meta.get("key_env") or "")
        if url and key_env:
            return url, key_env
    return "", ""


def _write_summary(out_dir: Path, payload: dict[str, Any]) -> None:
    out_summary = out_dir / "cascade-summary.json"
    out_summary.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Multi-stage fail-fast SOTA-Fail cascade runner")
    ap.add_argument("--config", type=Path, required=True, help="models.toml path")
    ap.add_argument(
        "--stages",
        required=True,
        help="comma-separated model[:attempts] specs in cascade order "
             "(e.g. muse-spark:3,gpt-6.1-terra:3,gemini-4-hydrogen:1,kimi-k3.1-pro:1,gemini-4-neon:1,gpt-6.3-astra:1)",
    )
    ap.add_argument(
        "--gates",
        default=None,
        help="comma-separated mandatory gate model config_ids that must ALL score passed=False for final admission "
             "(auto-defaults to gemini-4-neon,gpt-6.3-astra or legacy gpt-6.2-astra when both are present in --stages; pass '' to disable)",
    )
    ap.add_argument("--select", action="append", required=True, help="benchmark id or tag (repeatable)")
    ap.add_argument("--out-dir", type=Path, required=True, help="output directory for stage journals & filter plans")
    ap.add_argument("--attempts", type=int, default=3, help="default max fail-fast attempts per stage (default 3)")
    ap.add_argument("--jobs", type=int, default=4, help="parallel tasks per stage")
    ap.add_argument(
        "--grade-jobs",
        type=int,
        default=None,
        metavar="N",
        help="cap concurrent hardware grading/execution (Docker/GPU/KVM) independently of --jobs (passed to bench run)",
    )
    ap.add_argument(
        "--prefetch-images",
        action="store_true",
        help="enable background lookahead container image prefetching (passed to bench run --prefetch-images)",
    )
    ap.add_argument(
        "--kvm-warm-pool",
        action="store_true",
        help="enable KVM WarmVMPool fast-restore for desktop benchmarks (sets DYNBENCH_KVM_WARM_POOL=1 in child env)",
    )
    ap.add_argument("--limit", type=int, default=None, help="optional per-benchmark task limit for pilots")
    ap.add_argument("--judge", default=None, help="optional judge model config_id")
    ap.add_argument("--max-output-tokens", type=int, default=4096)
    ap.add_argument(
        "--initial-filter",
        type=Path,
        default=None,
        help="optional task-filter JSON applied to stage 1 (for resuming mid-cascade after a prior stage)",
    )
    ap.add_argument(
        "--fail-align-after",
        default=None,
        help="optional stage model config_id after which to emit a fail-alignment audit plan",
    )
    ap.add_argument(
        "--check-quota",
        action="store_true",
        help="query Magpie /v1/magpie/quotas at baseline and before/after each stage",
    )
    ap.add_argument(
        "--skip-exhausted",
        default="",
        help="comma-separated stage config_ids (or 'all' for non-gate stages) to automatically skip when quota is exhausted",
    )
    ap.add_argument(
        "--quota-min-remaining",
        type=float,
        default=1.0,
        help="minimum remaining percentage (0-100) required to run a quota-checked stage (default 1.0)",
    )
    ap.add_argument(
        "--forbid-accounts",
        action="append",
        default=[],
        help="comma-separated or repeatable forbidden accounts (e.g. codex:user@example.com); "
             "HALTS immediately with exit code 42 if usage increases or remaining decreases (>0%%)",
    )
    ap.add_argument(
        "--forbid-served-only",
        action="store_true",
        help="for --forbid-accounts carrying lastServedAt, only trip exit 42 when lastServedAt advances "
             "(avoids false trips from personal non-Magpie usage on active providers)",
    )
    ap.add_argument(
        "--max-quota-drop-pct",
        type=float,
        default=15.0,
        help="max allowed single-stage drop percentage on 5h/short windows for non-free providers (default 15.0)",
    )
    ap.add_argument(
        "--max-quota-drop-7d-pct",
        type=float,
        default=5.0,
        help="max allowed single-stage drop percentage on 7d/weekly windows for non-free providers (default 5.0)",
    )
    ap.add_argument(
        "--max-balance-drop",
        type=float,
        default=None,
        help="optional max allowed single-stage balance drop (e.g. 5.0 for DeepSeek CNY) before halting",
    )
    ap.add_argument(
        "--free-providers",
        default=",".join(DEFAULT_FREE_PROVIDERS),
        help="comma-separated provider names exempt from rapid-drop circuit breaker (default: muse-web)",
    )
    args = ap.parse_args(argv)
    if args.grade_jobs is not None and args.grade_jobs < 1:
        raise SystemExit("--grade-jobs must be >= 1")
    bench_env = ({**os.environ, "DYNBENCH_KVM_WARM_POOL": "1"} if args.kvm_warm_pool else None)

    stages = _parse_stages(args.stages, args.attempts)
    if not stages:
        raise SystemExit("--stages must list at least one model config_id")

    stage_ids = [mid for mid, _ in stages]
    if args.gates is None:
        if all(g in stage_ids for g in DEFAULT_DUAL_GATES):
            declared_gates = list(DEFAULT_DUAL_GATES)
        elif all(g in stage_ids for g in LEGACY_DUAL_GATES):
            declared_gates = list(LEGACY_DUAL_GATES)
        else:
            declared_gates = []
    else:
        declared_gates = _parse_csv(args.gates)
    gate_set = set(declared_gates)

    skip_set = set(_parse_csv(args.skip_exhausted))
    forbidden_accounts = _parse_forbid_accounts(args.forbid_accounts)
    free_providers = {p.lower() for p in _parse_csv(args.free_providers)}
    models_meta = _load_models_meta(args.config)
    active_providers: set[str] = set()
    for mid in stage_ids + ([args.judge] if args.judge else []):
        mname = str((models_meta.get(mid) or {}).get("model_name") or mid)
        if "/" in mname:
            active_providers.add(mname.split("/", 1)[0].strip().lower())
    quota_monitoring = bool(args.check_quota or forbidden_accounts)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    task_filter: Path | None = args.initial_filter
    last_pre_gate_filter: Path | None = args.initial_filter
    summary: list[dict[str, Any]] = []
    quota_audit: dict[str, Any] = {
        "enabled": quota_monitoring,
        "active_providers": sorted(active_providers),
        "forbidden_accounts": [f"{p}:{a}" if p else a for p, a in forbidden_accounts],
        "max_quota_drop_5h_pct": args.max_quota_drop_pct,
        "max_quota_drop_7d_pct": min(args.max_quota_drop_7d_pct, args.max_quota_drop_pct),
        "free_providers": sorted(free_providers),
        "baseline": None,
        "stage_snapshots": [],
    }
    circuit_breaker: dict[str, Any] = {"tripped": False}

    base_url, base_key_env = _resolve_quota_endpoint(stages, models_meta)
    baseline_snap: dict[str, dict[str, Any]] | None = None
    if quota_monitoring and base_url and base_key_env:
        baseline_rows = _fetch_magpie_quotas(base_url, base_key_env)
        if baseline_rows is not None:
            baseline_snap = _snapshot_quotas(baseline_rows)
            quota_audit["baseline"] = baseline_snap
            print(
                f"[quota] recorded baseline across {len(baseline_snap)} account(s)",
                file=sys.stderr,
                flush=True,
            )

    def _build_payload(*, early_stopped_empty: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "stages": summary,
            "acceleration": {
                "grade_jobs": args.grade_jobs,
                "prefetch_images": bool(args.prefetch_images),
                "kvm_warm_pool": bool(args.kvm_warm_pool),
            },
            "quota_circuit_breaker": circuit_breaker,
        }
        if quota_monitoring:
            payload["quota_audit"] = quota_audit
        if declared_gates:
            if early_stopped_empty and not any(r.get("model") in gate_set for r in summary):
                breakdown = {
                    "declared_gates": list(declared_gates),
                    "completed_gates": [],
                    "skipped_gates": [],
                    "missing_gates": [],
                    "all_gates_completed": True,
                    "early_stopped_empty": True,
                    "evaluated_tasks": 0,
                    "admitted_count": 0,
                    "rejected_passed": 0,
                    "rejected_unscored_or_truncated": 0,
                    "rejected_missing_or_skipped": 0,
                    "per_gate": {
                        g: {
                            "status": "not_needed_zero_residual",
                            "total_tasks": 0,
                            "scored_fail": 0,
                            "passed": 0,
                            "unscored": 0,
                            "truncated_fail": 0,
                        }
                        for g in declared_gates
                    },
                    "admitted_only_tasks": {},
                    "admitted_candidates": [],
                    "rejected_tasks": [],
                }
            else:
                breakdown = _evaluate_dual_gates(
                    declared_gates,
                    summary,
                    fallback_filter_path=last_pre_gate_filter,
                )
            payload["gates"] = list(declared_gates)
            payload["gate_breakdown"] = breakdown
            candidates_path = args.out_dir / "dual-gate-candidates.json"
            candidates_plan = {
                "schema": "dynbench-cascade-plan/v1",
                "gates": list(declared_gates),
                "summary": {
                    "evaluated_tasks": breakdown["evaluated_tasks"],
                    "admitted_count": breakdown["admitted_count"],
                    "kept_for_frontier": breakdown["admitted_count"],
                },
                "only_tasks": breakdown["admitted_only_tasks"],
                "admitted_candidates": breakdown["admitted_candidates"],
            }
            candidates_path.write_text(json.dumps(candidates_plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            payload["dual_gate_candidates_file"] = str(candidates_path)
        return payload

    def _halt_forbidden(stage_idx: int, model_id: str, phase: str, violations: list[dict[str, Any]]) -> int:
        nonlocal circuit_breaker
        circuit_breaker = {
            "tripped": True,
            "reason": "forbidden_account_used",
            "exit_code": FORBIDDEN_ACCOUNT_EXIT_CODE,
            "stage": stage_idx,
            "model": model_id,
            "phase": phase,
            "violations": violations,
        }
        print(
            f"[CIRCUIT BREAKER][FORBIDDEN ACCOUNT] stage {stage_idx} ({model_id}, {phase}): "
            f"{json.dumps(violations, ensure_ascii=False)}",
            file=sys.stderr,
            flush=True,
        )
        _write_summary(args.out_dir, _build_payload())
        return FORBIDDEN_ACCOUNT_EXIT_CODE

    def _halt_rapid_drop(stage_idx: int, model_id: str, alerts: list[dict[str, Any]]) -> int:
        nonlocal circuit_breaker
        circuit_breaker = {
            "tripped": True,
            "reason": "rapid_quota_drop",
            "exit_code": QUOTA_DROP_EXIT_CODE,
            "stage": stage_idx,
            "model": model_id,
            "phase": "post_stage",
            "alerts": alerts,
        }
        print(
            f"[CIRCUIT BREAKER][RAPID QUOTA DROP] after stage {stage_idx} ({model_id}): "
            f"{json.dumps(alerts, ensure_ascii=False)}",
            file=sys.stderr,
            flush=True,
        )
        _write_summary(args.out_dir, _build_payload())
        return QUOTA_DROP_EXIT_CODE

    early_stopped_empty = False

    for idx, (model_id, stage_attempts) in enumerate(stages, start=1):
        meta = models_meta.get(model_id, {})
        model_name = str(meta.get("model_name") or model_id)
        provider = model_name.split("/", 1)[0] if "/" in model_name else ""
        is_gate = model_id in gate_set
        # Never silently skip a declared mandatory gate via --skip-exhausted all.
        can_skip = (model_id in skip_set) or ("all" in skip_set and not is_gate)
        stage_url = str(meta.get("url") or base_url)
        stage_key_env = str(meta.get("key_env") or base_key_env)

        if not is_gate:
            last_pre_gate_filter = task_filter

        pre_snap: dict[str, dict[str, Any]] | None = None
        if quota_monitoring and stage_url and stage_key_env:
            quotas = _fetch_magpie_quotas(stage_url, stage_key_env)
            if quotas is not None:
                pre_snap = _snapshot_quotas(quotas)
                if baseline_snap is None:
                    baseline_snap = pre_snap
                    quota_audit["baseline"] = baseline_snap
                else:
                    violations = _check_forbidden_accounts(
                        baseline_snap,
                        pre_snap,
                        forbidden_accounts,
                        active_providers=active_providers or None,
                        served_only=bool(args.forbid_served_only),
                    )
                    if violations:
                        return _halt_forbidden(idx, model_id, "pre_stage", violations)
                if provider:
                    ok_q, q_msg = _provider_has_quota(
                        quotas,
                        provider,
                        model_name,
                        args.quota_min_remaining,
                        forbidden=forbidden_accounts,
                    )
                    print(f"[quota] stage {idx} ({model_id}, {stage_attempts}x) -> {q_msg}", file=sys.stderr, flush=True)
                    if not ok_q and can_skip:
                        print(
                            f"[cascade] skipping stage {idx} ({model_id}): {q_msg}; forwarding residual tasks to next stage.",
                            file=sys.stderr,
                            flush=True,
                        )
                        summary.append({
                            "stage": idx,
                            "model": model_id,
                            "attempts": stage_attempts,
                            "is_gate": is_gate,
                            "skipped": True,
                            "skip_reason": f"quota_exhausted: {q_msg}",
                        })
                        quota_audit["stage_snapshots"].append({
                            "stage": idx,
                            "model": model_id,
                            "skipped": True,
                            "pre": pre_snap,
                        })
                        continue

        journal = args.out_dir / f"stage{idx}-{model_id}.jsonl"
        next_filter = args.out_dir / f"stage{idx}-{model_id}.next-filter.json"
        if next_filter.is_file() and journal.is_file() and journal.stat().st_size > 0:
            plan = json.loads(next_filter.read_text(encoding="utf-8"))
            kept = int(plan["summary"]["kept_for_frontier"])
            print(f"[cascade] reusing completed stage {idx} ({model_id}): kept={kept}", file=sys.stderr, flush=True)
            summary.append({
                "stage": idx,
                "model": model_id,
                "attempts": stage_attempts,
                "is_gate": is_gate,
                "journal": str(journal),
                "next_filter": str(next_filter),
                "reused": True,
                **plan["summary"],
            })
            if kept == 0:
                print(f"[cascade] 0 residual tasks after reused stage {idx} ({model_id}); stopping early.", file=sys.stderr)
                early_stopped_empty = True
                break
            task_filter = next_filter
            if not is_gate:
                last_pre_gate_filter = next_filter
            continue

        cmd = _build_bench_run_cmd(
            config=args.config,
            model_id=model_id,
            stage_attempts=stage_attempts,
            jobs=args.jobs,
            max_output_tokens=args.max_output_tokens,
            journal=journal,
            select=args.select,
            limit=args.limit,
            judge=args.judge,
            task_filter=task_filter,
            grade_jobs=args.grade_jobs,
            prefetch_images=bool(args.prefetch_images),
        )

        # Exit code 1 from `bench run` means some rows were unscored (e.g. upstream timeout or quota hit);
        # `sota cascade` keeps unscored rows for the next stage rather than dropping them.
        if bench_env is not None:
            rc = _run(cmd, allow_exit_codes=(0, 1), env=bench_env)
        else:
            rc = _run(cmd, allow_exit_codes=(0, 1))

        # Re-fetch quotas immediately after stage execution to enforce forbidden-account & rapid-drop breakers.
        post_snap: dict[str, dict[str, Any]] | None = None
        if quota_monitoring and stage_url and stage_key_env:
            post_rows = _fetch_magpie_quotas(stage_url, stage_key_env)
            if post_rows is not None:
                post_snap = _snapshot_quotas(post_rows)
                quota_audit["stage_snapshots"].append({
                    "stage": idx,
                    "model": model_id,
                    "pre": pre_snap,
                    "post": post_snap,
                })
                if baseline_snap is not None:
                    violations = _check_forbidden_accounts(
                        baseline_snap,
                        post_snap,
                        forbidden_accounts,
                        active_providers=active_providers or None,
                        served_only=bool(args.forbid_served_only),
                    )
                    if violations:
                        return _halt_forbidden(idx, model_id, "post_stage", violations)
                if pre_snap is not None:
                    pre_violations = _check_forbidden_accounts(
                        pre_snap,
                        post_snap,
                        forbidden_accounts,
                        active_providers=active_providers or None,
                        served_only=bool(args.forbid_served_only),
                    )
                    if pre_violations:
                        return _halt_forbidden(idx, model_id, "post_stage", pre_violations)

        if rc != 0 and (not journal.is_file() or journal.stat().st_size == 0):
            if can_skip:
                print(
                    f"[cascade] stage {idx} ({model_id}) exited {rc} with empty journal; skipping to next stage.",
                    file=sys.stderr,
                    flush=True,
                )
                summary.append({
                    "stage": idx,
                    "model": model_id,
                    "attempts": stage_attempts,
                    "is_gate": is_gate,
                    "skipped": True,
                    "skip_reason": f"empty_journal_rc_{rc}",
                })
                continue
            raise subprocess.CalledProcessError(rc, cmd)

        _run([
            sys.executable, "-m", "dynbench", "sota", "cascade",
            "--journal", str(journal),
            "--models", model_id,
            "--output", str(next_filter),
        ])
        plan = json.loads(next_filter.read_text(encoding="utf-8"))
        kept = int(plan["summary"]["kept_for_frontier"])
        summary.append({
            "stage": idx,
            "model": model_id,
            "attempts": stage_attempts,
            "is_gate": is_gate,
            "journal": str(journal),
            "next_filter": str(next_filter),
            **plan["summary"],
        })

        if args.fail_align_after and model_id == args.fail_align_after:
            align_plan = args.out_dir / f"stage{idx}-{model_id}.fail-align-sample.json"
            _run([
                sys.executable, "-m", "dynbench", "sota", "align-sample",
                "--journal", str(journal),
                "--models", model_id,
                "--output", str(align_plan),
            ])

        # Evaluate rapid-drop breaker after recording stage outputs, BEFORE launching the next stage.
        if pre_snap is not None and post_snap is not None:
            drop_alerts = _check_rapid_quota_drop(
                pre_snap,
                post_snap,
                max_drop_5h_pct=args.max_quota_drop_pct,
                max_drop_7d_pct=args.max_quota_drop_7d_pct,
                free_providers=free_providers,
                max_balance_drop=args.max_balance_drop,
                active_providers=active_providers or None,
            )
            if drop_alerts:
                return _halt_rapid_drop(idx, model_id, drop_alerts)

        if kept == 0:
            print(f"[cascade] 0 residual tasks after stage {idx} ({model_id}); stopping early.", file=sys.stderr)
            early_stopped_empty = True
            break
        task_filter = next_filter
        if not is_gate:
            last_pre_gate_filter = next_filter

    _write_summary(args.out_dir, _build_payload(early_stopped_empty=early_stopped_empty))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
