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
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

from ..benchmarks import feeds, ledgers
from ..core import privacy
from ..core.io import file_digest, utc_now, write_text_atomic
from ..publishing import hf_export
from . import frozen_panel as frozen_mod
from .dynamic_state import STATE_SCHEMA, SotaDynamicState, _safe_shard_name

REFERENCE_SUBSTRING_MIN_CHARS = 12
_REFERENCE_FIELD_NAMES = frozenset({
    "reference",
    "reference_answer",
    "target",
    "answer",
    "gold",
    "gold_answer",
    "expected",
    "solution",
    "patch",
    "test_patch",
    "rubric",
    "rubrics",
    "criteria",
    "oracle",
    "tests",
    "unit_tests",
    "eval_script",
})
_VALID_FAILURE_MODES = frozenset({"capability", "upstream_defect", "grader", "harness_defect"})
_WS_RE = re.compile(r"\s+")


def normalize_reference_text(text: str) -> str:
    """Lowercase and collapse whitespace for deterministic reference-substring leak checks."""
    return _WS_RE.sub(" ", str(text or "").lower()).strip()


def _collect_strings(obj: Any, out: list[str], *, depth: int = 0) -> None:
    if depth > 6:
        return
    if isinstance(obj, str):
        if obj.strip():
            out.append(obj)
    elif isinstance(obj, list):
        for item in obj[:200]:
            _collect_strings(item, out, depth=depth + 1)
    elif isinstance(obj, dict):
        for val in obj.values():
            _collect_strings(val, out, depth=depth + 1)


def extract_reference_strings(row: dict[str, Any]) -> list[str]:
    """Extract candidate reference/target/answer/rubric/test strings from one local task row."""
    out: list[str] = []
    for key, val in row.items():
        if str(key).lower() in _REFERENCE_FIELD_NAMES:
            _collect_strings(val, out)
    payload = row.get("payload")
    if isinstance(payload, dict):
        for key, val in payload.items():
            if str(key).lower() in _REFERENCE_FIELD_NAMES:
                _collect_strings(val, out)
    return out


def check_reference_substrings(
    text: str,
    references: Iterable[str],
    *,
    min_len: int = REFERENCE_SUBSTRING_MIN_CHARS,
) -> list[str]:
    """Return any >= ``min_len``-char normalized reference substring found inside ``text``."""
    norm_text = normalize_reference_text(text)
    if len(norm_text) < min_len:
        return []
    hits: list[str] = []
    seen: set[str] = set()
    for raw_ref in references:
        norm_ref = normalize_reference_text(raw_ref)
        if len(norm_ref) < min_len:
            continue
        if norm_ref in norm_text:
            snippet = norm_ref[:40]
            if snippet not in seen:
                seen.add(snippet)
                hits.append(snippet)
            continue
        if len(norm_ref) <= 600:
            limit = len(norm_ref) - min_len + 1
            for idx in range(limit):
                sub = norm_ref[idx : idx + min_len]
                if sub != sub.strip():
                    continue
                if sub in norm_text:
                    if sub not in seen:
                        seen.add(sub)
                        hits.append(sub)
                    break
        else:
            # For very large code/rubric references, check each non-trivial line/clause cleanly.
            for line in str(raw_ref).splitlines():
                norm_line = normalize_reference_text(line)
                if len(norm_line) < min_len:
                    continue
                if norm_line in norm_text:
                    snippet = norm_line[:40]
                    if snippet not in seen:
                        seen.add(snippet)
                        hits.append(snippet)
                    break
                if len(norm_line) <= 200:
                    wlen = max(min_len, 16)
                    if len(norm_line) >= wlen:
                        for idx in range(len(norm_line) - wlen + 1):
                            sub = norm_line[idx : idx + wlen]
                            if sub == sub.strip() and sub in norm_text:
                                if sub not in seen:
                                    seen.add(sub)
                                    hits.append(sub)
                                break
    return hits


def load_local_benchmark_references(
    root: Path | None,
    benchmark_id: str,
) -> tuple[dict[str, list[str]], list[str]]:
    """Read-only extraction of reference strings from local ``data/benchmarks/<cid>/tasks.jsonl`` if present."""
    if root is None or not benchmark_id:
        return {}, []
    base = Path(root)
    candidates = [
        base / "data" / "benchmarks" / benchmark_id / "tasks.jsonl",
        base / "benchmarks" / benchmark_id / "tasks.jsonl",
    ]
    tasks_path = next((p for p in candidates if p.is_file()), None)
    if tasks_path is None:
        return {}, []
    by_task: dict[str, list[str]] = {}
    short_all: list[str] = []
    try:
        with tasks_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    continue
                refs = extract_reference_strings(row)
                if not refs:
                    continue
                tid = str(row.get("task_id") or "")
                if tid:
                    by_task[tid] = refs
                for r in refs:
                    nr = normalize_reference_text(r)
                    if REFERENCE_SUBSTRING_MIN_CHARS <= len(nr) <= 200:
                        short_all.append(nr)
    except (OSError, ValueError):
        return {}, []
    return by_task, short_all


def _sanitize_model_outcomes(raw: Any) -> list[dict[str, Any]]:
    """Convert raw ``model_outcomes`` dict or list into a sorted, label-sanitized list."""
    merged: dict[str, dict[str, int]] = {}
    if isinstance(raw, dict):
        items = [(k, v) for k, v in raw.items() if isinstance(v, dict)]
    elif isinstance(raw, list):
        items = [(it.get("model"), it) for it in raw if isinstance(it, dict)]
    else:
        return []
    for model_name, info in items:
        label = feeds._public_model_label(model_name)
        if not label:
            continue
        agg = merged.setdefault(label, {"attempts": 0, "passed": 0, "scored": 0, "truncated": 0})
        agg["attempts"] += max(0, int(info.get("attempts") or 0))
        agg["passed"] += max(0, int(info.get("passed") or 0))
        agg["scored"] += max(0, int(info.get("scored") or 0))
        trunc = info.get("truncated")
        if trunc is None:
            trunc = info.get("truncated_failures")
        agg["truncated"] += max(0, int(trunc or 0))
    out: list[dict[str, Any]] = []
    for label, agg in sorted(merged.items()):
        entry = {"model": label, **agg}
        extra = sorted(set(entry) - feeds.PUBLIC_SOTA_MODEL_OUTCOME_KEYS)
        if extra:
            raise ValueError(f"model_outcomes entry for {label!r} has non-whitelisted keys {extra}")
        out.append(entry)
    return out


def _load_curated_showcase(
    showcase_dir: Path | None,
    *,
    root: Path | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Load and validate curated pointer-only bilingual showcase rows under ``results/sota/showcase/``."""
    if showcase_dir is None or not Path(showcase_dir).is_dir():
        return {}
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for path in sorted(Path(showcase_dir).glob("*.jsonl")):
        cid = path.stem
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            where = f"{path.name}:{lineno}"
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"showcase {where}: expected JSON object")
            extra = sorted(set(row) - feeds.PUBLIC_SHOWCASE_INPUT_KEYS)
            if extra:
                raise ValueError(f"showcase {where}: non-whitelisted keys {extra}")
            ledgers.check_payload_keys(row, table=f"results/sota/showcase/{path.name}")
            tid = str(row.get("task_id") or "").strip()
            if not tid:
                raise ValueError(f"showcase {where}: missing task_id")
            fmode = str(row.get("failure_mode") or "capability").strip()
            if fmode not in _VALID_FAILURE_MODES:
                raise ValueError(f"showcase {where}: unsupported failure_mode {fmode!r}")
            diag = row.get("diagnosis")
            if diag is not None:
                if not isinstance(diag, dict) or set(diag) != {"zh", "en"}:
                    raise ValueError(f"showcase {where}: diagnosis must have exact keys zh and en")
                for lk in ("zh", "en"):
                    val = diag[lk]
                    if not isinstance(val, str) or not val.strip() or len(val) > 300:
                        raise ValueError(f"showcase {where}: diagnosis.{lk} must be non-empty string <= 300 chars")
                    leaks_found = sorted(
                        set(privacy.scan_text_for_leaks(val, root=root))
                        | set(hf_export.scan_text_for_leaks(val, root=root))
                    )
                    if leaks_found:
                        raise ValueError(f"showcase {where}: privacy/leak check refused diagnosis.{lk}: {leaks_found}")
            row_url = row.get("upstream_row_url")
            if row_url is not None and (not isinstance(row_url, str) or not row_url.startswith(("http://", "https://"))):
                raise ValueError(f"showcase {where}: upstream_row_url must be null or http(s) URL")
            out[(cid, tid)] = {
                "failure_mode": fmode,
                "diagnosis": diag,
                "upstream_row_url": row_url,
                "errata_id": str(row["errata_id"]) if row.get("errata_id") else None,
            }
    return out


def _resolve_disputed_metadata(
    bid: str,
    tid: str,
    review_event: dict[str, Any] | None,
    errata_recs: list[dict[str, Any]],
) -> tuple[str, str | None, dict[str, str]]:
    """Map a disputed task to clean pointer-only ``(failure_mode, errata_id, diagnosis)`` without raw event text."""
    reason_raw = str((review_event or {}).get("reason") or "")
    reason_upper = reason_raw.upper()
    if "DISPUTED_GRADER" in reason_upper or "DISPUTED_JUDGE" in reason_upper:
        failure_mode = "grader"
    elif "HARNESS" in reason_upper and "UPSTREAM" not in reason_upper:
        failure_mode = "harness_defect"
    else:
        failure_mode = "upstream_defect"

    bid_errata = [r for r in errata_recs if bid in (r.get("benchmark_ids") or [])]
    errata_id: str | None = None
    # 1. Exact task_refs match
    for rec in bid_errata:
        if any(str(ref.get("task_id") or "") == tid for ref in (rec.get("task_refs") or [])):
            errata_id = str(rec["id"])
            break
    # 2. Category-matched benchmark errata
    if errata_id is None and bid_errata:
        want_kind = "dynbench_fix" if failure_mode in ("grader", "harness_defect") else "upstream_defect"
        matched = [r for r in bid_errata if ledgers.errata_kind(str(r.get("defect_category") or "")) == want_kind]
        chosen = matched[-1] if matched else bid_errata[-1]
        errata_id = str(chosen["id"])

    if failure_mode == "grader":
        diagnosis = {
            "zh": "0%-FN 独立复核认定为评分器严格度或裁判假阴性争议题，已移出有效 SOTA-Fail 集合并关联勘误记录。",
            "en": "Flagged during 0%-FN re-audit as a grader strictness or judge false negative, excluded from active SOTA-Fail and linked to errata.",
        }
    elif failure_mode == "harness_defect":
        diagnosis = {
            "zh": "0%-FN 独立复核认定为评测脚手架或运行环境假阴性争议题，已移出有效 SOTA-Fail 集合并关联勘误记录。",
            "en": "Flagged during 0%-FN re-audit as a harness or runtime false negative, excluded from active SOTA-Fail and linked to errata.",
        }
    else:
        diagnosis = {
            "zh": "0%-FN 独立复核确认为上游题目、测试脚手架或评分细则缺陷，已标记为争议坏题并关联勘误记录。",
            "en": "Confirmed during 0%-FN re-audit as an upstream task, test-harness, or rubric defect, marked disputed and linked to errata.",
        }
    return failure_mode, errata_id, diagnosis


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
    showcase_dir: Path | None = None,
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
    errata_recs = ledgers.load_errata(Path(root), missing_ok=True) if root is not None else []
    resolved_showcase_dir = showcase_dir
    if resolved_showcase_dir is None:
        candidate_dirs = [Path(output_dir) / "showcase"]
        if root is not None:
            candidate_dirs.append(Path(root) / "results" / "sota" / "showcase")
        resolved_showcase_dir = next((p for p in candidate_dirs if p.is_dir()), None)
    curated_showcase = _load_curated_showcase(resolved_showcase_dir, root=root)
    ref_cache: dict[str, tuple[dict[str, list[str]], list[str]]] = {}

    def _refs_for(bid_: str, tid_: str) -> list[str]:
        if bid_ not in ref_cache:
            ref_cache[bid_] = load_local_benchmark_references(root, bid_)
        by_tid, short_all = ref_cache[bid_]
        return list(by_tid.get(tid_) or []) + short_all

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

        model_outcomes = _sanitize_model_outcomes(rec.get("model_outcomes"))
        curated = curated_showcase.get((bid, tid))
        review_ev = events_by_id.get(str(rec.get("review_ref") or ""))
        if curated is not None:
            failure_mode = curated["failure_mode"]
            diagnosis = curated["diagnosis"]
            upstream_row_url = curated["upstream_row_url"]
            errata_id = curated.get("errata_id")
        elif status == "disputed":
            failure_mode, errata_id, diagnosis = _resolve_disputed_metadata(bid, tid, review_ev, errata_recs)
            upstream_row_url = None
        else:
            failure_mode = str(rec.get("failure_mode") or rec.get("failure_category") or "capability")
            errata_id = str(rec["errata_id"]) if rec.get("errata_id") else None
            diagnosis = None
            upstream_row_url = None

        # Reference-Substring Leak Guard (zero model calls, read-only check against local tasks.jsonl)
        if diagnosis is not None:
            local_refs = _refs_for(bid, tid)
            for lk in ("zh", "en"):
                dval = diagnosis.get(lk)
                if not dval:
                    continue
                leaks_found = sorted(
                    set(privacy.scan_text_for_leaks(dval, root=root))
                    | set(hf_export.scan_text_for_leaks(dval, root=root))
                )
                if leaks_found:
                    raise ValueError(f"{key}: privacy/leak check refused diagnosis.{lk}: {leaks_found}")
                if local_refs:
                    ref_hits = check_reference_substrings(dval, local_refs)
                    if ref_hits:
                        raise ValueError(
                            f"{key}: reference-substring leak guard refused diagnosis.{lk} "
                            f"(matched >= {REFERENCE_SUBSTRING_MIN_CHARS}-char reference substring: {ref_hits[:3]})"
                        )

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
            "failure_category": str(rec.get("failure_category") or failure_mode),
            "failure_mode": failure_mode,
            "errata_id": errata_id,
            "area": area_map.get(bid) or rec.get("area"),
            "review_ref": rec.get("review_ref"),
            "model_outcomes": model_outcomes,
            "diagnosis": diagnosis,
            "upstream_row_url": upstream_row_url,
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
    panel_models: list[str] | None = None
    if frozen_panel is not None:
        panel_doc = frozen_mod.load_panel(Path(frozen_panel))
        panel_fp = str(panel_doc.get("panel_hash") or "")[:16] or None
        members = panel_doc.get("members") or []
        panel_size = len(members)
        min_attempts = int(panel_doc.get("min_attempts") or 1)
        panel_models = sorted({
            feeds._public_model_label(m.get("model_config_id") if isinstance(m, dict) else m)
            for m in members
            if feeds._public_model_label(m.get("model_config_id") if isinstance(m, dict) else m)
        }) or None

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
        if panel_models is None and isinstance(adoc.get("dual_gates"), list):
            clean_gates = [feeds._public_model_label(m) for m in adoc["dual_gates"] if feeds._public_model_label(m)]
            if clean_gates:
                panel_models = clean_gates
                if panel_size is None:
                    panel_size = len(clean_gates)
                if min_attempts is None:
                    min_attempts = 1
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
        archived_bids = sorted(audited_bids)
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
            "panel_models": panel_models,
            "hf_bundle": hf_bundle_info,
        },
        "pending_candidates": pending_total,
        "pending_benchmarks": pending_benchmarks,
        "benchmarks": dict(sorted(benchmarks_summary.items())),
    }

    # G2 + Leak scan before writing anything to disk
    ledgers.check_payload_keys(summary, table="results/sota/summary.json")
    summary_text = json.dumps(summary, indent=2, ensure_ascii=False) + "\n"
    summary_leaks = sorted(
        set(hf_export.scan_text_for_leaks(summary_text, root=root))
        | set(privacy.scan_text_for_leaks(summary_text, root=root))
    )
    if summary_leaks:
        raise ValueError(f"Privacy/leak check refused results/sota/summary.json: {', '.join(summary_leaks)}")

    serialized_shards: dict[str, str] = {}
    for bid, rows in sorted(by_bench.items()):
        rows.sort(key=lambda r: (str(r.get("activated_at") or ""), str(r.get("task_id") or "")))
        shard_name = _safe_shard_name(bid)
        body = "\n".join(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows) + "\n"
        shard_leaks = sorted(
            set(hf_export.scan_text_for_leaks(body, root=root))
            | set(privacy.scan_text_for_leaks(body, root=root))
        )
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
