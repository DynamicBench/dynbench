"""Persistent, git-friendly & HuggingFace-syncable dynamic state machine for >1,000-task SOTA-Fail & Evolving tracking.

Architecture (Control Plane vs Data Plane):
- **GitHub (Control Plane)**: Compact per-benchmark sharded JSONL under ``<state_dir>/tasks/<benchmark_id>.jsonl``
  plus an append-only ``events.jsonl`` log and ``summary.json``. Sharding by ``benchmark_id`` eliminates merge
  conflicts across maintainers and keeps diffs reviewable in PRs.
- **Hugging Face (Data Plane — e.g. ``DynamicBench/sota-fail``)**: Full Parquet tables
  (``tasks_state.parquet``, ``events.parquet``) + ``manifest.json`` + Dataset Card exported via
  ``export_hf_dataset()`` for community querying and reproducible snapshots.

Task lifecycle states:
- ``candidate``: Screened failure from ``bench run`` journals awaiting maintainer review.
- ``active``: Approved SOTA-Fail member tracked across periodic model re-evaluations.
- ``graduated``: Previously ``active`` task solved in >= ``confirm_passes`` independent attempts (Evolving).
- ``disputed``: Flagged for audit (extraction error, contamination, grader defect).
- ``retired``: Withdrawn or superseded.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from ..benchmarks import feeds, ledgers
from ..core.io import digest, file_digest, iter_jsonl, utc_now, write_text_atomic
from ..core.privacy import scan_text_for_leaks
from .bench_collection import task_revision
from .screen import independent_rows, screen

STATE_SCHEMA = "dynbench-sota-state/v1"
EVENT_SCHEMA = "dynbench-sota-event/v1"
VALID_STATES = frozenset({"candidate", "active", "graduated", "disputed", "retired"})
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]+$")


def _sanitize_outcomes(outcomes: Any) -> dict[str, Any]:
    if not isinstance(outcomes, dict):
        return {}
    return {feeds._public_model_label(str(k)): v for k, v in outcomes.items()}


def _sanitize_event_payload(payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    if isinstance(out.get("panel"), list):
        out["panel"] = [feeds._public_model_label(str(m)) for m in out["panel"]]
    if isinstance(out.get("solvers"), list):
        clean_solvers = []
        for s in out["solvers"]:
            if isinstance(s, dict):
                s_copy = dict(s)
                if "model_config_id" in s_copy:
                    s_copy["model_config_id"] = feeds._public_model_label(str(s_copy["model_config_id"]))
                clean_solvers.append(s_copy)
            else:
                clean_solvers.append(s)
        out["solvers"] = clean_solvers
    return out


def _write_parquet_table_atomic(target: Path, table: Any, pq_mod: Any) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        pq_mod.write_table(table, tmp)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def canonical_task_key(benchmark_id: str, task_id: str) -> str:
    if not benchmark_id or not task_id:
        raise ValueError("benchmark_id and task_id must be non-empty")
    return f"{benchmark_id}/{task_id}"


def _safe_shard_name(benchmark_id: str) -> str:
    if not _SAFE_ID.fullmatch(benchmark_id) or benchmark_id in {".", ".."}:
        raise ValueError(f"Unsafe benchmark_id for state shard: {benchmark_id!r}")
    return f"{benchmark_id}.jsonl"


class SotaDynamicState:
    """Sharded, git-diffable SOTA-Fail / Evolving state registry scaling cleanly past 10,000+ tasks."""

    def __init__(self, state_root: Path) -> None:
        self.root = Path(state_root)
        self.tasks_dir = self.root / "tasks"
        self.events_path = self.root / "events.jsonl"
        self.summary_path = self.root / "summary.json"

    def load_tasks(self) -> dict[str, dict[str, Any]]:
        tasks: dict[str, dict[str, Any]] = {}
        if not self.tasks_dir.is_dir():
            return tasks
        for shard in sorted(self.tasks_dir.glob("*.jsonl")):
            for rec in iter_jsonl(shard):
                key = rec["canonical_key"]
                tasks[key] = rec
        return tasks

    def load_events(self) -> list[dict[str, Any]]:
        if not self.events_path.is_file():
            return []
        return list(iter_jsonl(self.events_path))

    def _save_tasks(self, tasks: dict[str, dict[str, Any]]) -> None:
        by_bench: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for rec in tasks.values():
            by_bench[rec["benchmark_id"]].append(rec)
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        active_shards = set()
        for bid, rows in sorted(by_bench.items()):
            rows.sort(key=lambda r: r["canonical_key"])
            shard_name = _safe_shard_name(bid)
            active_shards.add(shard_name)
            body = "\n".join(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rows) + "\n"
            write_text_atomic(self.tasks_dir / shard_name, body)
        for existing in self.tasks_dir.glob("*.jsonl"):
            if existing.name not in active_shards:
                existing.unlink()

    def _append_events(self, new_events: list[dict[str, Any]]) -> None:
        if not new_events:
            return
        prior = self.events_path.read_text(encoding="utf-8") if self.events_path.is_file() else ""
        if prior and not prior.endswith("\n"):
            prior += "\n"
        lines = "".join(json.dumps(ev, sort_keys=True, ensure_ascii=False) + "\n" for ev in new_events)
        write_text_atomic(self.events_path, prior + lines)

    def _write_summary(self, tasks: dict[str, dict[str, Any]]) -> dict[str, Any]:
        by_status = Counter(r["status"] for r in tasks.values())
        by_bench = Counter(r["benchmark_id"] for r in tasks.values() if r["status"] == "active")
        summary = {
            "schema": STATE_SCHEMA,
            "updated_at": utc_now(),
            "total_tasks": len(tasks),
            "counts_by_status": {s: by_status.get(s, 0) for s in sorted(VALID_STATES)},
            "active_by_benchmark": dict(sorted(by_bench.items())),
        }
        write_text_atomic(self.summary_path, json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
        return summary

    def _make_event(self, kind: str, canonical_key: str, **payload: Any) -> dict[str, Any]:
        body = {
            "schema": EVENT_SCHEMA,
            "timestamp": utc_now(),
            "event": kind,
            "canonical_key": canonical_key,
            **payload,
        }
        return {"event_id": f"ev-{digest(body)[:16]}", **body}

    def review_task(
        self,
        canonical_key: str,
        decision: str,
        *,
        reviewer: str,
        reason: str,
    ) -> dict[str, Any]:
        """Apply a maintainer review transition (``approve`` -> ``active``, ``dispute`` -> ``disputed``, ``retire`` -> ``retired``)."""
        mapping = {"approve": "active", "approved": "active", "dispute": "disputed", "disputed": "disputed",
                   "retire": "retired", "retired": "retired", "reject": "retired", "rejected": "retired"}
        target_status = mapping.get(decision)
        if not target_status:
            raise ValueError(f"Unsupported review decision: {decision!r}")
        if not reviewer.strip() or not reason.strip():
            raise ValueError("Reviewer and reason are required")
        tasks = self.load_tasks()
        if canonical_key not in tasks:
            raise KeyError(f"Unknown task in SOTA dynamic state: {canonical_key!r}")
        rec = tasks[canonical_key]
        prev = rec["status"]
        ev = self._make_event(
            "review",
            canonical_key,
            from_status=prev,
            to_status=target_status,
            decision=decision,
            reviewer=reviewer.strip(),
            reason=reason.strip(),
            revision_hash=rec["revision_hash"],
        )
        rec["status"] = target_status
        rec["review_ref"] = ev["event_id"]
        rec["updated_at"] = ev["timestamp"]
        self._save_tasks(tasks)
        self._append_events([ev])
        self._write_summary(tasks)
        return {"task": rec, "event": ev}

    def ingest_bench_journals(
        self,
        rows: list[dict[str, Any]],
        *,
        panel: list[str] | None = None,
        min_attempts: int = 1,
        controls: dict[str, bool] | None = None,
        verify_report: dict[str, Any] | None = None,
        confirm_passes: int = 2,
    ) -> dict[str, Any]:
        """Ingest modern ``bench run`` JSONL rows: register new SOTA-Fail candidates, handle re-pins, and auto-graduate Evolving tasks."""
        if confirm_passes < 1:
            raise ValueError("confirm_passes must be >= 1")
        tasks = self.load_tasks()
        events: list[dict[str, Any]] = []
        now = utc_now()

        # 1. Screen failures on the panel (excluding flagged items when verify_report is provided).
        flagged_keys: set[str] = set()
        if verify_report:
            for item in verify_report.get("flagged_for_audit") or []:
                flagged_keys.add(canonical_task_key(item["benchmark_id"], item["task_id"]))

        dedup = independent_rows(rows)
        # Partition rows by latest revision per canonical key so upstream re-pins never crash ingestion.
        rows_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in dedup:
            key = canonical_task_key(row["benchmark_id"], row["task_id"])
            rows_by_key[key].append(row)

        latest_rev: dict[str, str] = {}
        latest_rows: list[dict[str, Any]] = []
        for key, krows in rows_by_key.items():
            # Pick the most recent revision by journal order
            rev = task_revision(krows[-1])
            latest_rev[key] = rev
            latest_rows.extend(r for r in krows if task_revision(r) == rev)

        screened = screen(latest_rows, panel=panel, min_attempts=min_attempts, controls=controls)
        entered, repinned, graduated, skipped_flagged = 0, 0, 0, 0

        # 1a. Update re-pinned revisions for tracked tasks evaluated by the panel on latest_rev BEFORE graduation checks
        # so active tasks solved on a re-pinned revision are not stuck on their old revision_hash, while stray
        # non-panel rows from a mismatched revision cannot silently repin and falsely graduate an active task.
        panel_models = set(screened.get("panel") or [])
        for key, rec in sorted(tasks.items()):
            new_rev = latest_rev.get(key)
            if new_rev is not None and rec["revision_hash"] != new_rev:
                panel_evaluated = any(
                    r.get("model_config_id") in panel_models and task_revision(r) == new_rev
                    for r in rows_by_key.get(key, ())
                )
                if not panel_evaluated:
                    continue
                old_rev = rec["revision_hash"]
                rec["revision_hash"] = new_rev
                if new_rev not in rec.setdefault("lineage", []):
                    rec["lineage"].append(new_rev)
                rec["updated_at"] = now
                events.append(self._make_event("repin", key, from_revision=old_rev, to_revision=new_rev))
                repinned += 1

        # 1b. Enter newly screened SOTA-Fail candidates and refresh model_outcomes for existing ones.
        for cand in screened.get("candidates") or []:
            key = canonical_task_key(cand["benchmark_id"], cand["task_id"])
            if key in flagged_keys:
                skipped_flagged += 1
                continue
            rev = latest_rev[key]
            if key not in tasks:
                rec = {
                    "canonical_key": key,
                    "benchmark_id": cand["benchmark_id"],
                    "task_id": cand["task_id"],
                    "revision_hash": rev,
                    "lineage": [rev],
                    "status": "candidate",
                    "entered_at": now,
                    "updated_at": now,
                    "review_ref": None,
                    "graduation_event_id": None,
                    "model_outcomes": cand.get("models") or {},
                }
                tasks[key] = rec
                events.append(self._make_event("enter", key, revision_hash=rev, panel=screened.get("panel") or []))
                entered += 1
            else:
                rec = tasks[key]
                rec.setdefault("model_outcomes", {}).update(cand.get("models") or {})

        # 2. Check active SOTA-Fail tasks for Evolving graduation (>= confirm_passes independent passing attempts by any model).
        # Require non-truncated outputs (runners emit ``output_truncated``; accept legacy ``truncated`` too)
        # and matching task revision so upstream re-pins never falsely graduate an older active revision.
        pass_rows_by_key_model: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for row in dedup:
            if row.get("passed") is True and not (row.get("output_truncated") or row.get("truncated")):
                key = canonical_task_key(row["benchmark_id"], row["task_id"])
                pass_rows_by_key_model[(key, str(row.get("model_config_id") or "unknown"))].append(row)

        graduated_keys: list[str] = []
        for key, rec in sorted(tasks.items()):
            if rec["status"] != "active":
                continue
            solvers = []
            for (k, model_id), prows in sorted(pass_rows_by_key_model.items()):
                if k != key:
                    continue
                matching = [r for r in prows if task_revision(r) == rec["revision_hash"]]
                if len(matching) >= confirm_passes:
                    solvers.append({
                        "model_config_id": model_id,
                        "passing_attempts": len(matching),
                        "protocol_hashes": sorted({
                            str(r.get("protocol_fingerprint_sha256") or r.get("task_protocol_hash") or "")
                            for r in matching
                            if r.get("protocol_fingerprint_sha256") or r.get("task_protocol_hash")
                        }),
                    })
            if solvers:
                ev = self._make_event(
                    "graduate",
                    key,
                    from_status="active",
                    to_status="graduated",
                    revision_hash=rec["revision_hash"],
                    confirm_passes=confirm_passes,
                    solvers=solvers,
                )
                rec["status"] = "graduated"
                rec["graduation_event_id"] = ev["event_id"]
                rec["updated_at"] = ev["timestamp"]
                events.append(ev)
                graduated += 1
                graduated_keys.append(key)

        self._save_tasks(tasks)
        self._append_events(events)
        summary = self._write_summary(tasks)
        return {
            "summary": summary,
            "entered_candidates": entered,
            "repinned_tasks": repinned,
            "graduated_to_evolving": graduated,
            "graduated_keys": graduated_keys,
            "skipped_verify_flagged": skipped_flagged,
            "events_appended": len(events),
        }

    def export_hf_dataset(
        self,
        out_dir: Path,
        *,
        hf_org: str = "DynamicBench",
        hf_repo: str = "sota-fail",
        include_candidates: bool = False,
        root: Path | None = None,
    ) -> dict[str, Any]:
        """Export the dynamic SOTA-Fail & Evolving registry as Hugging Face ready Parquet (+ JSONL) tables."""
        out = Path(out_dir)
        all_tasks = self.load_tasks()
        all_events = self.load_events()

        excluded_candidate_keys = {
            key for key, rec in all_tasks.items()
            if not include_candidates and rec.get("status") == "candidate"
        }
        kept_tasks = [rec for key, rec in sorted(all_tasks.items()) if key not in excluded_candidate_keys]
        kept_events = [ev for ev in all_events if ev.get("canonical_key") not in excluded_candidate_keys]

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
                    _sanitize_outcomes(r.get("model_outcomes")), sort_keys=True, ensure_ascii=False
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
                    _sanitize_event_payload(
                        {k: v for k, v in e.items() if k not in {"event_id", "timestamp", "event", "canonical_key"}}
                    ),
                    sort_keys=True,
                    ensure_ascii=False,
                ),
            }
            for e in kept_events
        ]

        # Validate pointer-only payload keys and leak patterns BEFORE writing any files.
        for row in flat_tasks:
            ledgers.check_payload_keys(row, table="tasks_state")
        for row in flat_events:
            ledgers.check_payload_keys(row, table="events")
        tasks_text = "\n".join(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in flat_tasks) + ("\n" if flat_tasks else "")
        events_text = "\n".join(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in flat_events) + ("\n" if flat_events else "")
        status_counts = Counter(r["status"] for r in kept_tasks)
        readme = (
            "---\nlicense: other\ntags:\n  - evaluation\n  - benchmark\n  - sota-fail\n  - dynbench\n---\n\n"
            f"# {hf_org}/{hf_repo}\n\n"
            "Dynamic **SOTA-Fail & Evolving** state tables maintained by DynBench. "
            f"Currently tracks **{len(flat_tasks)}** tasks ({status_counts.get('active', 0)} active SOTA-Fail, "
            f"{status_counts.get('graduated', 0)} graduated Evolving) across **{len(flat_events)}** auditable transitions.\n"
        )
        for label, blob in (
            ("repo", f"{hf_org}/{hf_repo}"),
            ("tasks_state.jsonl", tasks_text),
            ("events.jsonl", events_text),
            ("README.md", readme),
        ):
            leaks = scan_text_for_leaks(blob, root=root)
            if leaks:
                raise ValueError(f"Privacy/leak check refused export of {label!r}: detected {', '.join(leaks)}")

        out.mkdir(parents=True, exist_ok=True)
        written_files: list[str] = []
        tasks_jsonl = out / "tasks_state.jsonl"
        events_jsonl = out / "events.jsonl"
        write_text_atomic(tasks_jsonl, tasks_text)
        write_text_atomic(events_jsonl, events_text)
        written_files.extend(["tasks_state.jsonl", "events.jsonl"])

        parquet_written = False
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq

            task_schema = pa.schema([
                ("canonical_key", pa.string()),
                ("benchmark_id", pa.string()),
                ("task_id", pa.string()),
                ("revision_hash", pa.string()),
                ("status", pa.string()),
                ("entered_at", pa.string()),
                ("updated_at", pa.string()),
                ("review_ref", pa.string()),
                ("graduation_event_id", pa.string()),
                ("lineage_json", pa.string()),
                ("model_outcomes_json", pa.string()),
            ])
            event_schema = pa.schema([
                ("event_id", pa.string()),
                ("timestamp", pa.string()),
                ("event", pa.string()),
                ("canonical_key", pa.string()),
                ("payload_json", pa.string()),
            ])
            _write_parquet_table_atomic(out / "tasks_state.parquet", pa.Table.from_pylist(flat_tasks, schema=task_schema), pq)
            _write_parquet_table_atomic(out / "events.parquet", pa.Table.from_pylist(flat_events, schema=event_schema), pq)
            written_files.extend(["tasks_state.parquet", "events.parquet"])
            parquet_written = True
        except ImportError:
            parquet_written = False

        manifest = {
            "schema": "dynbench-hf-sota-state/v1",
            "org": hf_org,
            "repo": hf_repo,
            "exported_at": utc_now(),
            "pointer_only": True,
            "include_candidates": include_candidates,
            "excluded_candidates": len(excluded_candidate_keys),
            "excluded_events": len(all_events) - len(kept_events),
            "privacy_check": "passed",
            "total_tasks": len(flat_tasks),
            "total_events": len(flat_events),
            "counts_by_status": {s: status_counts.get(s, 0) for s in sorted(VALID_STATES)},
            "files": {name: {"sha256": file_digest(out / name), "bytes": (out / name).stat().st_size} for name in written_files},
        }
        manifest_text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
        manifest_leaks = scan_text_for_leaks(manifest_text, root=root)
        if manifest_leaks:
            raise ValueError(f"Privacy/leak check refused export of manifest.json: detected {', '.join(manifest_leaks)}")
        write_text_atomic(out / "manifest.json", manifest_text)
        write_text_atomic(out / "README.md", readme)
        return {"out_dir": str(out), "parquet": parquet_written, "manifest": manifest}


def upsert_leaderboard_release(
    release_path: Path,
    leaderboard_path: Path,
    *,
    issue_id: str | None = None,
    hf_dataset_uri: str | None = None,
) -> dict[str, Any]:
    """Connect an immutable published release snapshot directly into ``results/leaderboard/releases.json``."""
    rel = json.loads(Path(release_path).read_text(encoding="utf-8"))
    track = rel.get("track")
    if track not in {"sota-fail", "evolving"}:
        raise ValueError(f"Only sota-fail or evolving releases can be registered on the public leaderboard, got {track!r}")
    if leaderboard_path.is_file():
        board = json.loads(leaderboard_path.read_text(encoding="utf-8"))
    else:
        board = {"schema": "dynbench-leaderboard-releases/v1", "collections": {"sota-fail": {"issues": []}, "evolving": {"issues": []}}}
    cols = board.setdefault("collections", {})
    col = cols.setdefault(track, {"cadence": "weekly" if track == "sota-fail" else "monthly", "issues": []})
    issues = col.setdefault("issues", [])
    resolved_issue_id = issue_id or rel["snapshot_id"]
    entry = {
        "issue_id": resolved_issue_id,
        "snapshot_id": rel["snapshot_id"],
        "content_hash": rel["content_hash"],
        "protocol_hash": rel.get("protocol_hash"),
        "published_at": utc_now(),
        "actual_size": rel.get("actual_size", len(rel.get("members") or [])),
        "target_size": rel.get("target_size"),
        "panel": rel.get("panel") or [],
        "verification_tier": rel.get("verification_tier", "official_verified"),
        **({"hf_dataset_uri": hf_dataset_uri} if hf_dataset_uri else {}),
    }
    issues = [i for i in issues if i.get("snapshot_id") != rel["snapshot_id"] and i.get("issue_id") != resolved_issue_id]
    issues.append(entry)
    col["issues"] = issues
    write_text_atomic(leaderboard_path, json.dumps(board, indent=2, ensure_ascii=False) + "\n")
    return {"leaderboard": str(leaderboard_path), "track": track, "issue": entry}
