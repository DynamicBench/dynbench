"""On-demand upstream fetcher for arc-agi-2-upstream (ARC-AGI-2 public evaluation set, Apache-2.0).

Invoked by ``dynbench data pull --select arc-agi-2-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/arc-agi-2-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id arc-agi-2-upstream [--limit N]

Each evaluation task's test inputs become separate DynBench tasks (``arc-agi-2:<stem>-<i>``): the prompt
shows the training pairs and one test input as JSON grids; the reference is that test output.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

REPO = "https://github.com/arcprize/ARC-AGI-2.git"
COMMIT = "f3283f727488ad98fe575ea6a5ac981e4a188e49"
PROMPT = (
    "Each example maps an input grid to an output grid by the same hidden rule (cells are colours 0-9).\n"
    "{examples}\nTest input:\n{test}\n\nWork out the rule and apply it to the test input. "
    'End your reply with a JSON object on its own line: {{"output": [[...], ...]}} (the output grid).'
)


def _grid(g) -> str:
    return json.dumps(g, separators=(",", ":"))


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


def build_rows(repo_dir: Path, *, limit: int | None = None) -> list[dict]:
    """Convert upstream ``data/evaluation/*.json`` files into DynBench task rows."""
    files = sorted((repo_dir / "data" / "evaluation").glob("*.json"))
    rows: list[dict] = []
    for path in files:
        task = json.loads(path.read_text(encoding="utf-8"))
        examples = "\n".join(
            f"Example {i + 1}\nInput:\n{_grid(p['input'])}\nOutput:\n{_grid(p['output'])}\n"
            for i, p in enumerate(task["train"])
        )
        for i, test in enumerate(task["test"]):
            rows.append(
                {
                    "task_id": f"arc-agi-2:{path.stem}-{i}",
                    "payload": {"question": PROMPT.format(examples=examples, test=_grid(test["input"]))},
                    "reference": {"answer": test["output"]},
                }
            )
            if limit is not None and limit > 0 and len(rows) >= limit:
                return rows
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)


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


def materialize(repo_dir: Path, out_dir: Path, *, limit: int | None = None) -> dict:
    rows = build_rows(repo_dir, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream ARC-AGI-2 tasks found under {repo_dir}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize arc-agi-2-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="arc-agi-2-upstream")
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

    repo_dir = args.raw_dir / "ARC-AGI-2"
    _checkout_repo(repo_dir, env)
    summary = materialize(repo_dir, args.out, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
