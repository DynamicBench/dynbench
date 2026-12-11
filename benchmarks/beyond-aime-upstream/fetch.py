"""On-demand upstream fetcher for beyond-aime-upstream (ByteDance-Seed/BeyondAIME, 100 tasks, CC0-1.0).

Invoked by ``dynbench data pull --select beyond-aime-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/beyond-aime-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id beyond-aime-upstream [--limit N]

Downloads the pinned official Hugging Face parquet file directly from upstream:

    ``ByteDance-Seed/BeyondAIME`` @ ``c705198ae1043810b1e1693bd879250b51a7a523`` (``data/test.parquet``, 100 tasks)

Verifies the exact SHA-256 digest of the upstream parquet file and materializes all 100
competition math problems into gitignored ``data/benchmarks/beyond-aime-upstream/tasks.jsonl``.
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


REPO = "ByteDance-Seed/BeyondAIME"
REVISION = "c705198ae1043810b1e1693bd879250b51a7a523"
SPLIT = "test"
ASSET_FILE = "data/test.parquet"
ASSET_CACHE_NAME = "beyond-aime__test.parquet"
ASSET_SHA256 = "969750458ae4796e783b6b5ae004cf48587f10683bd5b5ac00220c50561e1df6"
EXPECTED_ROWS = 100
UPSTREAM_URL = f"https://huggingface.co/datasets/{REPO}/resolve/{REVISION}/{ASSET_FILE}"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS downgrades and strip Authorization across cross-host redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(resolved)
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme: {new_p.scheme!r}")
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        next_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


def _download_parquet(raw_dir: Path, *, proxy: str | None = None) -> Path:
    raw_dir.mkdir(parents=True, exist_ok=True)
    cached = raw_dir / ASSET_CACHE_NAME
    if cached.is_file() and _sha256_file(cached) == ASSET_SHA256:
        return cached

    # Reuse DynBench's content-addressed asset cache if already downloaded.
    candidates = [raw_dir.parent.parent / "_assets" / ASSET_SHA256]
    data_env = os.environ.get("DYNBENCH_DATA_DIR")
    if data_env:
        candidates.append(Path(data_env) / "_assets" / ASSET_SHA256)
    for asset_path in candidates:
        if asset_path.is_file() and _sha256_file(asset_path) == ASSET_SHA256:
            return asset_path

    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    eff_proxy = (
        proxy
        or os.environ.get("DYNBENCH_DATA_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
    )
    if eff_proxy:
        handlers.append(urllib.request.ProxyHandler({"http": eff_proxy, "https": eff_proxy}))
    opener = urllib.request.build_opener(*handlers)

    headers = {"User-Agent": "dynbench-beyond-aime-fetch/1.0"}
    hf_token = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if hf_token and urllib.parse.urlparse(UPSTREAM_URL).netloc.lower() == "huggingface.co":
        headers["Authorization"] = f"Bearer {hf_token}"

    last_err: Exception | None = None
    for attempt in range(3):
        fd, tmp_name = tempfile.mkstemp(prefix=".beyond-aime-", suffix=".tmp", dir=str(raw_dir))
        tmp = Path(tmp_name)
        try:
            req = urllib.request.Request(UPSTREAM_URL, headers=headers)
            digest = hashlib.sha256()
            with opener.open(req, timeout=120) as resp, os.fdopen(fd, "wb") as out:
                while chunk := resp.read(1 << 20):
                    digest.update(chunk)
                    out.write(chunk)
            got = digest.hexdigest()
            if got != ASSET_SHA256:
                raise RuntimeError(
                    f"upstream {REPO}/{ASSET_FILE} sha256 mismatch: expected {ASSET_SHA256}, got {got}"
                )
            os.replace(tmp, cached)
            return cached
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    raise RuntimeError(f"failed to download {UPSTREAM_URL} after 3 attempts: {last_err}") from last_err


def _read_parquet_rows(path: Path) -> list[dict]:
    import pyarrow.parquet as pq

    return pq.read_table(path).to_pylist()


def build_rows(
    raw_rows: list[dict],
    *,
    benchmark_id: str = "beyond-aime-upstream",
    limit: int | None = None,
    strict_counts: bool = True,
) -> list[dict]:
    """Convert pinned BeyondAIME parquet rows into deterministic DynBench task rows."""
    if strict_counts and len(raw_rows) != EXPECTED_ROWS:
        raise RuntimeError(f"{REPO}: expected {EXPECTED_ROWS} rows, got {len(raw_rows)}")

    records: list[dict] = []
    seen_problems: set[str] = set()

    for idx, row in enumerate(raw_rows):
        problem = row.get("problem")
        answer = row.get("answer")
        if not isinstance(problem, str) or not problem.strip():
            raise RuntimeError(f"{REPO} row {idx}: empty or non-string problem")
        if isinstance(answer, bool) or not isinstance(answer, int) or answer <= 0:
            raise RuntimeError(f"{REPO} row {idx}: expected positive int answer, got {answer!r}")

        norm_problem = problem.strip()
        if norm_problem in seen_problems:
            raise RuntimeError(f"{REPO} row {idx}: duplicate problem statement")
        seen_problems.add(norm_problem)

        answer_str = str(answer)
        task_id = f"beyond-aime:test-{idx + 1:03d}"
        records.append(
            {
                "task_id": task_id,
                "benchmark_id": benchmark_id,
                "source_revision": REVISION,
                "payload": {
                    "row_index": idx,
                    "question": problem,
                    "question_sha256": _sha256_text(problem),
                },
                "reference": {
                    "answer": answer_str,
                    "answer_sha256": _sha256_text(answer_str),
                    "split": SPLIT,
                },
            }
        )
        if limit is not None and limit > 0 and len(records) >= limit:
            return records

    if strict_counts and limit is None and len(records) != EXPECTED_ROWS:
        raise RuntimeError(f"expected {EXPECTED_ROWS} BeyondAIME tasks, got {len(records)}")
    return records


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows)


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
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "beyond-aime-upstream",
    limit: int | None = None,
    proxy: str | None = None,
) -> dict:
    parquet_path = _download_parquet(raw_dir, proxy=proxy)
    raw_rows = _read_parquet_rows(parquet_path)
    rows = build_rows(raw_rows, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no upstream BeyondAIME tasks materialized")
    text = render_jsonl(rows)
    out_path = out_dir / "tasks.jsonl"
    _write_atomic(out_path, text)
    return {
        "benchmark_id": benchmark_id,
        "tasks": len(rows),
        "tasks_path": str(out_path),
        "tasks_sha256": _sha256_text(text),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="output directory for tasks.jsonl")
    parser.add_argument("--raw-dir", type=Path, required=True, help="cache directory for raw parquet asset")
    parser.add_argument("--benchmark-id", default="beyond-aime-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args(argv)
    result = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        limit=args.limit,
        proxy=args.proxy,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
