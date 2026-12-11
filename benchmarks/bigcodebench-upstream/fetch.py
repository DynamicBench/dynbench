"""On-demand upstream fetcher for bigcodebench-upstream (BigCodeBench v0.1.4, Apache-2.0).

Invoked by ``dynbench data pull --select bigcodebench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/bigcodebench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id bigcodebench-upstream [--limit N]

Downloads ``data/v0.1.4-00000-of-00001.parquet`` from the pinned upstream
``hf://datasets/bigcode/bigcodebench`` commit, verifies its SHA-256 digest,
and materializes all 1,140 tasks into gitignored ``data/benchmarks/bigcodebench-upstream/tasks.jsonl``
with official ``BigCodeBench-Complete`` ``complete_prompt`` (full imports, signature,
and docstring including Requirements/Example; zero solution body), ``test``,
``canonical_solution``, and deterministic controls.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import ssl
import subprocess
import tempfile
import urllib.request
from pathlib import Path

REVISION = "b74c0d0bf70d2c0bc459be537895cca163007f1a"
ASSET_FILE = "data/v0.1.4-00000-of-00001.parquet"
UPSTREAM_URL = (
    f"https://huggingface.co/datasets/bigcode/bigcodebench/resolve/{REVISION}/{ASSET_FILE}"
)
UPSTREAM_SHA256 = "d9a4965821c9507ebdfb551c288656b2d5fe553234f5183044333ca8a4018267"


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


def _download_upstream(raw_dir: Path, proxy: str | None) -> Path:
    raw_dir.mkdir(parents=True, exist_ok=True)
    cached = raw_dir / "v0.1.4-00000-of-00001.parquet"
    if cached.is_file():
        if hashlib.sha256(cached.read_bytes()).hexdigest() == UPSTREAM_SHA256:
            return cached
        cached.unlink(missing_ok=True)

    handlers: list[urllib.request.BaseHandler] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    try:
        import certifi  # type: ignore[import-not-found]
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())))
    except Exception:
        pass
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(UPSTREAM_URL, headers={"User-Agent": "DynBench/1.0"})
    try:
        with opener.open(req, timeout=180) as resp:
            data = resp.read()
    except Exception:
        env = {**os.environ}
        if proxy:
            env["HTTPS_PROXY"] = proxy
            env["HTTP_PROXY"] = proxy
        done = subprocess.run(
            ["curl", "-fsSL", "--max-time", "180", UPSTREAM_URL],
            capture_output=True,
            env=env,
            check=True,
        )
        data = done.stdout

    actual = hashlib.sha256(data).hexdigest()
    if actual != UPSTREAM_SHA256:
        raise RuntimeError(
            f"BigCodeBench v0.1.4 parquet sha256 mismatch: expected {UPSTREAM_SHA256}, got {actual}"
        )
    _write_bytes_atomic(cached, data)
    return cached


def _parse_libs(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(x) for x in value]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            parsed = ast.literal_eval(text)
            if isinstance(parsed, (list, tuple)):
                return [str(x) for x in parsed]
        except Exception:
            pass
        return [text]
    return []


def _task_index(task_id: str) -> int:
    if "/" in task_id:
        try:
            return int(task_id.rsplit("/", 1)[-1])
        except ValueError:
            return 0
    return 0


def build_rows(raw_file: Path, *, benchmark_id: str = "bigcodebench-upstream",
               limit: int | None = None) -> list[dict]:
    """Convert upstream BigCodeBench v0.1.4 parquet into DynBench task rows."""
    try:
        import pyarrow.parquet as pq  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "pyarrow is required to materialize bigcodebench-upstream (install dynbench[data])"
        ) from exc

    raw_rows = pq.read_table(raw_file).to_pylist()
    raw_rows.sort(key=lambda r: _task_index(str(r["task_id"])))
    rows: list[dict] = []
    for idx, item in enumerate(raw_rows):
        upstream_id = str(item["task_id"])
        complete_prompt = str(item["complete_prompt"])
        code_prompt = str(item["code_prompt"])
        canonical_body = str(item["canonical_solution"])
        full_solution = code_prompt + canonical_body
        test_code = str(item["test"])
        entry_point = str(item.get("entry_point") or "task_func")
        libs = _parse_libs(item.get("libs"))
        broken_stub = f"def {entry_point}(*args, **kwargs):\n    raise RuntimeError('broken stub')\n"
        rows.append(
            {
                "task_id": f"bigcodebench:{upstream_id}",
                "benchmark_id": benchmark_id,
                "source_revision": REVISION,
                "payload": {
                    "row": idx,
                    "upstream_task_id": upstream_id,
                    "prompt_split": "complete",
                    "question": complete_prompt,
                    "entry_point": entry_point,
                    "libs": libs,
                },
                "reference": {
                    "answer": full_solution,
                    "test": test_code,
                    "entry_point": entry_point,
                    "controls": [
                        {
                            "name": "canonical_solution",
                            "answer": full_solution,
                            "expected": True,
                        },
                        {
                            "name": "broken_stub",
                            "answer": broken_stub,
                            "expected": False,
                        },
                    ],
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            break
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def materialize(raw_file: Path, out_dir: Path, *, benchmark_id: str = "bigcodebench-upstream",
                limit: int | None = None) -> dict:
    rows = build_rows(raw_file, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream BigCodeBench tasks found in {raw_file}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_bytes_atomic(target, text.encode("utf-8"))
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize bigcodebench-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="bigcodebench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = (
        args.proxy
        or os.environ.get("DYNBENCH_DATA_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
    )
    raw_file = _download_upstream(args.raw_dir, proxy)
    summary = materialize(raw_file, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
