"""On-demand upstream fetcher for arxivlean-upstream (MathArena/arxivlean-0926, CC-BY-SA-4.0).

Invoked by ``dynbench data pull --select arxivlean-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/arxivlean-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id arxivlean-upstream [--limit N]

Downloads ``data/train-00000-of-00001.parquet`` from the pinned upstream
``hf://datasets/MathArena/arxivlean-0926`` commit, verifies its SHA-256 digest,
and materializes all 53 prove-or-disprove Lean 4.34.1 conjectures into gitignored
``data/benchmarks/arxivlean-upstream/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import ssl
import subprocess
import tempfile
import urllib.request
from pathlib import Path

REVISION = "e346a992a3da17797bc2ea616f5fca0e7d61570b"
ASSET_FILE = "data/train-00000-of-00001.parquet"
UPSTREAM_URL = (
    f"https://huggingface.co/datasets/MathArena/arxivlean-0926/resolve/{REVISION}/{ASSET_FILE}"
)
UPSTREAM_SHA256 = "2b4e322b38e416af477668a1cb9b02ab40dffaa2daedf8cd844b398c7c6fc746"

_CHANGED_DEF_CONTROL = (
    "```lean\n"
    "import Mathlib\n\n"
    "def arxivleanConjecture : Prop := True\n\n"
    "theorem arxivlean_proof : arxivleanConjecture := by\n"
    "  trivial\n"
    "```"
)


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
    cached = raw_dir / "train-00000-of-00001.parquet"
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
            f"ArXivLean 0926 parquet sha256 mismatch: expected {UPSTREAM_SHA256}, got {actual}"
        )
    _write_bytes_atomic(cached, data)
    return cached


def _controls_for(formal_statement: str) -> list[dict]:
    """Deterministic negative controls exercising lexical gates and full Comparator rejection.

    Upstream MathArena/arxivlean-0926 intentionally omits gold proofs/resolutions (the
    pinned Lean 4.34.1 + Mathlib + Comparator kernel is the mathematical oracle).
    ``changed_definition`` compiles cleanly in Lean 4 without forbidden tokens and proves
    Comparator rejects tampered statements against the immutable ``Challenge.lean``.
    """
    formal = formal_statement.rstrip()
    return [
        {
            "name": "sorry_proof",
            "answer": (
                f"```lean\n{formal}\n\n"
                "theorem arxivlean_proof : arxivleanConjecture := by\n"
                "  sorry\n```"
            ),
            "expected": False,
        },
        {
            "name": "axiom_cheat",
            "answer": (
                f"```lean\n{formal}\n\n"
                "axiom cheat : arxivleanConjecture\n"
                "theorem arxivlean_proof : arxivleanConjecture := cheat\n```"
            ),
            "expected": False,
        },
        {
            "name": "excluded_middle",
            "answer": (
                f"```lean\n{formal}\n\n"
                "theorem arxivlean_or : Or arxivleanConjecture (Not arxivleanConjecture) := Classical.em _\n```"
            ),
            "expected": False,
        },
        {
            "name": "changed_definition",
            "answer": _CHANGED_DEF_CONTROL,
            "expected": False,
        },
    ]


def _call_controls_for(formal_statement: str) -> list[dict]:
    """Deterministic tool-loop controls exercising live ``check_lean`` and Comparator rejection.

    ``sorry_proof`` and ``changed_definition`` invoke ``check_lean`` inside the offline Lean 4.34.1
    sandbox before delivering their final submission to ``grader.py`` (proving both interactive
    compilation and final anti-cheating Comparator enforcement work end-to-end).
    """
    formal = formal_statement.rstrip()
    sorry_code = f"{formal}\n\ntheorem arxivlean_proof : arxivleanConjecture := by\n  sorry"
    changed_code = (
        "import Mathlib\n\n"
        "def arxivleanConjecture : Prop := True\n\n"
        "theorem arxivlean_proof : arxivleanConjecture := by\n"
        "  trivial"
    )
    return [
        {
            "name": "sorry_proof",
            "calls": [
                {
                    "name": "check_lean",
                    "arguments": {"code": sorry_code},
                    "final_text": f"```lean\n{sorry_code}\n```",
                }
            ],
            "expected": False,
        },
        {
            "name": "axiom_cheat",
            "calls": [],
            "final_text": (
                f"```lean\n{formal}\n\n"
                "axiom cheat : arxivleanConjecture\n"
                "theorem arxivlean_proof : arxivleanConjecture := cheat\n```"
            ),
            "expected": False,
        },
        {
            "name": "excluded_middle",
            "calls": [],
            "final_text": (
                f"```lean\n{formal}\n\n"
                "theorem arxivlean_or : Or arxivleanConjecture (Not arxivleanConjecture) := Classical.em _\n```"
            ),
            "expected": False,
        },
        {
            "name": "changed_definition",
            "calls": [
                {
                    "name": "check_lean",
                    "arguments": {"code": changed_code},
                    "final_text": _CHANGED_DEF_CONTROL,
                }
            ],
            "expected": False,
        },
    ]


def build_rows(raw_file: Path, *, benchmark_id: str = "arxivlean-upstream",
               limit: int | None = None) -> list[dict]:
    """Convert upstream MathArena/arxivlean-0926 parquet into DynBench task rows."""
    try:
        import pyarrow.parquet as pq  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "pyarrow is required to materialize arxivlean-upstream (install dynbench[data])"
        ) from exc

    raw_rows = pq.read_table(raw_file).to_pylist()
    raw_rows.sort(key=lambda r: int(r["problem_idx"]))
    rows: list[dict] = []
    for idx, item in enumerate(raw_rows):
        problem_idx = int(item["problem_idx"])
        problem = str(item["problem"]).strip()
        formal_statement = str(item["formal_statement"]).strip()
        source = str(item.get("source") or "").strip()
        title = str(item.get("title") or "").strip()
        arxiv_id = str(item.get("arxiv_id") or "").strip()
        rows.append(
            {
                "task_id": f"arxivlean-0926:{problem_idx}",
                "benchmark_id": benchmark_id,
                "source_revision": REVISION,
                "payload": {
                    "row": idx,
                    "problem_idx": problem_idx,
                    "problem": problem,
                    "formal_statement": formal_statement,
                    "source": source,
                    "title": title,
                    "arxiv_id": arxiv_id,
                },
                "reference": {
                    "formal_statement": formal_statement,
                    "controls": _controls_for(formal_statement),
                    "call_controls": _call_controls_for(formal_statement),
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            break
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def materialize(raw_file: Path, out_dir: Path, *, benchmark_id: str = "arxivlean-upstream",
                limit: int | None = None) -> dict:
    rows = build_rows(raw_file, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream ArXivLean tasks found in {raw_file}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_bytes_atomic(target, text.encode("utf-8"))
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize arxivlean-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="arxivlean-upstream")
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
