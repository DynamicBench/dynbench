"""On-demand upstream fetcher for kernelbench-upstream (ScalingIntelligence/KernelBench, MIT).

Invoked by ``dynbench data pull --select kernelbench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/kernelbench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id kernelbench-upstream [--limit N]

Downloads the three pinned upstream Parquet files (Levels 1, 2, and 3: 100 + 100 + 50 = 250 tasks)
directly from ``hf://datasets/ScalingIntelligence/KernelBench`` at the pinned revision, verifies
every SHA-256 digest, and materializes ``data/benchmarks/kernelbench-upstream/tasks.jsonl`` with
zero raw dataset committed to git.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

HF_REPO = "ScalingIntelligence/KernelBench"
REVISION = "ca1464e5d4723fd14f87b8e68306aaa1fe66b81b"

LEVEL_FILES: tuple[tuple[int, str, str], ...] = (
    (1, "data/level_1-00000-of-00001.parquet", "6e41d7c9ea4035d5b2dcc482a3c557f1b9322075388d26f8cc30d6231f996639"),
    (2, "data/level_2-00000-of-00001.parquet", "9ffd15860b52730587bf19af01255c010973e64f55d46084e92ce5fab4167325"),
    (3, "data/level_3-00000-of-00001.parquet", "49ffb983399d31c22423b5e20a9014caffaaf2ab934dee407cfc19296dc25c38"),
)

WRONG_OUTPUT_CODE = (
    "import torch\n"
    "import torch.nn as nn\n\n"
    "class ModelNew(nn.Module):\n"
    "    def __init__(self, *args, **kwargs):\n"
    "        super().__init__()\n\n"
    "    def forward(self, *args, **kwargs):\n"
    "        return torch.full((1,), 999999.0)\n"
)

MISSING_CLASS_CODE = (
    "def not_a_model(*args, **kwargs):\n"
    "    return None\n"
)

SYNTAX_ERROR_CODE = (
    "class ModelNew(:\n"
    "    pass\n"
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization on cross-host redirects and forbid HTTPS -> HTTP downgrades."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
        return next_req


def _download_parquet(raw_dir: Path, rel_path: str, expected_sha: str, *, proxy: str | None = None) -> Path:
    raw_dir.mkdir(parents=True, exist_ok=True)
    filename = Path(rel_path).name
    target = raw_dir / filename
    if target.is_file() and _sha256_file(target) == expected_sha:
        return target

    url = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{REVISION}/{rel_path}"
    handlers: list = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)

    headers = {"User-Agent": "dynbench-kernelbench-fetch"}
    hf_token = (os.environ.get("HF_TOKEN") or "").strip()
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        for attempt in range(4):
            try:
                digest = hashlib.sha256()
                req = urllib.request.Request(url, headers=headers)
                with opener.open(req, timeout=300) as resp, tmp.open("wb") as out:
                    while chunk := resp.read(1 << 20):
                        digest.update(chunk)
                        out.write(chunk)
                got = digest.hexdigest()
                if got != expected_sha:
                    raise RuntimeError(
                        f"{rel_path} sha256 mismatch (expected {expected_sha}, got {got})"
                    )
                os.replace(tmp, target)
                return target
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return target


def _rename_model_to_model_new(code: str) -> str:
    """Create a numerically identical positive-control ModelNew from the reference Model."""
    out = re.sub(r"\bclass\s+Model\b", "class ModelNew", code, count=1)
    out = re.sub(r"\bsuper\(\s*Model\b", "super(ModelNew", out)
    return out


def _read_parquet_rows(path: Path) -> list[dict]:
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError(
            "pyarrow is required to read KernelBench Parquet files (install with `pip install 'dynbench[data]'`)"
        ) from exc
    return pq.read_table(path).to_pylist()


def build_rows(parquet_paths: list[tuple[int, Path]], *, benchmark_id: str = "kernelbench-upstream",
               limit: int | None = None) -> list[dict]:
    """Convert pinned upstream Level 1-3 Parquet files into canonical DynBench task records."""
    rows: list[dict] = []
    seen_ids: set[str] = set()
    for expected_level, path in parquet_paths:
        raw_rows = _read_parquet_rows(path)
        raw_rows.sort(key=lambda r: (int(r["level"]), int(r["problem_id"]), str(r["name"])))
        for item in raw_rows:
            level = int(item["level"])
            if level != expected_level:
                raise RuntimeError(f"unexpected level {level} in {path.name} (expected {expected_level})")
            problem_id = int(item["problem_id"])
            name = str(item["name"])
            code = str(item["code"])
            task_id = f"kernelbench:L{level}_{name}"
            if task_id in seen_ids:
                raise RuntimeError(f"duplicate task_id {task_id!r}")
            seen_ids.add(task_id)
            code_sha = hashlib.sha256(code.encode("utf-8")).hexdigest()
            positive_code = _rename_model_to_model_new(code)
            rows.append(
                {
                    "task_id": task_id,
                    "benchmark_id": benchmark_id,
                    "source_revision": REVISION,
                    "payload": {
                        "op_name": name,
                        "level": level,
                        "problem_id": problem_id,
                        "reference_code": code,
                        "question_sha256": code_sha,
                    },
                    "reference": {
                        "reference_code": code,
                        "controls": [
                            {
                                "name": "reference_model_new",
                                "answer": positive_code,
                                "expected": True,
                            },
                            {
                                "name": "wrong_output_model_new",
                                "answer": WRONG_OUTPUT_CODE,
                                "expected": False,
                            },
                            {
                                "name": "missing_model_new_class",
                                "answer": MISSING_CLASS_CODE,
                                "expected": False,
                            },
                            {
                                "name": "syntax_error",
                                "answer": SYNTAX_ERROR_CODE,
                                "expected": False,
                            },
                        ],
                    },
                }
            )
            if limit is not None and limit > 0 and len(rows) >= limit:
                return rows
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=True, separators=(",", ":")) + "\n" for r in rows)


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


def materialize(parquet_paths: list[tuple[int, Path]], out_dir: Path, *,
                benchmark_id: str = "kernelbench-upstream", limit: int | None = None) -> dict:
    rows = build_rows(parquet_paths, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no upstream KernelBench rows found")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize kernelbench-upstream tasks.jsonl (Levels 1-3)")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="kernelbench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = args.proxy or os.environ.get("DYNBENCH_DATA_PROXY")
    parquet_paths = [
        (level, _download_parquet(args.raw_dir, rel_path, expected_sha, proxy=proxy))
        for level, rel_path, expected_sha in LEVEL_FILES
    ]
    summary = materialize(parquet_paths, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
