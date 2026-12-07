"""Deterministically build the full 77-task Long-Horizon Terminal-Bench 2.0 Harbor slice (pointer-only).

Source:
  - Official upstream GitHub repository (with full Harbor ``tests/`` and ``solution/``):
    ``git+https://github.com/zli12321/LHTB`` at pinned commit
    ``425ca40b302fd0ee64d877fc81a614d89018879a`` (Apache-2.0).
  - Official Hugging Face dataset card (environment-only mirror; holds out ``tests/`` & ``solution/``):
    ``hf://datasets/IntelligenceLab/Long-Horizon-Terminal-Bench@21458ac18bd0b903772c096ba69b9c9fd3957c93``.

All 77 official tasks (46 original LHTB 1.0 tasks in ``tasks/`` + 31 LHTB 2.0 additions in
``tasks-2.0/``) ship with ``verifier.environment_mode = "separate"`` and ``tests/Dockerfile``,
enforcing isolated offline grading in a fresh verifier container. Nothing from the upstream tasks
(instructions, solutions, tests, or payloads) is committed to git: ``tasks.jsonl`` stores only
task IDs, relative Harbor paths, git tree hashes, instruction SHA-256 digests, and pinned OCI
manifest digests.
"""
from __future__ import annotations

import argparse
import json
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.benchmarks.base import sha  # noqa: E402
from dynbench.benchmarks.kinds.harbor import _git, git_checkout, resolve_image_digest  # noqa: E402
from dynbench.core.io import file_digest  # noqa: E402

BENCHMARK_ID = "long-horizon-terminal-bench-upstream"
TASK_PREFIX = "long-horizon-terminal-bench"
DATASET_URL = "https://github.com/zli12321/LHTB"
DEFAULT_REVISION = "425ca40b302fd0ee64d877fc81a614d89018879a"
HF_DATASET = "hf://datasets/IntelligenceLab/Long-Horizon-Terminal-Bench@21458ac18bd0b903772c096ba69b9c9fd3957c93"
LICENSE = "Apache-2.0"

TASK_FOLDERS = (
    ("tasks", "1.0"),
    ("tasks-2.0", "2.0"),
)

COMPOSE_UNPINNED_TASKS = [
    "long-horizon-terminal-bench:chess-mate",
]
OFFLINE_REVIEWED_TASKS = [
    "long-horizon-terminal-bench:langchain-version-migration",
]


def _normalize_pin(raw: dict) -> dict:
    """For single-arch linux/amd64 OCI indexes, pin the linux/amd64 manifest digest directly."""
    platforms = raw.get("platform_digests") or {}
    if list(platforms.keys()) == ["linux/amd64"]:
        amd64_digest = platforms["linux/amd64"]
        return {
            "digest": amd64_digest,
            "index_digest": raw["digest"],
            "platform_digests": {"linux/amd64": amd64_digest},
        }
    return {"digest": raw["digest"], "platform_digests": platforms}


def _resolve_tags(tags: list[str], workers: int = 8) -> dict[str, dict]:
    pins: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(resolve_image_digest, tag): tag for tag in tags}
        for fut in as_completed(futs):
            tag = futs[fut]
            pins[tag] = fut.result()
    return pins


def build(
    revision: str,
    state_dir: Path,
    out_dir: Path,
    pins_cache: Path | None,
    workers: int,
) -> dict:
    checkout = git_checkout(state_dir, DATASET_URL, revision)

    discovered: list[tuple[str, str, Path]] = []
    seen_names: set[str] = set()
    for folder, version in TASK_FOLDERS:
        base = checkout / folder
        if not base.is_dir():
            raise RuntimeError(f"missing expected folder {folder!r} in {checkout}")
        for task_dir in sorted(p for p in base.iterdir() if p.is_dir() and (p / "task.toml").is_file()):
            name = task_dir.name
            if name in seen_names:
                raise RuntimeError(f"duplicate task name across folders: {name!r}")
            seen_names.add(name)
            discovered.append((folder, version, task_dir))

    if not discovered:
        raise RuntimeError(f"no Harbor tasks found in {checkout}")

    task_images: dict[str, str] = {}
    tag_set: set[str] = set()
    for folder, _version, task_dir in discovered:
        conf = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
        img = conf.get("environment", {}).get("docker_image") or conf.get("environment", {}).get("image")
        if not img:
            raise RuntimeError(f"{folder}/{task_dir.name}: missing environment.docker_image")
        task_images[task_dir.name] = img
        if "@sha256:" not in img:
            tag_set.add(img)

    raw_pins: dict[str, dict] = {}
    if pins_cache and pins_cache.is_file():
        cached = json.loads(pins_cache.read_text(encoding="utf-8"))
        raw_pins = cached.get("pins", cached)
    missing = sorted(tag_set - set(raw_pins))
    if missing:
        raw_pins.update(_resolve_tags(missing, workers=workers))

    rows: list[dict] = []
    v1_count = 0
    v2_count = 0
    oracle_count = 0
    no_oracle_tasks: list[str] = []

    for folder, version, task_dir in discovered:
        name = task_dir.name
        rel_path = f"{folder}/{name}"
        if not (task_dir / "tests" / "test.sh").is_file():
            raise RuntimeError(f"{rel_path}: missing tests/test.sh")
        if not (task_dir / "tests" / "Dockerfile").is_file():
            raise RuntimeError(f"{rel_path}: missing tests/Dockerfile")

        tree_id = _git(checkout, "rev-parse", f"HEAD:{rel_path}").strip()
        instruction = (task_dir / "instruction.md").read_text(encoding="utf-8")
        files = [p for p in task_dir.rglob("*") if p.is_file()]
        has_oracle = (task_dir / "solution" / "solve.sh").is_file()
        task_id = f"{TASK_PREFIX}:{name}"

        if version == "1.0":
            v1_count += 1
        else:
            v2_count += 1
        if has_oracle:
            oracle_count += 1
        else:
            no_oracle_tasks.append(task_id)

        ref: dict = {
            "harbor_task": rel_path,
            "tree_sha256": tree_id,
            "instruction_sha256": sha(instruction),
            "files": len(files),
            "bytes": sum(p.stat().st_size for p in files),
            "lhtb_version": version,
            "has_oracle": has_oracle,
        }
        img = task_images[name]
        if "@sha256:" not in img:
            ref["image_pins"] = {img: _normalize_pin(raw_pins[img])}

        rows.append(
            {
                "task_id": task_id,
                "payload": {"harbor_task": rel_path},
                "reference": ref,
            }
        )

    rows.sort(key=lambda r: r["task_id"])

    out_dir.mkdir(parents=True, exist_ok=True)
    tasks_path = out_dir / "tasks.jsonl"
    tasks_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    tasks_sha = file_digest(tasks_path)

    source = {
        "benchmark_id": BENCHMARK_ID,
        "location": f"git+{DATASET_URL}",
        "hf_dataset": HF_DATASET,
        "upstream_repo": DATASET_URL,
        "revision": revision,
        "license": LICENSE,
        "tasks_count": len(rows),
        "tasks_1_0_count": v1_count,
        "tasks_2_0_count": v2_count,
        "oracle_solution_count": oracle_count,
        "tasks_sha256": tasks_sha,
        "selection_rule": (
            "All 77 official Long-Horizon Terminal-Bench 2.0 (LHTB 2.0) Harbor tasks from "
            "zli12321/LHTB (46 original LHTB 1.0 tasks in tasks/ + 31 LHTB 2.0 additions in "
            "tasks-2.0/). Every task uses separate-container offline Docker verification "
            "(tests/Dockerfile + tests/test.sh) with OCI digest-pinned task images."
        ),
        "dropped_rows": 0,
        "host_notes": {
            "compose_unpinned_tasks": COMPOSE_UNPINNED_TASKS,
            "offline_reviewed_tasks": OFFLINE_REVIEWED_TASKS,
            "tasks_without_oracle_solution_count": len(no_oracle_tasks),
            "soft_solve_note": (
                "Official LHTB leaderboards count soft solves (reward >= 0.95); DynBench's stock "
                "Harbor verifier passes on reward >= 1.0 while recording the exact continuous "
                "float reward on every journal row."
            ),
            "continue_until_timeout_note": (
                "Upstream LHTB 2.0 sets continue_until_timeout=true in task.toml for modified "
                "Harbor multi-attempt loops; DynBench's stock Harbor runner executes single-shot "
                "episodes cleanly with zero verifier feedback leakage."
            ),
        },
        "build_script": "scripts/data/build_long_horizon_terminal_bench.py",
    }
    source_path = out_dir / "source.json"
    source_path.write_text(json.dumps(source, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "benchmark_id": BENCHMARK_ID,
        "tasks_count": len(rows),
        "tasks_1_0_count": v1_count,
        "tasks_2_0_count": v2_count,
        "oracle_solution_count": oracle_count,
        "tasks_sha256": tasks_sha,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--revision", default=DEFAULT_REVISION)
    parser.add_argument("--state-dir", type=Path, default=ROOT / ".local")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "benchmarks" / BENCHMARK_ID)
    parser.add_argument("--pins-cache", type=Path, default=None)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    summary = build(args.revision, args.state_dir, args.out_dir, args.pins_cache, args.workers)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
