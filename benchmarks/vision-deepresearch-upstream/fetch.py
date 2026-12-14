"""On-demand upstream fetcher for vision-deepresearch-upstream (VDR-Bench testmini, CC-BY-NC-SA-4.0 / MIT eval).

Invoked by ``dynbench data pull --select vision-deepresearch-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/vision-deepresearch-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id vision-deepresearch-upstream [--limit N]

Downloads the pinned ``vision-deepresearch_VDR-Bench-testmini.parquet`` (all 500 official multimodal visual
deep-research tasks across 3 difficulty tiers and 10 domains) directly from
``hf://datasets/Osilly/VDR-Bench-testmini`` at commit ``ffc9cede589a047297556e5b6d7c1a4d50e41db6``,
verifies its SHA-256 digest, and materializes pointer-only tasks into gitignored ``<out>/tasks.jsonl``.

Because ``Osilly/VDR-Bench-testmini`` is licensed under ``CC-BY-NC-SA-4.0`` (non-commercial), zero raw
question text, gold answers, or image bytes are written into git or ``tasks.jsonl``. Each task row stores
only its row index, metadata (``source_id``, ``tier``, ``domain``), and SHA-256 digests; ``composed``
hydrates ``question``, ``answer``, and ``image`` on demand directly from the pinned parquet asset with
per-row SHA-256 verification.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

HF_REPO = "Osilly/VDR-Bench-testmini"
HF_REVISION = "ffc9cede589a047297556e5b6d7c1a4d50e41db6"
ASSET_FILE = "vision-deepresearch_VDR-Bench-testmini.parquet"
PARQUET_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{ASSET_FILE}"
PARQUET_SHA256 = "ceb4f465d12e5287e40f61a310aefc7e586dfe3e492db715ef5c10964fe3130f"
UPSTREAM_CODE_REPO = "https://github.com/Osilly/Vision-DeepResearch"
UPSTREAM_CODE_COMMIT = "1f13ea7261de0ec8e9961d3ef2c9c33fcd6d27b1"
EXPECTED_TOTAL_ROWS = 500


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _find_cached_parquet(raw_dir: Path) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / ASSET_FILE,
        repo_root / "data" / "benchmarks" / "_assets" / PARQUET_SHA256,
        repo_root / "data" / "benchmarks" / "vision-deepresearch-upstream" / "raw" / ASSET_FILE,
    ]
    data_dir_env = os.environ.get("DYNBENCH_DATA_DIR")
    if data_dir_env:
        candidates.append(Path(data_dir_env).expanduser() / "_assets" / PARQUET_SHA256)
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == PARQUET_SHA256:
            return cand
    return None


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
        return next_req


def _download_parquet(raw_dir: Path, *, proxy: str | None = None) -> Path:
    cached = _find_cached_parquet(raw_dir)
    if cached is not None:
        return cached

    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)

    headers = {"User-Agent": "DynBench/1.0"}
    hf_token = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_HUB_TOKEN") or "").strip()
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / ASSET_FILE
    fd, tmp_name = tempfile.mkstemp(prefix=".vdr-bench-testmini.", suffix=".tmp", dir=str(raw_dir))
    tmp = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        req = urllib.request.Request(PARQUET_URL, headers=headers)
        with opener.open(req, timeout=600) as resp, os.fdopen(fd, "wb") as handle:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                handle.write(chunk)
        actual = digest.hexdigest()
        if actual != PARQUET_SHA256:
            raise RuntimeError(
                f"upstream {ASSET_FILE} sha256 mismatch: expected {PARQUET_SHA256}, got {actual}"
            )
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return target


def _parse_id_meta(source_id: str) -> tuple[str, str]:
    parts = source_id.split("_")
    tier = parts[0] if parts else "unknown"
    domain = parts[1] if len(parts) >= 2 else "unknown"
    return tier, domain


def build_rows(
    parquet_path: Path,
    *,
    benchmark_id: str = "vision-deepresearch-upstream",
    limit: int | None = None,
) -> list[dict]:
    """Read pinned VDR-Bench-testmini metadata columns (text only) and build all 500 pointer-only tasks."""
    import pyarrow.parquet as pq

    records = pq.read_table(parquet_path, columns=["id", "question", "answer"]).to_pylist()
    if len(records) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_TOTAL_ROWS} rows in upstream {ASSET_FILE}, got {len(records)}"
        )

    rows: list[dict] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(records):
        source_id = str(raw.get("id") or "").strip()
        raw_question = str(raw.get("question") or "")
        raw_answer = str(raw.get("answer") or "")
        if not source_id or not raw_question.strip() or not raw_answer.strip():
            raise RuntimeError(f"incomplete upstream VDR-Bench row {idx} (id={source_id!r})")
        task_id = f"vdr-bench:{source_id}"
        if task_id in seen_ids:
            raise RuntimeError(f"duplicate task_id {task_id!r} at row {idx}")
        seen_ids.add(task_id)

        tier, domain = _parse_id_meta(source_id)
        rows.append(
            {
                "task_id": task_id,
                "benchmark_id": benchmark_id,
                "source_revision": HF_REVISION,
                "payload": {
                    "row": idx,
                    "source_id": source_id,
                    "tier": tier,
                    "domain": domain,
                    "question_sha256": _sha256_text(raw_question),
                },
                "reference": {
                    "answer": {
                        "from": {
                            "asset": "dataset_meta",
                            "row": "payload.row",
                            "column": "answer",
                            "sha256": "reference.answer_sha256",
                        }
                    },
                    "answer_sha256": _sha256_text(raw_answer),
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            return rows
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)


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
    benchmark_id: str = "vision-deepresearch-upstream",
    limit: int | None = None,
    proxy: str | None = None,
) -> dict:
    parquet_path = _download_parquet(raw_dir, proxy=proxy)
    rows = build_rows(parquet_path, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no upstream VDR-Bench tasks materialized")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize vision-deepresearch-upstream (VDR-Bench) tasks.jsonl"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="vision-deepresearch-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = (
        args.proxy
        or os.environ.get("DYNBENCH_DATA_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
    )
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        limit=args.limit,
        proxy=proxy,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
