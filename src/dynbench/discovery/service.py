from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from ..adapters.benchmarks.jsonl import JSONLBenchmarkAdapter
from ..adapters.models.api import NoRedirect
from ..core.contracts import BenchmarkSource, BenchmarkVersion, DependencyUnavailable, Registry
from ..core.io import canonical, digest, now, read_json
from ..core.store import AuditStore
from .diff import version_diff
from .pinned import PinnedSliceAdapter, ReviewRequired


class ManifestObserver:
    def observe(self, source: BenchmarkSource, previous: dict | None) -> tuple[BenchmarkVersion | None, dict]:
        location = urlsplit(source.location)
        metadata = {}
        if location.scheme:
            if location.scheme != "https" or not location.hostname or location.username or location.password or location.query or location.fragment:
                raise ValueError("Source manifests require a credential-free HTTPS URL")
            headers = {"Accept": "application/json"}
            if previous and previous.get("etag"):
                headers["If-None-Match"] = previous["etag"]
            try:
                request = urllib.request.Request(source.location, headers=headers)
                with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
                    payload = response.read(2 * 1024 * 1024 + 1)
                    metadata["etag"] = response.headers.get("ETag")
            except urllib.error.HTTPError as error:
                code = error.code
                error.close()
                if code == 304 and previous and previous.get("latest_observed_version"):
                    return None, {"etag": previous.get("etag"), "not_modified": True}
                raise ValueError("Source HTTP error") from None
        else:
            path = Path(source.location)
            if path.stat().st_size > 2 * 1024 * 1024:
                raise ValueError("Source manifest exceeds size limit")
            payload = path.read_bytes()
        if len(payload) > 2 * 1024 * 1024:
            raise ValueError("Source manifest exceeds size limit")
        data = json.loads(payload)
        version = BenchmarkVersion(**data)
        if version.benchmark_id != source.benchmark_id or not version.revision:
            raise ValueError("Source manifest identity mismatch")
        if location.scheme and "local_path" in version.assets:
            raise ValueError("Remote manifests cannot reference local files")
        if not location.scheme and "local_path" in version.assets:
            assets = dict(version.assets)
            assets["local_path"] = str((Path(source.location).parent / assets["local_path"]).resolve())
            version = BenchmarkVersion(**{**asdict(version), "assets": assets})
        return version, metadata


# Observers whose location is a file or folder, resolved against the registry's directory.
LOCAL_OBSERVERS = {"manifest", "directory"}


def source_rows(path: Path) -> list[tuple[dict, Path]]:
    """Tracked upstreams: rows of the registry file plus the ``upstream`` block of each per-benchmark file.

    Returns (row, base) pairs; ``base`` is the folder a local location is relative to (the registry's
    folder for its own rows, the repository root for per-benchmark files).
    """
    path = Path(path)
    data = read_json(path)
    if data.get("schema_version") != 1:
        raise ValueError("Invalid source registry")
    rows = [(row, path.parent) for row in data.get("sources", [])]
    catalog_path = path.parent / "benchmarks" / "catalog.json"
    if catalog_path.exists():
        from ..benchmarks.catalog import entry_files, read_entry_file
        catalog = read_json(catalog_path)
        for file in entry_files(catalog_path, catalog):
            entry = read_entry_file(file)
            if entry.get("upstream"):
                rows.append(({"benchmark_id": entry["catalog"]["benchmark_id"], **entry["upstream"]}, path.parent.parent))
    return rows


def source_registry(path: Path) -> list[BenchmarkSource]:
    result = []
    for row, base in source_rows(path):
        source = BenchmarkSource(**row)
        if source.observer in LOCAL_OBSERVERS and not urlsplit(source.location).scheme:
            source = BenchmarkSource(**{**row, "location": str((base / source.location).resolve())})
        result.append(source)
    if len({s.benchmark_id for s in result}) != len(result):
        raise ValueError("Duplicate source ID")
    return result


class WorkQueue:
    def __init__(self, state_dir: Path):
        state_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(state_dir / "maintenance.sqlite", timeout=30)
        self.db.execute("""CREATE TABLE IF NOT EXISTS work (
            job_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, version_id TEXT NOT NULL,
            payload TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            lease_token TEXT, lease_until REAL, result TEXT, UNIQUE(source_id,version_id))""")

    def close(self):
        self.db.close()

    def enqueue(self, source: BenchmarkSource, version: BenchmarkVersion) -> str:
        key = digest([source.benchmark_id, version.version_id, "extract/v1"])
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO work(job_id,source_id,version_id,payload,status) VALUES(?,?,?,?,?)",
                            (key, source.benchmark_id, version.version_id,
                             canonical({"source": asdict(source), "version": asdict(version)}), "queued"))
        return key

    def claim(self, lease_seconds: int = 300, *, retry: bool = False, exclude: set[str] | None = None) -> dict | None:
        if lease_seconds < 1:
            raise ValueError("Lease must be positive")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            statuses = ("queued", "retryable_error") if retry else ("queued",)
            excluded = sorted(exclude or set())
            row = self.db.execute(
                "SELECT job_id,payload FROM work WHERE (status IN (" + ",".join("?" for _ in statuses) + ") "
                "OR (status='extracting' AND lease_until<?)) "
                + ("AND job_id NOT IN (" + ",".join("?" for _ in excluded) + ") " if excluded else "")
                + "ORDER BY rowid LIMIT 1", (*statuses, time.time(), *excluded)).fetchone()
            if not row:
                self.db.commit()
                return None
            token = uuid.uuid4().hex
            self.db.execute("UPDATE work SET status='extracting',lease_token=?,lease_until=?,attempts=attempts+1 WHERE job_id=?",
                            (token, time.time() + lease_seconds, row[0]))
            self.db.commit()
            return {"job_id": row[0], "lease_token": token, **json.loads(row[1])}
        except BaseException:
            self.db.rollback()
            raise

    def finish(self, job: dict, status: str, result: dict) -> None:
        if status not in {"finished", "retryable_error", "blocked"}:
            raise ValueError("Invalid processing status")
        with self.db:
            cursor = self.db.execute("UPDATE work SET status=?,result=?,lease_token=NULL,lease_until=NULL "
                                     "WHERE job_id=? AND status='extracting' AND lease_token=? AND lease_until>=?",
                                     (status, canonical(result), job["job_id"], job["lease_token"], time.time()))
            if cursor.rowcount != 1:
                raise ValueError("Lease expired or replaced")

    def renew(self, job: dict, lease_seconds: int = 300) -> None:
        if lease_seconds < 1:
            raise ValueError("Lease must be positive")
        with self.db:
            cursor = self.db.execute("UPDATE work SET lease_until=? WHERE job_id=? AND lease_token=? AND status='extracting' AND lease_until>=?",
                                     (time.time()+lease_seconds, job["job_id"], job["lease_token"], time.time()))
            if cursor.rowcount != 1:
                raise ValueError("Lease expired or replaced")

    def retry(self, job_id: str) -> None:
        with self.db:
            cursor = self.db.execute("UPDATE work SET status='queued' WHERE job_id=? AND status IN ('blocked','retryable_error')", (job_id,))
            if cursor.rowcount != 1:
                raise ValueError("Only blocked/error jobs can be requeued")

    def status(self) -> list[dict]:
        return [{"job_id": key, "source_id": source, "version_id": version, "processing_status": status,
                 "attempts": attempts, "result": json.loads(result) if result else None}
                for key, source, version, status, attempts, result in self.db.execute(
                    "SELECT job_id,source_id,version_id,status,attempts,result FROM work ORDER BY rowid")]


def health(store: AuditStore, sources: list[BenchmarkSource], *, stale_factor: float = 3.0) -> dict:
    """Failing observers and sources whose last successful check is older than ``stale_factor`` intervals."""
    failing, stale, never = [], [], []
    for source in sources:
        if source.tracking_status != "active":
            continue
        last = store.latest("source", source.benchmark_id) or {}
        if last.get("error"):
            failing.append({"source_id": source.benchmark_id, "error_detail": last.get("error_detail"),
                            "consecutive_failures": last.get("consecutive_failures", 1)})
        success = last.get("last_success_epoch")
        if not success:
            never.append(source.benchmark_id)
        elif time.time() - success > stale_factor * source.check_interval_seconds:
            stale.append({"source_id": source.benchmark_id, "days_since_success": round((time.time() - success) / 86400, 1)})
    return {"ok": not failing and not stale, "failing": failing, "stale": stale, "never_succeeded": never}


def daily(state_dir: Path, sources: list[BenchmarkSource], *, observers: Registry | None = None, force: bool = False) -> dict:
    from .observers import default_observers
    observers = observers or Registry()
    for name, observer in default_observers().items():
        if name not in observers.names():
            observers.register(name, observer)
    store, queue = AuditStore(state_dir), WorkQueue(state_dir)
    reports = []
    try:
        for source in sources:
            previous = store.latest("source", source.benchmark_id)
            if source.tracking_status != "active" or (not force and previous and previous.get("next_check_epoch", 0) > time.time()):
                reports.append({"source_id": source.benchmark_id, "status": "not_due_or_inactive"})
                continue
            body = {**(previous or {}), "source_id": source.benchmark_id, "last_checked_at": now(),
                    "tracking_status": source.tracking_status, "next_check_epoch": time.time() + source.check_interval_seconds}
            for key in ("record_id", "recorded_at"):
                body.pop(key, None)
            try:
                version, metadata = observers.require(source.observer).observe(source, previous)
                body.update(last_successful_check_at=now(), last_success_epoch=time.time(), error=None,
                            error_detail=None, consecutive_failures=0, **metadata)
                job_id, change = None, "unchanged"
                if version:
                    older = previous.get("version") if previous else None
                    if not older or version.version_id != previous.get("latest_observed_version"):
                        difference = version_diff(BenchmarkVersion(**older) if older else None, version)
                        body["diff"] = difference
                        change = "new_version" if not older or older["revision"] != version.revision else "upstream_rewrite"
                        job_id = queue.enqueue(source, version)
                        finished_before = [row for row in queue.status() if row["source_id"] == source.benchmark_id and row["processing_status"] == "finished"]
                        if difference["categories"] == ["metadata_only"] and finished_before:
                            old = finished_before[-1]
                            result = {**(old["result"] or {}), "metadata_only": True, "reused_from_version": old["version_id"]}
                            with queue.db:
                                queue.db.execute("UPDATE work SET status='finished',result=? WHERE job_id=? AND status='queued'",
                                                 (canonical(result), job_id))
                            change = "metadata_only"
                    body.update(latest_observed_version=version.version_id, version=asdict(version))
                finished = [row for row in queue.status() if row["source_id"] == source.benchmark_id and row["processing_status"] == "finished"]
                body["latest_finished_version"] = finished[-1]["version_id"] if finished else None
                body["needs_update"] = body.get("latest_observed_version") != body["latest_finished_version"]
                store.append("source", source.benchmark_id, body)
                reports.append({"source_id": source.benchmark_id, "status": change, "job_id": job_id,
                                "needs_update": body["needs_update"]})
            except (ValueError, OSError, TypeError, KeyError) as error:
                body["error"] = "dependency_unavailable" if isinstance(error, DependencyUnavailable) else "observation_error"
                # Keep why and for how long, so a broken observer is visible instead of silently stale.
                body["error_detail"] = f"{type(error).__name__}: {str(error)[:200]}"
                body["consecutive_failures"] = int((previous or {}).get("consecutive_failures") or 0) + 1
                store.append("source", source.benchmark_id, body)
                reports.append({"source_id": source.benchmark_id, "status": body["error"],
                                "error_detail": body["error_detail"], "consecutive_failures": body["consecutive_failures"]})
        return {"sources": reports, "paid_model_calls": 0, "queue": queue.status(),
                "health": health(store, sources)}
    finally:
        store.close()
        queue.close()


def work(state_dir: Path, *, max_jobs: int = 10, adapters: Registry | None = None, retry: bool = False, limit: int = 100) -> dict:
    if not 1 <= max_jobs <= 10000:
        raise ValueError("Invalid job limit")
    adapters = adapters or Registry()
    if "jsonl" not in adapters.names():
        adapters.register("jsonl", JSONLBenchmarkAdapter())
    if "mmlu_pro" not in adapters.names():
        from ..adapters.benchmarks.mmlu_pro import PinnedMMLUProSourceAdapter
        adapters.register("mmlu_pro", PinnedMMLUProSourceAdapter())
    if "pinned-slice" not in adapters.names():
        adapters.register("pinned-slice", PinnedSliceAdapter())
    if "composed-on-demand" not in adapters.names():
        adapters.register("composed-on-demand", PinnedSliceAdapter())
    queue, store = WorkQueue(state_dir), AuditStore(state_dir)
    results, seen = [], set()
    try:
        for _ in range(max_jobs):
            job = queue.claim(retry=retry, exclude=seen)
            if not job:
                break
            seen.add(job["job_id"])
            source = BenchmarkSource(**job["source"])
            version = BenchmarkVersion(**job["version"])
            try:
                imported = adapters.require(source.adapter).import_suite(state_dir, version, limit)
                if isinstance(imported, dict):  # A committed catalog slice, checked against the observation.
                    result = imported
                else:
                    from ..adapters.benchmarks.mmlu_pro import load_suite
                    suite, _ = load_suite(imported)  # Validate before marking finished.
                    result = {"suite": str(imported), "content_hash": suite["content_hash"]}
                status = "finished"
            except (ValueError, OSError, TypeError, KeyError) as error:
                status = "blocked" if isinstance(error, DependencyUnavailable) else "retryable_error"
                result = {"reason": "review_required" if isinstance(error, ReviewRequired) else
                          "adapter_unavailable" if status == "blocked" else "extraction_or_validation_error"}
                if isinstance(error, ReviewRequired):
                    result["detail"] = str(error)
            queue.finish(job, status, result)
            if status == "finished":
                prior = store.latest("source", source.benchmark_id)
                if prior:
                    prior = {k: v for k, v in prior.items() if k not in {"record_id", "recorded_at"}}
                    finished = [row["version_id"] for row in queue.status() if row["source_id"] == source.benchmark_id and row["processing_status"] == "finished"]
                    prior.update(latest_finished_version=finished[-1],
                                 needs_update=prior.get("latest_observed_version") not in finished)
                    store.append("source", source.benchmark_id, prior)
            results.append({"job_id": job["job_id"], "status": status, **result})
        return {"jobs": results, "paid_model_calls": 0}
    finally:
        queue.close()
        store.close()
