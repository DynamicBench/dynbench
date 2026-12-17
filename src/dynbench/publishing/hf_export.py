"""One-way, maintainer-triggered GitHub -> Hugging Face 4-table public data exporter.

Exports strictly pointer-only public tables from the GitHub repository (single source of truth)
to a local staging directory ready for explicit maintainer upload to Hugging Face Datasets
(e.g., ``DynamicBench/dynbench`` or ``DynamicBench/sota-fail``):

1. ``data/benchmarks_status/`` — Unified status of all tracked, onboarded, and certified benchmarks.
2. ``data/errata_and_fixes/`` — Curated ledger of verified 0%-FN benchmark/grader/env defect fixes.
3. ``data/accel_equivalence/`` — Curated ledger of verified RBA Profiling-First & Nanolize speedups.
4. ``data/sota_fail/`` — Dynamic SOTA-Fail & Evolving state (``tasks_state`` and ``events``),
   strictly excluding unapproved ``status == "candidate"`` rows by default.

Zero raw payloads, zero private paths/hostnames/credentials, and zero automatic network uploads.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from ..benchmarks import board, feeds, ledgers
from ..core.io import file_digest, utc_now, write_text_atomic
from ..core.privacy import (
    LEAK_PATTERNS as _LEAK_PATTERNS,
    env_secrets as _env_secrets,
    private_names as _private_names,
    scan_text_for_leaks,
)

BUNDLE_MANIFEST_SCHEMA = "dynbench-hf-bundle/v1"
# Ledger schemas, paths and the raw-payload key guard live in benchmarks/ledgers.py, shared with the site feeds.
ERRATA_SCHEMA = ledgers.ERRATA_SCHEMA
ACCELERATION_SCHEMA = ledgers.ACCELERATION_SCHEMA
_SOTA_VALID_STATES = frozenset({"candidate", "active", "graduated", "disputed", "retired"})

DEFAULT_ERRATA_REL = ledgers.DEFAULT_ERRATA_REL
DEFAULT_ACCELERATION_REL = ledgers.DEFAULT_ACCELERATION_REL

_FORBIDDEN_PAYLOAD_KEYS = ledgers.FORBIDDEN_PAYLOAD_KEYS
_check_payload_keys = ledgers.check_payload_keys


def _check_rows_and_text(label: str, rows: list[dict[str, Any]], jsonl_text: str, *, root: Path) -> None:
    for row in rows:
        _check_payload_keys(row, table=label)
    leaks = scan_text_for_leaks(jsonl_text, root=root)
    if leaks:
        raise ValueError(
            f"Privacy/leak check refused export of {label!r}: detected {', '.join(leaks)}"
        )


def _sanitize_model(name: str | None) -> str:
    return feeds._public_model_label(name)


_NUMERIC_OUTCOME_FIELDS = ("attempts", "scored", "passed", "truncated_failures")


def sanitize_model_outcomes(outcomes: Any) -> dict[str, Any]:
    """Sanitize internal model config keys to public labels, aggregating numeric counts on collisions."""
    if not isinstance(outcomes, dict):
        return {}
    clean: dict[str, Any] = {}
    for model_key, val in outcomes.items():
        if model_key is None:
            continue
        label = _sanitize_model(str(model_key))
        if not label:
            continue
        if isinstance(val, dict):
            existing = clean.get(label)
            if isinstance(existing, dict):
                merged = dict(existing)
                for field in _NUMERIC_OUTCOME_FIELDS:
                    if field in existing or field in val:
                        merged[field] = int(existing.get(field) or 0) + int(val.get(field) or 0)
                for extra_k, extra_v in val.items():
                    if extra_k not in _NUMERIC_OUTCOME_FIELDS and extra_k not in merged:
                        merged[extra_k] = extra_v
                clean[label] = merged
            else:
                entry = dict(val)
                for field in _NUMERIC_OUTCOME_FIELDS:
                    if field in entry and entry[field] is not None and not isinstance(entry[field], bool):
                        entry[field] = int(entry[field])
                clean[label] = entry
        elif label not in clean:
            clean[label] = val
    return clean


def _sanitize_sota_outcomes(outcomes: Any) -> dict[str, Any]:
    return sanitize_model_outcomes(outcomes)


def _sanitize_sota_event_payload(payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    if isinstance(out.get("panel"), list):
        out["panel"] = [_sanitize_model(str(m)) for m in out["panel"]]
    if isinstance(out.get("solvers"), list):
        sanitized_solvers = []
        for s in out["solvers"]:
            if isinstance(s, dict):
                s_copy = dict(s)
                if "model_config_id" in s_copy:
                    s_copy["model_config_id"] = _sanitize_model(str(s_copy["model_config_id"]))
                sanitized_solvers.append(s_copy)
            else:
                sanitized_solvers.append(s)
        out["solvers"] = sanitized_solvers
    return out


def _serialize_jsonl(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return ""
    return "\n".join(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows) + "\n"


def _parquet_available() -> bool:
    """Return True if pyarrow + parquet writing works in this Python environment."""
    try:
        import pyarrow as pa
        import pyarrow.json as paj
        import pyarrow.parquet as _pq  # noqa: F401

        schema = pa.schema([("_probe", pa.string())])
        paj.read_json(
            io.BytesIO(b'{"_probe": ""}\n'),
            parse_options=paj.ParseOptions(explicit_schema=schema),
        ).slice(0, 0)
        return True
    except (ImportError, ValueError, OSError):
        return False


def _write_parquet_atomic(
    target: Path,
    jsonl_text: str,
    schema_fields: list[tuple[str, str]],
) -> bool:
    """Write a Parquet table atomically via Arrow C++ JSON reader (avoids pandas ABI shim)."""
    try:
        import pyarrow as pa
        import pyarrow.json as paj
        import pyarrow.parquet as pq
    except ImportError:
        return False

    type_map = {
        "string": pa.string(),
        "int64": pa.int64(),
        "bool": pa.bool_(),
    }
    defaults = {"string": "", "int64": 0, "bool": False}
    schema = pa.schema([(name, type_map[dtype]) for name, dtype in schema_fields])
    parse_opts = paj.ParseOptions(explicit_schema=schema)
    if jsonl_text:
        table = paj.read_json(io.BytesIO(jsonl_text.encode("utf-8")), parse_options=parse_opts)
    else:
        dummy = json.dumps({name: defaults[dtype] for name, dtype in schema_fields}).encode("utf-8") + b"\n"
        table = paj.read_json(io.BytesIO(dummy), parse_options=parse_opts).slice(0, 0)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        pq.write_table(table, tmp)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return True


def _build_benchmarks_status_rows(root: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    load = board.json_loader(root)
    entries = board.catalog_entries(root, load)
    desktop_path = root / "configs/platforms/desktop.json"
    desktop = load("configs/platforms/desktop.json") if desktop_path.is_file() else {"environments": {}, "adapters": {}}
    cat_rows = board.catalog_rows(root, load, entries, desktop)
    cat_by_id = {r["benchmark_id"]: r for r in cat_rows}
    status_rows = board.benchmark_status(root, load, entries, cat_rows)
    lc = board.lifecycle(load, status_rows)

    # Optional enrichment from inventory.json for family names and tiers of onboarded catalog entries.
    inv_meta_by_cat: dict[str, dict[str, str]] = {}
    inv_integrated_families = 0
    inv_path = root / "configs/inventory.json"
    if inv_path.is_file():
        inv = load("configs/inventory.json")
        for group in inv.get("benchmarks") or []:
            area_id = str(group.get("id") or "")
            for item in group.get("items") or []:
                if item.get("status") == "integrated":
                    inv_integrated_families += 1
                for cid in item.get("catalog") or []:
                    inv_meta_by_cat[cid] = {
                        "name": str(item.get("name") or cid),
                        "tier": str(item.get("tier") or ""),
                        "area": area_id,
                    }

    rows: list[dict[str, Any]] = []
    certified_count = 0
    for sr in sorted(status_rows, key=lambda r: r["benchmark_id"]):
        bid = str(sr["benchmark_id"])
        crow = cat_by_id.get(bid) or {}
        imeta = inv_meta_by_cat.get(bid) or {}
        if sr.get("state") == "certified":
            certified_count += 1
        clean_smoke_models = sorted({_sanitize_model(m) for m in (sr.get("models") or []) if _sanitize_model(m)})
        clean_tested_models = [
            {
                "model": _sanitize_model(m.get("model")),
                "tasks": int(m.get("tasks") or 0),
                "passed": int(m.get("passed") or 0),
            }
            for m in (sr.get("tested_models") or [])
            if _sanitize_model(m.get("model"))
        ]
        rows.append({
            "benchmark_id": bid,
            "record_type": "catalog",
            "name": imeta.get("name") or bid,
            "stage": str(sr.get("stage") or "onboarded"),
            "certify_state": str(sr.get("state") or "none"),
            "verification_level": int(sr.get("level") or 0),
            "task_kind": str(sr.get("task_kind") or ""),
            "provenance": str(sr.get("provenance") or ""),
            "area": imeta.get("area") or str(sr.get("area") or ""),
            "tier": imeta.get("tier") or "",
            "priority": 0,
            "access": "public",
            "tasks": int(sr.get("tasks") or 0),
            "tasks_tested": int(sr.get("tasks_tested") or 0),
            "coverage": str(sr.get("coverage") or "none"),
            "aligned": bool(sr.get("aligned")),
            "tracked": bool(sr.get("tracked")),
            "license": str(sr.get("license") or ""),
            "license_class": str(sr.get("license_class") or "unknown"),
            "upstream": str(crow.get("upstream") or ""),
            "revision": str(crow.get("revision") or ""),
            "certified_at": str(sr.get("certified_at") or ""),
            "smoke_models_json": json.dumps(clean_smoke_models, ensure_ascii=False),
            "tested_models_json": json.dumps(clean_tested_models, sort_keys=True, ensure_ascii=False),
            "catalog_refs_json": json.dumps([bid], ensure_ascii=False),
            "pointer_only": True,
        })

    tracker_items = sorted(lc["items"], key=lambda it: str(it["id"]))
    for item in tracker_items:
        lic = str(item.get("license") or "")
        rows.append({
            "benchmark_id": str(item["id"]),
            "record_type": "tracked",
            "name": str(item.get("name") or item["id"]),
            "stage": str(item.get("stage") or ""),
            "certify_state": "",
            "verification_level": 0,
            "task_kind": str(item.get("kind") or ""),
            "provenance": "tracked",
            "area": str(item.get("area") or ""),
            "tier": str(item.get("tier") or ""),
            "priority": int(item.get("priority") or 0),
            "access": str(item.get("access") or ""),
            "tasks": int(item.get("tasks") or 0),
            "tasks_tested": 0,
            "coverage": "none",
            "aligned": False,
            "tracked": True,
            "license": lic,
            "license_class": board.license_bucket(lic or None),
            "upstream": str(item.get("upstream") or ""),
            "revision": "",
            "certified_at": "",
            "smoke_models_json": "[]",
            "tested_models_json": "[]",
            "catalog_refs_json": json.dumps(list(item.get("catalog") or []), ensure_ascii=False),
            "pointer_only": True,
        })

    stats = {
        "total_rows": len(rows),
        "catalog_entries": len(status_rows),
        "certified_entries": certified_count,
        "tracked_items": len(tracker_items),
        "tracked_families": inv_integrated_families + len(tracker_items) if inv_integrated_families else len(rows),
    }
    return rows, stats


def _build_errata_rows(errata_path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for rec in ledgers.read_errata_file(errata_path):
        rows.append({
            "id": str(rec["id"]),
            "benchmark_ids_json": json.dumps(list(rec["benchmark_ids"]), ensure_ascii=False),
            "defect_category": str(rec["defect_category"]),
            "severity": str(rec["severity"]),
            "fix_commit_sha": str(rec["fix_commit_sha"]),
            "fixed_at": str(rec["fixed_at"]),
            "root_cause": str(rec["root_cause"]),
            "resolution": str(rec["resolution"]),
            "verification_evidence": str(rec["verification_evidence"]),
            "pointer_only": True,
        })
    rows.sort(key=lambda r: (r["fixed_at"], r["id"]))
    return rows


def _build_acceleration_rows(accel_path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for rec in ledgers.read_acceleration_file(accel_path):
        rows.append({
            "id": str(rec["id"]),
            "title": str(rec["title"]),
            "component": str(rec["component"]),
            "benchmark_ids_json": json.dumps(list(rec["benchmark_ids"]), ensure_ascii=False),
            "optimization_category": str(rec["optimization_category"]),
            "commit_shas_json": json.dumps(list(rec["commit_shas"]), ensure_ascii=False),
            "verified_at": str(rec["verified_at"]),
            "baseline_summary": str(rec["baseline_summary"]),
            "optimization_summary": str(rec["optimization_summary"]),
            "measured_speedup": str(rec["measured_speedup"]),
            "metrics_json": json.dumps(rec.get("metrics") or {}, sort_keys=True, ensure_ascii=False),
            "equivalence_proof": str(rec["equivalence_proof"]),
            "zero_leak_verified": bool(rec.get("zero_leak_verified", True)),
            "pointer_only": True,
        })
    rows.sort(key=lambda r: (r["verified_at"], r["id"]))
    return rows


def _build_sota_fail_rows(
    sota_state_dir: Path | None,
    *,
    include_candidates: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    if sota_state_dir is None:
        return [], [], {
            "source_provided": False,
            "total_tasks": 0,
            "total_events": 0,
            "excluded_candidates": 0,
            "excluded_events": 0,
            "counts_by_status": {s: 0 for s in sorted(_SOTA_VALID_STATES)},
        }

    # Import maintenance before selection.dynamic_state to avoid package init cycle.
    from .. import maintenance as _maintenance  # noqa: F401
    from ..selection.dynamic_state import SotaDynamicState

    state = SotaDynamicState(Path(sota_state_dir))
    all_tasks = state.load_tasks()
    all_events = state.load_events()

    excluded_candidate_keys = {
        key for key, rec in all_tasks.items() if not include_candidates and rec.get("status") == "candidate"
    }
    kept_tasks = [
        rec for key, rec in sorted(all_tasks.items()) if key not in excluded_candidate_keys
    ]
    kept_events = [
        ev for ev in all_events if ev.get("canonical_key") not in excluded_candidate_keys
    ]

    # Validate raw records BEFORE JSON-stringifying nested dicts (model_outcomes_json / payload_json)
    # so injected forbidden payload keys can never bypass pointer-only checks.
    for rec in kept_tasks:
        _check_payload_keys(rec, table="sota_fail")
    for ev in kept_events:
        _check_payload_keys(ev, table="sota_events")

    flat_tasks = [
        {
            "canonical_key": str(r["canonical_key"]),
            "benchmark_id": str(r["benchmark_id"]),
            "task_id": str(r["task_id"]),
            "revision_hash": str(r["revision_hash"]),
            "status": str(r["status"]),
            "entered_at": str(r["entered_at"]),
            "updated_at": str(r["updated_at"]),
            "review_ref": str(r.get("review_ref") or ""),
            "graduation_event_id": str(r.get("graduation_event_id") or ""),
            "lineage_json": json.dumps(r.get("lineage") or [], ensure_ascii=False),
            "model_outcomes_json": json.dumps(
                _sanitize_sota_outcomes(r.get("model_outcomes")),
                sort_keys=True,
                ensure_ascii=False,
            ),
        }
        for r in kept_tasks
    ]
    flat_events = [
        {
            "event_id": str(e["event_id"]),
            "timestamp": str(e["timestamp"]),
            "event": str(e["event"]),
            "canonical_key": str(e["canonical_key"]),
            "payload_json": json.dumps(
                _sanitize_sota_event_payload(
                    {k: v for k, v in e.items() if k not in {"event_id", "timestamp", "event", "canonical_key"}}
                ),
                sort_keys=True,
                ensure_ascii=False,
            ),
        }
        for e in kept_events
    ]
    status_counts = Counter(r["status"] for r in kept_tasks)
    stats = {
        "source_provided": True,
        "total_tasks": len(flat_tasks),
        "total_events": len(flat_events),
        "excluded_candidates": len(excluded_candidate_keys),
        "excluded_events": len(all_events) - len(kept_events),
        "counts_by_status": {s: status_counts.get(s, 0) for s in sorted(_SOTA_VALID_STATES)},
    }
    return flat_tasks, flat_events, stats


_BENCHMARKS_STATUS_SCHEMA: list[tuple[str, str]] = [
    ("benchmark_id", "string"),
    ("record_type", "string"),
    ("name", "string"),
    ("stage", "string"),
    ("certify_state", "string"),
    ("verification_level", "int64"),
    ("task_kind", "string"),
    ("provenance", "string"),
    ("area", "string"),
    ("tier", "string"),
    ("priority", "int64"),
    ("access", "string"),
    ("tasks", "int64"),
    ("tasks_tested", "int64"),
    ("coverage", "string"),
    ("aligned", "bool"),
    ("tracked", "bool"),
    ("license", "string"),
    ("license_class", "string"),
    ("upstream", "string"),
    ("revision", "string"),
    ("certified_at", "string"),
    ("smoke_models_json", "string"),
    ("tested_models_json", "string"),
    ("catalog_refs_json", "string"),
    ("pointer_only", "bool"),
]

_ERRATA_SCHEMA: list[tuple[str, str]] = [
    ("id", "string"),
    ("benchmark_ids_json", "string"),
    ("defect_category", "string"),
    ("severity", "string"),
    ("fix_commit_sha", "string"),
    ("fixed_at", "string"),
    ("root_cause", "string"),
    ("resolution", "string"),
    ("verification_evidence", "string"),
    ("pointer_only", "bool"),
]

_ACCELERATION_SCHEMA: list[tuple[str, str]] = [
    ("id", "string"),
    ("title", "string"),
    ("component", "string"),
    ("benchmark_ids_json", "string"),
    ("optimization_category", "string"),
    ("commit_shas_json", "string"),
    ("verified_at", "string"),
    ("baseline_summary", "string"),
    ("optimization_summary", "string"),
    ("measured_speedup", "string"),
    ("metrics_json", "string"),
    ("equivalence_proof", "string"),
    ("zero_leak_verified", "bool"),
    ("pointer_only", "bool"),
]

_SOTA_TASKS_SCHEMA: list[tuple[str, str]] = [
    ("canonical_key", "string"),
    ("benchmark_id", "string"),
    ("task_id", "string"),
    ("revision_hash", "string"),
    ("status", "string"),
    ("entered_at", "string"),
    ("updated_at", "string"),
    ("review_ref", "string"),
    ("graduation_event_id", "string"),
    ("lineage_json", "string"),
    ("model_outcomes_json", "string"),
]

_SOTA_EVENTS_SCHEMA: list[tuple[str, str]] = [
    ("event_id", "string"),
    ("timestamp", "string"),
    ("event", "string"),
    ("canonical_key", "string"),
    ("payload_json", "string"),
]


def _render_hf_readme(
    *,
    hf_org: str,
    hf_repo: str,
    ext: str,
    bench_stats: dict[str, Any],
    errata_count: int,
    accel_count: int,
    sota_stats: dict[str, Any],
    preview_only: bool,
) -> str:
    preview_banner = (
        "\n> **PREVIEW ONLY (`--include-candidates`)**: This staging bundle includes unreviewed "
        "`status == \"candidate\"` SOTA-Fail rows for local maintainer review only. **Do not upload or publish.**\n"
        if preview_only
        else ""
    )
    return (
        "---\n"
        "license: other\n"
        "tags:\n"
        "  - evaluation\n"
        "  - benchmark\n"
        "  - sota-fail\n"
        "  - dynbench\n"
        "configs:\n"
        "  - config_name: benchmarks_status\n"
        "    default: true\n"
        "    data_files:\n"
        "      - split: train\n"
        f"        path: data/benchmarks_status/benchmarks_status.{ext}\n"
        "  - config_name: errata_and_fixes\n"
        "    data_files:\n"
        "      - split: train\n"
        f"        path: data/errata_and_fixes/errata_and_fixes.{ext}\n"
        "  - config_name: accel_equivalence\n"
        "    data_files:\n"
        "      - split: train\n"
        f"        path: data/accel_equivalence/accel_equivalence.{ext}\n"
        "  - config_name: sota_fail\n"
        "    data_files:\n"
        "      - split: train\n"
        f"        path: data/sota_fail/tasks_state.{ext}\n"
        "  - config_name: sota_events\n"
        "    data_files:\n"
        "      - split: train\n"
        f"        path: data/sota_fail/events.{ext}\n"
        "---\n\n"
        f"# {hf_org}/{hf_repo}\n"
        f"{preview_banner}\n"
        "Public, strictly **pointer-only** Hugging Face Data Plane snapshot exported one-way from the "
        "DynBench GitHub Control Plane via `dynbench publish export-hf`.\n\n"
        "## Tables\n\n"
        "| Config | Path | Rows | Description |\n"
        "| --- | --- | ---: | --- |\n"
        f"| `benchmarks_status` | `data/benchmarks_status/benchmarks_status.{ext}` | {bench_stats['total_rows']} | "
        f"{bench_stats['catalog_entries']} catalog entries ({bench_stats['certified_entries']} certified) + "
        f"{bench_stats['tracked_items']} tracked benchmarks ({bench_stats['tracked_families']} tracked families) |\n"
        f"| `errata_and_fixes` | `data/errata_and_fixes/errata_and_fixes.{ext}` | {errata_count} | "
        "Verified benchmark, grader, and environment defect fixes from 0%-FN audits |\n"
        f"| `accel_equivalence` | `data/accel_equivalence/accel_equivalence.{ext}` | {accel_count} | "
        "Verified RBA Profiling-First & Nanolize optimizations with equivalence proofs |\n"
        f"| `sota_fail` | `data/sota_fail/tasks_state.{ext}` | {sota_stats['total_tasks']} | "
        "Maintainer-reviewed SOTA-Fail & Evolving task state (pointer-only task keys & revisions) |\n"
        f"| `sota_events` | `data/sota_fail/events.{ext}` | {sota_stats['total_events']} | "
        "Append-only auditable SOTA-Fail & Evolving lifecycle transitions |\n\n"
        "## Governance & Pointer-Only Policy\n\n"
        "- **Single Source of Truth**: GitHub is the control plane; Hugging Face is a one-way public read mirror.\n"
        "- **Pointer-Only**: Zero raw benchmark prompts, reference answers, credentials, or private hostnames are exported.\n"
        "- **Human-Gated SOTA-Fail**: Unreviewed `candidate` rows are excluded by default (`preview_only: false`).\n"
    )


def export_hf_bundle(
    root: Path,
    output_dir: Path,
    *,
    sota_state_dir: Path | None = None,
    include_candidates: bool = False,
    hf_org: str = "DynamicBench",
    hf_repo: str = "dynbench",
    errata_path: Path | None = None,
    acceleration_path: Path | None = None,
) -> dict[str, Any]:
    """Export all 4 standardized DynBench public tables to ``output_dir`` with built-in leak gating.

    Raises ``ValueError`` before writing any files if schema validation or the privacy/leak check fails.
    Never uploads to Hugging Face; upload remains an explicit human maintainer action.
    """
    repo_root = Path(root).resolve()
    out = Path(output_dir)
    resolved_errata = Path(errata_path) if errata_path is not None else repo_root / DEFAULT_ERRATA_REL
    resolved_accel = Path(acceleration_path) if acceleration_path is not None else repo_root / DEFAULT_ACCELERATION_REL

    # 1. Build all 4 tables in memory first.
    bench_rows, bench_stats = _build_benchmarks_status_rows(repo_root)
    errata_rows = _build_errata_rows(resolved_errata)
    accel_rows = _build_acceleration_rows(resolved_accel)
    sota_tasks_rows, sota_events_rows, sota_stats = _build_sota_fail_rows(
        sota_state_dir, include_candidates=include_candidates
    )

    # 2. Detect pyarrow availability ahead of README rendering.
    has_parquet = _parquet_available()

    ext = "parquet" if has_parquet else "jsonl"
    preview_only = bool(include_candidates)

    table_specs: list[tuple[str, str, str, list[dict[str, Any]], list[tuple[str, str]]]] = [
        ("benchmarks_status", "data/benchmarks_status", "benchmarks_status", bench_rows, _BENCHMARKS_STATUS_SCHEMA),
        ("errata_and_fixes", "data/errata_and_fixes", "errata_and_fixes", errata_rows, _ERRATA_SCHEMA),
        ("accel_equivalence", "data/accel_equivalence", "accel_equivalence", accel_rows, _ACCELERATION_SCHEMA),
        ("sota_fail", "data/sota_fail", "tasks_state", sota_tasks_rows, _SOTA_TASKS_SCHEMA),
        ("sota_events", "data/sota_fail", "events", sota_events_rows, _SOTA_EVENTS_SCHEMA),
    ]

    # 3. Serialize & run built-in privacy/leak check BEFORE writing anything to output_dir.
    org_repo_leaks = scan_text_for_leaks(f"{hf_org}/{hf_repo}", root=repo_root)
    if org_repo_leaks:
        raise ValueError(
            f"Privacy/leak check refused export for {hf_org}/{hf_repo}: detected {', '.join(org_repo_leaks)}"
        )

    serialized_jsonl: dict[str, str] = {}
    for cfg_name, _, _, rows, _ in table_specs:
        text = _serialize_jsonl(rows)
        _check_rows_and_text(cfg_name, rows, text, root=repo_root)
        serialized_jsonl[cfg_name] = text

    exported_at = utc_now()
    preview_manifest: dict[str, Any] = {
        "schema": BUNDLE_MANIFEST_SCHEMA,
        "org": hf_org,
        "repo": hf_repo,
        "exported_at": exported_at,
        "format": "parquet+jsonl" if has_parquet else "jsonl",
        "parquet": has_parquet,
        "pointer_only": True,
        "include_candidates": include_candidates,
        "preview_only": preview_only,
        "uploaded": False,
        "privacy_check": "passed",
        "bench_stats": bench_stats,
        "sota_stats": sota_stats,
    }
    pre_manifest_leaks = scan_text_for_leaks(json.dumps(preview_manifest, ensure_ascii=False), root=repo_root)
    if pre_manifest_leaks:
        raise ValueError(
            f"Privacy/leak check refused export of manifest.json: detected {', '.join(pre_manifest_leaks)}"
        )

    readme_text = _render_hf_readme(
        hf_org=hf_org,
        hf_repo=hf_repo,
        ext=ext,
        bench_stats=bench_stats,
        errata_count=len(errata_rows),
        accel_count=len(accel_rows),
        sota_stats=sota_stats,
        preview_only=preview_only,
    )
    readme_leaks = scan_text_for_leaks(readme_text, root=repo_root)
    if readme_leaks:
        raise ValueError(f"Privacy/leak check refused export of README.md: detected {', '.join(readme_leaks)}")

    # 4. Stage all outputs in a sibling temp directory, verify final manifest/README, then commit atomically.
    out_resolved = out.resolve()
    out_resolved.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".hf-bundle-stage-", dir=str(out_resolved.parent)) as stage_str:
        stage = Path(stage_str)
        written_files: list[str] = []
        parquet_files: list[str] = []
        parquet_written = bool(has_parquet)
        table_manifest: dict[str, dict[str, Any]] = {}

        for cfg_name, rel_dir, stem, rows, schema_fields in table_specs:
            jsonl_rel = f"{rel_dir}/{stem}.jsonl"
            write_text_atomic(stage / jsonl_rel, serialized_jsonl[cfg_name])
            written_files.append(jsonl_rel)

            pq_rel: str | None = None
            if parquet_written:
                candidate_pq = f"{rel_dir}/{stem}.parquet"
                try:
                    ok_pq = _write_parquet_atomic(stage / candidate_pq, serialized_jsonl[cfg_name], schema_fields)
                except (ImportError, ValueError, OSError):
                    ok_pq = False
                if ok_pq:
                    pq_rel = candidate_pq
                    parquet_files.append(candidate_pq)
                else:
                    parquet_written = False
                    if (stage / candidate_pq).exists():
                        try:
                            (stage / candidate_pq).unlink()
                        except OSError:
                            pass

            entry_meta: dict[str, Any] = {
                "row_count": len(rows),
                "jsonl": jsonl_rel,
                "parquet": pq_rel,
            }
            if cfg_name == "benchmarks_status":
                entry_meta.update(bench_stats)
            elif cfg_name == "sota_fail":
                entry_meta.update({
                    "source_provided": sota_stats["source_provided"],
                    "excluded_candidates": sota_stats["excluded_candidates"],
                    "counts_by_status": sota_stats["counts_by_status"],
                })
            elif cfg_name == "sota_events":
                entry_meta["excluded_events"] = sota_stats["excluded_events"]
            table_manifest[cfg_name] = entry_meta

        if parquet_written:
            written_files.extend(parquet_files)
        else:
            # Drop any partial parquet files from earlier tables so format/manifest/files stay consistent.
            for pq_rel in parquet_files:
                pq_path = stage / pq_rel
                if pq_path.exists():
                    try:
                        pq_path.unlink()
                    except OSError:
                        pass
            for entry_meta in table_manifest.values():
                entry_meta["parquet"] = None

        actual_ext = "parquet" if parquet_written else "jsonl"
        if actual_ext != ext:
            readme_text = _render_hf_readme(
                hf_org=hf_org,
                hf_repo=hf_repo,
                ext=actual_ext,
                bench_stats=bench_stats,
                errata_count=len(errata_rows),
                accel_count=len(accel_rows),
                sota_stats=sota_stats,
                preview_only=preview_only,
            )
            readme_leaks = scan_text_for_leaks(readme_text, root=repo_root)
            if readme_leaks:
                raise ValueError(f"Privacy/leak check refused export of README.md: detected {', '.join(readme_leaks)}")

        write_text_atomic(stage / "README.md", readme_text)
        written_files.append("README.md")

        manifest: dict[str, Any] = {
            "schema": BUNDLE_MANIFEST_SCHEMA,
            "org": hf_org,
            "repo": hf_repo,
            "exported_at": exported_at,
            "format": "parquet+jsonl" if parquet_written else "jsonl",
            "parquet": parquet_written,
            "pointer_only": True,
            "include_candidates": include_candidates,
            "preview_only": preview_only,
            "uploaded": False,
            "privacy_check": "passed",
            "tables": table_manifest,
            "files": {
                rel: {"sha256": file_digest(stage / rel), "bytes": (stage / rel).stat().st_size}
                for rel in sorted(written_files)
            },
        }
        manifest_text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
        manifest_leaks = scan_text_for_leaks(manifest_text, root=repo_root)
        if manifest_leaks:
            raise ValueError(f"Privacy/leak check refused export of manifest.json: detected {', '.join(manifest_leaks)}")
        write_text_atomic(stage / "manifest.json", manifest_text)

        out_resolved.mkdir(parents=True, exist_ok=True)
        for rel in [*written_files, "manifest.json"]:
            dst = out_resolved / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(stage / rel, dst)
        if not parquet_written:
            for _cfg_name, rel_dir, stem, _rows, _schema_fields in table_specs:
                stale_pq = out_resolved / f"{rel_dir}/{stem}.parquet"
                if stale_pq.exists():
                    stale_pq.unlink()

    return {
        "output_dir": str(out),
        "org": hf_org,
        "repo": hf_repo,
        "format": manifest["format"],
        "parquet": parquet_written,
        "pointer_only": True,
        "include_candidates": include_candidates,
        "preview_only": preview_only,
        "uploaded": False,
        "privacy_check": "passed",
        "tables": {name: meta["row_count"] for name, meta in table_manifest.items()},
        "manifest": str(out / "manifest.json"),
        "readme": str(out / "README.md"),
    }
