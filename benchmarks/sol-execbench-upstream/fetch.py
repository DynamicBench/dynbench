"""On-demand upstream fetcher for sol-execbench-upstream (nvidia/SOL-ExecBench).

Invoked by ``dynbench data pull --select sol-execbench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/sol-execbench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id sol-execbench-upstream [--limit N]

Downloads the 4 pinned upstream Parquet files (``FlashInfer-Bench``, ``L1``, ``L2``, ``Quant``)
from ``hf://datasets/nvidia/SOL-ExecBench@63699402f003496acc3af4eb534a5304a8ac1ea9``, verifies
every SHA-256 digest, filters out only the 9 ``FlashInfer-Bench`` rows requiring external
``flashinfer-trace`` ``.safetensors`` blobs not bundled in ``nvidia/SOL-ExecBench``, and
materializes all 226 self-contained tasks into gitignored
``data/benchmarks/sol-execbench-upstream/tasks.jsonl`` with ZERO raw dataset committed to git.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

HF_REPO = "nvidia/SOL-ExecBench"
REVISION = "63699402f003496acc3af4eb534a5304a8ac1ea9"

SPLIT_FILES: tuple[tuple[str, str, str], ...] = (
    ("FlashInfer-Bench", "data/FlashInfer-Bench.parquet", "89d1feacf02b6f8c07ec8d67a9dbb2c531652251095a7f762f2bc296f6a1fe74"),
    ("L1", "data/L1.parquet", "dbaf8476812194920e405118cc5f4abc65035b79a4307b5ee88fb07666ceed48"),
    ("L2", "data/L2.parquet", "4a55a4bfbe9a6f9b2ad4c5c5c680977e66926175643739530bf5a8ca3e87cd54"),
    ("Quant", "data/Quant.parquet", "aa30e9a66ac2292499eacb1cc73ad789ddc7c5f5808ddb10d9dc211e94560036"),
)

# Representative certify_tasks spanning all 4 splits (FlashInfer-Bench, L1, L2, Quant).
CERTIFY_ORDER: tuple[str, ...] = (
    "sol-execbench:FlashInfer-Bench/021_rmsnorm_h128",
    "sol-execbench:L1/011_rotary_position_embedding",
    "sol-execbench:L2/006_multimodal_rope_position_calculation",
    "sol-execbench:Quant/014_fp8_yarn_rope_embedding",
)

WRONG_OUTPUT_CODE = (
    "import torch\n\n"
    "def run(*args, **kwargs):\n"
    "    for a in args:\n"
    "        if isinstance(a, torch.Tensor):\n"
    "            return torch.full((1,), 999999.0, dtype=torch.float32, device=a.device)\n"
    "    return torch.full((1,), 999999.0, dtype=torch.float32)\n"
)

ALL_ZEROS_CODE = (
    "import torch\n\n"
    "def run(*args, **kwargs):\n"
    "    for a in args:\n"
    "        if isinstance(a, torch.Tensor):\n"
    "            return torch.zeros_like(a)\n"
    "    return torch.zeros((1,), dtype=torch.float32)\n"
)

MISSING_ENTRYPOINT_CODE = (
    "def broken_kernel(*args, **kwargs):\n"
    "    return None\n"
)

SYNTAX_ERROR_CODE = (
    "def run(:\n"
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

    headers = {"User-Agent": "dynbench-sol-execbench-fetch"}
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
                with opener.open(req, timeout=180) as resp, tmp.open("wb") as out:
                    while chunk := resp.read(1 << 20):
                        digest.update(chunk)
                        out.write(chunk)
                got = digest.hexdigest()
                if got != expected_sha:
                    raise RuntimeError(f"{rel_path} sha256 mismatch (expected {expected_sha}, got {got})")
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


def _read_parquet_rows(path: Path) -> list[dict]:
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError(
            "pyarrow is required to read SOL-ExecBench Parquet files (install with `pip install 'dynbench[data]'`)"
        ) from exc
    return pq.read_table(path).to_pylist()


def _extract_run_signature(reference_code: str, fallback_args: list[str]) -> str:
    try:
        tree = ast.parse(reference_code)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "run":
                params = [a.arg for a in node.args.args]
                return f"def run({', '.join(params)}):"
    except SyntaxError:
        pass
    return f"def run({', '.join(fallback_args)}):"


def _uses_external_safetensors(workloads: list[dict]) -> bool:
    for wl in workloads:
        for spec in (wl.get("inputs") or {}).values():
            if isinstance(spec, dict) and spec.get("type") == "safetensors":
                return True
    return False


def build_rows(
    parquet_paths: list[tuple[str, Path]],
    *,
    benchmark_id: str = "sol-execbench-upstream",
    limit: int | None = None,
) -> tuple[list[dict], dict]:
    """Convert pinned upstream SOL-ExecBench Parquets into canonical DynBench task rows."""
    rows: list[dict] = []
    seen_ids: set[str] = set()
    split_counts: dict[str, int] = {}
    dropped_safetensors: list[str] = []

    for split_name, path in parquet_paths:
        raw_rows = _read_parquet_rows(path)
        raw_rows.sort(key=lambda r: str(r["name"]))
        kept_in_split = 0
        for item in raw_rows:
            name = str(item["name"]).strip()
            workloads = json.loads(str(item["workloads"]))
            if _uses_external_safetensors(workloads):
                dropped_safetensors.append(f"{split_name}/{name}")
                continue

            task_id = f"sol-execbench:{split_name}/{name}"
            if task_id in seen_ids:
                raise RuntimeError(f"duplicate task_id {task_id!r}")
            seen_ids.add(task_id)

            description = str(item.get("description") or "").strip()
            axes_raw = str(item["axes"])
            inputs_raw = str(item["inputs"])
            outputs_raw = str(item["outputs"])
            ref_code = str(item["reference"])
            custom_in = item.get("custom_inputs_entrypoint")
            inputs_obj = json.loads(inputs_raw)
            outputs_obj = json.loads(outputs_raw)
            run_sig = _extract_run_signature(ref_code, list(inputs_obj.keys()))

            payload = {
                "split": split_name,
                "op_name": name,
                "hf_id": str(item.get("hf_id") or ""),
                "description": description,
                "axes_schema": axes_raw,
                "inputs_schema": inputs_raw,
                "outputs_schema": outputs_raw,
                "run_signature": run_sig,
                "reference_code": ref_code,
                "question_sha256": hashlib.sha256(
                    (description + "\n" + ref_code).encode("utf-8")
                ).hexdigest(),
            }
            reference = {
                "reference_code": ref_code,
                "definition": {
                    "name": name,
                    "split": split_name,
                    "axes": json.loads(axes_raw),
                    "inputs": inputs_obj,
                    "input_order": list(inputs_obj.keys()),
                    "outputs": outputs_obj,
                    "output_order": list(outputs_obj.keys()),
                    "custom_inputs_entrypoint": str(custom_in) if custom_in else None,
                },
                "workloads": workloads,
                "controls": [
                    {
                        "name": "reference_run",
                        "answer": ref_code,
                        "expected": True,
                    },
                    {
                        "name": "wrong_output",
                        "answer": WRONG_OUTPUT_CODE,
                        "expected": False,
                    },
                    {
                        "name": "missing_run_entrypoint",
                        "answer": MISSING_ENTRYPOINT_CODE,
                        "expected": False,
                    },
                    {
                        "name": "syntax_error",
                        "answer": SYNTAX_ERROR_CODE,
                        "expected": False,
                    },
                ],
            }
            rows.append(
                {
                    "task_id": task_id,
                    "benchmark_id": benchmark_id,
                    "source_revision": REVISION,
                    "payload": payload,
                    "reference": reference,
                }
            )
            kept_in_split += 1
        split_counts[split_name] = kept_in_split

    # Place certify_tasks first so default --limit / --controls-limit exercises all 4 splits.
    cert_rank = {tid: idx for idx, tid in enumerate(CERTIFY_ORDER)}
    split_rank = {name: idx for idx, (name, _, _) in enumerate(SPLIT_FILES)}
    rows.sort(
        key=lambda r: (
            0 if r["task_id"] in cert_rank else 1,
            cert_rank.get(r["task_id"], 999),
            split_rank.get(r["payload"]["split"], 99),
            r["payload"]["op_name"],
        )
    )
    if limit is not None and limit > 0:
        rows = rows[:limit]
    stats = {
        "rows": len(rows),
        "split_counts": split_counts,
        "dropped": len(dropped_safetensors),
        "dropped_safetensors": dropped_safetensors,
    }
    return rows, stats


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


def materialize(
    parquet_paths: list[tuple[str, Path]],
    out_dir: Path,
    *,
    benchmark_id: str = "sol-execbench-upstream",
    limit: int | None = None,
) -> dict:
    rows, stats = build_rows(parquet_paths, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no upstream SOL-ExecBench rows found")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        **stats,
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize sol-execbench-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="sol-execbench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = args.proxy or os.environ.get("DYNBENCH_DATA_PROXY")
    parquet_paths = [
        (split, _download_parquet(args.raw_dir, rel_path, expected_sha, proxy=proxy))
        for split, rel_path, expected_sha in SPLIT_FILES
    ]
    summary = materialize(parquet_paths, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
