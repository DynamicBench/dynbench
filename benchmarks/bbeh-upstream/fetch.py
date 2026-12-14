"""On-demand upstream fetcher for bbeh-upstream (BIG-Bench Extra Hard — official BBEH-mini, Apache-2.0 / CC-BY-4.0).

Invoked by ``dynbench data pull --select bbeh-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/bbeh-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id bbeh-upstream [--limit N]

Reads the official ``bbeh/mini/data.json`` split (460 examples: 20 per task across all 23 BBEH task
families, excluding the top-level ``canary`` sentinel) from ``google-deepmind/bbeh`` at pinned commit
``80d12ca916b7158f22293fcf3144f4d3d854d4be``, resolves each example's canonical upstream
``<task_name>-<index:04d>`` ID against ``bbeh/benchmark_tasks/*/task.json``, and writes ``tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

REPO = "https://github.com/google-deepmind/bbeh.git"
COMMIT = "80d12ca916b7158f22293fcf3144f4d3d854d4be"
MINI_RELPATH = Path("bbeh") / "mini" / "data.json"
MINI_SHA256 = "14e77b3d6be68faa008d268abf53b1f8d2420ffdd762504a304dafc3f8d43026"
EXPECTED_MINI_ROWS = 460


def _checkout_repo(repo_dir: Path, env: dict[str, str]) -> None:
    if (repo_dir / ".git").is_dir():
        head = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            env=env,
        )
        if head.returncode == 0 and head.stdout.strip() == COMMIT:
            status = subprocess.run(
                ["git", "-C", str(repo_dir), "status", "--porcelain"],
                capture_output=True,
                text=True,
                env=env,
            )
            if status.returncode == 0 and not status.stdout.strip():
                return
            subprocess.run(["git", "-C", str(repo_dir), "checkout", "-q", "--force", COMMIT], check=True, env=env)
            return
    repo_dir.mkdir(parents=True, exist_ok=True)
    if not (repo_dir / ".git").is_dir():
        subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "fetch", "-q", "--depth", "1", REPO, COMMIT], check=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "checkout", "-q", "--force", "FETCH_HEAD"], check=True, env=env)


def _index_full_tasks(repo_dir: Path) -> dict[tuple[str, str], list[str]]:
    """Map ``(input, target)`` pairs to canonical ``<task_name>-<idx:04d>`` IDs."""
    index: dict[tuple[str, str], list[str]] = {}
    for task_file in sorted((repo_dir / "bbeh" / "benchmark_tasks").glob("*/task.json")):
        task_name = task_file.parent.name
        data = json.loads(task_file.read_text(encoding="utf-8"))
        for idx, example in enumerate(data.get("examples") or []):
            key = (example["input"], example["target"])
            index.setdefault(key, []).append(f"{task_name}-{idx:04d}")
    return index


def build_rows(repo_dir: Path, *, benchmark_id: str = "bbeh-upstream", limit: int | None = None) -> list[dict]:
    """Convert official upstream ``bbeh/mini/data.json`` (460 examples) into DynBench task rows.

    Falls back to ``bbeh/benchmark_tasks/*/task.json`` only for minimal offline unit-test fixtures
    that omit ``bbeh/mini/data.json``.
    """
    mini_file = repo_dir / MINI_RELPATH
    if mini_file.is_file():
        data = json.loads(mini_file.read_text(encoding="utf-8"))
        examples = data.get("examples") or []
        full_index = _index_full_tasks(repo_dir)
        used_ids: set[str] = set()
        rows: list[dict] = []
        for idx, example in enumerate(examples):
            key = (example["input"], example["target"])
            hits = full_index.get(key) or []
            task_id = next((h for h in hits if h not in used_ids), None) or f"bbeh_mini-{idx:04d}"
            used_ids.add(task_id)
            rows.append(
                {
                    "task_id": task_id,
                    "benchmark_id": benchmark_id,
                    "source_revision": COMMIT,
                    "payload": {"input": example["input"]},
                    "reference": {"answer": example["target"]},
                }
            )
            if limit is not None and limit > 0 and len(rows) >= limit:
                return rows
        return rows

    task_files = sorted((repo_dir / "bbeh" / "benchmark_tasks").glob("*/task.json"))
    rows = []
    for task_file in task_files:
        task_name = task_file.parent.name
        data = json.loads(task_file.read_text(encoding="utf-8"))
        for idx, example in enumerate(data.get("examples") or []):
            rows.append(
                {
                    "task_id": f"{task_name}-{idx:04d}",
                    "benchmark_id": benchmark_id,
                    "source_revision": COMMIT,
                    "payload": {"input": example["input"]},
                    "reference": {"answer": example["target"]},
                }
            )
            if limit is not None and limit > 0 and len(rows) >= limit:
                return rows
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def _write_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def materialize(repo_dir: Path, out_dir: Path, *, benchmark_id: str = "bbeh-upstream",
                limit: int | None = None) -> dict:
    rows = build_rows(repo_dir, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream BBEH tasks found under {repo_dir}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize bbeh-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="bbeh-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY")
    if proxy:
        env["HTTPS_PROXY"] = proxy
        env["HTTP_PROXY"] = proxy
        env["https_proxy"] = proxy
        env["http_proxy"] = proxy

    repo_dir = args.raw_dir / "bbeh"
    _checkout_repo(repo_dir, env)
    mini_file = repo_dir / MINI_RELPATH
    if not mini_file.is_file():
        raise RuntimeError(f"official BBEH-mini file missing at {mini_file}")
    actual_sha = hashlib.sha256(mini_file.read_bytes()).hexdigest()
    if actual_sha != MINI_SHA256:
        raise RuntimeError(
            f"BBEH-mini sha256 mismatch for {MINI_RELPATH}: expected {MINI_SHA256}, got {actual_sha}"
        )
    summary = materialize(repo_dir, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    if args.limit is None and summary["rows"] != EXPECTED_MINI_ROWS:
        raise RuntimeError(f"expected {EXPECTED_MINI_ROWS} BBEH-mini rows, got {summary['rows']}")
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
