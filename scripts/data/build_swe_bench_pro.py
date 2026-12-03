"""Deterministically build the full 642-task SWE-bench Pro V2 Harbor slice (pointer-only).

Source:
  - Harbor task specs: git+https://github.com/scaleapi/SWE-bench_Pro-os @ v2.0.0
    (pinned commit 66f92766bba642462d4bbe5479e83f91f9211862, ``v2/tasks/``)
  - Container images: ``ghcr.io/scaleapi/swe-bench_pro-v2:<instance_id>``
    (anonymous public pull; every tag pinned to its immutable ``linux/amd64`` OCI manifest digest)
  - HuggingFace dataset mirror: ``ScaleAI/SWE-bench_Pro`` (config ``default`` = 642 V2 tasks)

Nothing from the upstream tasks (instructions, patches, tests, or repos) is committed to git.
``benchmarks/swe-bench-pro-upstream/tasks.jsonl`` contains only task IDs, relative paths,
git tree hashes, instruction SHA-256 digests, and pinned OCI image digests.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import tomllib
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.benchmarks.base import sha  # noqa: E402
from dynbench.benchmarks.kinds.harbor import MANIFEST_ACCEPT, _git, git_checkout  # noqa: E402
from dynbench.compose.assets import _opener  # noqa: E402
from dynbench.core.io import file_digest  # noqa: E402

DATASET_URL = "https://github.com/scaleapi/SWE-bench_Pro-os"
DEFAULT_REVISION = "66f92766bba642462d4bbe5479e83f91f9211862"
HF_MIRROR = "hf://datasets/ScaleAI/SWE-bench_Pro@2d52cb3df914a3fcf80c7f66738b3a88ae37fc50"
TASKS_ROOT = "v2/tasks"
GHCR_REPO = "scaleapi/swe-bench_pro-v2"


def _ghcr_token(opener) -> str:
    url = f"https://ghcr.io/token?service=ghcr.io&scope=repository:{GHCR_REPO}:pull"
    with opener.open(urllib.request.Request(url), timeout=30) as resp:
        token = json.loads(resp.read()).get("token")
    if not token:
        raise RuntimeError("GHCR anonymous token response had no token")
    return token


def _resolve_all_pins(tags: list[str], workers: int = 16) -> dict[str, dict]:
    opener = _opener()
    token = _ghcr_token(opener)

    def fetch_one(full_tag: str) -> tuple[str, dict]:
        tag = full_tag.rsplit(":", 1)[1]
        url = f"https://ghcr.io/v2/{GHCR_REPO}/manifests/{tag}"
        for attempt in range(5):
            try:
                req = urllib.request.Request(
                    url,
                    headers={"Authorization": f"Bearer {token}", "Accept": MANIFEST_ACCEPT},
                )
                with opener.open(req, timeout=60) as resp:
                    data = resp.read()
                    digest = resp.headers.get("Docker-Content-Digest") or (
                        "sha256:" + hashlib.sha256(data).hexdigest()
                    )
                    doc = json.loads(data)
                    platforms: dict[str, str] = {}
                    for m in doc.get("manifests", []):
                        plat = m.get("platform") or {}
                        os_name, arch = plat.get("os", ""), plat.get("architecture", "")
                        if m.get("digest") and os_name and arch and os_name != "unknown" and arch != "unknown":
                            key = f"{os_name}/{arch}" + (f"/{plat['variant']}" if plat.get("variant") else "")
                            platforms[key] = m["digest"]
                    return full_tag, {"digest": digest, "platform_digests": platforms}
            except Exception:
                if attempt == 4:
                    raise
                time.sleep(1.5 ** attempt)
        raise RuntimeError(f"failed to resolve {full_tag}")

    pins: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(fetch_one, tag) for tag in tags]
        for fut in as_completed(futs):
            full_tag, pin = fut.result()
            pins[full_tag] = pin
    return pins


def _normalize_pin(raw: dict) -> dict:
    """For single-arch linux/amd64 OCI indexes, pin the linux/amd64 manifest digest directly.

    Pulling a linux/amd64-only OCI index digest without ``--platform`` fails on arm64 hosts
    ("no matching manifest for linux/arm64/v8"), whereas pulling the underlying linux/amd64
    manifest digest succeeds on both x86_64 (natively) and arm64 (via Rosetta/QEMU emulation).
    """
    platforms = raw.get("platform_digests") or {}
    if list(platforms.keys()) == ["linux/amd64"]:
        amd64_digest = platforms["linux/amd64"]
        return {
            "digest": amd64_digest,
            "index_digest": raw["digest"],
            "platform_digests": {"linux/amd64": amd64_digest},
        }
    return {"digest": raw["digest"], "platform_digests": platforms}


def build(revision: str, state_dir: Path, out_dir: Path, pins_cache: Path | None, workers: int) -> dict:
    checkout = git_checkout(state_dir, DATASET_URL, revision)
    tasks_base = checkout / TASKS_ROOT
    task_dirs = sorted(p for p in tasks_base.iterdir() if p.is_dir() and (p / "task.toml").is_file())
    if not task_dirs:
        raise RuntimeError(f"no Harbor tasks found under {tasks_base}")

    hard51_path = checkout / "v2" / "hard51_ids.txt"
    hard51 = {
        line.strip()
        for line in hard51_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    } if hard51_path.is_file() else set()

    task_images: dict[str, str] = {}
    for task_dir in task_dirs:
        conf = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
        img = conf.get("environment", {}).get("docker_image") or conf.get("environment", {}).get("image")
        if not img:
            raise RuntimeError(f"{task_dir.name}: task.toml missing environment.docker_image")
        task_images[task_dir.name] = img

    raw_pins: dict[str, dict] = {}
    if pins_cache and pins_cache.is_file():
        cached = json.loads(pins_cache.read_text(encoding="utf-8"))
        raw_pins = cached.get("pins", cached)
    missing_tags = sorted(set(task_images.values()) - set(raw_pins))
    if missing_tags:
        raw_pins.update(_resolve_all_pins(missing_tags, workers=workers))

    rows: list[dict] = []
    repo_counts: dict[str, int] = {}
    for task_dir in task_dirs:
        name = task_dir.name
        rel_path = f"{TASKS_ROOT}/{name}"
        tree_id = _git(checkout, "rev-parse", f"HEAD:{rel_path}").strip()
        instruction = (task_dir / "instruction.md").read_text(encoding="utf-8")
        files = [p for p in task_dir.rglob("*") if p.is_file()]
        img_tag = task_images[name]
        pin = _normalize_pin(raw_pins[img_tag])
        body = name.removeprefix("instance_")
        owner, rest = body.split("__", 1)
        repo_name = re.sub(r"-[0-9a-f]{40}.*$", "", rest)
        repo_slug = f"{owner}/{repo_name}"
        repo_counts[repo_slug] = repo_counts.get(repo_slug, 0) + 1
        rows.append(
            {
                "task_id": f"swe-bench-pro:{name}",
                "payload": {"harbor_task": rel_path},
                "reference": {
                    "harbor_task": rel_path,
                    "tree_sha256": tree_id,
                    "instruction_sha256": sha(instruction),
                    "files": len(files),
                    "bytes": sum(p.stat().st_size for p in files),
                    "hard51": name in hard51,
                    "image_pins": {img_tag: pin},
                },
            }
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    tasks_path = out_dir / "tasks.jsonl"
    tasks_text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    tasks_path.write_text(tasks_text, encoding="utf-8")
    tasks_sha = file_digest(tasks_path)

    source = {
        "benchmark_id": "swe-bench-pro-upstream",
        "location": f"git+{DATASET_URL}",
        "hf_mirror": HF_MIRROR,
        "revision": revision,
        "release_tag": "v2.0.0",
        "license": "MIT",
        "license_note": (
            "SWE-bench Pro evaluation harness and Harbor task specs are MIT-licensed; "
            "underlying repository source, patches, and tests remain subject to their respective "
            "upstream open-source licenses. Committed tasks.jsonl is strictly pointer-only "
            "(task IDs, git tree hashes, instruction SHA-256 digests, and pinned OCI image digests)."
        ),
        "tasks_root": TASKS_ROOT,
        "tasks_count": len(rows),
        "hard51_count": sum(1 for r in rows if r["reference"]["hard51"]),
        "dropped_count": 0,
        "repositories": dict(sorted(repo_counts.items())),
        "selection_rule": (
            "Full 642-task validated public SWE-bench Pro V2 (v2.0.0) Harbor release from "
            "scaleapi/SWE-bench_Pro-os (v2/tasks/) across 11 repositories (Go, Python, JavaScript, "
            "TypeScript). Every prebuilt GHCR image (ghcr.io/scaleapi/swe-bench_pro-v2:<instance_id>) "
            "is pinned to its immutable linux/amd64 OCI manifest digest."
        ),
        "tasks_sha256": tasks_sha,
        "build_script": "scripts/data/build_swe_bench_pro.py",
    }
    source_path = out_dir / "source.json"
    source_path.write_text(json.dumps(source, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "tasks_count": len(rows),
        "hard51_count": source["hard51_count"],
        "tasks_sha256": tasks_sha,
        "tasks_bytes": tasks_path.stat().st_size,
        "repositories": source["repositories"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--revision", default=DEFAULT_REVISION)
    parser.add_argument("--state-dir", type=Path, default=ROOT / ".local")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "benchmarks" / "swe-bench-pro-upstream")
    parser.add_argument("--pins-cache", type=Path, default=ROOT / ".local" / "sbp_v2_digests.json")
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args()
    summary = build(args.revision, args.state_dir, args.out_dir, args.pins_cache, args.workers)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
