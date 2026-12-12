"""Benchmarks index, coverage matrix, ops health, and sharded task-index builders."""
from __future__ import annotations

from pathlib import Path
from typing import Any

try:
    from . import _feeds_common as _c
except ImportError:
    import sys as _sys

    _c = _sys.modules["dynbench_benchmarks__feeds_common"]

_lc = _c.load_sibling("_feeds_lifecycle")
board = _c.board

BLOCKER_LABELS = _c.BLOCKER_LABELS
INDEX_SCHEMA = _c.INDEX_SCHEMA
LIFECYCLE_LABELS = _c.LIFECYCLE_LABELS
MATRIX_SCHEMA = _c.MATRIX_SCHEMA
PUBLIC_SOTA_STATES = _c.PUBLIC_SOTA_STATES
REPO_ROOT = _c.REPO_ROOT
RUNG_LABELS = _c.RUNG_LABELS
SOTA_TASK_SHARD_SIZE = _c.SOTA_TASK_SHARD_SIZE
STAGE_ORDER = _c.STAGE_ORDER
TASK_INDEX_SCHEMA = _c.TASK_INDEX_SCHEMA
TIER_ORDER = _c.TIER_ORDER
_clean_prose = _c._clean_prose
_clip = _c._clip
_derive_onboarded_rung = _c._derive_onboarded_rung
_derive_tracked_rung = _c._derive_tracked_rung
_family_entry_ids = _c._family_entry_ids
_load_ops_config = _c._load_ops_config
_models_summary = _c._models_summary
_primary_license_class = _c._primary_license_class
_public_model_label = _c._public_model_label
_rung_counts = _c._rung_counts
_sota_task_row = _c._sota_task_row
_tier_of = _c._tier_of
_compute_family_taxonomy = _lc._compute_family_taxonomy
_empty_lifecycle = _lc._empty_lifecycle
_entry_lifecycles = _lc._entry_lifecycles
_outcome_bucket_mask = _lc._outcome_bucket_mask
family_lifecycle = _lc.family_lifecycle
lifecycle_mask = _lc.lifecycle_mask


def _build_ops_health(
    status: list[dict],
    items: list[dict],
    root: Path | None,
) -> dict:
    """Real operational telemetry for the maintenance-oriented Status page."""
    base = root if root is not None else REPO_ROOT
    cov_doc = _c._load_json_dict(base / "results/coverage/summary.json")
    last_coverage_at = cov_doc.get("generated_at") if cov_doc else None

    cert_dates = sorted([str(r["certified_at"]) for r in status if r.get("certified_at")], reverse=True)
    last_certified_at = cert_dates[0] if cert_dates else None

    never_scored = [
        {
            "id": it["id"],
            "name": it["name"],
            "tier": it["tier"],
            "area": it["area"],
            "reason": (it.get("blocker_reason") or {}).get("detail", ""),
        }
        for it in items
        if it.get("stage") == "onboarded" and it.get("rung") == "blocked"
    ]
    stale_entries = [
        {
            "entry_id": r["benchmark_id"],
            "state": r["state"],
            "reasons": r.get("reasons") or [],
        }
        for r in status
        if r.get("state") in ("stale", "failed", "incomplete")
    ]
    untracked_entries = [r["benchmark_id"] for r in status if not r.get("tracked")]
    return {
        "last_coverage_at": last_coverage_at,
        "last_certified_at": last_certified_at,
        "never_scored_count": len(never_scored),
        "never_scored": never_scored,
        "stale_count": len(stale_entries),
        "stale_entries": stale_entries,
        "untracked_count": len(untracked_entries),
    }

def build_benchmarks_index(
    status: list[dict],
    lifecycle: dict,
    inv_groups: list[dict],
    funnel: list[dict],
    lang: str,
    *,
    generated_at: str,
    workers: dict[str, list[dict]] | None = None,
    entries: list[dict] | None = None,
    capabilities: dict | None = None,
    accel: list[dict] | None = None,
    errata: list[dict] | None = None,
    sota: dict | None = None,
) -> dict:
    """Lightweight index of ALL benchmarks (onboarded + tracked) for fast scale-up to 1,000+ items.

    Each item carries ``lc`` (lifecycle bitmask, bit i = ``LIFECYCLE_STAGES[i]`` reached), ``ob`` (4-bit
    outcome bucket mask matching ``pipeline.outcome_taxonomy`` 1:1), and, when non-zero, ``sf: [open, graduated]``
    public SOTA-Fail counts. ``capabilities`` is accepted for call compatibility; the 6-layer hooks catalog lives
    in the overview feed only.
    """
    by_id = {r["benchmark_id"]: r for r in status}
    raw_by_id = {e["benchmark_id"]: e for e in (entries or []) if isinstance(e, dict) and e.get("benchmark_id")}
    workers = workers or {}
    errata_list = list(errata or [])
    entry_cells = _entry_lifecycles(status, accel, sota)
    sota_tasks = (sota or {}).get("tasks") or {}

    def lifecycle_fields(item: dict) -> dict:
        ids = _family_entry_ids(item, entry_cells)
        out: dict[str, Any] = {"lc": lifecycle_mask(family_lifecycle([entry_cells[i] for i in ids])) if ids else 0}
        own_st = [by_id[i] for i in ids if i in by_id]
        raw_own = [raw_by_id[i] for i in ids if i in raw_by_id]
        ftax = _compute_family_taxonomy(
            stage=str(item.get("stage") or ""),
            rung=str(item.get("rung") or ""),
            blocker_reason=item.get("blocker_reason") if isinstance(item.get("blocker_reason"), dict) else None,
            tasks=item.get("tasks") if isinstance(item.get("tasks"), int) else None,
            tested=int(item.get("tested") or 0),
            entry_ids=ids,
            own_status=own_st,
            raw_own=raw_own,
            errata=errata_list,
            sota=sota,
        )
        out["ob"] = _outcome_bucket_mask(ftax)
        rows = [r for i in ids for r in sota_tasks.get(i) or []]
        sf = [sum(1 for r in rows if r.get("status") == "active"), sum(1 for r in rows if r.get("status") == "graduated")]
        if any(sf):
            out["sf"] = sf
        return out

    def pick(ids: list[str] | None) -> list[dict]:
        return [by_id[i] for i in (ids or []) if i in by_id]

    def pick_raw(ids: list[str] | None) -> list[dict]:
        return [raw_by_id[i] for i in (ids or []) if i in raw_by_id]

    def worker_refs(*ids: str | None) -> list[dict]:
        seen: set[tuple[str, str]] = set()
        out: list[dict] = []
        for ident in ids:
            if not ident:
                continue
            for w in workers.get(ident) or []:
                key = (str(w.get("wave")), str(w.get("id")))
                if key not in seen:
                    seen.add(key)
                    out.append(w)
        return out

    def _best_rate_for(own_status: list[dict]) -> dict | None:
        per: dict[str, dict[str, int]] = {}
        for row in own_status:
            for m in row.get("tested_models") or []:
                label = _public_model_label(m.get("model")) if isinstance(m, dict) else ""
                if not label:
                    continue
                agg = per.setdefault(label, {"tasks": 0, "passed": 0})
                agg["tasks"] += int(m.get("tasks") or 0)
                agg["passed"] += int(m.get("passed") or 0)
        rated = [{"model": k, "tasks": v["tasks"], "passed": v["passed"]} for k, v in per.items() if v["tasks"] > 0]
        if not rated:
            return None
        best = max(rated, key=lambda m: (m["passed"] / m["tasks"], m["tasks"], m["model"]))
        return {
            "model": best["model"],
            "rate": round(best["passed"] / best["tasks"], 4),
            "passed": best["passed"],
            "n": best["tasks"],
        }

    items: list[dict] = []
    for group in inv_groups:
        for b in group.get("items") or []:
            if b.get("status") != "integrated":
                continue
            own = pick(b.get("catalog"))
            raw_own = pick_raw(b.get("catalog"))
            tasks = sum(int(e.get("tasks") or 0) for e in own)
            tested = sum(min(int(e.get("tasks_tested") or 0), int(e.get("tasks") or e.get("tasks_tested") or 0)) for e in own)
            cov = "full" if own and all(e.get("coverage") == "full" for e in own) else ("partial" if tested > 0 else "none")
            rung, blocker_reason = _derive_onboarded_rung(b["id"], own, raw_own, lang)
            item: dict[str, Any] = {
                "id": b["id"],
                "name": b["name"],
                "rung": rung,
                "stage": "onboarded",
                "dispatch": "done",
                "area": group.get("id") or (own[0]["area"] if own else "knowledge") or "knowledge",
                "year": b.get("year"),
                "tasks": tasks or b.get("tasks") or None,
                "level": max((int(e.get("level") or 0) for e in own), default=0),
                "coverage": cov,
                "tested": tested,
                "access": None,
                "kind": own[0]["task_kind"] if own else None,
                "priority": None,
                "tier": _tier_of(b, "T1"),
                "license_class": _primary_license_class(own),
                "certified_count": sum(1 for e in own if e.get("state") == "certified"),
                "entry_count": len(own),
                "entry_ids": [e["benchmark_id"] for e in own],
                "models_summary": _models_summary(own),
                "best_rate": _best_rate_for(own),
            }
            if blocker_reason:
                item["blocker_reason"] = blocker_reason
            item.update(lifecycle_fields(item))
            refs = worker_refs(b["id"], *(b.get("catalog") or []))
            if refs:
                item["workers"] = refs
            items.append(item)

    for raw in lifecycle.get("items") or []:
        own = pick(raw.get("catalog"))
        lic = raw.get("license")
        rung, blocker_reason = _derive_tracked_rung(raw, lang)
        item = {
            "id": raw["id"],
            "name": raw["name"],
            "rung": rung,
            "stage": raw["stage"],
            "dispatch": raw.get("dispatch") or "research",
            "area": raw["area"],
            "year": raw.get("year"),
            "tasks": raw.get("tasks"),
            "level": -1,
            "coverage": "none",
            "tested": 0,
            "access": raw.get("access"),
            "kind": raw.get("kind"),
            "priority": raw.get("priority"),
            "tier": _tier_of(raw, "T2"),
            "license_class": board.license_bucket(lic) if lic else (_primary_license_class(own) if own else "unknown"),
            "certified_count": sum(1 for e in own if e.get("state") == "certified"),
            "entry_count": len(own),
            "entry_ids": [e["benchmark_id"] for e in own],
            "models_summary": _models_summary(own),
            "best_rate": None,
        }
        if blocker_reason:
            item["blocker_reason"] = blocker_reason
        item.update(lifecycle_fields(item))
        refs = worker_refs(raw["id"], *(raw.get("catalog") or []))
        if refs:
            item["workers"] = refs
        items.append(item)

    stage_counts = {s: sum(1 for it in items if it["stage"] == s) for s in STAGE_ORDER}
    tier_counts = {t: sum(1 for it in items if it.get("tier") == t) for t in TIER_ORDER}
    rung_counts = _rung_counts(items)
    t0_rung_counts = _rung_counts(items, tier="T0")
    dispatch_counts: dict[str, int] = {}
    for it in items:
        key = str(it["dispatch"]).split(":")[0]
        dispatch_counts[key] = dispatch_counts.get(key, 0) + 1

    ops_cfg = _load_ops_config(None, lang)
    ops_health = _build_ops_health(status, items, None)

    return {
        "schema": INDEX_SCHEMA,
        "lang": lang,
        "generated_at": generated_at,
        "ops_config": ops_cfg,
        "ops_health": ops_health,
        "rung_labels": RUNG_LABELS.get(lang, RUNG_LABELS["zh"]),
        "blocker_labels": BLOCKER_LABELS.get(lang, BLOCKER_LABELS["zh"]),
        "lifecycle_labels": LIFECYCLE_LABELS.get(lang, LIFECYCLE_LABELS["zh"]),
        "stages": lifecycle.get("stages") or {},
        "tiers": lifecycle.get("tiers") or {},
        "access": lifecycle.get("access") or {},
        "new_kinds": lifecycle.get("new_kinds") or {},
        "funnel": funnel,
        "counts": {
            "total": len(items),
            "onboarded": stage_counts.get("onboarded", 0),
            "catalog_entries": len(status),
            "certified": sum(1 for r in status if r.get("state") == "certified"),
            "tasks_total": sum(int(r.get("tasks") or 0) for r in status),
            "rungs": rung_counts,
            "t0_rungs": t0_rung_counts,
            "stages": stage_counts,
            "tiers": tier_counts,
            "levels": [sum(1 for r in status if r.get("level") == lvl) for lvl in range(5)],
            "coverage": [sum(1 for r in status if r.get("coverage") == c) for c in ("none", "partial", "full")],
            "dispatch": dispatch_counts,
            "audited": sum(1 for it in items if int(it.get("lc") or 0) & (1 << 3)),
            "sota_active": sum(int((it.get("sf") or [0, 0])[0]) for it in items if it.get("sf")),
        },
        "items": items,
    }

def build_matrix(status: list[dict], run_matrix: dict | None = None, *, generated_at: str) -> dict:
    """Sparse benchmark × model pass matrix (coverage summary + optional live run journals)."""
    cov_cells = sorted(
        [
            {
                "benchmark": r["benchmark_id"],
                "model": _public_model_label(m.get("model")),
                "passed": int(m.get("passed") or 0),
                "failed": max(0, int(m.get("tasks") or 0) - int(m.get("passed") or 0)),
                "unscored": 0,
            }
            for r in status
            for m in r.get("tested_models") or []
            if m.get("model")
        ],
        key=lambda c: (c["benchmark"], c["model"]),
    )
    runs = run_matrix or {"models": [], "benchmarks": [], "cells": []}
    return {
        "schema": MATRIX_SCHEMA,
        "generated_at": generated_at,
        "coverage": {
            "models": sorted({c["model"] for c in cov_cells}),
            "benchmarks": sorted({c["benchmark"] for c in cov_cells}),
            "cells": cov_cells,
        },
        "runs": {
            "models": runs.get("models") or [],
            "benchmarks": runs.get("benchmarks") or [],
            "cells": runs.get("cells") or [],
        },
    }

def build_benchmark_task_index(
    family_id: str,
    catalog_ids: list[str],
    sota: dict | None,
    *,
    generated_at: str,
    shard_size: int = SOTA_TASK_SHARD_SIZE,
) -> list[dict] | None:
    """Sharded pointer-only SOTA task index for one family (``<id>.tasks.json``, ``<id>.tasks.<n>.json``).

    Returns ``None`` when the public SOTA snapshot has no non-candidate tasks for this family.
    """
    if shard_size < 1:
        raise ValueError("shard_size must be >= 1")
    sota = sota or {}
    if not sota.get("published"):
        return None
    raw_rows = [
        r
        for cid in catalog_ids
        for r in (sota.get("tasks") or {}).get(cid) or []
        if r.get("status") in PUBLIC_SOTA_STATES
    ]
    if not raw_rows:
        return None
    rows = [_sota_task_row(r, now=generated_at) for r in raw_rows]
    rows.sort(key=lambda r: (str(r.get("activated_at") or ""), str(r.get("task_id") or "")))
    total = len(rows)
    count = (total + shard_size - 1) // shard_size
    shards: list[dict] = []
    for idx in range(count):
        chunk = rows[idx * shard_size : (idx + 1) * shard_size]
        shards.append({
            "schema": TASK_INDEX_SCHEMA,
            "id": family_id,
            "generated_at": generated_at,
            "total": total,
            "shard": {"index": idx, "count": count},
            "rows": chunk,
        })
    return shards
