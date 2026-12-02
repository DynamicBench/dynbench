"""On-demand upstream fetcher for bbeh-upstream (BIG-Bench Extra Hard, Apache-2.0 / CC-BY-4.0).

Invoked by ``dynbench data pull --select bbeh-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/bbeh-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id bbeh-upstream [--limit N]

Reads all 23 task directories under ``bbeh/benchmark_tasks/*/task.json``, emits the ``examples`` split
(excluding the top-level ``canary`` sentinel) in sorted directory order, and writes ``tasks.jsonl``.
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


def build_rows(repo_dir: Path, *, benchmark_id: str = "bbeh-upstream", limit: int | None = None) -> list[dict]:
    """Convert upstream ``bbeh/benchmark_tasks/*/task.json`` files into DynBench task rows."""
    task_files = sorted((repo_dir / "bbeh" / "benchmark_tasks").glob("*/task.json"))
    rows: list[dict] = []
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
    summary = materialize(repo_dir, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
