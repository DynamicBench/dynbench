"""Task-first SOTA-Fail showcase feed builder (``sota-fail/index.json``)."""
from __future__ import annotations

from collections import Counter
from typing import Any

try:
    from . import _feeds_common as _c
except ImportError:
    import sys as _sys

    _c = _sys.modules["dynbench_benchmarks__feeds_common"]

board = _c.board
ledgers = _c.ledgers
PUBLIC_SHOWCASE_KEYS = _c.PUBLIC_SHOWCASE_KEYS
PUBLIC_SOTA_STATES = _c.PUBLIC_SOTA_STATES
SOTA_SHOWCASE_SCHEMA = _c.SOTA_SHOWCASE_SCHEMA
_SHOWCASE_STATUS_ORDER = _c._SHOWCASE_STATUS_ORDER
_normalize_upstream = _c._normalize_upstream
_public_model_label = _c._public_model_label


def _showcase_task_row(
    row: dict,
    *,
    family_id: str,
    area: str,
    license_spdx: str | None,
    license_class: str,
    upstream_url: str | None,
    bench_snap: dict | None,
) -> dict[str, Any]:
    """Build one strictly whitelisted ``ShowcaseTask`` (L0 pointer + forensics, D2=A)."""
    cid = str(row.get("benchmark_id") or "")
    tid = str(row.get("task_id") or "")
    key = str(row.get("canonical_key") or f"{cid}/{tid}")
    status = str(row.get("status") or "")
    if status not in PUBLIC_SOTA_STATES:
        raise ValueError(f"ShowcaseTask {key}: status {status!r} is not public")
    review_state = "disputed" if status == "disputed" else "signed_off"
    failure_mode = str(row.get("failure_mode") or row.get("failure_category") or (
        "upstream_defect" if status == "disputed" else "capability"
    ))
    raw_diag = row.get("diagnosis")
    diagnosis: dict[str, str] | None = None
    if isinstance(raw_diag, dict) and isinstance(raw_diag.get("zh"), str) and isinstance(raw_diag.get("en"), str):
        diagnosis = {"zh": raw_diag["zh"], "en": raw_diag["en"]}

    models_out: list[dict[str, Any]] = []
    for item in row.get("model_outcomes") or []:
        if not isinstance(item, dict):
            continue
        mlabel = _public_model_label(item.get("model"))
        if not mlabel:
            continue
        models_out.append({
            "model": mlabel,
            "attempts": max(0, int(item.get("attempts") or 0)),
            "passed": max(0, int(item.get("passed") or 0)),
            "scored": max(0, int(item.get("scored") or 0)),
            "truncated": max(0, int(item.get("truncated") or 0)),
        })

    snap = bench_snap or {}
    scr = snap.get("screening") if isinstance(snap.get("screening"), dict) else {}
    aud = snap.get("audit") if isinstance(snap.get("audit"), dict) else {}
    graduated_at = row.get("graduated_at") if status == "graduated" else None
    first_solver = _public_model_label(row.get("first_solver")) or None
    out: dict[str, Any] = {
        "key": key,
        "family_id": family_id,
        "catalog_id": cid,
        "task_id": tid,
        "revision_short": str(row.get("revision_hash") or "")[:12],
        "status": status,
        "review_state": review_state,
        "area": area or str(row.get("area") or "knowledge"),
        "failure_mode": failure_mode,
        "diagnosis": diagnosis,
        "models": models_out,
        "audit": {
            "screened_at": scr.get("screened_at"),
            "audited_at": aud.get("audited_at"),
            "activated_at": row.get("activated_at"),
            "graduated_at": graduated_at,
            "first_solver": first_solver,
            "review_ref": row.get("review_ref"),
            "errata_id": row.get("errata_id"),
        },
        "license": {
            "spdx": license_spdx,
            "class": license_class or "unknown",
            "preview": False,
        },
        "upstream": {
            "url": upstream_url,
            "row_url": row.get("upstream_row_url"),
        },
        "excerpt": None,
        "console": f"dynbench data pull --select {cid} && dynbench console --task {key}",
    }
    extra = sorted(set(out) - PUBLIC_SHOWCASE_KEYS)
    if extra:
        raise ValueError(f"ShowcaseTask {key}: non-whitelisted keys {extra}")
    ledgers.check_payload_keys(out, table="sota-fail/index.json")
    return out

def build_sota_showcase(
    sota: dict | None,
    status: list[dict],
    catalog: list[dict],
    inv_groups_zh: list[dict],
    inv_groups_en: list[dict] | None = None,
    *,
    entries: list[dict] | None = None,
    errata: list[dict] | None = None,
    generated_at: str,
) -> dict[str, Any]:
    """Dedicated SOTA-Fail showcase index (``site/public/data/sota-fail/index.json``, schema v1)."""
    del errata  # errata_id is already linked per task row in results/sota/tasks/*.jsonl
    sota = sota or {}
    status_by_id = {r["benchmark_id"]: r for r in status}
    cat_by_id = {c["benchmark_id"]: c for c in catalog}
    raw_by_id = {e["benchmark_id"]: e for e in (entries or []) if isinstance(e, dict) and e.get("benchmark_id")}
    en_inv_by_id = {
        b["id"]: b
        for g in (inv_groups_en or inv_groups_zh)
        for b in g.get("items") or []
        if b.get("status") == "integrated"
    }
    cid_meta: dict[str, dict[str, Any]] = {}
    for g_zh in inv_groups_zh:
        area_id = str(g_zh.get("id") or "knowledge")
        for b_zh in g_zh.get("items") or []:
            if b_zh.get("status") != "integrated":
                continue
            fid = str(b_zh["id"])
            b_en = en_inv_by_id.get(fid, b_zh)
            for cid in b_zh.get("catalog") or []:
                cid_meta[str(cid)] = {
                    "family_id": fid,
                    "name_zh": str(b_zh.get("name") or fid),
                    "name_en": str(b_en.get("name") or b_zh.get("name") or fid),
                    "area": area_id,
                    "fallback_upstream": b_zh.get("upstream"),
                }

    sota_benches = sota.get("benchmarks") or {}
    showcase_rows: list[dict[str, Any]] = []
    for cid, rows in sorted((sota.get("tasks") or {}).items()):
        meta = cid_meta.get(cid) or {"family_id": cid, "name_zh": cid, "name_en": cid, "area": "knowledge"}
        st_row = status_by_id.get(cid) or {}
        cat_row = cat_by_id.get(cid) or {}
        raw_row = raw_by_id.get(cid) or {}
        tracked = raw_row.get("_upstream") or {}
        up_url = (
            _normalize_upstream(cat_row.get("upstream"))
            or _normalize_upstream(tracked.get("location"))
            or _normalize_upstream(meta.get("fallback_upstream"))
        )
        lic_spdx = st_row.get("license") or cat_row.get("license")
        lic_class = str(st_row.get("license_class") or (board.license_bucket(lic_spdx) if lic_spdx else "unknown"))
        bench_snap = sota_benches.get(cid) if isinstance(sota_benches.get(cid), dict) else None
        for row in rows:
            if row.get("status") not in PUBLIC_SOTA_STATES:
                continue
            showcase_rows.append(
                _showcase_task_row(
                    row,
                    family_id=meta["family_id"],
                    area=meta["area"],
                    license_spdx=lic_spdx,
                    license_class=lic_class,
                    upstream_url=up_url,
                    bench_snap=bench_snap,
                )
            )

    # Counts
    counts = {
        "active": sum(1 for r in showcase_rows if r["status"] == "active"),
        "candidate_verified": 0,
        "graduated": sum(1 for r in showcase_rows if r["status"] == "graduated"),
        "disputed": sum(1 for r in showcase_rows if r["status"] == "disputed"),
    }

    # Facets
    bench_agg: dict[str, dict[str, Any]] = {}
    area_agg: dict[str, dict[str, Any]] = {}
    mode_counts: Counter[str] = Counter()
    for r in showcase_rows:
        fid = r["family_id"]
        cid = r["catalog_id"]
        meta = cid_meta.get(cid) or {"name_zh": fid, "name_en": fid}
        ba = bench_agg.setdefault(fid, {
            "id": fid,
            "catalog_id": cid,
            "name": meta["name_en"],
            "name_i18n": {"zh": meta["name_zh"], "en": meta["name_en"]},
            "area": r["area"],
            "n": 0,
            "active": 0,
            "graduated": 0,
            "disputed": 0,
        })
        ba["n"] += 1
        if r["status"] in ("active", "graduated", "disputed"):
            ba[r["status"]] += 1

        aa = area_agg.setdefault(r["area"], {"id": r["area"], "n": 0, "active": 0, "disputed": 0})
        aa["n"] += 1
        if r["status"] == "active":
            aa["active"] += 1
        elif r["status"] == "disputed":
            aa["disputed"] += 1

        mode_counts[r["failure_mode"]] += 1

    active_by_fid = {fid: info["active"] for fid, info in bench_agg.items()}
    showcase_rows.sort(
        key=lambda r: (
            _SHOWCASE_STATUS_ORDER.get(r["status"], 9),
            -active_by_fid.get(r["family_id"], 0),
            r["family_id"],
            r["task_id"],
        )
    )

    facets_benchmarks = sorted(bench_agg.values(), key=lambda x: (-x["active"], -x["n"], x["id"]))
    facets_areas = sorted(area_agg.values(), key=lambda x: (-x["active"], -x["n"], x["id"]))
    facets_modes = [{"id": m, "n": n} for m, n in sorted(mode_counts.items(), key=lambda kv: (-kv[1], kv[0]))]

    # Spotlight: top 3 benchmarks with the most active SOTA-Fails + example task & diagnosis
    spotlight: list[dict[str, Any]] = []
    for binfo in [b for b in facets_benchmarks if b["active"] > 0][:3]:
        ex = next(
            (r for r in showcase_rows if r["family_id"] == binfo["id"] and r["status"] == "active"),
            None,
        )
        spotlight.append({
            "id": binfo["id"],
            "catalog_id": binfo["catalog_id"],
            "name": binfo["name"],
            "name_i18n": binfo["name_i18n"],
            "area": binfo["area"],
            "active": binfo["active"],
            "graduated": binfo["graduated"],
            "disputed": binfo["disputed"],
            "example_task_id": ex["task_id"] if ex else None,
            "example_key": ex["key"] if ex else None,
            "example_diagnosis": ex["diagnosis"] if ex else None,
        })

    src = sota.get("source") if isinstance(sota.get("source"), dict) else {}
    panel_models = [
        _public_model_label(m) for m in (src.get("panel_models") or []) if _public_model_label(m)
    ]
    if not panel_models:
        inferred = sorted({m["model"] for r in showcase_rows for m in r.get("models") or []})
        panel_models = inferred[:2]

    doc: dict[str, Any] = {
        "schema": SOTA_SHOWCASE_SCHEMA,
        "generated_at": generated_at,
        "panel": {
            "models": panel_models,
            "fingerprint": src.get("panel_fingerprint"),
            "min_attempts": src.get("min_attempts") or 1,
        },
        "counts": counts,
        "facets": {
            "benchmarks": facets_benchmarks,
            "areas": facets_areas,
            "failure_modes": facets_modes,
        },
        "spotlight": spotlight,
        "tasks": showcase_rows,
    }
    ledgers.check_payload_keys(doc, table="sota-fail/index.json")
    return doc
