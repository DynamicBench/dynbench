"""Build the pointer-only Harbor task manifest for Terminal-Bench 4.1.0 (``terminal-bench-4-upstream``).

Pins all 66 official tasks from ``hf://datasets/harborframework/terminal-bench`` at the immutable
``v4.1.0`` commit (``c113b65be3040328e8d56a1361d90556d39ede4d``). Zero raw dataset text or media
blobs are written to git: each row stores only the upstream ``harbor_task`` path, ``tree_sha256``,
``instruction_sha256``, file count, and byte count.

Usage:
    DYNBENCH_DATA_PROXY=http://127.0.0.1:7890 PYTHONPATH=src python scripts/data/build_terminal_bench_4.py
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.benchmarks.base import sha
from dynbench.benchmarks.kinds.harbor import _get, _verify, tree, tree_digest
from dynbench.core.io import file_digest

BENCHMARK_ID = "terminal-bench-4-upstream"
TASK_PREFIX = "terminal-bench-4"
HF_REPO = "harborframework/terminal-bench"
DATASET_URI = f"hf://datasets/{HF_REPO}"
UPSTREAM_TAG = "v4.1.0"
UPSTREAM_REVISION = "c113b65be3040328e8d56a1361d90556d39ede4d"
LICENSE = "Apache-2.0"

GPU_TASKS = [
    "terminal-bench-4:fp8-rmsnorm-gemm",
    "terminal-bench-4:jax-speedrun-gpu",
    "terminal-bench-4:math-eval-grader",
]
VERIFIER_EGRESS_TASKS = [
    "terminal-bench-4:payments-pipeline-fix",
    "terminal-bench-4:vba-userform-port",
]
OFFLINE_REVIEWED_TASKS = [
    "terminal-bench-4:cumulative-layout-shift",
    "terminal-bench-4:live-database-cutover",
    "terminal-bench-4:nextjs-performance",
]


def _build_one(task_path: str, revision: str) -> dict:
    name = task_path.rsplit("/", 1)[-1]
    files = tree(HF_REPO, revision, task_path)
    meta = {f["path"]: f for f in files}
    instr_path = f"{task_path}/instruction.md"
    raw = _get(
        f"https://huggingface.co/datasets/{HF_REPO}/resolve/{revision}/"
        f"{urllib.parse.quote(instr_path)}"
    )
    if not _verify(raw, meta[instr_path]):
        raise RuntimeError(f"{instr_path}: content hash mismatch")
    instruction = raw.decode("utf-8")
    return {
        "task_id": f"{TASK_PREFIX}:{name}",
        "payload": {"harbor_task": task_path},
        "reference": {
            "harbor_task": task_path,
            "tree_sha256": tree_digest(files),
            "instruction_sha256": sha(instruction),
            "files": len(files),
            "bytes": sum(f.get("size") or 0 for f in files),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--revision", default=UPSTREAM_REVISION)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    listing = json.loads(
        _get(f"https://huggingface.co/api/datasets/{HF_REPO}/tree/{args.revision}/tasks")
    )
    task_paths = sorted(item["path"] for item in listing if item.get("type") == "directory")

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(lambda p: _build_one(p, args.revision), task_paths))
    rows.sort(key=lambda r: r["task_id"])

    out_dir = ROOT / "benchmarks" / BENCHMARK_ID
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks_path = out_dir / "tasks.jsonl"
    tasks_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )

    source = {
        "benchmark_id": BENCHMARK_ID,
        "location": DATASET_URI,
        "upstream_repo": "https://github.com/harbor-framework/terminal-bench",
        "tag": UPSTREAM_TAG,
        "revision": args.revision,
        "license": LICENSE,
        "tasks_count": len(rows),
        "tasks_sha256": file_digest(tasks_path),
        "selection_rule": (
            "All 66 official tasks from Terminal-Bench v4.1.0 (harborframework/terminal-bench "
            "at tag v4.1.0), pointer-only Harbor manifests with upstream digest-pinned base images."
        ),
        "dropped_rows": 0,
        "host_notes": {
            "gpu_tasks": GPU_TASKS,
            "verifier_egress_tasks": VERIFIER_EGRESS_TASKS,
            "offline_reviewed_tasks": OFFLINE_REVIEWED_TASKS,
        },
        "build_script": "scripts/data/build_terminal_bench_4.py",
    }
    source_path = out_dir / "source.json"
    source_path.write_text(json.dumps(source, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"benchmark_id": BENCHMARK_ID, "tasks_count": len(rows), "tasks_sha256": source["tasks_sha256"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
