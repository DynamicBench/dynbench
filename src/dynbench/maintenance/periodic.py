"""Periodic maintenance auditing and planning across catalog benchmarks, certified records, and SOTA-Fail state.

This module is strictly zero-cost (``paid_model_calls == 0``) and read-only on repository and
state files. It unifies three periodic governance checks that were previously disconnected:

1. **Schema-aware upstream pin & drift coverage** across all ``benchmarks/*/source.json``
   variants (``files``, ``file``/``sha256``, ``asset_file``/``asset_sha256``, ``asset_files``,
   ``upstream_files``, ``parquet_path``/``parquet_sha256``, ``shards``, ``assets``, ``revision``,
   and OCI image digest manifests).
2. **Certified record staleness detection** across ``configs/benchmarks/certified/*.json``
   (SHA-256 fingerprint drift, failed records, age expiry, and T0 inventory gaps).
3. **SOTA-Fail / Evolving dynamic state & budget guard inspection** over ``<state>/sota-state/``
   and ``maintenance.sqlite``, surfacing re-eval schedules while enforcing ``human_review_required``.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..benchmarks.catalog import DEFAULT_CATALOG, entries_dir, load_catalog
from ..benchmarks.certify import RECORDS_DIR, fingerprint
from ..core.contracts import BenchmarkVersion
from ..core.io import file_digest
from ..core.store import AuditStore
from ..discovery.pinned import pins as legacy_pins
from ..discovery.service import WorkQueue, health as observer_health, source_registry

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_REGISTERED_WORK_ADAPTERS = frozenset({"jsonl", "mmlu_pro", "pinned-slice", "composed-on-demand"})

_OCI_PIN_FILE_PAIRS = (
    ("image_digests_file", "image_digests_sha256"),
    ("image_pins_file", "image_pins_sha256"),
    ("base_image_pins", "base_image_pins_sha256"),
)


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _record_file_pin(files: dict[str, str], name: Any, sha: Any) -> None:
    if isinstance(name, str) and name.strip() and _is_sha256(sha):
        files[name.strip()] = sha


def extract_source_pins(root: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """Extract all pinned upstream revisions, file hashes, and OCI image pins from a benchmark entry."""
    source_rel = entry.get("source")
    source_path = (root / source_rel) if source_rel else None
    source: dict[str, Any] = {}
    if source_path and source_path.is_file():
        source = json.loads(source_path.read_text(encoding="utf-8"))

    files: dict[str, str] = {}
    styles: list[str] = []

    # 1. Classic schemas: files: {name: sha256} and file + sha256
    if isinstance(source.get("files"), dict):
        before = len(files)
        for name, sha in source["files"].items():
            _record_file_pin(files, name, sha)
        if len(files) > before:
            styles.append("files")
    if source.get("file") and _is_sha256(source.get("sha256")):
        _record_file_pin(files, source["file"], source["sha256"])
        styles.append("file_sha256")

    # 2. Modern composed/data-recipe schemas
    if source.get("asset_file") and _is_sha256(source.get("asset_sha256")):
        _record_file_pin(files, source["asset_file"], source["asset_sha256"])
        styles.append("asset_file")

    if isinstance(source.get("asset_files"), dict):
        before = len(files)
        for name, sha in source["asset_files"].items():
            _record_file_pin(files, name, sha)
        if len(files) > before:
            styles.append("asset_files")

    if source.get("parquet_path") and _is_sha256(source.get("parquet_sha256")):
        _record_file_pin(files, source["parquet_path"], source["parquet_sha256"])
        styles.append("parquet_path")

    if source.get("media_file") and _is_sha256(source.get("media_sha256")):
        _record_file_pin(files, source["media_file"], source["media_sha256"])
        styles.append("media_file")

    if isinstance(source.get("shards"), list):
        before = len(files)
        for item in source["shards"]:
            if isinstance(item, dict):
                _record_file_pin(files, item.get("relpath") or item.get("path") or item.get("file"), item.get("sha256"))
        if len(files) > before:
            styles.append("shards")

    if isinstance(source.get("upstream_files"), dict):
        before = len(files)
        for key, val in source["upstream_files"].items():
            if _is_sha256(val):
                _record_file_pin(files, key, val)
            elif isinstance(val, dict):
                _record_file_pin(files, val.get("path") or val.get("file"), val.get("sha256"))
        if len(files) > before:
            styles.append("upstream_files")

    assets = source.get("assets")
    if isinstance(assets, dict):
        before = len(files)
        if assets.get("parquet") and _is_sha256(assets.get("parquet_sha256")):
            _record_file_pin(files, assets["parquet"], assets["parquet_sha256"])
        if assets.get("archive") and _is_sha256(assets.get("archive_sha256")):
            _record_file_pin(files, assets["archive"], assets["archive_sha256"])
        if assets.get("file") and _is_sha256(assets.get("sha256")):
            _record_file_pin(files, assets["file"], assets["sha256"])
        for key, val in assets.items():
            if isinstance(val, dict):
                _record_file_pin(files, val.get("path") or val.get("file"), val.get("sha256"))
            elif _is_sha256(val) and not key.endswith("_sha256") and key != "sha256":
                _record_file_pin(files, key, val)
        if len(files) > before:
            styles.append("assets_dict")
    elif isinstance(assets, list):
        before = len(files)
        for item in assets:
            if isinstance(item, dict):
                _record_file_pin(files, item.get("file") or item.get("path") or item.get("relpath"), item.get("sha256"))
        if len(files) > before:
            styles.append("assets_list")

    # 3. Single-file HTTPS sha256 & revision pins
    single_sha256 = None
    for candidate in (source.get("sha256"), source.get("asset_sha256"), source.get("file_sha256")):
        if _is_sha256(candidate):
            single_sha256 = candidate
            break
    if not single_sha256 and isinstance(assets, dict) and _is_sha256(assets.get("sha256")):
        single_sha256 = assets["sha256"]

    revision = entry.get("upstream_commit") or source.get("revision")
    if revision and not styles:
        styles.append("revision_only")

    # 4. OCI / container image pin manifests
    oci_pins: list[dict[str, Any]] = []
    oci_errors: list[str] = []
    for path_key, sha_key in _OCI_PIN_FILE_PAIRS:
        rel = source.get(path_key)
        if not isinstance(rel, str) or not rel.strip():
            continue
        pin_file = root / rel
        expected_sha = source.get(sha_key)
        ok = pin_file.is_file()
        actual_sha = file_digest(pin_file) if ok else None
        if not ok:
            oci_errors.append(f"{path_key} missing: {rel}")
        elif _is_sha256(expected_sha) and actual_sha != expected_sha:
            oci_errors.append(f"{path_key} sha256 mismatch: expected {expected_sha[:12]}, got {str(actual_sha)[:12]}")
            ok = False
        oci_pins.append({"field": path_key, "path": rel, "ok": ok})
    if isinstance(source.get("image_pins"), (dict, list)) and source["image_pins"]:
        oci_pins.append({"field": "image_pins", "inline": True, "ok": True})
    if isinstance(source.get("vm_base_image"), (str, dict)) and source["vm_base_image"]:
        oci_pins.append({"field": "vm_base_image", "inline": True, "ok": True})

    return {
        "revision": revision,
        "files": files,
        "sha256": single_sha256,
        "oci_pins": oci_pins,
        "oci_errors": oci_errors,
        "schema_styles": styles or ["none"],
        "has_pin": bool(revision or files or single_sha256 or oci_pins),
    }


def compare_upstream_observation(
    root: Path,
    entry: dict[str, Any],
    version: BenchmarkVersion,
) -> dict[str, Any]:
    """Compare an observed upstream ``BenchmarkVersion`` against schema-aware pins for ``entry``."""
    pinned = extract_source_pins(root, entry)
    observed_files = version.assets.get("files")

    if "dataset" in version.assets and isinstance(observed_files, dict):
        if pinned["files"]:
            moved = sorted(name for name, sha in pinned["files"].items() if observed_files.get(name) != sha)
            if moved:
                return {
                    "status": "review_required",
                    "reason": "pinned_files_changed",
                    "moved_files": moved,
                    "pinned_revision": pinned["revision"],
                    "observed_revision": version.revision,
                }
            return {
                "status": "ok",
                "reason": "pinned_files_match",
                "checked_files": len(pinned["files"]),
                "pinned_revision": pinned["revision"],
                "observed_revision": version.revision,
            }
        # Fallback when an HF dataset pins a commit SHA or file_sha256 rather than a filename map
        if pinned["revision"]:
            if _COMMIT_RE.fullmatch(str(pinned["revision"])):
                if version.revision != pinned["revision"]:
                    return {
                        "status": "review_required",
                        "reason": "dataset_revision_changed",
                        "moved_files": [],
                        "pinned_revision": pinned["revision"],
                        "observed_revision": version.revision,
                    }
                return {
                    "status": "ok",
                    "reason": "dataset_revision_matches",
                    "pinned_revision": pinned["revision"],
                    "observed_revision": version.revision,
                }
            if _is_sha256(pinned["revision"]) and pinned["revision"] in set(observed_files.values()):
                return {
                    "status": "ok",
                    "reason": "dataset_file_digest_present",
                    "pinned_revision": pinned["revision"],
                    "observed_revision": version.revision,
                }
            if _is_sha256(pinned["revision"]):
                return {
                    "status": "review_required",
                    "reason": "dataset_file_digest_missing",
                    "moved_files": [],
                    "pinned_revision": pinned["revision"],
                    "observed_revision": version.revision,
                }

    if "sha256" in version.assets:
        if not pinned["sha256"]:
            return {"status": "unpinned", "reason": "missing_https_sha256_pin", "observed_revision": version.revision}
        if version.assets["sha256"] != pinned["sha256"]:
            return {
                "status": "review_required",
                "reason": "https_file_sha256_changed",
                "pinned_sha256": pinned["sha256"],
                "observed_sha256": version.assets["sha256"],
            }
        return {"status": "ok", "reason": "https_file_sha256_matches", "observed_revision": version.revision}

    if "repository" in version.assets:
        if not pinned["revision"]:
            return {"status": "unpinned", "reason": "missing_git_revision_pin", "observed_revision": version.revision}
        if version.revision != pinned["revision"]:
            return {
                "status": "review_required",
                "reason": "git_head_changed",
                "pinned_revision": pinned["revision"],
                "observed_revision": version.revision,
            }
        return {"status": "ok", "reason": "git_head_matches", "observed_revision": version.revision}

    if entry.get("provenance") == "ported" and isinstance(observed_files, dict):
        return {"status": "ok", "reason": "ported_directory_observed", "observed_revision": version.revision}

    return {"status": "unpinned", "reason": "no_comparable_pin", "observed_revision": version.revision}


def audit_upstream_pins(
    root: Path,
    *,
    only_certified: bool = False,
    catalog_path: Path = DEFAULT_CATALOG,
    sources_path: Path | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Audit upstream tracking and pin coverage across catalog or certified benchmarks."""
    catalog = catalog if catalog is not None else load_catalog(root, catalog_path)
    entries = catalog["benchmarks"]
    if only_certified:
        cert_ids = {p.stem for p in (root / RECORDS_DIR).glob("*.json")}
        entries = [e for e in entries if e["benchmark_id"] in cert_ids]

    reg_path = sources_path or (root / "configs" / "sources.json")
    tracked = {s.benchmark_id: s for s in source_registry(reg_path)} if reg_path.is_file() else {}

    by_kind = Counter(e["task_kind"] for e in entries)
    by_observer: Counter[str] = Counter()
    untracked_upstream: list[str] = []
    unregistered_adapters: list[dict[str, str]] = []
    legacy_blind_spots: list[dict[str, Any]] = []
    unpinned: list[dict[str, Any]] = []
    oci_pin_errors: list[dict[str, Any]] = []
    covered = 0

    for entry in entries:
        bid = entry["benchmark_id"]
        src = tracked.get(bid)
        if src:
            by_observer[src.observer] += 1
            if src.adapter not in _REGISTERED_WORK_ADAPTERS:
                unregistered_adapters.append({"benchmark_id": bid, "adapter": src.adapter, "observer": src.observer})
        elif entry.get("provenance") == "upstream":
            untracked_upstream.append(bid)

        extracted = extract_source_pins(root, entry)
        if extracted["oci_errors"]:
            oci_pin_errors.append({"benchmark_id": bid, "errors": extracted["oci_errors"]})

        # Check schema-aware drift comparability
        obs = src.observer if src else None
        comparable = False
        if obs == "hf-dataset":
            comparable = bool(extracted["files"] or extracted["revision"])
            # Also track legacy discovery/pinned.py blind spots so maintainers see what needs fixing
            old_pin = legacy_pins(root, entry)
            if not (old_pin["files"] or old_pin["revision"]):
                legacy_blind_spots.append({
                    "benchmark_id": bid,
                    "task_kind": entry["task_kind"],
                    "schema_styles": extracted["schema_styles"],
                })
        elif obs == "https-file":
            comparable = bool(extracted["sha256"])
        elif obs == "git-remote":
            comparable = bool(extracted["revision"])
        elif obs == "directory" or entry.get("provenance") != "upstream":
            comparable = True

        if comparable:
            covered += 1
        else:
            unpinned.append({"benchmark_id": bid, "task_kind": entry["task_kind"], "observer": obs})

    return {
        "scope": "certified" if only_certified else "catalog",
        "total": len(entries),
        "covered_schema_aware": covered,
        "by_task_kind": dict(sorted(by_kind.items())),
        "by_observer": dict(sorted(by_observer.items())),
        "untracked_upstream": sorted(untracked_upstream),
        "unregistered_adapters": sorted(unregistered_adapters, key=lambda x: x["benchmark_id"]),
        "legacy_pinned_blind_spots": sorted(legacy_blind_spots, key=lambda x: x["benchmark_id"]),
        "unpinned": sorted(unpinned, key=lambda x: x["benchmark_id"]),
        "oci_pin_errors": sorted(oci_pin_errors, key=lambda x: x["benchmark_id"]),
        "ok": not untracked_upstream and not unpinned and not oci_pin_errors,
    }


def _inventory_t0_catalog_ids(inventory_path: Path) -> set[str]:
    if not inventory_path.is_file():
        return set()
    data = json.loads(inventory_path.read_text(encoding="utf-8"))
    t0_ids: set[str] = set()
    for group in data.get("benchmarks") or []:
        for item in group.get("items") or []:
            if item.get("tier") != "T0":
                continue
            cat = item.get("catalog")
            if isinstance(cat, list):
                t0_ids.update(str(c) for c in cat if c)
            elif isinstance(cat, str) and cat:
                t0_ids.add(cat)
    return t0_ids


def audit_certified_records(
    root: Path,
    *,
    max_age_days: int = 90,
    catalog_path: Path = DEFAULT_CATALOG,
    inventory_path: Path | None = None,
    state_dir: Path | None = None,
    now_utc: datetime | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Detect stale certified fingerprints, failed records, age-expired records, and uncertified T0 entries."""
    if max_age_days < 1:
        raise ValueError("max_age_days must be >= 1")
    now_dt = now_utc or datetime.now(timezone.utc)
    catalog = catalog if catalog is not None else load_catalog(root, catalog_path)
    index_path = catalog_path if catalog_path.is_absolute() else root / catalog_path
    entries_folder = entries_dir(index_path, catalog)
    by_id = {e["benchmark_id"]: e for e in catalog["benchmarks"]}

    records_dir = root / RECORDS_DIR
    cert_files = sorted(records_dir.glob("*.json")) if records_dir.is_dir() else []
    certified_ids: set[str] = set()

    stale_fingerprints: list[dict[str, Any]] = []
    failed_records: list[dict[str, Any]] = []
    expired_records: list[dict[str, Any]] = []
    orphan_records: list[str] = []

    for path in cert_files:
        bid = path.stem
        certified_ids.add(bid)
        if bid not in by_id:
            orphan_records.append(bid)
            continue
        rec = json.loads(path.read_text(encoding="utf-8"))
        entry = by_id[bid]
        needs_judge = "judge" in (entry.get("roles") or {}) or entry["task_kind"] == "judge-qa"
        refresh_cmd = (
            f"dynbench bench certify {bid} --config .local/models.toml --models <fast_model>"
            + (" --judge <judge_model>" if needs_judge else "")
            + f" --limit 2 --output configs/benchmarks/certified/{bid}.json"
        )

        if rec.get("status") == "fail":
            failed_records.append({"benchmark_id": bid, "failed": rec.get("failed") or [], "command": refresh_cmd})

        recorded_fp = rec.get("fingerprint") or {}
        current_fp = fingerprint(
            root, bid, catalog_path, state_dir=state_dir, entries_folder=entries_folder, entry=entry
        )
        if recorded_fp != current_fp:
            changed_keys = sorted(k for k in set(recorded_fp) | set(current_fp) if recorded_fp.get(k) != current_fp.get(k))
            stale_fingerprints.append({
                "benchmark_id": bid,
                "changed_keys": changed_keys,
                "command": refresh_cmd,
            })

        certified_at = _parse_iso_utc((rec.get("run") or {}).get("certified_at"))
        if certified_at is not None:
            age_days = (now_dt - certified_at).total_seconds() / 86400
            if age_days > max_age_days:
                expired_records.append({
                    "benchmark_id": bid,
                    "certified_at": (rec.get("run") or {}).get("certified_at"),
                    "age_days": round(age_days, 1),
                    "command": refresh_cmd,
                })

    inv_path = inventory_path or (root / "configs" / "inventory.json")
    t0_ids = _inventory_t0_catalog_ids(inv_path)
    # Exclude local ported fixtures without upstream provenance from T0 uncertified alert only if absent; report all T0 gaps explicitly.
    uncertified_t0 = sorted(cid for cid in t0_ids if cid not in certified_ids and cid in by_id)

    return {
        "total_certified": len(certified_ids),
        "stale_fingerprints": stale_fingerprints,
        "failed_records": failed_records,
        "expired_records": expired_records,
        "orphan_records": sorted(orphan_records),
        "uncertified_t0": uncertified_t0,
        "ok": not stale_fingerprints and not failed_records and not orphan_records,
    }


def _budget_accounts_snapshot(state_dir: Path) -> list[dict[str, Any]]:
    db_path = state_dir / "maintenance.sqlite"
    if not db_path.is_file():
        return []
    with closing(sqlite3.connect(db_path, timeout=30)) as db:
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='budgets'"
        ).fetchone()
        if not has_table:
            return []
        rows = db.execute("SELECT account_id, limit_micros FROM budgets ORDER BY account_id").fetchall()
        out: list[dict[str, Any]] = []
        for account_id, limit in rows:
            spent = db.execute(
                "SELECT COALESCE(sum(COALESCE(accounted,reserved)),0) FROM reservations WHERE account_id=?",
                (account_id,),
            ).fetchone()[0]
            open_res = db.execute(
                "SELECT count(*) FROM reservations WHERE account_id=? AND state='reserved'",
                (account_id,),
            ).fetchone()[0]
            out.append({
                "account_id": account_id,
                "limit_usd": str(Decimal(limit) / 1000000),
                "accounted_usd": str(Decimal(spent) / 1000000),
                "remaining_usd": str(Decimal(max(0, limit - spent)) / 1000000),
                "overrun": spent > limit,
                "open_reservations": open_res,
            })
        return out


def audit_sota_state(
    state_dir: Path,
    *,
    sota_state_dir: Path | None = None,
    recheck_days: int = 30,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Inspect sharded SOTA-Fail / Evolving state and local budget guards for periodic re-evaluation planning."""
    if recheck_days < 1:
        raise ValueError("recheck_days must be >= 1")
    now_dt = now_utc or datetime.now(timezone.utc)
    root_dir = sota_state_dir or (state_dir / "sota-state")
    from ..selection.dynamic_state import SotaDynamicState
    mgr = SotaDynamicState(root_dir)
    tasks = mgr.load_tasks()
    events = mgr.load_events()

    counts = Counter(rec["status"] for rec in tasks.values())
    stale_active: list[dict[str, Any]] = []
    pending_candidates: list[str] = []
    disputed_keys: list[str] = []

    for key, rec in sorted(tasks.items()):
        status = rec.get("status")
        if status == "candidate":
            pending_candidates.append(key)
        elif status == "disputed":
            disputed_keys.append(key)
        elif status == "active":
            updated = _parse_iso_utc(rec.get("updated_at") or rec.get("entered_at"))
            if updated is not None:
                age_days = (now_dt - updated).total_seconds() / 86400
                if age_days > recheck_days:
                    stale_active.append({
                        "canonical_key": key,
                        "benchmark_id": rec["benchmark_id"],
                        "task_id": rec["task_id"],
                        "age_days": round(age_days, 1),
                    })

    budgets = _budget_accounts_snapshot(state_dir)
    return {
        "sota_state_dir": str(root_dir),
        "initialized": bool(tasks or events or mgr.summary_path.is_file()),
        "total_tasks": len(tasks),
        "total_events": len(events),
        "counts_by_status": {
            s: counts.get(s, 0) for s in ("active", "candidate", "disputed", "graduated", "retired")
        },
        "stale_active_tasks": stale_active,
        "pending_candidates_count": len(pending_candidates),
        "disputed_count": len(disputed_keys),
        "human_review_required": bool(pending_candidates or disputed_keys),
        "auto_approve_allowed": False,
        "budgets": budgets,
    }


def _observer_and_queue_snapshot(root: Path, state_dir: Path, sources_path: Path | None = None) -> dict[str, Any]:
    db_path = state_dir / "maintenance.sqlite"
    if not db_path.is_file():
        return {"initialized": False, "health": None, "blocked_jobs": [], "retryable_jobs": [], "review_required_jobs": []}
    reg_path = sources_path or (root / "configs" / "sources.json")
    sources = source_registry(reg_path) if reg_path.is_file() else []
    store, queue = AuditStore(state_dir), WorkQueue(state_dir)
    try:
        h = observer_health(store, sources) if sources else None
        jobs = queue.status()
    finally:
        store.close()
        queue.close()
    blocked = [j for j in jobs if j["processing_status"] == "blocked"]
    retryable = [j for j in jobs if j["processing_status"] == "retryable_error"]
    review_req = [j for j in blocked if (j.get("result") or {}).get("reason") == "review_required"]
    return {
        "initialized": True,
        "health": h,
        "total_jobs": len(jobs),
        "blocked_jobs": blocked,
        "retryable_jobs": retryable,
        "review_required_jobs": review_req,
    }


def build_maintenance_plan(
    root: Path,
    state_dir: Path,
    *,
    only_certified: bool = True,
    max_certify_age_days: int = 90,
    sota_recheck_days: int = 30,
    catalog_path: Path = DEFAULT_CATALOG,
    sources_path: Path | None = None,
    inventory_path: Path | None = None,
    sota_state_dir: Path | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build a unified, zero-cost periodic maintenance plan with prioritized actionable tasks."""
    catalog = load_catalog(root, catalog_path)
    pins_report = audit_upstream_pins(
        root, only_certified=only_certified, catalog_path=catalog_path, sources_path=sources_path, catalog=catalog
    )
    cert_report = audit_certified_records(
        root,
        max_age_days=max_certify_age_days,
        catalog_path=catalog_path,
        inventory_path=inventory_path,
        state_dir=state_dir,
        now_utc=now_utc,
        catalog=catalog,
    )
    sota_report = audit_sota_state(
        state_dir, sota_state_dir=sota_state_dir, recheck_days=sota_recheck_days, now_utc=now_utc
    )
    obs_report = _observer_and_queue_snapshot(root, state_dir, sources_path=sources_path)

    actions: list[dict[str, Any]] = []

    for item in cert_report["stale_fingerprints"]:
        actions.append({
            "priority": "P0",
            "category": "certified_fingerprint_stale",
            "benchmark_id": item["benchmark_id"],
            "detail": f"Changed files: {', '.join(item['changed_keys'])}",
            "command": item["command"],
            "human_review_required": False,
        })
    for item in cert_report["failed_records"]:
        actions.append({
            "priority": "P0",
            "category": "certified_record_failed",
            "benchmark_id": item["benchmark_id"],
            "detail": f"Failed checks: {', '.join(item['failed'])}",
            "command": item["command"],
            "human_review_required": False,
        })
    for item in pins_report["oci_pin_errors"]:
        actions.append({
            "priority": "P0",
            "category": "oci_pin_integrity_error",
            "benchmark_id": item["benchmark_id"],
            "detail": "; ".join(item["errors"]),
            "human_review_required": True,
        })
    for job in obs_report["review_required_jobs"]:
        actions.append({
            "priority": "P0",
            "category": "upstream_repin_required",
            "benchmark_id": job["source_id"],
            "detail": (job.get("result") or {}).get("detail") or "upstream moved away from pinned files",
            "command": f"dynbench maintain requeue --job-id {job['job_id']}  # after re-pinning and re-certifying",
            "human_review_required": True,
        })
    for item in pins_report["unregistered_adapters"]:
        actions.append({
            "priority": "P1",
            "category": "unregistered_maintenance_adapter",
            "benchmark_id": item["benchmark_id"],
            "detail": f"Adapter {item['adapter']!r} not registered in discovery/service.py:work()",
            "human_review_required": False,
        })
    if sota_report["stale_active_tasks"]:
        benches = sorted({t["benchmark_id"] for t in sota_report["stale_active_tasks"]})
        actions.append({
            "priority": "P1",
            "category": "sota_active_recheck_due",
            "detail": f"{len(sota_report['stale_active_tasks'])} active SOTA-Fail task(s) older than {sota_recheck_days}d across {', '.join(benches[:8])}",
            "command": "dynbench sota sync-state --journal <rerun.jsonl> --frozen-panel <panel.json> --confirm-passes 2",
            "human_review_required": False,
        })
    if sota_report["human_review_required"]:
        actions.append({
            "priority": "P1",
            "category": "sota_maintainer_review_queue",
            "detail": f"{sota_report['pending_candidates_count']} candidate(s) and {sota_report['disputed_count']} disputed task(s) awaiting human maintainer review",
            "command": "dynbench review --kind task --entity-id <revision_hash> --decision approved|rejected --reviewer <name> --reason <note>",
            "human_review_required": True,
        })
    for budget in sota_report["budgets"]:
        if budget["overrun"] or budget["open_reservations"]:
            actions.append({
                "priority": "P1",
                "category": "budget_guard_attention",
                "detail": f"Account {budget['account_id']}: remaining={budget['remaining_usd']} USD, overrun={budget['overrun']}, open_reservations={budget['open_reservations']}",
                "human_review_required": True,
            })
    for item in cert_report["expired_records"]:
        actions.append({
            "priority": "P2",
            "category": "certified_record_aging",
            "benchmark_id": item["benchmark_id"],
            "detail": f"Certified {item['age_days']}d ago (> {max_certify_age_days}d)",
            "command": item["command"],
            "human_review_required": False,
        })

    return {
        "schema": "dynbench-maintenance-plan/v1",
        "paid_model_calls": 0,
        "human_review_required": any(a["human_review_required"] for a in actions),
        "upstream_pins": pins_report,
        "certified_records": cert_report,
        "observer_queue": obs_report,
        "sota_state": sota_report,
        "actions": actions,
    }
