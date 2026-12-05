"""On-demand upstream fetcher for hwe-bench-upstream (henryen/hwe-bench v1.1, Apache-2.0, 172 open-source tasks).

Invoked by ``dynbench data pull --select hwe-bench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/hwe-bench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id hwe-bench-upstream [--limit N]

Downloads ``hwe_bench_full.jsonl`` directly from
``hf://datasets/henryen/hwe-bench@ef3f000af6abdb4a8b4ba6292069694f4d17f14d``, verifies its exact
SHA-256 digest, filters to the 172 open-source hardware bug-repair tasks with publicly distributed
Docker images across 5 repositories (dropping the 245 ``lowRISC/opentitan`` tasks whose upstream
evaluation requires proprietary Synopsys VCS), pins every per-PR OCI image digest from
``image_digests.json``, and materializes gitignored ``<out>/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HF_REPO = "henryen/hwe-bench"
HF_REVISION = "ef3f000af6abdb4a8b4ba6292069694f4d17f14d"
JSONL_NAME = "hwe_bench_full.jsonl"
JSONL_SHA256 = "89864f576c38eace67bf2f4b4279558621e12559b9fefc908ba8fc4be0164bf1"
JSONL_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{JSONL_NAME}"

EXPECTED_UPSTREAM_TOTAL = 417
EXPECTED_OPENTITAN_DROPPED = 245
EXPECTED_OPEN_SOURCE_TOTAL = 172
EXPECTED_COUNTS: dict[str, int] = {
    "lowRISC/ibex": 35,
    "openhwgroup/cva6": 35,
    "chipsalliance/caliptra-rtl": 16,
    "chipsalliance/rocket-chip": 32,
    "OpenXiangShan/XiangShan": 54,
}
REPO_ORDER: tuple[str, ...] = (
    "lowRISC/ibex",
    "openhwgroup/cva6",
    "chipsalliance/caliptra-rtl",
    "chipsalliance/rocket-chip",
    "OpenXiangShan/XiangShan",
)
REPO_HOME_OVERRIDE: dict[tuple[str, str], str] = {
    ("OpenXiangShan", "XiangShan"): "xiangshan",
}
REPO_ENV_SCRIPT: dict[str, str] = {
    "lowRISC/ibex": "/etc/ibex_bash_env",
    "openhwgroup/cva6": "/etc/cva6_bash_env",
    "OpenXiangShan/XiangShan": "/etc/xiangshan_bash_env",
}
# Official upstream extended timeout list from pku-liang/hwe-bench evaluator.py
EXTENDED_TIMEOUT_INSTANCES: frozenset[str] = frozenset({
    "chipsalliance/rocket-chip:pr-177",
    "chipsalliance/rocket-chip:pr-387",
    "chipsalliance/rocket-chip:pr-1493",
    "chipsalliance/rocket-chip:pr-1761",
    "chipsalliance/rocket-chip:pr-2036",
    "chipsalliance/rocket-chip:pr-2167",
})

# Official upstream Harbor evaluation constraints from hwe_bench/harness/harbor/adapter.py
EVALUATION_CONSTRAINTS = (
    "## Evaluation constraints\n\n"
    "Solve this task using only the files and tools already present in the task "
    "environment. Do not issue commands or invoke tools to access the Internet "
    "or any external service, including GitHub, git remotes, package registries, "
    "search engines, documentation sites, or external APIs."
)

# Official upstream build-artifact excludes from hwe_bench/harness/harbor/templates/test.sh.j2
DIFF_EXCLUDES: tuple[str, ...] = (
    "build/",
    "build*/",
    "obj_dir/",
    "sim_build/",
    "jgproject/",
    "_build/",
    "scratch/",
    "csrc/",
    "simv",
    "simv.*",
    "simv.daidir/",
    "DVEfiles/",
    "ucli.key",
    "transcript",
    "*.vcd",
    "*.fst",
    "*.vlt",
    "*.verilator_*",
    ".claude/",
    ".codex/",
    ".aider*",
    "*.log",
    "*.swp",
    "*~",
    "*.bak",
    "__pycache__/",
    ".pytest_cache/",
    ".venv/",
    ".cache/",
    ".Xil/",
)


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization on cross-host redirects and block HTTPS downgrades."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and (new_p.netloc or "").lower() != (old_p.netloc or "").lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_hf_token(env: dict[str, str]) -> str | None:
    tok = (env.get("HF_TOKEN") or env.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if tok:
        return tok
    tok_path = Path.home() / ".cache" / "huggingface" / "token"
    if tok_path.is_file():
        val = tok_path.read_text(encoding="utf-8").strip()
        if val:
            return val
    return None


def _find_cached_jsonl(raw_dir: Path, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / JSONL_NAME,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / JSONL_NAME,
        repo_root / "data" / "benchmarks" / "_assets" / JSONL_SHA256,
        repo_root / ".local" / "state" / "assets" / JSONL_SHA256,
        repo_root / ".local" / "explore" / JSONL_NAME,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([base / benchmark_id / "raw" / JSONL_NAME, base / "_assets" / JSONL_SHA256])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == JSONL_SHA256:
            return cand
    return None


def _ensure_jsonl(raw_dir: Path, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    cached = _find_cached_jsonl(raw_dir, benchmark_id, env)
    if cached is not None:
        return cached

    raw_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": "DynBench/1.0"}
    tok = _read_hf_token(env)
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    dest = raw_dir / JSONL_NAME
    fd, tmp_name = tempfile.mkstemp(prefix=f".{JSONL_NAME}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    last_err: Exception | None = None
    try:
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(JSONL_URL, headers=headers)
                h = hashlib.sha256()
                with opener.open(req, timeout=300) as resp, tmp.open("wb") as out:
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        h.update(chunk)
                        out.write(chunk)
                got = h.hexdigest()
                if got != JSONL_SHA256:
                    raise RuntimeError(f"SHA-256 mismatch for {JSONL_NAME}: expected {JSONL_SHA256}, got {got}")
                os.replace(tmp, dest)
                return dest
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as err:
                last_err = err
                if attempt < 3:
                    time.sleep(attempt * 2)
        raise RuntimeError(f"failed to fetch {JSONL_NAME} after 3 attempts: {last_err}") from last_err
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _load_image_digests() -> dict[str, dict[str, str]]:
    path = Path(__file__).resolve().with_name("image_digests.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _ordered_open_source_rows(raw_rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Filter out OpenTitan (VCS-only) and interleave repos deterministically by simulation_cost."""
    kept: list[dict[str, Any]] = []
    dropped = 0
    for r in raw_rows:
        if r.get("org") == "lowRISC" and r.get("repo") == "opentitan":
            dropped += 1
            continue
        kept.append(r)

    # Group by (simulation_cost, org/repo), sort each group by PR number, then interleave across repos
    # within each simulation_cost tier so small --limit slices cover multiple hardware repositories.
    tiers = sorted({int(r.get("simulation_cost") or 99) for r in kept})
    ordered: list[dict[str, Any]] = []
    for cost in tiers:
        queues: dict[str, list[dict[str, Any]]] = {}
        for rk in REPO_ORDER:
            bucket = [
                r for r in kept
                if int(r.get("simulation_cost") or 99) == cost and f"{r['org']}/{r['repo']}" == rk
            ]
            bucket.sort(key=lambda r: int(r["number"]))
            if bucket:
                queues[rk] = bucket
        while queues:
            for rk in list(REPO_ORDER):
                q = queues.get(rk)
                if not q:
                    continue
                ordered.append(q.pop(0))
                if not q:
                    queues.pop(rk, None)
    return ordered, dropped


def build_tasks_from_jsonl(
    jsonl_path: Path,
    digests: dict[str, dict[str, str]],
    *,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int], int]:
    raw_rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(raw_rows) != EXPECTED_UPSTREAM_TOTAL:
        raise RuntimeError(f"expected {EXPECTED_UPSTREAM_TOTAL} upstream rows, got {len(raw_rows)}")

    ordered, dropped = _ordered_open_source_rows(raw_rows)
    if dropped != EXPECTED_OPENTITAN_DROPPED or len(ordered) != EXPECTED_OPEN_SOURCE_TOTAL:
        raise RuntimeError(
            f"unexpected split counts: kept={len(ordered)} (expected {EXPECTED_OPEN_SOURCE_TOTAL}), "
            f"dropped={dropped} (expected {EXPECTED_OPENTITAN_DROPPED})"
        )

    tasks: list[dict[str, Any]] = []
    by_repo: dict[str, int] = {}
    seen_ids: set[str] = set()
    for row in ordered:
        org = str(row["org"]).strip()
        repo = str(row["repo"]).strip()
        num = int(row["number"])
        repo_key = f"{org}/{repo}"
        instance_id = f"{repo_key}:pr-{num}"
        task_id = f"hwe-bench:{org}__{repo}-pr-{num}"
        if task_id in seen_ids:
            raise RuntimeError(f"duplicate task_id {task_id!r}")
        seen_ids.add(task_id)

        pin = digests.get(instance_id)
        if not pin or not pin.get("digest"):
            raise RuntimeError(f"missing pinned OCI image digest for {instance_id}")

        repo_home = REPO_HOME_OVERRIDE.get((org, repo), repo)
        ps = str(row.get("problem_statement") or "").rstrip()
        fix_patch = str(row.get("fix_patch") or "")
        tb_script = str(row.get("tb_script") or "")
        if not ps or not fix_patch.strip() or not tb_script.strip():
            raise RuntimeError(f"{instance_id}: missing problem_statement, fix_patch, or tb_script")

        f2p = sorted((row.get("f2p_tests") or {}).keys()) if isinstance(row.get("f2p_tests"), dict) else list(row.get("f2p_tests") or [])
        p2p = sorted((row.get("p2p_tests") or {}).keys()) if isinstance(row.get("p2p_tests"), dict) else list(row.get("p2p_tests") or [])
        fixed = sorted((row.get("fixed_tests") or {}).keys()) if isinstance(row.get("fixed_tests"), dict) else list(row.get("fixed_tests") or [])
        if not f2p:
            raise RuntimeError(f"{instance_id}: empty f2p_tests")

        payload: dict[str, Any] = {
            "instance_id": instance_id,
            "org": org,
            "repo": repo,
            "pr_number": num,
            "simulation_cost": int(row.get("simulation_cost") or 0),
            "workdir": f"/home/{repo_home}",
            "image": pin["tag"],
            "image_digest": pin["digest"],
            "base_commit_files": [
                "/home/base_commit.txt",
                f"/home/{repo}_base_commit.txt",
                f"/home/{repo_home}_base_commit.txt",
            ],
            "diff_excludes": list(DIFF_EXCLUDES),
            "cpus": 4,
            "memory_mb": 16384,
            "problem_statement": f"{ps}\n\n{EVALUATION_CONSTRAINTS}",
        }
        if repo_key in REPO_ENV_SCRIPT:
            payload["env_script"] = REPO_ENV_SCRIPT[repo_key]

        by_repo[repo_key] = by_repo.get(repo_key, 0) + 1
        tasks.append({
            "task_id": task_id,
            "payload": payload,
            "reference": {
                "grader_mode": "hwe-bench",
                "instance_id": instance_id,
                "patch": fix_patch,
                "tb_script": tb_script,
                "f2p_tests": f2p,
                "p2p_tests": p2p,
                "fixed_tests": fixed,
                "timeout_sec": 4500 if instance_id in EXTENDED_TIMEOUT_INSTANCES else 1800,
            },
        })

    if by_repo != EXPECTED_COUNTS:
        raise RuntimeError(f"per-repo count mismatch: got {by_repo}, expected {EXPECTED_COUNTS}")
    if limit is not None:
        tasks = tasks[:limit]
    return tasks, by_repo, dropped


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "hwe-bench-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    jsonl_path = _ensure_jsonl(raw_dir, benchmark_id=benchmark_id, env=env, proxy=proxy)
    digests = _load_image_digests()
    tasks, by_repo, dropped = build_tasks_from_jsonl(jsonl_path, digests, limit=limit)

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "tasks.jsonl"
    fd, tmp_name = tempfile.mkstemp(prefix=".tasks.jsonl.", suffix=".tmp", dir=str(out_dir))
    tmp = Path(tmp_name)
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as fh:
            for t in tasks:
                line = (json.dumps(t, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                h.update(line)
                fh.write(line)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        "rows": len(tasks),
        "dropped_opentitan": dropped,
        "by_repo": by_repo,
        "tasks_path": str(target),
        "tasks_sha256": h.hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize hwe-bench-upstream (172 open-source RTL/Chisel hardware tasks)"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="hwe-bench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        env=env,
        proxy=proxy,
        limit=args.limit,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
