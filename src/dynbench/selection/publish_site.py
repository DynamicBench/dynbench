"""Maintainer-gated public SOTA snapshot generator for the static site (``dynbench sota publish-site``).

Reads the local sharded dynamic state machine (``.local/sota-state``) plus optional screening, 0%-FN audit,
frozen-panel, and staged HF bundle manifests, and writes a strictly pointer-only public snapshot under
``--output`` (typically ``results/sota/``):

- ``<output>/summary.json``            (schema ``dynbench-public-sota/v1``)
- ``<output>/tasks/<catalog_id>.jsonl`` (non-candidate pointer rows only, sharded by catalog id)

Guarantees:
- **Zero model calls** and **read-only** on ``--sota-state-dir``.
- **G4 (candidate exclusion & pointer whitelist)**: ``status == "candidate"`` rows are NEVER written; every
  output row is validated against ``feeds.PUBLIC_SOTA_TASK_KEYS`` and ``ledgers.check_payload_keys``.
- **G6 (model anonymization)**: ``first_solver`` passes through ``feeds._public_model_label``.
- **Leak check**: every written file passes ``hf_export.scan_text_for_leaks``.
- **Maintainer gate**: only writes local files; never commits, pushes, approves reviews, or uploads.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from ..benchmarks import feeds, ledgers
from ..core.io import file_digest, utc_now, write_text_atomic
from ..publishing import hf_export
from . import frozen_panel as frozen_mod
from .dynamic_state import STATE_SCHEMA, SotaDynamicState, _safe_shard_name


def _read_json(path: Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def _classify_exclusion(item: dict[str, Any]) -> str:
    """Bucket a ``sota verify`` / audit flagged item into one of the 5 public exclusion classes."""
    reasons = " ".join(
        str(x)
        for x in (
            item.get("root_cause_code") or "",
            item.get("reason") or "",
            item.get("category") or "",
            *(item.get("flags") or []),
            *(item.get("reasons") or []),
            *(item.get("flag_reasons") or []),
        )
    ).lower()
    if "truncat" in reasons or "token" in reasons or "max_turns" in reasons:
        return "truncation"
    if "extract" in reasons or "format" in reasons or "regex" in reasons:
        return "extraction"
    if (
        "upstream" in reasons
        or "defect" in reasons
        or "ambig" in reasons
        or "wrong_gold" in reasons
        or "wrong_gt" in reasons
        or "bad_answer" in reasons
        or "probabilistic" in reasons
        or "contradictory" in reasons
        or "unsatisfiable" in reasons
        or "csv" in reasons
    ):
        return "upstream_defect"
    if (
        "env" in reasons
        or "oom" in reasons
        or "timeout" in reasons
        or "infra" in reasons
        or "unscored" in reasons
        or "missing_binary" in reasons
        or "ro_fs" in reasons
        or "network" in reasons
        or "sandbox" in reasons
        or "harness_collision" in reasons
    ):
        return "environment"
    return "grader"


def _benchmark_areas(root: Path | None) -> dict[str, str]:
    if root is None:
        return {}
    inv_path = Path(root) / "configs" / "inventory.json"
    if not inv_path.is_file():
        return {}
    try:
        inv = json.loads(inv_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, str] = {}
    for group in inv.get("benchmarks") or []:
        area = str(group.get("id") or "")
        for item in group.get("items") or []:
            for cid in item.get("catalog") or []:
                if area:
                    out[str(cid)] = area
    return out


def publish_site_snapshot(
    sota_state_dir: Path,
    *,
    output_dir: Path,
    frozen_panel: Path | None = None,
    screen_path: Path | None = None,
    verify_path: Path | None = None,
    audit_summary_path: Path | None = None,
    hf_bundle_manifest: Path | None = None,
    root: Path | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Generate sanitized pointer-only ``results/sota/`` files for maintainer review and commit."""
    state_root = Path(sota_state_dir)
    if not state_root.is_dir():
        raise FileNotFoundError(f"SOTA state directory not found: {state_root}")

    now = generated_at or utc_now()
    mgr = SotaDynamicState(state_root)
    tasks = mgr.load_tasks()
    events = mgr.load_events()

    # Index lifecycle events per canonical key (read-only)
    first_active_at: dict[str, str] = {}
    grad_events: dict[str, dict[str, Any]] = {}
    events_by_id: dict[str, dict[str, Any]] = {}
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_id = ev.get("event_id")
        if isinstance(ev_id, str):
            events_by_id[ev_id] = ev
        key = str(ev.get("canonical_key") or "")
        if not key:
            continue
        kind = ev.get("event")
        ts = ev.get("timestamp")
        if kind == "review" and ev.get("to_status") == "active" and isinstance(ts, str):
            if key not in first_active_at or ts < first_active_at[key]:
                first_active_at[key] = ts
        elif kind == "graduate":
            grad_events[key] = ev

    area_map = _benchmark_areas(root)
    by_bench: dict[str, list[dict[str, Any]]] = defaultdict(list)
    pending_by_bid: Counter[str] = Counter()
    disputed_by_bid: Counter[str] = Counter()
    live_by_bid: Counter[str] = Counter()
    state_bids: set[str] = set()
    excluded_candidates = 0
    published_count = 0

    for key, rec in sorted(tasks.items()):
        status = str(rec.get("status") or "")
        bid = str(rec.get("benchmark_id") or "")
        if bid:
            state_bids.add(bid)
        if status == "candidate":
            excluded_candidates += 1
            if bid:
                pending_by_bid[bid] += 1
            continue
        if status not in feeds.PUBLIC_SOTA_STATES:
            raise ValueError(f"{key}: unsupported status {status!r} for public SOTA snapshot")

        tid = str(rec.get("task_id") or "")
        rev = str(rec.get("revision_hash") or "")
        activated_at = first_active_at.get(key) or rec.get("activated_at") or rec.get("entered_at") or now

        if status == "disputed" and bid:
            disputed_by_bid[bid] += 1
        elif status in ("active", "graduated") and bid:
            live_by_bid[bid] += 1

        graduated_at: str | None = None
        first_solver: str | None = None
        confirm_passes: int | None = None
        if status == "graduated":
            gev = events_by_id.get(str(rec.get("graduation_event_id") or "")) or grad_events.get(key)
            if isinstance(gev, dict):
                graduated_at = gev.get("timestamp") if isinstance(gev.get("timestamp"), str) else rec.get("updated_at")
                cp = gev.get("confirm_passes")
                if isinstance(cp, int):
                    confirm_passes = cp
                solvers = gev.get("solvers") or []
                if solvers and isinstance(solvers[0], dict):
                    raw_solver = solvers[0].get("model_config_id")
                    first_solver = feeds._public_model_label(raw_solver) or None
            else:
                graduated_at = rec.get("updated_at")

        pub_row: dict[str, Any] = {
            "canonical_key": key,
            "benchmark_id": bid,
            "task_id": tid,
            "revision_hash": rev,
            "status": status,
            "activated_at": activated_at,
            "graduated_at": graduated_at,
            "first_solver": first_solver,
            "confirm_passes": confirm_passes,
            "failure_category": str(rec.get("failure_category") or "capability"),
            "area": area_map.get(bid) or rec.get("area"),
            "review_ref": rec.get("review_ref"),
        }
        # Strict G4 whitelist + G2 raw-payload key check
        extra = sorted(set(pub_row) - feeds.PUBLIC_SOTA_TASK_KEYS)
        if extra:
            raise ValueError(f"{key}: non-whitelisted keys {extra}")
        ledgers.check_payload_keys(pub_row, table=f"results/sota/tasks/{bid}.jsonl")
        by_bench[bid].append(pub_row)
        published_count += 1

    # Build source provenance (strictly whitelisted keys per PUBLIC_SOTA_SOURCE_KEYS)
    panel_fp: str | None = None
    panel_size: int | None = None
    min_attempts: int | None = None
    if frozen_panel is not None:
        panel_doc = frozen_mod.load_panel(Path(frozen_panel))
        panel_fp = str(panel_doc.get("panel_hash") or "")[:16] or None
        panel_size = len(panel_doc.get("members") or [])
        min_attempts = int(panel_doc.get("min_attempts") or 1)

    hf_bundle_info: dict[str, Any] | None = None
    hf_archived_at: str | None = None
    if hf_bundle_manifest is not None:
        mp = Path(hf_bundle_manifest)
        mdoc = _read_json(mp)
        hf_archived_at = str(mdoc.get("generated_at") or mdoc.get("exported_at") or now)
        tables_summary: dict[str, int] = {}
        for tname, tinfo in sorted((mdoc.get("tables") or {}).items()):
            if isinstance(tinfo, dict) and isinstance(tinfo.get("row_count"), int):
                tables_summary[str(tname)] = int(tinfo["row_count"])
        hf_bundle_info = {
            "exported_at": hf_archived_at,
            "manifest_sha256": file_digest(mp)[:16],
        }
        if tables_summary:
            hf_bundle_info["tables"] = tables_summary

    benchmarks_summary: dict[str, dict[str, Any]] = {}

    # Optional --screen report
    if screen_path is not None:
        sdoc = _read_json(Path(screen_path))
        screened_at = str(sdoc.get("generated_at") or now)
        if panel_size is None and isinstance(sdoc.get("panel"), list):
            panel_size = len(sdoc["panel"])
        if min_attempts is None and isinstance(sdoc.get("min_attempts"), int):
            min_attempts = sdoc["min_attempts"]
        for card in sdoc.get("scorecards") or []:
            if not isinstance(card, dict) or not card.get("benchmark_id"):
                continue
            bid = str(card["benchmark_id"])
            scored_attempts = int(card.get("scored") or 0)
            passed_attempts = int(card.get("passed") or 0)
            failed_attempts = max(0, scored_attempts - passed_attempts)
            tasks_n = int(card.get("tasks") or 0)
            incomplete = int(card.get("incomplete_panel") or 0)
            scored_tasks = max(0, tasks_n - incomplete)
            unscored_tasks = min(max(0, incomplete), tasks_n)
            benchmarks_summary.setdefault(bid, {})["screening"] = {
                "tasks_total": tasks_n,
                "scored": scored_tasks,
                "panel_screened": scored_tasks,
                "passed": passed_attempts,
                "failed": failed_attempts,
                "unscored": unscored_tasks,
                "common_fail": int(card.get("candidates") or 0),
                "screened_at": screened_at,
            }

    # Optional --verify report
    if verify_path is not None:
        vdoc = _read_json(Path(verify_path))
        audited_at = str(vdoc.get("generated_at") or now)
        ver_by_bid: Counter[str] = Counter()
        flag_by_bid: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in vdoc.get("verified_candidates") or []:
            if isinstance(item, dict) and item.get("benchmark_id"):
                ver_by_bid[str(item["benchmark_id"])] += 1
        for item in vdoc.get("flagged_for_audit") or []:
            if isinstance(item, dict) and item.get("benchmark_id"):
                flag_by_bid[str(item["benchmark_id"])].append(item)
        for bid in sorted(set(ver_by_bid) | set(flag_by_bid)):
            flags = flag_by_bid.get(bid) or []
            classes = {"extraction": 0, "grader": 0, "environment": 0, "upstream_defect": 0, "truncation": 0}
            for item in flags:
                classes[_classify_exclusion(item)] += 1
            benchmarks_summary.setdefault(bid, {})["audit"] = {
                "verified": ver_by_bid.get(bid, 0),
                "suspect": len(flags),
                "excluded": len(flags),
                "excluded_by_class": classes,
                "audited_at": audited_at,
            }

    # Optional --audit-summary / --confirmed-all report (pointer-only aggregate counts, zero candidate IDs)
    if audit_summary_path is not None:
        adoc = _read_json(Path(audit_summary_path))
        audited_at = str(adoc.get("generated_at_utc") or adoc.get("generated_at") or now)
        flag_by_bid = defaultdict(list)
        for item in adoc.get("flagged_for_audit") or []:
            if isinstance(item, dict) and item.get("benchmark_id"):
                flag_by_bid[str(item["benchmark_id"])].append(item)
        per_bench = adoc.get("per_benchmark") if isinstance(adoc.get("per_benchmark"), dict) else {}
        for bid, info in sorted(per_bench.items()):
            if not isinstance(info, dict):
                continue
            bid_s = str(bid)
            dataset_tasks = int(info.get("dataset_tasks") or 0)
            strict_fails = int(info.get("strict_dual_gate_fails") or 0)
            confirmed_0fn = int(info.get("confirmed_0fn_count") or 0)
            excluded_n = int(info.get("excluded_count") or 0)
            unscored_retry = int(info.get("unscored_retry_count") or 0)
            disputed_n = max(int(info.get("disputed_after_deep_reverify") or 0), disputed_by_bid.get(bid_s, 0))
            if tasks and bid_s in state_bids:
                pending_n = pending_by_bid.get(bid_s, 0)
            else:
                pending_n = max(0, confirmed_0fn - live_by_bid.get(bid_s, 0))
            flags = flag_by_bid.get(bid_s) or []
            prev_audit = (benchmarks_summary.get(bid_s) or {}).get("audit")
            prev_classes = prev_audit.get("excluded_by_class") if isinstance(prev_audit, dict) else None
            classes = {"extraction": 0, "grader": 0, "environment": 0, "upstream_defect": 0, "truncation": 0}
            if flags:
                for item in flags:
                    classes[_classify_exclusion(item)] += 1
                if isinstance(prev_classes, dict):
                    for cls_key in classes:
                        classes[cls_key] = max(classes[cls_key], int(prev_classes.get(cls_key) or 0))
            elif isinstance(prev_classes, dict):
                for cls_key in classes:
                    classes[cls_key] = int(prev_classes.get(cls_key) or 0)
            benchmarks_summary.setdefault(bid_s, {})["audit"] = {
                "audited_tasks": dataset_tasks,
                "strict_dual_gate_fails": strict_fails,
                "verified": confirmed_0fn,
                "pending_candidates": pending_n,
                "suspect": excluded_n,
                "excluded": excluded_n,
                "disputed": disputed_n,
                "unscored_retry": unscored_retry,
                "excluded_by_class": classes,
                "audited_at": audited_at,
            }
            if "screening" not in benchmarks_summary[bid_s]:
                scored_tasks = max(0, dataset_tasks - unscored_retry)
                unscored_tasks = min(max(0, unscored_retry), dataset_tasks)
                benchmarks_summary[bid_s]["screening"] = {
                    "tasks_total": dataset_tasks,
                    "scored": scored_tasks,
                    "panel_screened": scored_tasks,
                    "passed": None,
                    "failed": None,
                    "unscored": unscored_tasks,
                    "common_fail": strict_fails,
                    "screened_at": audited_at,
                }

    # Optional --hf-bundle-manifest -> archive metadata + errata/acceleration cross-reference
    if hf_archived_at is not None:
        errata_by_bid: dict[str, list[str]] = defaultdict(list)
        accel_by_bid: dict[str, list[str]] = defaultdict(list)
        if root is not None:
            for rec in ledgers.load_errata(Path(root), missing_ok=True):
                for cid in rec.get("benchmark_ids") or []:
                    errata_by_bid[str(cid)].append(str(rec["id"]))
            for rec in ledgers.load_acceleration(Path(root), missing_ok=True):
                if not ledgers.accel_counts_for_entry(rec):
                    continue
                for cid in rec.get("benchmark_ids") or []:
                    if str(cid) != ledgers.GLOBAL_TARGET:
                        accel_by_bid[str(cid)].append(str(rec["id"]))
        audited_bids = {bid for bid, bm in benchmarks_summary.items() if bm.get("audit")}
        archived_bids = sorted(set(by_bench) | audited_bids)
        for bid in archived_bids:
            arch: dict[str, Any] = {
                "archived_at": hf_archived_at,
                "errata_ids": sorted(set(errata_by_bid.get(bid) or [])),
            }
            if accel_by_bid.get(bid):
                arch["accel_ids"] = sorted(set(accel_by_bid[bid]))
            if disputed_by_bid.get(bid):
                arch["disputed_tasks"] = disputed_by_bid[bid]
            benchmarks_summary.setdefault(bid, {})["archive"] = arch

    pending_total = sum(
        int((bm.get("audit") or {}).get("pending_candidates") or 0)
        for bm in benchmarks_summary.values()
    )
    pending_benchmarks = sum(
        1 for bm in benchmarks_summary.values()
        if int((bm.get("audit") or {}).get("pending_candidates") or 0) > 0
    )
    if pending_total == 0 and excluded_candidates > 0:
        pending_total = excluded_candidates
        pending_benchmarks = sum(1 for c in pending_by_bid.values() if c > 0)

    summary = {
        "schema": feeds.PUBLIC_SOTA_SCHEMA,
        "generated_at": now,
        "source": {
            "state_schema": STATE_SCHEMA,
            "panel_fingerprint": panel_fp,
            "panel_size": panel_size,
            "min_attempts": min_attempts,
            "hf_bundle": hf_bundle_info,
        },
        "pending_candidates": pending_total,
        "pending_benchmarks": pending_benchmarks,
        "benchmarks": dict(sorted(benchmarks_summary.items())),
    }

    # G2 + Leak scan before writing anything to disk
    ledgers.check_payload_keys(summary, table="results/sota/summary.json")
    summary_text = json.dumps(summary, indent=2, ensure_ascii=False) + "\n"
    summary_leaks = hf_export.scan_text_for_leaks(summary_text, root=root)
    if summary_leaks:
        raise ValueError(f"Privacy/leak check refused results/sota/summary.json: {', '.join(summary_leaks)}")

    serialized_shards: dict[str, str] = {}
    for bid, rows in sorted(by_bench.items()):
        rows.sort(key=lambda r: (str(r.get("activated_at") or ""), str(r.get("task_id") or "")))
        shard_name = _safe_shard_name(bid)
        body = "\n".join(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows) + "\n"
        shard_leaks = hf_export.scan_text_for_leaks(body, root=root)
        if shard_leaks:
            raise ValueError(f"Privacy/leak check refused results/sota/tasks/{shard_name}: {', '.join(shard_leaks)}")
        serialized_shards[shard_name] = body

    # Write atomically and prune stale shards
    out_root = Path(output_dir)
    tasks_out = out_root / "tasks"
    tasks_out.mkdir(parents=True, exist_ok=True)
    write_text_atomic(out_root / "summary.json", summary_text)
    for shard_name, body in serialized_shards.items():
        write_text_atomic(tasks_out / shard_name, body)
    for existing in tasks_out.glob("*.jsonl"):
        if existing.name not in serialized_shards:
            existing.unlink()

    # Round-trip verify with feeds.load_public_sota() (requires parent dir with results/sota or direct check)
    return {
        "schema": feeds.PUBLIC_SOTA_SCHEMA,
        "output_dir": str(out_root),
        "generated_at": now,
        "published_tasks": published_count,
        "excluded_candidates": excluded_candidates,
        "pending_candidates": pending_total,
        "pending_benchmarks": pending_benchmarks,
        "shards": sorted(serialized_shards),
        "benchmarks": sorted(benchmarks_summary),
        "paid_model_calls": 0,
        "committed": False,
        "human_review_required": True,
    }
