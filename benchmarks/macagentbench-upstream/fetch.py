"""On-demand upstream fetcher for macagentbench-upstream (JetAstra/MacAgentBench, MIT).

Invoked by ``dynbench data pull --select macagentbench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/macagentbench-upstream/fetch.py \
      --out <dir> --raw-dir <dir> --benchmark-id macagentbench-upstream [--limit N]

Downloads the pinned ``JetAstra/MacAgentBench`` commit tarball (~2.3 MB), verifies its
SHA-256, all pinned evaluator/controller source files, and all 676 task JSON files against
``manifest.json``, and materializes:

1. ``<out>/tasks.jsonl`` — 676 deterministic DynBench task records (SHA-256 pinned in
   ``source.json`` and ``configs/benchmarks/entries/macagentbench-upstream.json``).
2. ``<out>/tasks/<category>/<stem>.json`` — 676 individual desktop-adapter task files under
   gitignored ``data/benchmarks/macagentbench-upstream/tasks/`` for ``DesktopTask`` (``os="macos"``),
   with globally unique ``id`` (``macagentbench:<category>/<stem>``) and ``reference_command``
   stripped so no solution command ever lives in the materialized task file.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO = "JetAstra/MacAgentBench"
REVISION = "65632d1479bfb3aa1d2d3e292628f94d1743808f"
MANIFEST_PATH = Path(__file__).resolve().with_name("manifest.json")
EXPECTED_TOTAL_TASKS = 676

# Certify smoke/control tasks placed first so `--limit 2` exercises representative offline macOS GUI tasks.
CERTIFY_TASK_PATHS: tuple[str, ...] = (
    "new_peekaboo/1_1.json",
    "new_reminders/1_1.json",
    "new_tmux/1_1.json",
    "terminal/3_1.json",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_bytes_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _write_text_atomic(target: Path, text: str) -> None:
    _write_bytes_atomic(target, text.encode("utf-8"))


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("repo") != REPO or data.get("revision") != REVISION:
        raise RuntimeError(f"manifest repo/revision mismatch: {data.get('repo')}@{data.get('revision')}")
    return data


def _download_archive(url: str, expected_sha256: str, dest: Path, proxy: str | None) -> Path:
    if dest.is_file() and _sha256_file(dest) == expected_sha256:
        return dest
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "DynBench/1.0"})
    last_err: Exception | None = None
    raw: bytes | None = None
    for attempt in range(1, 6):
        try:
            with opener.open(req, timeout=120) as resp:
                raw = resp.read()
            break
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 5:
                time.sleep(min(attempt * 2, 8))
    if raw is None:
        raise RuntimeError(f"failed to download {url} after 5 attempts: {last_err}") from last_err
    actual = _sha256_bytes(raw)
    if actual != expected_sha256:
        raise RuntimeError(
            f"SHA-256 mismatch for {url}: expected {expected_sha256}, got {actual}"
        )
    _write_bytes_atomic(dest, raw)
    return dest


def _safe_extract_tarball(archive: Path, dest_dir: Path) -> Path:
    """Extract only safe regular files/dirs from the pinned commit archive and return the repo root."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    top_dirs: set[str] = set()
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise RuntimeError(f"unsafe tar entry path: {member.name!r}")
            if member.issym() or member.islnk():
                continue
            target = (dest_dir / member.name).resolve()
            if not target.is_relative_to(dest_resolved):
                raise RuntimeError(f"tar entry escapes extraction dir: {member.name!r}")
            parts = Path(member.name).parts
            if parts:
                top_dirs.add(parts[0])
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    _write_bytes_atomic(target, src.read())
    if len(top_dirs) != 1:
        raise RuntimeError(f"expected single top-level directory in archive, got {sorted(top_dirs)}")
    return dest_dir / next(iter(top_dirs))


def _verify_pinned_files(repo_root: Path, manifest: dict[str, Any]) -> None:
    for section in ("pinned_files", "task_files_sha256"):
        pinned: dict[str, str] = manifest.get(section) or {}
        for rel, expected in sorted(pinned.items()):
            fpath = repo_root / rel
            if not fpath.is_file():
                raise RuntimeError(f"missing expected upstream file ({section}): {rel}")
            actual = _sha256_file(fpath)
            if actual != expected:
                raise RuntimeError(f"SHA-256 mismatch for {rel}: expected {expected}, got {actual}")


def ordered_task_relpaths(task_files_sha256: dict[str, str]) -> list[str]:
    """Return relative task paths under ``tasks/`` with ``CERTIFY_TASK_PATHS`` first."""
    all_rels = sorted(
        rel[len("tasks/"):] for rel in task_files_sha256 if rel.startswith("tasks/") and rel.endswith(".json")
    )
    certify_set = set(CERTIFY_TASK_PATHS)
    missing = [p for p in CERTIFY_TASK_PATHS if p not in set(all_rels)]
    if missing:
        raise RuntimeError(f"certify tasks missing from upstream manifest: {missing}")
    return [*CERTIFY_TASK_PATHS, *[p for p in all_rels if p not in certify_set]]


def build_records_from_repo(
    repo_root: Path,
    manifest: dict[str, Any],
    *,
    benchmark_id: str = "macagentbench-upstream",
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Parse all pinned upstream task files into JSONL records and sanitized adapter task JSONs."""
    task_hashes: dict[str, str] = manifest.get("task_files_sha256") or {}
    rel_paths = ordered_task_relpaths(task_hashes)
    if len(rel_paths) != EXPECTED_TOTAL_TASKS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_TASKS} tasks, got {len(rel_paths)}")

    records: list[dict[str, Any]] = []
    adapter_tasks: dict[str, dict[str, Any]] = {}
    seen_ids: set[str] = set()

    for rel in rel_paths:
        upstream_rel = f"tasks/{rel}"
        fpath = repo_root / upstream_rel
        raw_bytes = fpath.read_bytes()
        file_sha = _sha256_bytes(raw_bytes)
        expected_sha = task_hashes.get(upstream_rel)
        if expected_sha and file_sha != expected_sha:
            raise RuntimeError(f"SHA-256 mismatch for {upstream_rel}: expected {expected_sha}, got {file_sha}")
        raw = json.loads(raw_bytes.decode("utf-8"))

        rel_path = Path(rel)
        category = rel_path.parts[0]
        stem = rel_path.stem
        task_id = f"macagentbench:{category}/{stem}"
        if task_id in seen_ids:
            raise RuntimeError(f"duplicate task_id: {task_id}")
        seen_ids.add(task_id)

        instruction = str(raw["instruction"]).strip()
        if not instruction:
            raise RuntimeError(f"empty instruction in {upstream_rel}")

        evaluation_mode = "fine_grained" if raw.get("scoring_components") else "legacy"
        related_apps = [str(a) for a in (raw.get("related_apps") or [])]

        # Build sanitized verifier task file (strip reference_command so no solution command is stored).
        task_obj = {k: v for k, v in raw.items() if k != "reference_command"}
        task_obj["id"] = task_id
        task_obj["macagentbench"] = {
            "category": category,
            "upstream_id": str(raw.get("id", stem)),
            "source_file": upstream_rel,
            "source_sha256": file_sha,
            "evaluation_mode": evaluation_mode,
        }
        adapter_tasks[rel] = task_obj

        records.append(
            {
                "task_id": task_id,
                "benchmark_id": benchmark_id,
                "category": category,
                "related_apps": related_apps,
                "instruction": instruction,
                "evaluation_mode": evaluation_mode,
                "source_file": upstream_rel,
                "source_sha256": file_sha,
                "source_revision": REVISION,
            }
        )

    return records, adapter_tasks


def materialize(
    repo_root: Path,
    manifest: dict[str, Any],
    out_dir: Path,
    *,
    tasks_dir: Path | None = None,
    benchmark_id: str = "macagentbench-upstream",
    limit: int | None = None,
) -> dict[str, Any]:
    records, adapter_tasks = build_records_from_repo(repo_root, manifest, benchmark_id=benchmark_id)
    if limit is not None and limit > 0:
        records = records[:limit]
        keep = {rec["source_file"][len("tasks/"):] for rec in records}
        adapter_tasks = {k: v for k, v in adapter_tasks.items() if k in keep}

    desktop_tasks_dir = tasks_dir if tasks_dir is not None else (out_dir / "tasks")
    for rel, task_obj in adapter_tasks.items():
        _write_text_atomic(desktop_tasks_dir / rel, json.dumps(task_obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n")

    jsonl_text = "".join(json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n" for rec in records)
    jsonl_path = out_dir / "tasks.jsonl"
    _write_text_atomic(jsonl_path, jsonl_text)
    return {
        "benchmark_id": benchmark_id,
        "rows": len(records),
        "tasks_jsonl": str(jsonl_path),
        "tasks_sha256": _sha256_bytes(jsonl_text.encode("utf-8")),
        "tasks_dir": str(desktop_tasks_dir),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, help="Output directory for tasks.jsonl")
    parser.add_argument("--raw-dir", required=True, help="Cache directory for pinned upstream tarball")
    parser.add_argument("--benchmark-id", default="macagentbench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--manifest", default=str(MANIFEST_PATH))
    parser.add_argument("--proxy", default=os.environ.get("DYNBENCH_DATA_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"))
    args = parser.parse_args()

    manifest = load_manifest(Path(args.manifest))
    raw_dir = Path(args.raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    archive = raw_dir / f"MacAgentBench-{REVISION}.tar.gz"
    _download_archive(manifest["archive_url"], manifest["archive_sha256"], archive, args.proxy)

    with tempfile.TemporaryDirectory(prefix="macagentbench-extract-") as tmp:
        repo_root = _safe_extract_tarball(archive, Path(tmp))
        _verify_pinned_files(repo_root, manifest)
        summary = materialize(
            repo_root,
            manifest,
            Path(args.out),
            tasks_dir=raw_dir.parent / "tasks",
            benchmark_id=args.benchmark_id,
            limit=args.limit,
        )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
