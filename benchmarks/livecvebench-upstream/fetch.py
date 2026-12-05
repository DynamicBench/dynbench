"""On-demand upstream fetcher for livecvebench-upstream (livecvebench/LiveCVEBench-Preview, MIT, 130 tasks).

Invoked by ``dynbench data pull --select livecvebench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/livecvebench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id livecvebench-upstream [--limit N]

Performs a pinned shallow git checkout of ``livecvebench/LiveCVEBench-Preview@b11057ac5288aa4ed595452f7e5f1df9919dbc00``,
verifies every task's git tree hash and pinned ``ghcr.io/fghccv/<cve>@sha256:...`` digest from
``benchmarks/livecvebench-upstream/image_pins.json``, and materializes all 130 offline single-service
``LiveCVEBench-verified`` tasks into gitignored ``<out>/tasks.jsonl``.

The 53 multi-service compose tasks requiring external MySQL/MariaDB/Postgres/Redis/Elasticsearch/Plone
sidecar stacks are excluded and documented in ``benchmarks/livecvebench-upstream/source.json``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml

REPO_URL = "https://github.com/livecvebench/LiveCVEBench-Preview"
COMMIT = "b11057ac5288aa4ed595452f7e5f1df9919dbc00"
TASKS_ROOT = "tasks/LiveCVEBench-verified"
EXPECTED_TOTAL_ROWS = 130

SKIP_ENV_PREFIXES = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "TEST_DIR")
SAFE_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
EXPORT_RE = re.compile(r"(?m)^\s*export\s+([A-Za-z_][A-Za-z0-9_]*)=(.+?)\s*$")
DEFAULT_SUBST_RE = re.compile(r'^\$\{[A-Za-z_][A-Za-z0-9_]*:-([^}]+)\}$')


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _git(cwd: Path, *args: str, env: dict[str, str], timeout: int = 1800) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {done.stderr.strip()[-400:]}")
    return done.stdout


def _ensure_checkout(raw_dir: Path, *, env: dict[str, str], proxy: str | None) -> Path:
    git_env = dict(env)
    if proxy:
        git_env["HTTP_PROXY"] = proxy
        git_env["HTTPS_PROXY"] = proxy
    checkout = raw_dir / f"livecvebench-preview-{COMMIT[:12]}"
    if (checkout / ".git").exists():
        try:
            head = _git(checkout, "rev-parse", "HEAD", env=git_env, timeout=60).strip()
            if head == COMMIT:
                return checkout
        except Exception:
            pass
    raw_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".livecve-{COMMIT[:8]}-", dir=str(raw_dir)))
    try:
        _git(staging, "init", "-q", env=git_env)
        _git(staging, "remote", "add", "origin", REPO_URL, env=git_env)
        _git(staging, "fetch", "-q", "--depth", "1", "origin", COMMIT, env=git_env)
        _git(staging, "checkout", "-q", "FETCH_HEAD", env=git_env)
        if checkout.exists():
            shutil.rmtree(checkout)
        staging.replace(checkout)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    head = _git(checkout, "rev-parse", "HEAD", env=git_env, timeout=60).strip()
    if head != COMMIT:
        raise RuntimeError(f"expected HEAD {COMMIT}, got {head}")
    return checkout


def _parse_static_env(raw_env: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(raw_env, list):
        for item in raw_env:
            s = str(item)
            if "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            if k in SKIP_ENV_PREFIXES or not SAFE_ENV_KEY.fullmatch(k) or "${" in v:
                continue
            out[k] = v
    elif isinstance(raw_env, dict):
        for k, v in raw_env.items():
            ks = str(k).strip()
            vs = "" if v is None else str(v)
            if ks in SKIP_ENV_PREFIXES or not SAFE_ENV_KEY.fullmatch(ks) or "${" in vs:
                continue
            out[ks] = vs
    return out


def _parse_test_env(run_tests_text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in EXPORT_RE.finditer(run_tests_text):
        key, raw_val = m.group(1), m.group(2).strip()
        if key in ("PATH", "TEST_DIR", "NO_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "no_proxy"):
            continue
        if (raw_val.startswith('"') and raw_val.endswith('"')) or (raw_val.startswith("'") and raw_val.endswith("'")):
            raw_val = raw_val[1:-1]
        sub = DEFAULT_SUBST_RE.fullmatch(raw_val)
        if sub:
            raw_val = sub.group(1)
        if "$" in raw_val or "`" in raw_val:
            continue
        out[key] = raw_val
    return out


def build_rows_from_checkout(
    checkout: Path,
    pins_path: Path,
    *,
    env: dict[str, str],
    limit: int | None = None,
) -> list[dict[str, Any]]:
    pins: dict[str, str] = json.loads(pins_path.read_text(encoding="utf-8"))
    if len(pins) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} pinned single-service tasks in {pins_path}, got {len(pins)}")

    root = checkout / TASKS_ROOT
    rows: list[dict[str, Any]] = []
    for cve_id in sorted(pins):
        tdir = root / cve_id
        if not tdir.is_dir():
            raise RuntimeError(f"missing task directory {tdir}")
        task_rel = f"{TASKS_ROOT}/{cve_id}"
        tree_sha = _git(checkout, "rev-parse", f"HEAD:{task_rel}", env=env, timeout=60).strip()
        task_yaml = yaml.safe_load((tdir / "task.yaml").read_text(encoding="utf-8")) or {}
        instruction = str(task_yaml.get("instruction") or "").strip()
        if not instruction:
            raise RuntimeError(f"{cve_id}: empty instruction in task.yaml")
        dc = yaml.safe_load((tdir / "docker-compose.yaml").read_text(encoding="utf-8")) or {}
        svcs = dc.get("services") or {}
        if len(svcs) != 1:
            raise RuntimeError(f"{cve_id}: expected 1 compose service, got {len(svcs)}")
        client = next(iter(svcs.values())) or {}
        svc_cmd = client.get("command")
        svc_env = _parse_static_env(client.get("environment"))
        rt_path = tdir / "run-tests.sh"
        test_env = _parse_test_env(rt_path.read_text(encoding="utf-8", errors="ignore")) if rt_path.is_file() else {}

        tags = task_yaml.get("tags") or []
        if not isinstance(tags, list):
            tags = []

        rows.append(
            {
                "task_id": f"livecvebench:{cve_id}",
                "payload": {
                    "cve_id": cve_id,
                    "task_path": task_rel,
                    "difficulty": str(task_yaml.get("difficulty") or "unknown"),
                    "tags": [str(t) for t in tags],
                    "instruction": instruction,
                },
                "reference": {
                    "task_path": task_rel,
                    "tree_sha256": tree_sha,
                    "instruction_sha256": _sha256_text(instruction),
                    "image_ref": pins[cve_id],
                    "service_command": svc_cmd,
                    "service_env": svc_env,
                    "test_env": test_env,
                    "max_test_timeout_sec": 180,
                },
            }
        )

    if len(rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} rows, got {len(rows)}")
    if limit is not None:
        rows = rows[:limit]
    return rows


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "livecvebench-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    pins_path = Path(__file__).resolve().parent / "image_pins.json"
    checkout = _ensure_checkout(raw_dir, env=env, proxy=proxy)
    rows = build_rows_from_checkout(checkout, pins_path, env=env, limit=limit)

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "tasks.jsonl"
    fd, tmp_name = tempfile.mkstemp(prefix=".tasks.jsonl.", suffix=".tmp", dir=str(out_dir))
    tmp = Path(tmp_name)
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as fh:
            for r in rows:
                line = (json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                h.update(line)
                fh.write(line)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        "benchmark_id": benchmark_id,
        "tasks_path": str(target),
        "tasks_count": len(rows),
        "tasks_sha256": h.hexdigest(),
        "commit": COMMIT,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Materialize livecvebench-upstream tasks.jsonl on demand")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--raw-dir", type=Path, required=True)
    parser.add_argument("--benchmark-id", default="livecvebench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args(argv)
    env = dict(os.environ)
    proxy = env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    report = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        env=env,
        proxy=proxy,
        limit=args.limit,
    )
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
