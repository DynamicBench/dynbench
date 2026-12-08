"""On-demand upstream fetcher for waa-windows (Microsoft WindowsAgentArena, MIT).

Invoked by ``dynbench data pull --select waa-windows`` via ``core.data._run_fetch_script``:

    python benchmarks/waa-windows/fetch.py \
      --out <dir> --raw-dir <dir> --benchmark-id waa-windows [--limit N]

Uses either a local pinned checkout at ``${DYNBENCH_NATIVE}/WindowsAgentArena`` (when present)
or downloads the pinned ``microsoft/WindowsAgentArena`` commit tarball directly from GitHub,
verifies ``test_all.json`` and all 154 official task JSON files against ``manifest.json``
SHA-256 digests, normalizes the 2 upstream duplicate JSON ``id`` typos to their canonical
``test_all.json`` task IDs, and materializes:

1. ``<out>/tasks.jsonl`` — 154 deterministic pointer records (SHA-256 pinned in ``source.json``
   and ``configs/benchmarks/entries/waa-windows.json``).
2. ``<raw-dir>/../tasks/<domain>/<task_id>.json`` — 154 official WAA task files under
   gitignored ``data/benchmarks/waa-windows/tasks/`` for ``DesktopTask`` (``os="windows"``).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO = "microsoft/WindowsAgentArena"
REVISION = "eb220c4dcf64babefc1bfc287edda91ab04132ed"
EXAMPLES_SUBPATH = "src/win-arena-container/client/evaluation_examples_windows"
MANIFEST_PATH = Path(__file__).resolve().with_name("manifest.json")
EXPECTED_TOTAL_TASKS = 154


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


def _download_archive(url: str, expected_sha256: str | None, dest: Path, proxy: str | None) -> Path:
    if dest.is_file() and (not expected_sha256 or _sha256_file(dest) == expected_sha256):
        return dest
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "DynBench/1.0"})
    last_err: Exception | None = None
    raw: bytes | None = None
    for attempt in range(1, 4):
        try:
            with opener.open(req, timeout=180) as resp:
                raw = resp.read()
            break
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(attempt * 2)
    if raw is None:
        raise RuntimeError(f"failed to download {url} after 3 attempts: {last_err}") from last_err
    actual = _sha256_bytes(raw)
    if expected_sha256 and actual != expected_sha256:
        raise RuntimeError(f"SHA-256 mismatch for {url}: expected {expected_sha256}, got {actual}")
    _write_bytes_atomic(dest, raw)
    return dest


def _extract_examples_from_tarball(archive: Path, dest_dir: Path) -> Path:
    """Safely extract only evaluation_examples_windows/ from the pinned commit tarball."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    target_root = dest_dir / EXAMPLES_SUBPATH
    marker = target_root / "test_all.json"
    if marker.is_file():
        return target_root

    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            parts = Path(member.name).parts
            if len(parts) < 2:
                continue
            rel = Path(*parts[1:])
            if not rel.as_posix().startswith(EXAMPLES_SUBPATH + "/"):
                continue
            out_path = (dest_dir / rel).resolve()
            if not out_path.is_relative_to(dest_resolved):
                raise RuntimeError(f"unsafe tar member path: {member.name!r}")
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            _write_bytes_atomic(out_path, extracted.read())
    if not marker.is_file():
        raise RuntimeError(f"archive {archive} missing {EXAMPLES_SUBPATH}/test_all.json")
    return target_root


def _resolve_examples_root(manifest: dict[str, Any], raw_dir: Path, proxy: str | None) -> Path:
    native_root = os.environ.get("DYNBENCH_NATIVE")
    if native_root:
        candidate = Path(os.path.expanduser(native_root)) / "WindowsAgentArena" / EXAMPLES_SUBPATH
        test_all = candidate / "test_all.json"
        if test_all.is_file() and _sha256_file(test_all) == manifest["test_all_sha256"]:
            return candidate

    archive = raw_dir / f"WindowsAgentArena-{REVISION[:12]}.tar.gz"
    _download_archive(manifest["archive_url"], manifest.get("archive_sha256"), archive, proxy)
    return _extract_examples_from_tarball(archive, raw_dir / f"src-{REVISION[:12]}")


def materialize(
    out_dir: Path,
    raw_dir: Path,
    benchmark_id: str = "waa-windows",
    *,
    limit: int | None = None,
    manifest_path: Path = MANIFEST_PATH,
    examples_root: Path | None = None,
    proxy: str | None = None,
) -> dict[str, Any]:
    manifest = load_manifest(manifest_path)
    entries = list(manifest.get("tasks") or [])
    if len(entries) != EXPECTED_TOTAL_TASKS:
        raise RuntimeError(f"manifest task count {len(entries)} != expected {EXPECTED_TOTAL_TASKS}")

    root = examples_root or _resolve_examples_root(manifest, raw_dir, proxy)
    test_all_path = root / "test_all.json"
    if not test_all_path.is_file():
        raise RuntimeError(f"missing test_all.json under {root}")
    actual_test_all = _sha256_file(test_all_path)
    if actual_test_all != manifest["test_all_sha256"]:
        raise RuntimeError(
            f"test_all.json SHA-256 mismatch: expected {manifest['test_all_sha256']}, got {actual_test_all}"
        )

    examples_dir = root / "examples"
    tasks_out_dir = raw_dir.parent / "tasks"
    tasks_out_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in entries:
        task_id = str(item["task_id"])
        rel_path = str(item["rel_path"])
        expected_sha = str(item["upstream_sha256"])
        src_path = (examples_dir / rel_path).resolve()
        if examples_dir.resolve() not in src_path.parents or not src_path.is_file():
            raise RuntimeError(f"missing upstream WAA task file: {rel_path}")
        raw_bytes = src_path.read_bytes()
        actual_sha = _sha256_bytes(raw_bytes)
        if actual_sha != expected_sha:
            raise RuntimeError(
                f"SHA-256 mismatch for {rel_path}: expected {expected_sha}, got {actual_sha}"
            )
        task_obj = json.loads(raw_bytes.decode("utf-8"))
        # Normalize the 2 upstream duplicate JSON `id` fields to their canonical test_all.json task ID.
        upstream_json_id = str(task_obj.get("id") or "")
        if upstream_json_id != task_id:
            task_obj["upstream_json_id"] = upstream_json_id
            task_obj["id"] = task_id
        if task_id in seen_ids:
            raise RuntimeError(f"duplicate canonical task_id {task_id!r}")
        seen_ids.add(task_id)

        dest_task = tasks_out_dir / rel_path
        _write_text_atomic(dest_task, json.dumps(task_obj, indent=2, ensure_ascii=False) + "\n")

        ev = task_obj.get("evaluator") or {}
        func = ev.get("func")
        infeasible = func == "infeasible" or func == ["infeasible"]
        instruction = str(task_obj.get("instruction") or "")
        rows.append(
            {
                "task_id": task_id,
                "benchmark_id": benchmark_id,
                "source_revision": REVISION,
                "domain": str(item["domain"]),
                "rel_path": rel_path,
                "infeasible": bool(infeasible),
                "related_apps": list(task_obj.get("related_apps") or []),
                "upstream_sha256": actual_sha,
                "instruction_sha256": _sha256_bytes(instruction.encode("utf-8")),
            }
        )

    selected = rows[:limit] if limit is not None else rows
    jsonl = "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in selected)
    tasks_jsonl = out_dir / "tasks.jsonl"
    _write_text_atomic(tasks_jsonl, jsonl)
    return {
        "tasks_count": len(selected),
        "total_manifest_tasks": len(rows),
        "tasks_sha256": _sha256_bytes(jsonl.encode("utf-8")),
        "tasks_jsonl": str(tasks_jsonl),
        "tasks_dir": str(tasks_out_dir),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="waa-windows")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args(argv)
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    summary = materialize(args.out, args.raw_dir, args.benchmark_id, limit=args.limit, proxy=proxy)
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
