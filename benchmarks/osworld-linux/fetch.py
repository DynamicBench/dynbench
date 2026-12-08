"""On-demand upstream fetcher for osworld-linux (OSWorld-Verified, Apache-2.0).

Invoked by ``dynbench data pull --select osworld-linux`` via ``core.data._run_fetch_script``:

    python benchmarks/osworld-linux/fetch.py \
      --out <dir> --raw-dir <dir> --benchmark-id osworld-linux [--limit N]

Uses the pinned ``xlang-ai/OSWorld`` commit (``98c0c7082d428ab7c713446b7e740b9c502374d9``):
- If ``${DYNBENCH_NATIVE}/OSWorld`` is already checked out at the exact pinned commit and all
  pinned files + task JSONs match ``manifest.json``, reuses it locally without a redundant download.
- Otherwise downloads the pinned commit tarball from GitHub into ``<raw-dir>``, verifies its
  SHA-256 (when pinned in ``manifest.json``) and safely extracts it.

Verifies every pinned manifest/evaluator file and all 360 official ``test_nogdrive.json`` task
JSONs against their exact SHA-256 digests in ``manifest.json``, then materializes:

1. ``<out>/tasks.jsonl`` — 360 deterministic DynBench task records (SHA-256 pinned in
   ``source.json`` and ``configs/benchmarks/entries/osworld-linux.json``), with strict reference
   isolation (no evaluator/expected rules in ``payload``).
2. ``<raw-dir>/../tasks/<domain>/<uuid>.json`` — 360 verbatim upstream OSWorld task JSONs under
   gitignored ``data/benchmarks/osworld-linux/tasks/`` for ``OSWorldAdapter`` (`os="linux"`).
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

REPO = "xlang-ai/OSWorld"
REVISION = "98c0c7082d428ab7c713446b7e740b9c502374d9"
MANIFEST_PATH = Path(__file__).resolve().with_name("manifest.json")
EXPECTED_TOTAL_TASKS = 360
EXPECTED_INFEASIBLE_TASKS = 25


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
            with opener.open(req, timeout=300) as resp:
                raw = resp.read()
            break
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    if raw is None:
        raise RuntimeError(f"failed to download {url} after 3 attempts: {last_err}") from last_err
    actual = _sha256_bytes(raw)
    if expected_sha256 and actual != expected_sha256:
        raise RuntimeError(f"SHA-256 mismatch for {url}: expected {expected_sha256}, got {actual}")
    _write_bytes_atomic(dest, raw)
    return dest


def _safe_extract_tarball(archive: Path, dest_dir: Path) -> Path:
    """Extract safe regular files/dirs from the pinned commit archive and return the repo root."""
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
    pinned: dict[str, str] = manifest.get("pinned_files") or {}
    for rel, expected in sorted(pinned.items()):
        fpath = repo_root / rel
        if not fpath.is_file():
            raise RuntimeError(f"pinned upstream file missing: {rel}")
        actual = _sha256_file(fpath)
        if actual != expected:
            raise RuntimeError(f"pinned upstream file hash mismatch for {rel}: expected {expected}, got {actual}")


def _try_local_native_repo(manifest: dict[str, Any]) -> Path | None:
    native_root = os.environ.get("DYNBENCH_NATIVE")
    if not native_root:
        return None
    candidate = Path(os.path.expanduser(native_root)) / "OSWorld"
    if not candidate.is_dir():
        return None
    try:
        _verify_pinned_files(candidate, manifest)
    except RuntimeError:
        return None
    return candidate


def build_tasks(
    repo_root: Path,
    manifest: dict[str, Any],
    *,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, bytes]]:
    """Verify upstream task JSONs against ``manifest`` and return ``(rows, raw_task_files)``."""
    _verify_pinned_files(repo_root, manifest)

    examples_root = repo_root / "evaluation_examples" / "examples"
    nogdrive = json.loads((repo_root / "evaluation_examples" / "test_nogdrive.json").read_text(encoding="utf-8"))
    infeasible = json.loads((repo_root / "evaluation_examples" / "test_infeasible.json").read_text(encoding="utf-8"))

    nogdrive_set = {f"{domain}/{tid}.json" for domain, ids in nogdrive.items() for tid in ids}
    infeasible_set = {f"{domain}/{tid}.json" for domain, ids in infeasible.items() for tid in ids}

    ordered_tasks = list(manifest.get("tasks") or [])
    expected_hashes: dict[str, str] = dict(manifest.get("task_sha256") or {})
    if set(ordered_tasks) != nogdrive_set:
        raise RuntimeError(
            f"manifest task set mismatch vs test_nogdrive.json: "
            f"missing={sorted(nogdrive_set - set(ordered_tasks))[:5]}, "
            f"extra={sorted(set(ordered_tasks) - nogdrive_set)[:5]}"
        )
    if len(ordered_tasks) != int(manifest.get("expected_tasks", EXPECTED_TOTAL_TASKS)):
        raise RuntimeError(f"expected {manifest.get('expected_tasks')} tasks, got {len(ordered_tasks)}")

    rows: list[dict[str, Any]] = []
    raw_files: dict[str, bytes] = {}
    seen_ids: set[str] = set()
    selected = ordered_tasks[:limit] if (limit is not None and limit > 0) else ordered_tasks

    for rel in selected:
        domain = rel.split("/", 1)[0]
        src = (examples_root / rel).resolve()
        if examples_root.resolve() not in src.parents or not src.is_file():
            raise RuntimeError(f"task file missing or outside examples root: {rel}")
        raw_bytes = src.read_bytes()
        actual_sha = _sha256_bytes(raw_bytes)
        expected_sha = expected_hashes.get(rel)
        if expected_sha and actual_sha != expected_sha:
            raise RuntimeError(f"task SHA-256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}")
        obj = json.loads(raw_bytes.decode("utf-8"))
        task_id = str(obj.get("id") or "").strip()
        instruction = str(obj.get("instruction") or "").strip()
        if not task_id or not instruction:
            raise RuntimeError(f"task {rel} missing id or instruction")
        if task_id in seen_ids:
            raise RuntimeError(f"duplicate task_id {task_id!r} at {rel}")
        seen_ids.add(task_id)

        evaluator = obj.get("evaluator") or {}
        eval_func = evaluator.get("func")
        is_infeasible = rel in infeasible_set or eval_func == "infeasible"
        raw_files[rel] = raw_bytes
        rows.append(
            {
                "task_id": task_id,
                "payload": {
                    "domain": domain,
                    "relative_path": rel,
                    "instruction": instruction,
                    "snapshot": str(obj.get("snapshot") or ""),
                    "related_apps": [str(a) for a in (obj.get("related_apps") or [])],
                    "infeasible": is_infeasible,
                    "proxy": bool(obj.get("proxy", False)),
                },
                "reference": {
                    "evaluator_func": eval_func,
                    "config_steps": len(obj.get("config") or []),
                    "infeasible": is_infeasible,
                    "upstream_file": f"evaluation_examples/examples/{rel}",
                    "upstream_file_sha256": actual_sha,
                    "upstream_commit": REVISION,
                },
            }
        )

    return rows, raw_files


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    proxy: str | None = None,
    limit: int | None = None,
    manifest_path: Path = MANIFEST_PATH,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    manifest = load_manifest(manifest_path)
    source_mode = "explicit_repo"
    if repo_root is None:
        local_repo = _try_local_native_repo(manifest)
        if local_repo is not None:
            source_mode = "local_native"
            rows, raw_files = build_tasks(local_repo, manifest, limit=limit)
        else:
            source_mode = "archive_download"
            raw_dir.mkdir(parents=True, exist_ok=True)
            archive_path = raw_dir / f"OSWorld-{REVISION[:12]}.tar.gz"
            _download_archive(manifest["archive_url"], manifest.get("archive_sha256"), archive_path, proxy)
            with tempfile.TemporaryDirectory(prefix="osworld-extract-") as tmp_dir:
                extracted_repo = _safe_extract_tarball(archive_path, Path(tmp_dir))
                rows, raw_files = build_tasks(extracted_repo, manifest, limit=limit)
    else:
        rows, raw_files = build_tasks(repo_root, manifest, limit=limit)

    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_text_atomic(target, text)

    # Materialize verbatim upstream task JSONs next to raw_dir (data/benchmarks/osworld-linux/tasks/)
    # so OSWorldAdapter loads all 360 tasks under task_root with zero raw payloads committed to git.
    desktop_tasks_dir = raw_dir.parent / "tasks"
    desktop_tasks_dir.mkdir(parents=True, exist_ok=True)
    for rel, raw_bytes in raw_files.items():
        _write_bytes_atomic(desktop_tasks_dir / rel, raw_bytes)

    domain_counts: dict[str, int] = {}
    for row in rows:
        dom = row["payload"]["domain"]
        domain_counts[dom] = domain_counts.get(dom, 0) + 1

    return {
        "rows": len(rows),
        "infeasible_tasks": sum(1 for r in rows if r["payload"]["infeasible"]),
        "domains": dict(sorted(domain_counts.items())),
        "source_mode": source_mode,
        "tasks_path": str(target),
        "desktop_tasks_dir": str(desktop_tasks_dir),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize all 360 official OSWorld-Verified Linux tasks.")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="osworld-linux")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(args.raw_dir, args.out, proxy=proxy, limit=args.limit)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
