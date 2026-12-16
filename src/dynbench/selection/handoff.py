"""Pointer-only Split-Cascade Handoff (`export-handoff` / `merge-handoff`).

Enables a two-party split SOTA-Fail cascade with zero raw payload leakage and
strict protocol-lock verification:

1. ``export_handoff(...)``:
   Reads one or more Stage-1 (cheap/pre-screen) bench run journals, applies
   monotonic fail-fast pruning (any task with ``passed is True`` in any stage is
   eliminated), blocks by default when any unresolved task is unscored
   (``passed is None``) so operators ``--resume`` first, and writes two strictly
   pointer-only files into ``out_dir``:

   * ``handoff_manifest.json`` (``dynbench-handoff/v1``): exact protocol lock
     metadata (``tasks_sha256``, ``entry_sha256``, ``max_output_tokens``,
     ``judge_models``, ``protocol_fingerprints``), per-benchmark counts,
     residual/unscored task IDs, and ready-to-run ``partner_command``.
   * ``residual_filter.json`` (``dynbench-cascade-plan/v1``): task-filter JSON
     natively accepted by both ``scripts/sota/run_cascade.py --initial-filter``
     and ``dynbench bench run --task-filter``.

2. ``merge_handoff(...)``:
   Reads ``handoff_manifest.json``, local Stage-1 journals, and collaborator
   Stage-2 journals; enforces strict protocol & fingerprint parity (failing with
   ``ProtocolDriftError`` when ``strict_fingerprint=True`` and any locked field
   drifted); verifies remote coverage of every expected residual task (reporting
   missing, unscored, and truncated remote tasks explicitly); and writes a
   deduplicated ``merged.jsonl`` plus pointer-only ``merge_report.json``.
"""
from __future__ import annotations

import json
import shlex
import subprocess
from collections import defaultdict
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from ..benchmarks import ledgers
from ..core.io import digest, file_digest, utc_now, write_text_atomic
from ..core.privacy import scan_text_for_leaks
from ..core.resources import data_root
from .cascade import CASCADE_SCHEMA
from .frozen_panel import PRE_JUDGE_ERROR_STATUSES
from .judge_policy import (
    benchmark_judge_policy,
    canonical_model_name,
    is_self_judging,
    load_judge_policy,
)
from .screen import independent_rows, load_rows

HANDOFF_SCHEMA = "dynbench-handoff/v1"
MERGE_REPORT_SCHEMA = "dynbench-handoff-merge/v1"
RESIDUAL_FILTER_FILENAME = "residual_filter.json"
HANDOFF_MANIFEST_FILENAME = "handoff_manifest.json"
MERGED_JOURNAL_FILENAME = "merged.jsonl"
MERGE_REPORT_FILENAME = "merge_report.json"

FORBIDDEN_HANDOFF_KEYS: frozenset[str] = ledgers.FORBIDDEN_PAYLOAD_KEYS | frozenset({
    "answer_raw",
    "answer_extracted",
    "extracted_answer",
    "reference",
    "gold",
    "target",
    "response",
    "response_text",
    "model_response",
    "canonical_solution",
    "solution",
})


class HandoffError(ValueError):
    """Base error for Split-Cascade handoff export/merge failures."""


class UnscoredTasksError(HandoffError):
    """Raised when Stage-1 journals contain unscored tasks and ``allow_unscored=False``."""

    def __init__(self, message: str, unscored_tasks: dict[str, list[str]]):
        super().__init__(message)
        self.unscored_tasks = unscored_tasks


class ProtocolDriftError(HandoffError):
    """Raised when Stage-1 and Stage-2 protocol locks disagree."""

    def __init__(self, message: str, drifts: list[dict[str, Any]]):
        super().__init__(message)
        self.drifts = drifts


class HandoffLeakError(HandoffError):
    """Raised when a pointer-only handoff artifact would leak raw payloads or secrets."""


def _normalize_paths(paths: Path | str | Sequence[Path | str] | None) -> list[Path]:
    if paths is None:
        return []
    if isinstance(paths, (Path, str)):
        return [Path(paths)]
    return [Path(p) for p in paths]


def _normalize_benchmark_ids(benchmark_id: str | Sequence[str] | None) -> set[str] | None:
    if benchmark_id is None:
        return None
    raw_items = [benchmark_id] if isinstance(benchmark_id, str) else list(benchmark_id)
    selected = {part.strip() for item in raw_items for part in str(item).split(",") if part.strip()}
    return selected or None


def _resolve_repo_root(repo_root: Path | str | None) -> Path | None:
    if repo_root is not None:
        return Path(repo_root)
    cwd = Path.cwd()
    if (cwd / "configs" / "benchmarks" / "entries").is_dir():
        return cwd
    try:
        root = data_root()
        if (root / "configs" / "benchmarks" / "entries").is_dir():
            return root
    except Exception:
        pass
    return None


def _git_commit(root: Path | None) -> str | None:
    if root is None or not root.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _entry_sha256(root: Path | None, benchmark_id: str) -> str | None:
    if root is None:
        return None
    entry_path = root / "configs" / "benchmarks" / "entries" / f"{benchmark_id}.json"
    if entry_path.is_file():
        return file_digest(entry_path)
    return None


def _extract_source_payload_strings(rows: Iterable[dict[str, Any]]) -> list[str]:
    """Collect distinctive raw payload strings from source rows to verify zero leakage."""
    safe_ids: set[str] = set()
    raw_candidates: list[str] = []

    def _collect_strings(val: Any) -> None:
        if isinstance(val, str):
            text = val.strip()
            if len(text) >= 8:
                raw_candidates.append(text)
        elif isinstance(val, dict):
            for v in val.values():
                _collect_strings(v)
        elif isinstance(val, list):
            for item in val:
                _collect_strings(item)

    for row in rows:
        if not isinstance(row, dict):
            continue
        for id_key in ("benchmark_id", "task_id", "model_config_id", "requested_model", "returned_model",
                       "judge_model_config_id", "judge_requested_model", "source_revision", "grader"):
            v = row.get(id_key)
            if isinstance(v, str) and v:
                safe_ids.add(v)
        for key, value in row.items():
            if str(key) in FORBIDDEN_HANDOFF_KEYS:
                _collect_strings(value)

    seen: set[str] = set()
    secrets: list[str] = []
    for item in raw_candidates:
        if item in safe_ids or item in seen:
            continue
        seen.add(item)
        secrets.append(item)
    return secrets


def _check_forbidden_keys(obj: Any, *, label: str, path: str = "$") -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if str(key) in FORBIDDEN_HANDOFF_KEYS:
                raise HandoffLeakError(
                    f"Pointer-only check refused {label}: forbidden payload key {key!r} at {path}.{key}"
                )
            _check_forbidden_keys(value, label=label, path=f"{path}.{key}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_forbidden_keys(item, label=label, path=f"{path}[{idx}]")


def _assert_pointer_only(
    payload: dict[str, Any],
    *,
    label: str,
    root: Path | None = None,
    forbidden_strings: Sequence[str] = (),
) -> str:
    """Validate strict pointer-only & zero-leak compliance and return canonical JSON text."""
    _check_forbidden_keys(payload, label=label)
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    leaks = scan_text_for_leaks(text, root=root)
    if leaks:
        raise HandoffLeakError(
            f"Privacy/leak check refused {label}: detected {', '.join(leaks)}"
        )
    for secret in forbidden_strings:
        if secret in text:
            raise HandoffLeakError(
                f"Pointer-only check refused {label}: raw source payload string leaked into artifact"
            )
    return text


def _row_tasks_sha256(row: dict[str, Any]) -> str | None:
    val = row.get("tasks_file_sha256") or row.get("tasks_sha256")
    return str(val).strip() if isinstance(val, str) and val.strip() else None


def _row_judge_model(row: dict[str, Any]) -> str | None:
    for key in ("judge_requested_model", "judge_model_config_id", "judge_model"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _row_judge_cli_id(row: dict[str, Any]) -> str | None:
    for key in ("judge_model_config_id", "judge_model", "judge_requested_model"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _row_max_output_tokens(row: dict[str, Any]) -> int | None:
    val = row.get("max_output_tokens")
    if isinstance(val, bool) or val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _is_truncated_fail(row: dict[str, Any]) -> bool:
    return row.get("passed") is False and bool(row.get("output_truncated") or row.get("truncated"))


def _quote_arg(value: str) -> str:
    return shlex.quote(value)


def _build_partner_command(
    benchmark_ids: Sequence[str],
    *,
    max_output_tokens: int | list[int] | None,
    judge_cli_model: str | None,
    filter_filename: str = RESIDUAL_FILTER_FILENAME,
    out_dir_hint: str = ".local/stage2-handoff",
) -> str:
    parts = [
        "python",
        "scripts/sota/run_cascade.py",
        "--config",
        ".local/models.toml",
        "--stages",
        "gpt-6.3-astra:1",
    ]
    for bid in benchmark_ids:
        parts.extend(["--select", _quote_arg(bid)])
    parts.extend(["--initial-filter", _quote_arg(filter_filename)])
    mot_val: int | None = None
    if isinstance(max_output_tokens, int):
        mot_val = max_output_tokens
    elif isinstance(max_output_tokens, list) and max_output_tokens:
        mot_val = max(int(x) for x in max_output_tokens)
    if mot_val is not None:
        parts.extend(["--max-output-tokens", str(mot_val)])
    if judge_cli_model:
        parts.extend(["--judge", _quote_arg(judge_cli_model)])
    parts.extend(["--out-dir", _quote_arg(out_dir_hint)])
    return " ".join(parts)


def _collect_benchmark_protocol(
    bid: str,
    bench_rows: list[dict[str, Any]],
    *,
    repo_root: Path | None,
) -> dict[str, Any]:
    tasks_shas: set[str] = set()
    stage1_models: set[str] = set()
    judge_models: set[str] = set()
    judge_cli_ids: set[str] = set()
    judge_fps: set[str] = set()
    max_tokens: set[int] = set()
    task_proto_hashes: set[str] = set()
    comp_shas: set[str] = set()
    graders: set[str] = set()
    source_revs: set[str] = set()
    by_model_fps: dict[str, set[str]] = defaultdict(set)

    for row in bench_rows:
        mid = row.get("model_config_id")
        if isinstance(mid, str) and mid:
            stage1_models.add(mid)
        tsha = _row_tasks_sha256(row)
        if tsha:
            tasks_shas.add(tsha)
        is_pre_env_err = row.get("passed") is None and row.get("status") == "environment_error"
        mot = _row_max_output_tokens(row)
        if mot is not None and not is_pre_env_err:
            max_tokens.add(mot)
        tph = row.get("task_protocol_hash")
        if isinstance(tph, str) and tph.strip():
            task_proto_hashes.add(tph.strip())
        csha = row.get("composition_sha256")
        if isinstance(csha, str) and csha.strip():
            comp_shas.add(csha.strip())
        grd = row.get("grader")
        if isinstance(grd, str) and grd.strip():
            graders.add(grd.strip())
        srev = row.get("source_revision")
        if isinstance(srev, str) and srev.strip():
            source_revs.add(srev.strip())
        pfp = row.get("protocol_fingerprint_sha256")
        if isinstance(pfp, str) and pfp.strip() and isinstance(mid, str) and mid:
            by_model_fps[mid].add(pfp.strip())
        if not (row.get("passed") is None and row.get("status") in PRE_JUDGE_ERROR_STATUSES):
            jm = _row_judge_model(row)
            if jm:
                judge_models.add(jm)
            jcli = _row_judge_cli_id(row)
            if jcli:
                judge_cli_ids.add(jcli)
            jfp = row.get("judge_model_config_fingerprint")
            if isinstance(jfp, str) and jfp.strip():
                judge_fps.add(jfp.strip())

    if len(tasks_shas) > 1:
        drifts = [{
            "benchmark_id": bid,
            "field": "tasks_sha256",
            "expected": sorted(tasks_shas)[0],
            "observed": sorted(tasks_shas),
            "reason": "stage1_journals_mixed_tasks_sha256",
        }]
        raise ProtocolDriftError(
            f"Stage-1 journals for {bid!r} contain conflicting tasks_file_sha256 values: {sorted(tasks_shas)}",
            drifts,
        )

    tasks_sha256 = next(iter(tasks_shas)) if tasks_shas else None
    sorted_mot = sorted(max_tokens)
    mot_field: int | list[int] | None
    if len(sorted_mot) == 1:
        mot_field = sorted_mot[0]
    elif len(sorted_mot) > 1:
        mot_field = sorted_mot
    else:
        mot_field = None

    return {
        "tasks_sha256": tasks_sha256,
        "entry_sha256": _entry_sha256(repo_root, bid),
        "stage1_models": sorted(stage1_models),
        "judge_models": sorted(judge_models),
        "judge_cli_ids": sorted(judge_cli_ids),
        "max_output_tokens": mot_field,
        "protocol_fingerprints": {
            "task_protocol_hashes": sorted(task_proto_hashes),
            "composition_sha256s": sorted(comp_shas),
            "graders": sorted(graders),
            "source_revisions": sorted(source_revs),
            "judge_config_fingerprints": sorted(judge_fps),
            "by_model": {m: sorted(fps) for m, fps in sorted(by_model_fps.items())},
        },
    }


def export_handoff(
    journal_paths: Path | str | Sequence[Path | str],
    out_dir: Path | str,
    benchmark_id: str | Sequence[str] | None = None,
    allow_unscored: bool = False,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Export a pointer-only Stage-1 -> Stage-2 residual filter and protocol lock manifest."""
    paths = _normalize_paths(journal_paths)
    if not paths:
        raise HandoffError("export_handoff requires at least one Stage-1 journal path")
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"Stage-1 journal not found: {path}")

    raw_rows = load_rows(paths)
    selected_bids = _normalize_benchmark_ids(benchmark_id)
    if selected_bids is not None:
        raw_rows = [r for r in raw_rows if str(r.get("benchmark_id") or "") in selected_bids]
    if not raw_rows:
        scope = f" matching benchmark_id={sorted(selected_bids)}" if selected_bids else ""
        raise HandoffError(f"No journal rows found{scope}")

    source_secrets = _extract_source_payload_strings(raw_rows)
    dedup_rows = independent_rows(raw_rows)

    by_bench_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_bench_task: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for row in dedup_rows:
        bid = str(row.get("benchmark_id") or "").strip()
        tid = str(row.get("task_id") or "").strip()
        if not bid or not tid:
            continue
        by_bench_rows[bid].append(row)
        by_bench_task[bid][tid].append(row)

    if not by_bench_task:
        raise HandoffError("No valid (benchmark_id, task_id) rows found in Stage-1 journals")

    resolved_root = _resolve_repo_root(repo_root)
    git_sha = _git_commit(resolved_root)

    benchmarks_manifest: dict[str, dict[str, Any]] = {}
    only_tasks: dict[str, list[str]] = {}
    filter_per_benchmark: dict[str, dict[str, int]] = {}
    unscored_by_bench: dict[str, list[str]] = {}
    all_stage1_models: set[str] = set()
    all_max_tokens: set[int] = set()
    all_judge_cli_ids: set[str] = set()

    total_seen = 0
    total_solved = 0
    total_residual = 0
    total_unscored = 0
    total_forwarded = 0

    for bid in sorted(by_bench_task):
        tasks_map = by_bench_task[bid]
        solved_ids: list[str] = []
        residual_ids: list[str] = []
        unscored_ids: list[str] = []
        truncated_fail_ids: list[str] = []

        for tid in sorted(tasks_map):
            attempts = tasks_map[tid]
            if any(r.get("passed") is True for r in attempts):
                solved_ids.append(tid)
            elif any(r.get("passed") is None for r in attempts) or not any(r.get("passed") is False for r in attempts):
                unscored_ids.append(tid)
            else:
                residual_ids.append(tid)
                if any(_is_truncated_fail(r) for r in attempts):
                    truncated_fail_ids.append(tid)

        if unscored_ids:
            unscored_by_bench[bid] = unscored_ids

        proto = _collect_benchmark_protocol(bid, by_bench_rows[bid], repo_root=resolved_root)
        all_stage1_models.update(proto["stage1_models"])
        mot = proto["max_output_tokens"]
        if isinstance(mot, int):
            all_max_tokens.add(mot)
        elif isinstance(mot, list):
            all_max_tokens.update(mot)
        judge_cli_ids = proto.pop("judge_cli_ids")
        all_judge_cli_ids.update(judge_cli_ids)
        judge_cli_model = judge_cli_ids[0] if len(judge_cli_ids) == 1 else (
            proto["judge_models"][0] if len(proto["judge_models"]) == 1 else None
        )

        # Forward residual tasks (and unscored tasks only when explicitly permitted via allow_unscored=True).
        forwarded_ids = sorted(set(residual_ids) | (set(unscored_ids) if allow_unscored else set()))
        if forwarded_ids:
            only_tasks[bid] = forwarded_ids

        bench_total = len(tasks_map)
        total_seen += bench_total
        total_solved += len(solved_ids)
        total_residual += len(residual_ids)
        total_unscored += len(unscored_ids)
        total_forwarded += len(forwarded_ids)

        partner_cmd = _build_partner_command(
            [bid],
            max_output_tokens=mot,
            judge_cli_model=judge_cli_model,
            filter_filename=RESIDUAL_FILTER_FILENAME,
            out_dir_hint=f".local/stage2-{bid}",
        )

        benchmarks_manifest[bid] = {
            "benchmark_id": bid,
            "tasks_sha256": proto["tasks_sha256"],
            "entry_sha256": proto["entry_sha256"],
            "total_seen": bench_total,
            "solved_count": len(solved_ids),
            "residual_count": len(residual_ids),
            "unscored_count": len(unscored_ids),
            "truncated_fail_count": len(truncated_fail_ids),
            "stage1_models": proto["stage1_models"],
            "judge_models": proto["judge_models"],
            "max_output_tokens": mot,
            "protocol_fingerprints": proto["protocol_fingerprints"],
            "residual_task_ids": residual_ids,
            "unscored_task_ids": unscored_ids,
            "expected_remote_task_ids": forwarded_ids,
            "partner_command": partner_cmd,
        }
        filter_per_benchmark[bid] = {
            "total": bench_total,
            "dropped_easy": len(solved_ids),
            "kept_hard": len(residual_ids),
            "kept_unscored": len(unscored_ids) if allow_unscored else 0,
        }

    if unscored_by_bench and not allow_unscored:
        details = "; ".join(
            f"{bid}: {len(tids)} unscored ({', '.join(tids[:5])}{'...' if len(tids) > 5 else ''})"
            for bid, tids in sorted(unscored_by_bench.items())
        )
        raise UnscoredTasksError(
            f"Refusing to export handoff with {total_unscored} unscored Stage-1 task(s) [{details}]. "
            "Run `dynbench bench run --resume` first to resolve unscored rows, or pass --allow-unscored to override.",
            unscored_by_bench,
        )

    pruning_rate = round(total_solved / total_seen, 4) if total_seen else 0.0
    top_mot: int | list[int] | None = (
        next(iter(all_max_tokens)) if len(all_max_tokens) == 1
        else (sorted(all_max_tokens) if all_max_tokens else None)
    )
    top_judge = next(iter(all_judge_cli_ids)) if len(all_judge_cli_ids) == 1 else None
    residual_bids = sorted(only_tasks) if only_tasks else sorted(benchmarks_manifest)
    top_partner_cmd = _build_partner_command(
        residual_bids,
        max_output_tokens=top_mot,
        judge_cli_model=top_judge,
        filter_filename=RESIDUAL_FILTER_FILENAME,
        out_dir_hint=".local/stage2-handoff",
    )

    manifest_body: dict[str, Any] = {
        "schema": HANDOFF_SCHEMA,
        "pointer_only": True,
        "created_at": utc_now(),
        "git_commit": git_sha,
        "allow_unscored": bool(allow_unscored),
        "residual_filter": RESIDUAL_FILTER_FILENAME,
        "summary": {
            "benchmarks": len(benchmarks_manifest),
            "total_seen": total_seen,
            "solved_count": total_solved,
            "residual_count": total_residual,
            "unscored_count": total_unscored,
            "forwarded_count": total_forwarded,
            "pruning_rate": pruning_rate,
        },
        "partner_command": top_partner_cmd,
        "benchmarks": benchmarks_manifest,
    }
    manifest_payload = {**manifest_body, "manifest_sha256": digest(manifest_body)}

    filter_payload: dict[str, Any] = {
        "schema": CASCADE_SCHEMA,
        "pointer_only": True,
        "handoff_schema": HANDOFF_SCHEMA,
        "stage1_models": sorted(all_stage1_models),
        "summary": {
            "total_tasks": total_seen,
            "dropped_easy": total_solved,
            "dropped_unscored": 0 if allow_unscored else total_unscored,
            "unscored_tasks": total_unscored,
            "kept_for_frontier": total_forwarded,
            "estimated_frontier_call_savings": pruning_rate,
        },
        "per_benchmark": filter_per_benchmark,
        "only_tasks": only_tasks,
    }

    manifest_text = _assert_pointer_only(
        manifest_payload,
        label=HANDOFF_MANIFEST_FILENAME,
        root=resolved_root,
        forbidden_strings=source_secrets,
    )
    filter_text = _assert_pointer_only(
        filter_payload,
        label=RESIDUAL_FILTER_FILENAME,
        root=resolved_root,
        forbidden_strings=source_secrets,
    )

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    manifest_file = out_path / HANDOFF_MANIFEST_FILENAME
    filter_file = out_path / RESIDUAL_FILTER_FILENAME
    write_text_atomic(manifest_file, manifest_text)
    write_text_atomic(filter_file, filter_text)

    return {
        **manifest_payload,
        "manifest_path": str(manifest_file),
        "residual_filter_path": str(filter_file),
    }


def _expected_mot_set(raw: Any) -> set[int]:
    if raw is None or isinstance(raw, bool):
        return set()
    if isinstance(raw, int):
        return {raw}
    if isinstance(raw, list):
        return {int(x) for x in raw if not isinstance(x, bool)}
    return set()


def _check_protocol_parity(
    bid: str,
    manifest_bench: dict[str, Any],
    remote_rows: list[dict[str, Any]],
    *,
    judge_policy: dict[str, Any] | None = None,
    allow_cross_gateway_judge: bool = True,
    allow_equivalence_check_substitution: bool = True,
    judge_audit: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Compare remote Stage-2 rows against the benchmark's locked Stage-1 protocol."""
    drifts: list[dict[str, Any]] = []
    seen_drift_keys: set[tuple[str, str, str | None, str]] = set()
    seen_audit_keys: set[tuple[str, str, str | None, str]] = set()
    b_policy = benchmark_judge_policy(bid, judge_policy)
    judge_tier = (b_policy or {}).get("judge_tier")

    def _add_drift(field: str, expected: Any, observed: Any, *, model_id: str | None = None, task_id: str | None = None) -> None:
        key = (bid, field, model_id, json.dumps(observed, sort_keys=True, default=str))
        if key in seen_drift_keys:
            return
        seen_drift_keys.add(key)
        entry: dict[str, Any] = {
            "benchmark_id": bid,
            "field": field,
            "expected": expected,
            "observed": observed,
        }
        if model_id is not None:
            entry["model_config_id"] = model_id
        if task_id is not None:
            entry["task_id"] = task_id
        drifts.append(entry)

    def _add_judge_audit(resolution: str, expected: Any, observed: Any, *, model_id: str | None = None) -> None:
        if judge_audit is None:
            return
        key = (bid, resolution, model_id, json.dumps(observed, sort_keys=True, default=str))
        if key in seen_audit_keys:
            return
        seen_audit_keys.add(key)
        entry: dict[str, Any] = {
            "benchmark_id": bid,
            "judge_tier": judge_tier or "unspecified",
            "resolution": resolution,
            "expected_judges": expected,
            "observed_judges": observed,
        }
        if model_id is not None:
            entry["model_config_id"] = model_id
        judge_audit.append(entry)

    expected_tasks_sha = manifest_bench.get("tasks_sha256")
    expected_mot = _expected_mot_set(manifest_bench.get("max_output_tokens"))
    expected_judges = set(manifest_bench.get("judge_models") or [])
    pf = manifest_bench.get("protocol_fingerprints") or {}
    expected_task_proto = set(pf.get("task_protocol_hashes") or [])
    expected_comp = set(pf.get("composition_sha256s") or [])
    expected_graders = set(pf.get("graders") or [])
    expected_revs = set(pf.get("source_revisions") or [])
    expected_judge_fps = set(pf.get("judge_config_fingerprints") or [])
    expected_by_model = {
        str(m): set(vals) for m, vals in (pf.get("by_model") or {}).items() if isinstance(vals, list)
    }

    remote_fps_by_model: dict[str, set[str]] = defaultdict(set)

    for row in remote_rows:
        mid = str(row.get("model_config_id") or "") or None
        tid = str(row.get("task_id") or "") or None
        is_pre_env_err = row.get("passed") is None and row.get("status") == "environment_error"

        obs_tasks_sha = _row_tasks_sha256(row)
        if expected_tasks_sha and not is_pre_env_err:
            if obs_tasks_sha is None or obs_tasks_sha != expected_tasks_sha:
                _add_drift("tasks_sha256", expected_tasks_sha, obs_tasks_sha, model_id=mid, task_id=tid)
        elif expected_tasks_sha and obs_tasks_sha is not None and obs_tasks_sha != expected_tasks_sha:
            _add_drift("tasks_sha256", expected_tasks_sha, obs_tasks_sha, model_id=mid, task_id=tid)

        obs_mot = _row_max_output_tokens(row)
        if expected_mot and not is_pre_env_err:
            if obs_mot is None or obs_mot not in expected_mot:
                _add_drift("max_output_tokens", sorted(expected_mot), obs_mot, model_id=mid, task_id=tid)

        raw_tph = row.get("task_protocol_hash")
        obs_tph = raw_tph.strip() if isinstance(raw_tph, str) and raw_tph.strip() else None
        if expected_task_proto and not is_pre_env_err:
            if obs_tph is None or obs_tph not in expected_task_proto:
                _add_drift("task_protocol_hash", sorted(expected_task_proto), obs_tph, model_id=mid, task_id=tid)
        elif expected_task_proto and obs_tph is not None and obs_tph not in expected_task_proto:
            _add_drift("task_protocol_hash", sorted(expected_task_proto), obs_tph, model_id=mid, task_id=tid)

        raw_comp = row.get("composition_sha256")
        obs_comp = raw_comp.strip() if isinstance(raw_comp, str) and raw_comp.strip() else None
        if expected_comp and not is_pre_env_err:
            if obs_comp is None or obs_comp not in expected_comp:
                _add_drift("composition_sha256", sorted(expected_comp), obs_comp, model_id=mid, task_id=tid)
        elif expected_comp and obs_comp is not None and obs_comp not in expected_comp:
            _add_drift("composition_sha256", sorted(expected_comp), obs_comp, model_id=mid, task_id=tid)

        raw_grader = row.get("grader")
        obs_grader = raw_grader.strip() if isinstance(raw_grader, str) and raw_grader.strip() else None
        if expected_graders and not is_pre_env_err:
            if obs_grader is None or obs_grader not in expected_graders:
                _add_drift("grader", sorted(expected_graders), obs_grader, model_id=mid, task_id=tid)
        elif expected_graders and obs_grader is not None and obs_grader not in expected_graders:
            _add_drift("grader", sorted(expected_graders), obs_grader, model_id=mid, task_id=tid)

        raw_rev = row.get("source_revision")
        obs_rev = raw_rev.strip() if isinstance(raw_rev, str) and raw_rev.strip() else None
        if expected_revs and not is_pre_env_err:
            if obs_rev is None or obs_rev not in expected_revs:
                _add_drift("source_revision", sorted(expected_revs), obs_rev, model_id=mid, task_id=tid)
        elif expected_revs and obs_rev is not None and obs_rev not in expected_revs:
            _add_drift("source_revision", sorted(expected_revs), obs_rev, model_id=mid, task_id=tid)

        raw_pfp = row.get("protocol_fingerprint_sha256")
        obs_pfp = raw_pfp.strip() if isinstance(raw_pfp, str) and raw_pfp.strip() else None
        if mid and obs_pfp is not None:
            remote_fps_by_model[mid].add(obs_pfp)
        if mid and mid in expected_by_model and expected_by_model[mid]:
            if not is_pre_env_err:
                if obs_pfp is None or obs_pfp not in expected_by_model[mid]:
                    _add_drift(
                        "protocol_fingerprint_sha256",
                        sorted(expected_by_model[mid]),
                        obs_pfp,
                        model_id=mid,
                        task_id=tid,
                    )
            elif obs_pfp is not None and obs_pfp not in expected_by_model[mid]:
                _add_drift(
                    "protocol_fingerprint_sha256",
                    sorted(expected_by_model[mid]),
                    obs_pfp,
                    model_id=mid,
                    task_id=tid,
                )

        # Judge parity on rows that actually reached grading/judging.
        no_judge_call = (
            row.get("passed") is None
            or row.get("extraction_status") == "no_final_answer"
            or row.get("judge_status") == "empty_answer"
        )
        if not no_judge_call:
            obs_judge = _row_judge_model(row)
            obs_judge_names = {obs_judge} if obs_judge else set()
            exp_canon = {canonical_model_name(j) for j in expected_judges if canonical_model_name(j)}
            obs_canon = {canonical_model_name(j) for j in obs_judge_names if canonical_model_name(j)}
            exact_judge_match = bool(obs_judge_names & expected_judges)
            cross_gw_same_model = (
                allow_cross_gateway_judge
                and bool(exp_canon)
                and bool(obs_canon & exp_canon)
            )
            eq_check_sub = (
                allow_equivalence_check_substitution
                and judge_tier == "equivalence_checker"
                and bool(obs_judge_names)
            )
            judge_name_accepted = False
            if expected_judges:
                if not obs_judge_names:
                    _add_drift("judge", sorted(expected_judges), None, model_id=mid, task_id=tid)
                elif exact_judge_match:
                    candidate_ref = str(row.get("requested_model") or mid or "")
                    self_judge_hits = (
                        [j for j in sorted(obs_judge_names) if is_self_judging(candidate_ref, j)]
                        if judge_tier == "equivalence_checker"
                        else []
                    )
                    if self_judge_hits:
                        _add_drift(
                            "judge_self_judging",
                            f"non-self-judging check model for {candidate_ref}",
                            self_judge_hits,
                            model_id=mid,
                            task_id=tid,
                        )
                    else:
                        judge_name_accepted = True
                elif cross_gw_same_model:
                    candidate_ref = str(row.get("requested_model") or mid or "")
                    self_judge_hits = (
                        [j for j in sorted(obs_judge_names) if is_self_judging(candidate_ref, j)]
                        if judge_tier == "equivalence_checker"
                        else []
                    )
                    if self_judge_hits:
                        _add_drift(
                            "judge_self_judging",
                            f"non-self-judging check model for {candidate_ref}",
                            self_judge_hits,
                            model_id=mid,
                            task_id=tid,
                        )
                    else:
                        judge_name_accepted = True
                        _add_judge_audit(
                            "cross_gateway_same_model",
                            sorted(expected_judges),
                            sorted(obs_judge_names),
                            model_id=mid,
                        )
                elif eq_check_sub:
                    candidate_ref = str(row.get("requested_model") or mid or "")
                    self_judge_hits = [j for j in sorted(obs_judge_names) if is_self_judging(candidate_ref, j)]
                    if self_judge_hits:
                        _add_drift(
                            "judge_self_judging",
                            f"non-self-judging check model for {candidate_ref}",
                            self_judge_hits,
                            model_id=mid,
                            task_id=tid,
                        )
                    else:
                        judge_name_accepted = True
                        _add_judge_audit(
                            "equivalence_checker_substitution",
                            sorted(expected_judges),
                            sorted(obs_judge_names),
                            model_id=mid,
                        )
                else:
                    _add_drift("judge", sorted(expected_judges), sorted(obs_judge_names), model_id=mid, task_id=tid)
            raw_jfp = row.get("judge_model_config_fingerprint")
            obs_jfp = raw_jfp.strip() if isinstance(raw_jfp, str) and raw_jfp.strip() else None
            if expected_judge_fps and (obs_jfp is None or obs_jfp not in expected_judge_fps):
                if not exact_judge_match and cross_gw_same_model and judge_name_accepted:
                    _add_judge_audit(
                        "cross_gateway_fingerprint_waived",
                        sorted(expected_judges),
                        sorted(obs_judge_names),
                        model_id=mid,
                    )
                elif eq_check_sub and judge_name_accepted:
                    pass
                else:
                    _add_drift(
                        "judge_model_config_fingerprint",
                        sorted(expected_judge_fps),
                        obs_jfp,
                        model_id=mid,
                        task_id=tid,
                    )

    # Also catch protocol drift within Stage 2 itself (same model run under 2 different fingerprints).
    for mid, fps in sorted(remote_fps_by_model.items()):
        if len(fps) > 1:
            _add_drift(
                "protocol_fingerprint_sha256",
                sorted(fps)[0],
                sorted(fps),
                model_id=mid,
            )

    return drifts


def _dedupe_merged_rows(local_rows: list[dict[str, Any]], remote_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    combined = independent_rows(list(local_rows) + list(remote_rows))
    combined.sort(
        key=lambda r: (
            str(r.get("benchmark_id") or ""),
            str(r.get("task_id") or ""),
            str(r.get("model_config_id") or ""),
            int(r.get("attempt", 0) or 0),
        )
    )
    return combined


def merge_handoff(
    local_journals: Path | str | Sequence[Path | str],
    remote_journals: Path | str | Sequence[Path | str],
    manifest_path: Path | str,
    out_dir: Path | str,
    panel_models: Sequence[str] | None = None,
    min_attempts: int = 1,
    strict_fingerprint: bool = True,
    *,
    allow_cross_gateway_judge: bool = True,
    allow_equivalence_check_substitution: bool = True,
    judge_policy: dict[str, Any] | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Verify protocol parity and merge local Stage-1 and remote Stage-2 journals."""
    if min_attempts < 1:
        raise HandoffError("min_attempts must be >= 1")

    mpath = Path(manifest_path)
    if not mpath.is_file():
        raise FileNotFoundError(f"Handoff manifest not found: {mpath}")
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema") != HANDOFF_SCHEMA:
        raise HandoffError(f"{mpath}: expected schema {HANDOFF_SCHEMA!r}")
    declared_sha = manifest.get("manifest_sha256")
    if not isinstance(declared_sha, str) or not declared_sha.strip():
        raise HandoffError(f"{mpath}: missing or invalid manifest_sha256")
    body = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    computed_sha = digest(body)
    if computed_sha != declared_sha.strip():
        raise HandoffError(
            f"{mpath}: manifest_sha256 mismatch (declared {declared_sha!r}, computed {computed_sha!r})"
        )
    manifest_benchmarks = manifest.get("benchmarks")
    if not isinstance(manifest_benchmarks, dict) or not manifest_benchmarks:
        raise HandoffError(f"{mpath}: manifest contains no benchmarks")

    local_paths = _normalize_paths(local_journals)
    remote_paths = _normalize_paths(remote_journals)
    if not local_paths:
        raise HandoffError("merge_handoff requires at least one local Stage-1 journal path")
    for p in local_paths:
        if not p.is_file():
            raise FileNotFoundError(f"Local journal not found: {p}")
    for p in remote_paths:
        if not p.is_file():
            raise FileNotFoundError(f"Remote journal not found: {p}")

    local_raw = load_rows(local_paths)
    remote_raw = load_rows(remote_paths)
    source_secrets = _extract_source_payload_strings(local_raw + remote_raw)

    local_ind = independent_rows(local_raw)
    remote_ind = independent_rows(remote_raw)
    merged_rows = _dedupe_merged_rows(local_raw, remote_raw)

    local_by_bench: dict[str, list[dict[str, Any]]] = defaultdict(list)
    remote_by_bench: dict[str, list[dict[str, Any]]] = defaultdict(list)
    merged_by_bench_task: dict[str, dict[str, dict[str, list[dict[str, Any]]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    remote_by_bench_task: dict[str, dict[str, dict[str, list[dict[str, Any]]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )

    for row in local_ind:
        bid = str(row.get("benchmark_id") or "").strip()
        if bid:
            local_by_bench[bid].append(row)
    for row in remote_ind:
        bid = str(row.get("benchmark_id") or "").strip()
        tid = str(row.get("task_id") or "").strip()
        mid = str(row.get("model_config_id") or "").strip()
        if bid:
            remote_by_bench[bid].append(row)
        if bid and tid and mid:
            remote_by_bench_task[bid][tid][mid].append(row)
    for row in merged_rows:
        bid = str(row.get("benchmark_id") or "").strip()
        tid = str(row.get("task_id") or "").strip()
        mid = str(row.get("model_config_id") or "").strip()
        if bid and tid and mid:
            merged_by_bench_task[bid][tid][mid].append(row)

    resolved_root = _resolve_repo_root(repo_root)
    active_judge_policy = judge_policy if judge_policy is not None else load_judge_policy(root=resolved_root)

    all_drifts: list[dict[str, Any]] = []
    judge_audit: list[dict[str, Any]] = []
    for bid in sorted(manifest_benchmarks):
        all_drifts.extend(
            _check_protocol_parity(
                bid,
                manifest_benchmarks[bid],
                remote_by_bench.get(bid, []),
                judge_policy=active_judge_policy,
                allow_cross_gateway_judge=allow_cross_gateway_judge,
                allow_equivalence_check_substitution=allow_equivalence_check_substitution,
                judge_audit=judge_audit,
            )
        )

    if all_drifts and strict_fingerprint:
        summary_bits = [
            f"{d['benchmark_id']}: {d['field']} expected {d['expected']!r} got {d['observed']!r}"
            + (f" (model={d['model_config_id']})" if d.get("model_config_id") else "")
            for d in all_drifts
        ]
        raise ProtocolDriftError(
            "Protocol drift detected during handoff merge: " + "; ".join(summary_bits),
            all_drifts,
        )

    explicit_panel = sorted(set(panel_models)) if panel_models else None
    local_models_global = sorted({str(r["model_config_id"]) for r in local_ind if r.get("model_config_id")})
    remote_models_global = sorted({str(r["model_config_id"]) for r in remote_ind if r.get("model_config_id")})

    per_benchmark_report: dict[str, dict[str, Any]] = {}
    candidates_list: list[dict[str, str]] = []
    candidate_task_ids: dict[str, list[str]] = {}
    remote_missing_all: list[dict[str, Any]] = []
    remote_unscored_all: list[dict[str, Any]] = []
    remote_truncated_all: list[dict[str, Any]] = []

    total_tasks = 0
    total_stage1_solved = 0
    total_stage2_solved = 0
    total_candidates = 0
    total_remote_missing = 0
    total_remote_unscored = 0
    total_remote_truncated = 0

    for bid in sorted(manifest_benchmarks):
        m_bench = manifest_benchmarks[bid]
        expected_remote = list(
            m_bench["expected_remote_task_ids"]
            if "expected_remote_task_ids" in m_bench
            else m_bench.get("residual_task_ids") or []
        )
        bench_local_models = sorted({str(r["model_config_id"]) for r in local_by_bench.get(bid, []) if r.get("model_config_id")})
        bench_remote_models = sorted({str(r["model_config_id"]) for r in remote_by_bench.get(bid, []) if r.get("model_config_id")})
        if explicit_panel is not None:
            required_panel = list(explicit_panel)
            required_remote = [m for m in explicit_panel if m not in set(bench_local_models)]
            if not required_remote:
                required_remote = list(bench_remote_models)
        else:
            required_remote = list(bench_remote_models) or list(remote_models_global)
            required_panel = sorted(set(bench_local_models) | set(required_remote))

        bench_stage1_solved = int(m_bench.get("solved_count", 0))
        bench_total = int(m_bench.get("total_seen", bench_stage1_solved + len(expected_remote)))
        bench_stage2_solved: list[str] = []
        bench_candidates: list[str] = []
        bench_missing: list[dict[str, Any]] = []
        bench_unscored: list[dict[str, Any]] = []
        bench_truncated: list[dict[str, Any]] = []

        remote_panel_set = set(required_panel) | set(required_remote)
        for tid in expected_remote:
            r_by_model = remote_by_bench_task[bid].get(tid, {})
            m_by_model = merged_by_bench_task[bid].get(tid, {})

            # Any panel remote model solving the task eliminates it in Stage 2.
            if any(
                r.get("passed") is True
                for mid_r, rows in r_by_model.items()
                if (not remote_panel_set or mid_r in remote_panel_set)
                for r in rows
            ):
                bench_stage2_solved.append(tid)
                continue

            # If Stage-2 had no models at all for a non-empty expected residual set, every task is missing.
            if not required_remote:
                item = {"benchmark_id": bid, "task_id": tid, "missing_models": ["<no_remote_models>"]}
                bench_missing.append(item)
                remote_missing_all.append(item)
                continue

            missing_models = [m for m in required_remote if not r_by_model.get(m)]
            if missing_models:
                item = {"benchmark_id": bid, "task_id": tid, "missing_models": sorted(missing_models)}
                bench_missing.append(item)
                remote_missing_all.append(item)
                continue

            # Check remote unscored / insufficient scored attempts.
            unscored_models: list[str] = []
            truncated_models: list[str] = []
            for m in required_remote:
                m_rows = r_by_model.get(m, [])
                scored = [r for r in m_rows if r.get("passed") is not None]
                has_unscored = any(r.get("passed") is None for r in m_rows)
                if has_unscored or len(scored) < min_attempts:
                    unscored_models.append(m)
                elif any(_is_truncated_fail(r) for r in scored):
                    truncated_models.append(m)

            if unscored_models:
                item = {"benchmark_id": bid, "task_id": tid, "unscored_models": sorted(unscored_models)}
                bench_unscored.append(item)
                remote_unscored_all.append(item)
                continue

            if truncated_models:
                item = {"benchmark_id": bid, "task_id": tid, "truncated_models": sorted(truncated_models)}
                bench_truncated.append(item)
                remote_truncated_all.append(item)
                continue

            # Verify full required panel across merged (Stage-1 + Stage-2) rows.
            panel_missing = [m for m in required_panel if not m_by_model.get(m)]
            if panel_missing:
                item = {"benchmark_id": bid, "task_id": tid, "missing_models": sorted(panel_missing)}
                bench_missing.append(item)
                remote_missing_all.append(item)
                continue

            panel_solved = any(
                r.get("passed") is True
                for m in required_panel
                for r in m_by_model.get(m, [])
            )
            if panel_solved:
                bench_stage2_solved.append(tid)
                continue

            panel_unscored = [
                m for m in required_panel
                if any(r.get("passed") is None for r in m_by_model.get(m, []))
                or sum(1 for r in m_by_model.get(m, []) if r.get("passed") is not None) < min_attempts
            ]
            if panel_unscored:
                item = {"benchmark_id": bid, "task_id": tid, "unscored_models": sorted(panel_unscored)}
                bench_unscored.append(item)
                remote_unscored_all.append(item)
                continue

            panel_truncated = [
                m for m in required_panel
                if any(_is_truncated_fail(r) for r in m_by_model.get(m, []))
            ]
            if panel_truncated:
                item = {"benchmark_id": bid, "task_id": tid, "truncated_models": sorted(panel_truncated)}
                bench_truncated.append(item)
                remote_truncated_all.append(item)
                continue

            bench_candidates.append(tid)
            candidates_list.append({"benchmark_id": bid, "task_id": tid})

        if bench_candidates:
            candidate_task_ids[bid] = bench_candidates

        total_tasks += bench_total
        total_stage1_solved += bench_stage1_solved
        total_stage2_solved += len(bench_stage2_solved)
        total_candidates += len(bench_candidates)
        total_remote_missing += len(bench_missing)
        total_remote_unscored += len(bench_unscored)
        total_remote_truncated += len(bench_truncated)

        per_benchmark_report[bid] = {
            "benchmark_id": bid,
            "total_tasks": bench_total,
            "stage1_solved": bench_stage1_solved,
            "expected_remote_count": len(expected_remote),
            "stage2_solved": len(bench_stage2_solved),
            "candidate_count": len(bench_candidates),
            "remote_missing_count": len(bench_missing),
            "remote_unscored_count": len(bench_unscored),
            "remote_truncated_count": len(bench_truncated),
            "local_models": bench_local_models,
            "remote_models": bench_remote_models,
            "required_panel": required_panel,
            "candidate_task_ids": bench_candidates,
            "remote_missing_task_ids": [x["task_id"] for x in bench_missing],
            "remote_unscored_task_ids": [x["task_id"] for x in bench_unscored],
            "remote_truncated_task_ids": [x["task_id"] for x in bench_truncated],
        }

    extra_remote_benchmarks = sorted(set(remote_by_bench) - set(manifest_benchmarks))
    report_payload: dict[str, Any] = {
        "schema": MERGE_REPORT_SCHEMA,
        "pointer_only": True,
        "created_at": utc_now(),
        "manifest_schema": manifest.get("schema"),
        "manifest_sha256": manifest.get("manifest_sha256"),
        "merged_journal": MERGED_JOURNAL_FILENAME,
        "min_attempts": min_attempts,
        "panel_models": explicit_panel if explicit_panel is not None else sorted(set(local_models_global) | set(remote_models_global)),
        "local_models": local_models_global,
        "remote_models": remote_models_global,
        "summary": {
            "total_tasks": total_tasks,
            "stage1_solved": total_stage1_solved,
            "stage2_solved": total_stage2_solved,
            "all_fail_candidates": total_candidates,
            "remote_missing": total_remote_missing,
            "remote_unscored": total_remote_unscored,
            "remote_truncated": total_remote_truncated,
            "merged_rows": len(merged_rows),
            "remote_coverage_complete": (total_remote_missing == 0 and total_remote_unscored == 0),
        },
        "fingerprint_parity": {
            "ok": len(all_drifts) == 0,
            "strict": bool(strict_fingerprint),
            "drift_count": len(all_drifts),
            "drifts": all_drifts,
            "judge_audit": judge_audit,
        },
        "extra_remote_benchmarks": extra_remote_benchmarks,
        "per_benchmark": per_benchmark_report,
        "candidate_task_ids": candidate_task_ids,
        "candidates": candidates_list,
        "remote_missing": remote_missing_all,
        "remote_unscored": remote_unscored_all,
        "remote_truncated": remote_truncated_all,
    }

    report_text = _assert_pointer_only(
        report_payload,
        label=MERGE_REPORT_FILENAME,
        root=resolved_root,
        forbidden_strings=source_secrets,
    )

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    merged_file = out_path / MERGED_JOURNAL_FILENAME
    report_file = out_path / MERGE_REPORT_FILENAME

    merged_text = (
        "\n".join(json.dumps(r, ensure_ascii=False) for r in merged_rows) + "\n"
        if merged_rows else ""
    )
    write_text_atomic(merged_file, merged_text)
    write_text_atomic(report_file, report_text)

    return {
        **report_payload,
        "merged_journal_path": str(merged_file),
        "merge_report_path": str(report_file),
    }
