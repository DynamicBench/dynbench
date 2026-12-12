"""Per-benchmark detail v3 core + lazy ``.protocol.json`` and ``.engineering.json`` builders."""
from __future__ import annotations

import statistics
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from . import _feeds_common as _c
except ImportError:
    import sys as _sys

    _c = _sys.modules["dynbench_benchmarks__feeds_common"]

_proto = _c.load_sibling("_feeds_protocol")
_lc = _c.load_sibling("_feeds_lifecycle")
_show = _c.load_sibling("_feeds_showcase")
board = _c.board
ledgers = _c.ledgers

DETAIL_ENGINEERING_SCHEMA = _c.DETAIL_ENGINEERING_SCHEMA
DETAIL_PROTOCOL_SCHEMA = _c.DETAIL_PROTOCOL_SCHEMA
DETAIL_SCHEMA_V3 = _c.DETAIL_SCHEMA_V3
FEEDS_VERSION = _c.FEEDS_VERSION
PUBLIC_SOTA_STATES = _c.PUBLIC_SOTA_STATES
REPO_ROOT = _c.REPO_ROOT
RUNG_LABELS = _c.RUNG_LABELS
WORKSPACE_TASK_KINDS = _c.WORKSPACE_TASK_KINDS
_SHOWCASE_STATUS_ORDER = _c._SHOWCASE_STATUS_ORDER
_accel_row = _c._accel_row
_clean_prose = _c._clean_prose
_clip = _c._clip
_derive_onboarded_rung = _c._derive_onboarded_rung
_derive_tracked_rung = _c._derive_tracked_rung
_errata_row = _c._errata_row
_normalize_upstream = _c._normalize_upstream
_primary_license_class = _c._primary_license_class
_public_model_label = _c._public_model_label
_repo_url = _c._repo_url
_tier_of = _c._tier_of
_wilson_ci95 = _c._wilson_ci95
_iter_task_strings = _proto._iter_task_strings
build_protocol = _proto.build_protocol
build_token_ngram_index = _proto.build_token_ngram_index
has_token_overlap = _proto.has_token_overlap
_compute_family_taxonomy = _lc._compute_family_taxonomy
_empty_lifecycle = _lc._empty_lifecycle
_entry_lifecycles = _lc._entry_lifecycles
family_lifecycle = _lc.family_lifecycle
km_survival = _lc.km_survival
lifecycle_furthest = _lc.lifecycle_furthest
lifecycle_mask = _lc.lifecycle_mask
_showcase_task_row = _show._showcase_task_row


def _build_cli(entry_ids: list[str], raw_entries: list[dict]) -> dict | None:
    """Copyable local-reproduction commands (spec §5.5); keys are language independent."""
    if not entry_ids:
        return None
    sel = " ".join(entry_ids)
    needs_judge = any(
        bool(e.get("roles") and "judge" in e["roles"]) or e.get("task_kind") == "judge-qa" for e in raw_entries
    )
    run = (f"dynbench bench run --select {sel} --config .local/models.toml --models <config_id> "
           f"--limit 2 --journal .local/run.jsonl")
    if needs_judge:
        run += " --role judge=<config_id>"
    harness_capable = any(
        e.get("task_kind") in WORKSPACE_TASK_KINDS
        or (
            e.get("task_kind") == "composed"
            and ((e.get("composition") or {}).get("interaction") or {}).get("type") in ("agent", "tools")
        )
        for e in raw_entries
    )
    harness = (
        f"dynbench bench run --select {sel} --config .local/models.toml --models <config_id> "
        f"--harness <bundle.json> --limit 2 --journal .local/run.jsonl"
    ) if harness_capable else None
    return {
        "pull": f"dynbench data pull --select {sel}",
        "run": run,
        "certify": "\n".join(f"dynbench bench certify {i}" for i in entry_ids),
        "harness": harness,
    }

def _screening_block(own_status: list[dict], entry_ids: list[str], sota: dict | None) -> dict:
    """Screening funnel of a family: coverage summary (anonymised, G6) or the public SOTA snapshot when present."""
    per: dict[str, dict[str, int]] = {}
    for row in own_status:
        for m in row.get("tested_models") or []:
            label = _public_model_label(m.get("model")) if isinstance(m, dict) else ""
            if not label:
                continue
            agg = per.setdefault(label, {"tasks": 0, "passed": 0})
            agg["tasks"] += int(m.get("tasks") or 0)
            agg["passed"] += int(m.get("passed") or 0)
    per_model = [{"model": k, "tasks": v["tasks"], "passed": v["passed"]} for k, v in sorted(per.items())]
    rated = [m for m in per_model if m["tasks"] > 0]
    rates = [m["passed"] / m["tasks"] for m in rated]
    best = max(rated, key=lambda m: (m["passed"] / m["tasks"], m["tasks"]), default=None)
    sota_rows = [r for cid in entry_ids for r in ((sota or {}).get("tasks") or {}).get(cid) or []]
    tasks_total = sum(int(r.get("tasks") or 0) for r in own_status)
    scored_init = sum(int(r.get("tasks_tested") or 0) for r in own_status)
    if tasks_total > 0:
        scored_init = min(scored_init, tasks_total)
    block: dict[str, Any] = {
        "tasks_total": tasks_total,
        "scored": scored_init,
        "panel_screened": None,
        "common_fail": None,
        "verified": None,
        "suspect": None,
        "excluded": None,
        "sota_open": sum(1 for r in sota_rows if r.get("status") == "active"),
        "sota_graduated": sum(1 for r in sota_rows if r.get("status") == "graduated"),
        "outcomes": {
            "passed": sum(m["passed"] for m in per_model),
            "failed": sum(max(0, m["tasks"] - m["passed"]) for m in per_model),
            "unscored": None,  # the coverage summary keeps scored rows only
            "unit": "task×model",
        },
        "coverage": {
            "models": len(per_model),
            "median_rate": round(statistics.median(rates), 4) if rates else None,
            "best_rate": round(best["passed"] / best["tasks"], 4) if best else None,
            "best_ci95": _wilson_ci95(best["passed"], best["tasks"]) if best else None,
            "per_model": per_model,
        },
        "source": "coverage",
    }
    snaps = [((sota or {}).get("benchmarks") or {}).get(cid) or {} for cid in entry_ids]
    screens = [s.get("screening") for s in snaps if isinstance(s.get("screening"), dict)]
    audits = [s.get("audit") for s in snaps if isinstance(s.get("audit"), dict)]
    if (sota or {}).get("published") and (screens or audits):

        def total(rows: list[dict], key: str) -> int | None:
            vals = [r.get(key) for r in rows if isinstance(r.get(key), int)]
            return sum(vals) if vals else None

        if screens:
            scored_val = max(block["scored"], total(screens, "scored") or 0)
            ps_val = total(screens, "panel_screened")
            if tasks_total > 0:
                scored_val = min(scored_val, tasks_total)
                if ps_val is not None:
                    ps_val = min(ps_val, tasks_total)
            block["scored"] = scored_val
            block["panel_screened"] = ps_val
            block["common_fail"] = total(screens, "common_fail")
            passed_tot = total(screens, "passed")
            failed_tot = total(screens, "failed")
            unscored_tot = total(screens, "unscored")
            if passed_tot is not None or failed_tot is not None:
                block["outcomes"] = {
                    "passed": passed_tot or 0,
                    "failed": failed_tot or 0,
                    "unscored": unscored_tot,
                    "unit": "task×model×attempt",
                }
            elif unscored_tot is not None:
                block["outcomes"]["unscored"] = unscored_tot
            block["source"] = "public-sota"
        if audits:
            block["verified"] = total(audits, "verified")
            block["suspect"] = total(audits, "suspect")
            block["excluded"] = total(audits, "excluded")
            pending_tot = total(audits, "pending_candidates")
            if pending_tot is not None:
                block["pending_candidates"] = pending_tot
            audited_tot = total(audits, "audited_tasks")
            if audited_tot is not None:
                block["audited_tasks"] = audited_tot
            strict_tot = total(audits, "strict_dual_gate_fails")
            if strict_tot is not None:
                block["strict_dual_gate_fails"] = strict_tot
            if not screens:
                block["source"] = "public-sota"
    return block

def _identity_block(
    tier: str,
    license_: str | None,
    license_class: str,
    raw_own: list[dict],
    cat_rows: list[dict],
    *,
    fallback_upstream: str | None = None,
    fallback_location: str | None = None,
    payload_index: set[int] | None = None,
) -> dict:
    first_raw = raw_own[0] if raw_own else {}
    tracked = first_raw.get("_upstream") or {}
    cat = cat_rows[0] if cat_rows else {}
    revision = cat.get("revision") if isinstance(cat.get("revision"), str) else None
    location = tracked.get("location") or fallback_location or (cat.get("upstream") if isinstance(cat.get("upstream"), str) else None)
    url = (_normalize_upstream(cat.get("upstream")) or _normalize_upstream(tracked.get("location"))
           or _normalize_upstream(fallback_upstream) or _normalize_upstream(fallback_location))
    upstream = {
        "url": url,
        "location": location,
        "revision": revision,
        "revision_short": revision[:12] if revision else None,
        "observer": tracked.get("observer"),
        "adapter": tracked.get("adapter"),
    }
    selection = None
    if cat_rows:
        tasks = [c.get("tasks") for c in cat_rows]
        ups = [c.get("upstream_rows") for c in cat_rows]
        n_tasks = sum(tasks) if all(isinstance(t, int) for t in tasks) else None
        n_up = sum(ups) if all(isinstance(u, int) and not isinstance(u, bool) for u in ups) else None
        rule = next((c.get("selection") for c in cat_rows if isinstance(c.get("selection"), str) and c["selection"]), None)
        clipped_rule = _clip(rule, 600) if rule else None
        rule_redacted = False
        if clipped_rule and payload_index and has_token_overlap(clipped_rule, payload_index):
            clipped_rule = None
            rule_redacted = True
        selection = {
            "upstream_tasks": n_up,
            "tasks": n_tasks,
            "dropped": (n_up - n_tasks) if n_up is not None and n_tasks is not None and n_up >= n_tasks else None,
            "rule": clipped_rule,
        }
        if rule_redacted:
            selection["rule_redacted"] = True
    return {
        "tier": tier,
        "license": license_,
        "license_class": license_class,
        "pointer_only": license_class not in ("permissive", "project"),
        "upstream": upstream if any(v for v in upstream.values()) else None,
        "selection": selection,
    }

def _ledger_block(
    entry_ids: list[str],
    accel: list[dict],
    errata: list[dict],
    repo_url: str,
    *,
    payload_index: set[int] | None = None,
) -> dict:
    ids = set(entry_ids)
    errata_rows: list[dict] = []
    for r in errata:
        if not (ids & set(r.get("benchmark_ids") or [])):
            continue
        row = _errata_row(r, repo_url)
        if payload_index and row["root_cause"] and has_token_overlap(row["root_cause"], payload_index):
            row["root_cause"] = ""
            row["root_cause_redacted"] = True
        errata_rows.append(row)
    return {
        "errata": errata_rows,
        "acceleration": [_accel_row(r, repo_url) for r in accel if ids & set(r.get("benchmark_ids") or [])],
        "global_acceleration": [
            {"id": r["id"], "title": r.get("title"), "measured_speedup": r.get("measured_speedup"),
             "verified_at": r.get("verified_at")}
            for r in accel if ledgers.GLOBAL_TARGET in (r.get("benchmark_ids") or [])
        ],
    }

def _entry_detail(r: dict, cat: dict | None) -> dict:
    cat = cat or {}
    clean_tested = [
        {**m, "model": _public_model_label(m.get("model"))}
        if isinstance(m, dict) and m.get("model")
        else m
        for m in (r.get("tested_models") or [])
    ]
    clean_models = [_public_model_label(m) for m in (r.get("models") or []) if _public_model_label(m)]
    clean_judge = _public_model_label(r.get("judge")) or None
    return {
        "id": r["benchmark_id"],
        "kind": r["task_kind"],
        "provenance": r.get("provenance"),
        "area": r.get("area"),
        "tasks": r.get("tasks"),
        "state": r["state"],
        "reasons": r.get("reasons") or [],
        "level": r["level"],
        "coverage": r["coverage"],
        "tested": r.get("tasks_tested") or 0,
        "tested_models": clean_tested,
        "certified_at": r.get("certified_at"),
        "models": clean_models,
        "judge": clean_judge,
        "license": r.get("license"),
        "license_class": r.get("license_class") or "unknown",
        "tracked": bool(r.get("tracked")),
        "smoke": r.get("smoke"),
        "upstream": _normalize_upstream(cat.get("upstream")),
        "revision": cat.get("revision"),
        "selection": cat.get("selection"),
    }

def _status_pill_for(
    *,
    stage: str,
    rung: str,
    audited: bool,
    active: int,
    disputed: int,
) -> dict[str, str]:
    """One concise hero status pill replacing the 6-stage lifecycle rail on detail pages."""
    if stage != "onboarded":
        tone = "amber" if rung == "blocked" else "slate"
        return {
            "zh": RUNG_LABELS["zh"].get(rung, rung),
            "en": RUNG_LABELS["en"].get(rung, rung),
            "tone": tone,
        }
    if audited:
        if active > 0:
            zh = f"已审计 · {active} 题 SOTA-Fail" + (f" · {disputed} 争议" if disputed else "")
            en = f"Audited · {active} SOTA-Fail" + (f" · {disputed} disputed" if disputed else "")
            return {"zh": zh, "en": en, "tone": "rose"}
        if disputed > 0:
            return {
                "zh": f"已审计 · 无 SOTA-Fail · {disputed} 争议",
                "en": f"Audited · 0 SOTA-Fail · {disputed} disputed",
                "tone": "amber",
            }
        return {"zh": "已审计 · 无 SOTA-Fail", "en": "Audited · 0 SOTA-Fail", "tone": "emerald"}
    if rung == "certified":
        return {"zh": "已认证", "en": "Certified", "tone": "emerald"}
    if rung == "blocked":
        return {"zh": "受阻", "en": "Blocked", "tone": "amber"}
    return {
        "zh": RUNG_LABELS["zh"].get(rung, rung),
        "en": RUNG_LABELS["en"].get(rung, rung),
        "tone": "slate",
    }

def _empty_reason_for(
    *,
    stage: str,
    tested: int,
    active: int,
    disputed: int,
    audits: list[dict[str, Any]],
) -> dict[str, str] | None:
    """Honest one-line explanation shown when a benchmark has 0 active SOTA-Fail tasks."""
    if active > 0:
        return None
    if stage != "onboarded":
        return {
            "zh": "本基准尚未完成接入与模型评测，暂无 SOTA-Fail 题。",
            "en": "This benchmark is tracked and not yet onboarded or evaluated, so it has no SOTA-Fail tasks.",
        }
    if audits:
        strict_fails = sum(int(a.get("strict_dual_gate_fails") or 0) for a in audits)
        excluded = sum(int(a.get("excluded") or 0) for a in audits)
        cls_totals = Counter()
        for a in audits:
            ex_cls = a.get("excluded_by_class")
            if isinstance(ex_cls, dict):
                for ck, cv in ex_cls.items():
                    cls_totals[ck] += int(cv or 0)
        if strict_fails == 0 and disputed == 0:
            return {
                "zh": "本基准已完成双门 0%-FN 审计，未发现双前沿模型共同失败题，暂无 SOTA-Fail 题。",
                "en": "0%-FN dual-gate audit complete with zero unanimous frontier failures, so no SOTA-Fail tasks remain.",
            }
        trunc = cls_totals.get("truncation", 0)
        if trunc > 0 and trunc == excluded and disputed == 0:
            return {
                "zh": f"本基准暂无 SOTA-Fail 题 · {trunc} 道双门共同失败均因输出截断被排除，未计入有效能力题。",
                "en": f"No SOTA-Fail tasks · all {trunc} dual-gate failures were excluded for output truncation.",
            }
        zh_parts: list[str] = []
        en_parts: list[str] = []
        class_labels = [
            ("truncation", "输出截断", "output truncation"),
            ("upstream_defect", "上游题目缺陷", "upstream task defects"),
            ("grader", "评分器或裁判假阴性", "grader or judge false negatives"),
            ("extraction", "答案抽取偏差", "answer-extraction mismatches"),
            ("environment", "环境或超时异常", "environment or timeout errors"),
        ]
        for key, zh_lbl, en_lbl in class_labels:
            cnt = cls_totals.get(key, 0)
            if cnt > 0:
                zh_parts.append(f"{cnt} 道{zh_lbl}")
                en_parts.append(f"{cnt} {en_lbl}")
        if disputed > 0 and not cls_totals.get("upstream_defect"):
            zh_parts.append(f"{disputed} 道争议坏题")
            en_parts.append(f"{disputed} disputed defects")
        if zh_parts:
            return {
                "zh": f"本基准暂无有效 SOTA-Fail 题 · {strict_fails} 道双门共同失败经 0%-FN 核查均被排除：{'、'.join(zh_parts)}。",
                "en": f"No active SOTA-Fail tasks · all {strict_fails} dual-gate failures were excluded in 0%-FN audit: {', '.join(en_parts)}.",
            }
        return {
            "zh": f"本基准暂无有效 SOTA-Fail 题 · {strict_fails} 道双门共同失败经 0%-FN 核查均未确认属于真实能力短板。",
            "en": f"No active SOTA-Fail tasks · none of the {strict_fails} dual-gate failures were confirmed as capability failures in 0%-FN audit.",
        }
    if tested > 0:
        return {
            "zh": "本基准已完成覆盖率评测，尚未进入冻结双门 0%-FN 筛题审计。",
            "en": "Coverage evaluation is recorded, pending frozen dual-gate 0%-FN screening and audit.",
        }
    return {
        "zh": "本基准已接入并等待冻结双门面板评测，暂无 SOTA-Fail 题。",
        "en": "Onboarded and awaiting frozen dual-gate panel evaluation, so no SOTA-Fail tasks yet.",
    }

def build_benchmark_detail_bundles(
    status: list[dict],
    catalog: list[dict],
    lifecycle_zh: dict,
    lifecycle_en: dict,
    inv_groups_zh: list[dict],
    inv_groups_en: list[dict],
    *,
    workers: dict[str, list[dict]] | None = None,
    entries: list[dict] | None = None,
    capabilities: dict | None = None,
    accel: list[dict] | None = None,
    errata: list[dict] | None = None,
    sota: dict | None = None,
    generated_at: str | None = None,
    repo_head: str | None = None,
    repo_url: str | None = None,
    root: Path | None = None,
    leak_scan: Any = None,
) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
    """Build v3 slim core benchmark details + lazy ``.protocol.json`` and ``.engineering.json`` siblings.

    Returns ``(cores, protocols, engineerings)`` keyed by benchmark family id.
    """
    del capabilities  # 6-layer hooks catalog lives in overview feed only (v3 drops per-benchmark recipe)
    base = Path(root if root is not None else REPO_ROOT)
    status_by_id = {r["benchmark_id"]: r for r in status}
    cat_by_id = {c["benchmark_id"]: c for c in catalog}
    raw_by_id = {e["benchmark_id"]: e for e in (entries or []) if isinstance(e, dict) and e.get("benchmark_id")}
    workers = workers or {}
    accel = list(accel or [])
    errata = list(errata or [])
    now = generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    repo = repo_url if repo_url is not None else _repo_url(base)
    entry_cells = _entry_lifecycles(status, accel, sota)
    provenance = {"generated_at": now, "repo_head": repo_head, "feeds_version": FEEDS_VERSION}
    global_accel_count = sum(1 for r in accel if ledgers.GLOBAL_TARGET in (r.get("benchmark_ids") or []))
    sota_benches = (sota or {}).get("benchmarks") or {}
    sota_tasks_map = (sota or {}).get("tasks") or {}

    def pick_entries(ids: list[str] | None) -> list[dict]:
        return [_entry_detail(status_by_id[i], cat_by_id.get(i)) for i in (ids or []) if i in status_by_id]

    def pick_status(ids: list[str] | None) -> list[dict]:
        return [status_by_id[i] for i in (ids or []) if i in status_by_id]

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

    def _best_kpi(screening_block: dict) -> dict | None:
        per_model = (screening_block.get("coverage") or {}).get("per_model") or []
        rated = [m for m in per_model if int(m.get("tasks") or 0) > 0]
        if not rated:
            return None
        best = max(rated, key=lambda m: (m["passed"] / m["tasks"], m["tasks"], m["model"]))
        return {
            "model": best["model"],
            "rate": round(best["passed"] / best["tasks"], 4),
            "passed": int(best["passed"]),
            "n": int(best["tasks"]),
            "ci95": _wilson_ci95(int(best["passed"]), int(best["tasks"])),
        }

    en_inv_by_id = {
        b["id"]: (b, g)
        for g in inv_groups_en
        for b in g.get("items") or []
        if b.get("status") == "integrated"
    }
    en_trk_by_id = {i["id"]: i for i in lifecycle_en.get("items") or []}

    cores: dict[str, dict] = {}
    protocol_docs: dict[str, dict] = {}
    engineering_docs: dict[str, dict] = {}

    def _build_family(
        *,
        bid: str,
        name_zh: str,
        name_en: str,
        integrated: bool,
        tier: str,
        area: str,
        year: Any,
        stage: str,
        rung: str,
        blocker_zh: dict | None,
        blocker_en: dict | None,
        note_zh: str,
        note_en: str,
        ids: list[str],
        own: list[dict],
        own_status: list[dict],
        raw_own: list[dict],
        tasks: int | None,
        tested: int,
        license_: str | None,
        license_class: str,
        fallback_upstream: str | None = None,
        fallback_location: str | None = None,
        catalog_for_workers: list[str] | None = None,
    ) -> None:
        counted = [i for i in ids if i in entry_cells] if integrated else []
        own_ids = ids if integrated else []
        stages = family_lifecycle([entry_cells[i] for i in counted]) if counted else _empty_lifecycle()
        family_payload_index: set[int] = set()
        protocols: list[dict[str, Any]] = []
        if integrated:
            for raw_ent in raw_own:
                cid = str(raw_ent.get("benchmark_id") or "")
                tpath = board._resolve_tasks_file(base, raw_ent)
                is_local = bool(tpath is not None and tpath.is_file())
                strings, pkeys = _iter_task_strings(tpath) if is_local else ([], set())
                pidx = build_token_ngram_index(strings) if strings else set()
                family_payload_index.update(pidx)
                cert_rec = _c._load_json_dict(base / board.RECORDS / f"{cid}.json") if cid else None
                src_json = _c._load_json_dict(base / raw_ent["source"]) if raw_ent.get("source") else None
                st_row = status_by_id.get(cid) or {}
                ent_lc = str(st_row.get("license_class") or license_class)
                protocols.append(
                    build_protocol(
                        raw_ent,
                        cert_rec,
                        src_json,
                        tpath,
                        ent_lc,
                        root=base,
                        leak_scan=leak_scan,
                        errata_recs=errata,
                        payload_index=pidx,
                        payload_keys=pkeys,
                        local_available=is_local,
                    )
                )
            if family_payload_index:
                for ent_row in own:
                    sel = ent_row.get("selection")
                    if isinstance(sel, str) and sel and has_token_overlap(sel, family_payload_index):
                        ent_row["selection"] = None

        taxonomy = _compute_family_taxonomy(
            stage=stage,
            rung=rung,
            blocker_reason=blocker_zh,
            tasks=tasks if isinstance(tasks, int) else None,
            tested=tested,
            entry_ids=own_ids,
            own_status=own_status if integrated else [],
            raw_own=raw_own if integrated else [],
            errata=errata,
            sota=sota,
        )
        ident_full = _identity_block(
            tier,
            license_,
            license_class,
            raw_own if integrated else [],
            [cat_by_id[i] for i in own_ids if i in cat_by_id],
            fallback_upstream=fallback_upstream,
            fallback_location=fallback_location,
            payload_index=family_payload_index or None,
        )
        full_cli = _build_cli(own_ids, raw_own) if integrated else None
        screening = _screening_block(own_status if integrated else [], own_ids, sota)
        ledger = _ledger_block(own_ids, accel, errata, repo, payload_index=family_payload_index or None)

        # Build ShowcaseTask rows for this family (ordered active -> graduated -> disputed -> retired)
        family_sota_rows: list[dict[str, Any]] = []
        for cid in own_ids:
            st_row = status_by_id.get(cid) or {}
            cat_row = cat_by_id.get(cid) or {}
            raw_row = raw_by_id.get(cid) or {}
            tracked = raw_row.get("_upstream") or {}
            up_url = (
                _normalize_upstream(cat_row.get("upstream"))
                or _normalize_upstream(tracked.get("location"))
                or _normalize_upstream(fallback_upstream)
            )
            lic_spdx = st_row.get("license") or cat_row.get("license") or license_
            lic_cls = str(st_row.get("license_class") or license_class or "unknown")
            bench_snap = sota_benches.get(cid) if isinstance(sota_benches.get(cid), dict) else None
            for r in sota_tasks_map.get(cid) or []:
                if r.get("status") not in PUBLIC_SOTA_STATES:
                    continue
                family_sota_rows.append(
                    _showcase_task_row(
                        r,
                        family_id=bid,
                        area=area,
                        license_spdx=lic_spdx,
                        license_class=lic_cls,
                        upstream_url=up_url,
                        bench_snap=bench_snap,
                    )
                )
        family_sota_rows.sort(
            key=lambda r: (_SHOWCASE_STATUS_ORDER.get(r["status"], 9), r["task_id"])
        )
        active_n = sum(1 for r in family_sota_rows if r["status"] == "active")
        grad_n = sum(1 for r in family_sota_rows if r["status"] == "graduated")
        disp_n = sum(1 for r in family_sota_rows if r["status"] == "disputed")
        retired_n = sum(1 for r in family_sota_rows if r["status"] == "retired")
        audits = [
            (sota_benches.get(cid) or {}).get("audit")
            for cid in own_ids
            if isinstance((sota_benches.get(cid) or {}).get("audit"), dict)
        ]
        cand_n = sum(int(a.get("pending_candidates") or 0) for a in audits)
        audited = bool((stages.get("audited") or {}).get("reached")) or bool(audits)

        up_full = ident_full.get("upstream") if isinstance(ident_full.get("upstream"), dict) else None
        lean_upstream = (
            {"url": up_full.get("url"), "revision_short": up_full.get("revision_short")}
            if up_full and (up_full.get("url") or up_full.get("revision_short"))
            else None
        )
        lean_blocker = (
            {
                "zh": str(blocker_zh.get("detail") or blocker_zh.get("label") or ""),
                "en": str((blocker_en or blocker_zh).get("detail") or (blocker_en or blocker_zh).get("label") or ""),
            }
            if isinstance(blocker_zh, dict)
            else None
        )
        has_protocol = bool(integrated and (protocols or full_cli))
        has_engineering = bool(integrated)

        cores[bid] = {
            "schema": DETAIL_SCHEMA_V3,
            "id": bid,
            "name": name_zh,
            "name_i18n": {"zh": name_zh, "en": name_en},
            "tier": tier,
            "area": area,
            "year": year,
            "stage": stage,
            "rung": rung,
            "entry_ids": own_ids,
            "status_pill": _status_pill_for(
                stage=stage, rung=rung, audited=audited, active=active_n, disputed=disp_n
            ),
            "identity": {
                "note": {"zh": note_zh, "en": note_en},
                "upstream": lean_upstream,
                "license": {
                    "spdx": ident_full.get("license"),
                    "class": ident_full.get("license_class"),
                    "pointer_only": bool(ident_full.get("pointer_only")),
                },
                "blocker": lean_blocker,
            },
            "kpis": {
                "tasks": tasks,
                "tested": tested,
                "best": _best_kpi(screening) if integrated else None,
                "sota": {
                    "active": active_n,
                    "candidate": cand_n,
                    "disputed": disp_n,
                    "graduated": grad_n,
                },
                "errata": len(ledger["errata"]),
            },
            "featured_tasks": family_sota_rows[:6],
            "featured_total": {"active": active_n, "graduated": grad_n, "disputed": disp_n},
            "empty_reason": _empty_reason_for(
                stage=stage, tested=tested, active=active_n, disputed=disp_n, audits=audits
            ),
            "cli_run": (full_cli or {}).get("run") if integrated else None,
            "console_cmd": f"dynbench data pull --select {' '.join(own_ids)} && dynbench console" if integrated and own_ids else None,
            "has_protocol": has_protocol,
            "has_engineering": has_engineering,
            "provenance": provenance,
            "outcome_taxonomy": taxonomy,
        }

        if has_protocol:
            protocol_docs[bid] = {
                "schema": DETAIL_PROTOCOL_SCHEMA,
                "id": bid,
                "entry_ids": own_ids,
                "protocol": protocols,
                "cli": full_cli,
                "selection": ident_full.get("selection"),
                "provenance": provenance,
            }
        if has_engineering:
            raw_sota_rows = [r for cid in counted for r in sota_tasks_map.get(cid) or []]
            engineering_docs[bid] = {
                "schema": DETAIL_ENGINEERING_SCHEMA,
                "id": bid,
                "entry_ids": own_ids,
                "errata": ledger["errata"],
                "acceleration": ledger["acceleration"],
                "global_accel_count": global_accel_count,
                "lifecycle": {
                    "stages": stages,
                    "furthest": lifecycle_furthest(stages),
                    "mask": lifecycle_mask(stages),
                },
                "entries": own,
                "workers": worker_refs(bid, *(catalog_for_workers or [])),
                "screening": screening,
                "evolution": {
                    "published": bool((sota or {}).get("published")),
                    "km": km_survival(raw_sota_rows, now=now) if raw_sota_rows else None,
                    "tasks_file": f"{bid}.tasks.json" if raw_sota_rows else None,
                    "summary": {
                        "open": active_n,
                        "graduated": grad_n,
                        "disputed": disp_n,
                        "retired": retired_n,
                    },
                },
                "provenance": provenance,
            }

    for g_zh in inv_groups_zh:
        for b_zh in g_zh.get("items") or []:
            if b_zh.get("status") != "integrated":
                continue
            bid = b_zh["id"]
            b_en, g_en = en_inv_by_id.get(bid, (b_zh, g_zh))
            own = pick_entries(b_zh.get("catalog"))
            own_status = pick_status(b_zh.get("catalog"))
            raw_own = pick_raw(b_zh.get("catalog"))
            tasks = sum(int(e.get("tasks") or 0) for e in own) or b_zh.get("tasks") or None
            tested = sum(min(int(e.get("tested") or 0), int(e.get("tasks") or e.get("tested") or 0)) for e in own)
            rung, blocker_zh = _derive_onboarded_rung(bid, own_status, raw_own, "zh")
            _, blocker_en = _derive_onboarded_rung(bid, own_status, raw_own, "en")
            _build_family(
                bid=bid,
                name_zh=b_zh["name"],
                name_en=b_en["name"],
                integrated=True,
                tier=_tier_of(b_zh, "T1"),
                area=g_zh.get("id") or (own[0]["area"] if own else "knowledge") or "knowledge",
                year=b_zh.get("year"),
                stage="onboarded",
                rung=rung,
                blocker_zh=blocker_zh,
                blocker_en=blocker_en,
                note_zh=_clean_prose(b_zh.get("note") or g_zh.get("summary") or ""),
                note_en=_clean_prose(b_en.get("note") or g_en.get("summary") or ""),
                ids=[e["id"] for e in own],
                own=own,
                own_status=own_status,
                raw_own=raw_own,
                tasks=tasks,
                tested=tested,
                license_=own[0]["license"] if own else None,
                license_class=_primary_license_class(own),
                fallback_upstream=b_zh.get("upstream"),
                catalog_for_workers=b_zh.get("catalog"),
            )

    for i_zh in lifecycle_zh.get("items") or []:
        bid = i_zh["id"]
        i_en = en_trk_by_id.get(bid, i_zh)
        own = pick_entries(i_zh.get("catalog"))
        rung, blocker_zh = _derive_tracked_rung(i_zh, "zh")
        _, blocker_en = _derive_tracked_rung(i_en, "en")
        lic = i_zh.get("license")
        _build_family(
            bid=bid,
            name_zh=i_zh["name"],
            name_en=i_en["name"],
            integrated=False,
            tier=_tier_of(i_zh, "T2"),
            area=i_zh["area"],
            year=i_zh.get("year"),
            stage=i_zh["stage"],
            rung=rung,
            blocker_zh=blocker_zh,
            blocker_en=blocker_en,
            note_zh=_clean_prose(i_zh.get("note") or ""),
            note_en=_clean_prose(i_en.get("note") or ""),
            ids=[e["id"] for e in own],
            own=own,
            own_status=pick_status(i_zh.get("catalog")),
            raw_own=pick_raw(i_zh.get("catalog")),
            tasks=i_zh.get("tasks"),
            tested=0,
            license_=lic,
            license_class=board.license_bucket(lic) if lic else (_primary_license_class(own) if own else "unknown"),
            fallback_upstream=i_zh.get("upstream"),
            fallback_location=i_zh.get("location"),
            catalog_for_workers=i_zh.get("catalog"),
        )

    return cores, protocol_docs, engineering_docs

def build_benchmark_details(
    status: list[dict],
    catalog: list[dict],
    lifecycle_zh: dict,
    lifecycle_en: dict,
    inv_groups_zh: list[dict],
    inv_groups_en: list[dict],
    *,
    workers: dict[str, list[dict]] | None = None,
    entries: list[dict] | None = None,
    capabilities: dict | None = None,
    accel: list[dict] | None = None,
    errata: list[dict] | None = None,
    sota: dict | None = None,
    generated_at: str | None = None,
    repo_head: str | None = None,
    repo_url: str | None = None,
    root: Path | None = None,
    leak_scan: Any = None,
) -> dict[str, dict]:
    """Per-benchmark slim core detail payloads (``benchmarks/<id>.json``, schema ``dynbench-benchmark-detail/v3``)."""
    cores, _, _ = build_benchmark_detail_bundles(
        status,
        catalog,
        lifecycle_zh,
        lifecycle_en,
        inv_groups_zh,
        inv_groups_en,
        workers=workers,
        entries=entries,
        capabilities=capabilities,
        accel=accel,
        errata=errata,
        sota=sota,
        generated_at=generated_at,
        repo_head=repo_head,
        repo_url=repo_url,
        root=root,
        leak_scan=leak_scan,
    )
    return cores
