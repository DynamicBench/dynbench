#!/usr/bin/env python3
"""Pointer-only on-demand fetcher for ``phi-bench-upstream``.

Clones ``one2piece2hello/faibench_Frontier_InfraBench`` (Apache-2.0) at its
pinned 40-hex commit into ``--raw-dir``, verifies ``HEAD`` and
``tasks_index.json`` SHA-256, filters out:
- 3 Hopper (``sm_90``)-only CuTe FlashAttention tasks that cannot run their
  fused path on non-Hopper RTX 4090 (``sm_89``) GPUs;
- 2 tasks lacking an upstream oracle reference implementation
  (``has_oracle: false``).

Materializes gitignored ``data/benchmarks/phi-bench-upstream/tasks.jsonl`` with
all 80 reproducible offline Docker tasks (40 CPU + 40 single-GPU SM_89-ready),
pinning each task's git tree SHA-1 and ``instruction.md`` SHA-256. Zero raw task
source trees, instructions, hidden tests, or oracle patches are committed to git.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

UPSTREAM_REPO = "https://github.com/one2piece2hello/faibench_Frontier_InfraBench.git"
UPSTREAM_COMMIT = "90d7251b03f51ebf30a3ffdf0323aed764fd920e"
TASKS_INDEX_SHA256 = "45760d5a39a93a60329c546451062a5c7173dff4153343deddc91029a16eb8f7"

# Hopper (sm_90)-only tasks whose upstream Dockerfiles explicitly note that
# their CuTe DSL fused path targets Hopper (sm_90) and does not run on sm_89.
HOPPER_ONLY_TASKS = frozenset({
    "wro-flashattn-cute-blocksparse",
    "wro-flashattn-cute-blocksparse-bwd",
    "wro-flashattn-cute-scoremod-tanh",
})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def _ensure_checkout(raw_dir: Path, *, proxy: str | None = None) -> Path:
    checkout = raw_dir / f"faibench_Frontier_InfraBench@{UPSTREAM_COMMIT}"
    git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if proxy:
        git_env["HTTPS_PROXY"] = proxy
        git_env["https_proxy"] = proxy
        git_env["HTTP_PROXY"] = proxy
        git_env["http_proxy"] = proxy

    if checkout.exists() and (checkout / ".git").exists():
        try:
            if (
                _git(checkout, "rev-parse", "HEAD", env=git_env) == UPSTREAM_COMMIT
                and (checkout / "tasks_index.json").is_file()
            ):
                return checkout
        except subprocess.CalledProcessError:
            pass
        shutil.rmtree(checkout, ignore_errors=True)

    raw_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".phibench-", dir=raw_dir))
    try:
        _git(staging, "init", "-q", env=git_env)
        _git(staging, "remote", "add", "origin", UPSTREAM_REPO, env=git_env)
        _git(staging, "fetch", "-q", "--depth", "1", "origin", UPSTREAM_COMMIT, env=git_env)
        _git(staging, "checkout", "-q", "FETCH_HEAD", env=git_env)
        if _git(staging, "rev-parse", "HEAD", env=git_env) != UPSTREAM_COMMIT:
            raise ValueError(f"PhiBench checkout commit mismatch (expected {UPSTREAM_COMMIT})")
        staging.replace(checkout)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return checkout


def _has_negative_control(pkg_dir: Path) -> bool:
    solve = pkg_dir / "solution" / "solve.sh"
    if not solve.is_file():
        return False
    text = solve.read_text(encoding="utf-8", errors="ignore")
    if "--negative" not in text:
        return False
    if (pkg_dir / "solution" / "negative.patch").is_file() or (pkg_dir / "negative.patch").is_file():
        return True
    if any(pkg_dir.glob("solution/*negative*")) or any(pkg_dir.glob("tests/*negative*")):
        return True
    return False


def build_rows_from_repo(
    repo_dir: Path,
    *,
    limit: int | None = None,
    verify_index_sha256: bool = True,
    use_git_tree: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    idx_path = repo_dir / "tasks_index.json"
    if not idx_path.is_file():
        raise FileNotFoundError(f"missing {idx_path}")
    if verify_index_sha256:
        got = _sha256_file(idx_path)
        if got != TASKS_INDEX_SHA256:
            raise ValueError(f"tasks_index.json sha256 {got} != pinned {TASKS_INDEX_SHA256}")

    index = json.loads(idx_path.read_text(encoding="utf-8"))
    entries = index.get("tasks") or []
    rows: list[dict[str, Any]] = []
    dropped_hopper: list[str] = []
    dropped_no_oracle: list[str] = []

    for item in sorted(entries, key=lambda x: (str(x["bench"]), str(x["task"]))):
        bench = str(item["bench"])
        task = str(item["task"])
        if task in HOPPER_ONLY_TASKS:
            dropped_hopper.append(f"{bench}/{task}")
            continue
        if not item.get("has_oracle"):
            dropped_no_oracle.append(f"{bench}/{task}")
            continue

        pkg_rel = str(item["package_root"]).strip("/")
        pkg_dir = (repo_dir / pkg_rel).resolve()
        if not pkg_dir.is_relative_to(repo_dir.resolve()) or not pkg_dir.is_dir():
            raise FileNotFoundError(f"missing package root {pkg_rel}")
        inst_path = pkg_dir / "instruction.md"
        if not inst_path.is_file():
            raise FileNotFoundError(f"missing instruction.md under {pkg_rel}")
        inst_text = inst_path.read_text(encoding="utf-8")
        inst_sha = _sha256_bytes(inst_text.encode("utf-8"))

        if use_git_tree:
            tree_sha1 = _git(repo_dir, "rev-parse", f"HEAD:{pkg_rel}")
        else:
            tree_sha1 = hashlib.sha1(pkg_rel.encode("utf-8")).hexdigest()

        gpus = int(item.get("gpus") or 0)
        reward_class = str(item.get("reward_class") or "performance")
        ref_speedup = item.get("ref_speedup")
        has_neg = _has_negative_control(pkg_dir)

        # Pointer-only zero-leak payload: never contains oracle patches or hidden tests.
        payload: dict[str, Any] = {
            "bench": bench,
            "task": task,
            "package_root": pkg_rel,
            "gpus": gpus,
            "reward_class": reward_class,
            "task_kind": str(item.get("task_kind") or ""),
            "primary_edit_paths": list(item.get("primary_edit_paths") or []),
            "instruction_sha256": inst_sha,
        }
        reference: dict[str, Any] = {
            "package_root": pkg_rel,
            "tree_sha1": tree_sha1,
            "instruction_sha256": inst_sha,
            "gpus": gpus,
            "reward_class": reward_class,
            "ref_speedup": float(ref_speedup) if ref_speedup is not None else None,
            "has_negative_control": has_neg,
        }
        rows.append({
            "task_id": f"phi-bench:{bench}/{task}",
            "payload": payload,
            "reference": reference,
        })

    if limit is not None:
        rows = rows[:limit]

    stats = {
        "upstream_total": len(entries),
        "retained": len(rows),
        "dropped_hopper_sm90": dropped_hopper,
        "dropped_no_oracle": dropped_no_oracle,
        "cpu_tasks": sum(1 for r in rows if r["reference"]["gpus"] == 0),
        "gpu_tasks": sum(1 for r in rows if r["reference"]["gpus"] > 0),
        "implementation_tasks": sum(1 for r in rows if r["reference"]["reward_class"] == "implementation"),
        "performance_tasks": sum(1 for r in rows if r["reference"]["reward_class"] == "performance"),
    }
    return rows, stats


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "phi-bench-upstream",
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    checkout = _ensure_checkout(raw_dir, proxy=proxy)
    rows, stats = build_rows_from_repo(checkout, limit=limit, verify_index_sha256=True, use_git_tree=True)

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "tasks.jsonl"
    fd, tmp_name = tempfile.mkstemp(prefix=".tasks.jsonl.", suffix=".tmp", dir=str(out_dir))
    tmp = Path(tmp_name)
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as fh:
            for row in rows:
                line = (json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                h.update(line)
                fh.write(line)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        "benchmark_id": benchmark_id,
        "rows": len(rows),
        "stats": stats,
        "tasks_path": str(target),
        "tasks_sha256": h.hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize phi-bench-upstream (one2piece2hello/faibench_Frontier_InfraBench, Apache-2.0)"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="phi-bench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = args.proxy or os.environ.get("DYNBENCH_DATA_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        proxy=proxy,
        limit=args.limit,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
