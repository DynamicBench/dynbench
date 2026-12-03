"""On-demand upstream fetcher for erqa-upstream (Google DeepMind ERQA, 400 embodied reasoning tasks).

Invoked by ``dynbench data pull --select erqa-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/erqa-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id erqa-upstream [--limit N]

Downloads the pinned parquet distribution ``hf://datasets/FlagEval/ERQA`` at commit
``6bf393250b0981c3f6dd77eb58b6d6879038633f`` (``data/test-00000-of-00001.parquet``, verified
400/400 byte-for-byte identical across questions, answers, question types, visual indices, and
encoded image bytes to official ``embodiedreasoning/ERQA@5bba488252c5b345a43335bfb9239b6bf12bd91c``
``data/erqa.tfrecord``, CC-BY-4.0), verifies its SHA-256 digest, and materializes all 400 tasks
into gitignored ``data/benchmarks/erqa-upstream/tasks.jsonl``.

Images (1–16 per task) are resolved lazily on demand from the pinned parquet asset by row index;
zero raw images or dataset payloads are committed to git. For the 30 multi-image tasks with
non-zero ``visual_indices``, inline ``[Image 1]..[Image N]`` markers are inserted at the exact
character offsets defined by Google DeepMind's official ``eval_harness.py``.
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

HF_REPO = "FlagEval/ERQA"
HF_REVISION = "6bf393250b0981c3f6dd77eb58b6d6879038633f"
ASSET_RELPATH = "data/test-00000-of-00001.parquet"
ASSET_FILENAME = "test-00000-of-00001.parquet"
PARQUET_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{ASSET_RELPATH}"
PARQUET_SHA256 = "bf322be4c62c4d1a7b01f89921407133d3392f3f087a87e3298739298261649d"

UPSTREAM_ORIGIN_REPO = "https://github.com/embodiedreasoning/ERQA"
UPSTREAM_ORIGIN_COMMIT = "5bba488252c5b345a43335bfb9239b6bf12bd91c"
UPSTREAM_TFRECORD_SHA256 = "1974f5e587eac144cc3ba325477477b8ad6a56c22ce4e419c34229520b4c93e2"
EXPECTED_TOTAL_ROWS = 400
VALID_ANSWERS = frozenset({"A", "B", "C", "D"})


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _write_atomic_bytes(target: Path, data: bytes) -> None:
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


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS -> non-HTTPS redirects and strip Authorization when crossing hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
        return next_req


def _find_cached_parquet(raw_dir: Path) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / ASSET_FILENAME,
        repo_root / "data" / "benchmarks" / "_assets" / PARQUET_SHA256,
        repo_root / "data" / "benchmarks" / "erqa-upstream" / "raw" / ASSET_FILENAME,
    ]
    data_dir_env = os.environ.get("DYNBENCH_DATA_DIR")
    if data_dir_env:
        candidates.append(Path(data_dir_env).expanduser() / "_assets" / PARQUET_SHA256)
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == PARQUET_SHA256:
            return cand
    return None


def _download_parquet(raw_dir: Path, *, proxy: str | None = None, hf_token: str | None = None) -> Path:
    cached = _find_cached_parquet(raw_dir)
    if cached is not None:
        return cached

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
        _NoDowngradeRedirect(),
    )
    headers = {"User-Agent": "DynBench/1.0"}
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / ASSET_FILENAME
    fd, tmp_name = tempfile.mkstemp(prefix=f".{ASSET_FILENAME}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        req = urllib.request.Request(PARQUET_URL, headers=headers)
        with opener.open(req, timeout=300) as resp, tmp.open("wb") as handle:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                handle.write(chunk)
        actual = digest.hexdigest()
        if actual != PARQUET_SHA256:
            raise RuntimeError(
                f"upstream {ASSET_FILENAME} sha256 mismatch: expected {PARQUET_SHA256}, got {actual}"
            )
        os.replace(tmp, target)
        return target
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def format_interleaved_question(question: str, visual_indices: list[int], num_images: int) -> str:
    """Insert ``[Image 1]..[Image N]`` markers when ``visual_indices`` interleaves images mid-question.

    Matches the character-offset splitting logic in Google DeepMind's official
    ``embodiedreasoning/ERQA/eval_harness.py``. Questions where all images precede the text
    (empty or all-zero ``visual_indices``) are kept 100% verbatim.
    """
    if not visual_indices or len(visual_indices) != num_images or not any(v > 0 for v in visual_indices):
        return question

    pairs = sorted(enumerate(visual_indices), key=lambda pair: (pair[1], pair[0]))
    parts: list[str] = []
    last_pos = 0
    for img_idx, pos in pairs:
        if 0 <= pos <= len(question):
            if pos > last_pos:
                parts.append(question[last_pos:pos])
            parts.append(f"[Image {img_idx + 1}]")
            last_pos = pos
        else:
            parts.append(f"[Image {img_idx + 1}]")
    if last_pos < len(question):
        parts.append(question[last_pos:])
    body = "".join(parts)
    return f"Images are attached in order as [Image 1]..[Image {num_images}], referenced inline below:\n{body}"


def build_rows(
    parquet_path: Path,
    *,
    benchmark_id: str = "erqa-upstream",
    limit: int | None = None,
) -> list[dict]:
    """Read pinned ERQA parquet and build all 400 DynBench composed multimodal MCQ tasks."""
    import pyarrow.parquet as pq

    table = pq.read_table(
        parquet_path,
        columns=["question_id", "question", "question_type", "answer", "visual_indices", "images"],
    )
    qids = table["question_id"].to_pylist()
    questions = table["question"].to_pylist()
    qtypes = table["question_type"].to_pylist()
    answers = table["answer"].to_pylist()
    vis_lists = table["visual_indices"].to_pylist()
    img_col = table["images"]

    total = len(qids)
    if limit is None and total != EXPECTED_TOTAL_ROWS:
        raise ValueError(f"expected {EXPECTED_TOTAL_ROWS} ERQA rows, got {total}")

    rows: list[dict] = []
    seen_ids: set[str] = set()
    for idx in range(total):
        qid = str(qids[idx]).strip()
        if not qid:
            raise ValueError(f"row {idx}: missing question_id")
        if qid in seen_ids:
            raise ValueError(f"row {idx}: duplicate question_id {qid!r}")
        seen_ids.add(qid)

        raw_question = str(questions[idx])
        if not raw_question.strip():
            raise ValueError(f"row {idx} ({qid}): empty question")

        answer = str(answers[idx]).strip().upper()
        if answer not in VALID_ANSWERS:
            raise ValueError(f"row {idx} ({qid}): unexpected answer {answer!r}; expected one of {sorted(VALID_ANSWERS)}")

        qtype = str(qtypes[idx] or "Unknown").strip()
        visual_indices = [int(v) for v in (vis_lists[idx] or [])]
        num_images = len(img_col[idx])
        if num_images < 1:
            raise ValueError(f"row {idx} ({qid}): expected at least 1 image")

        formatted_question = format_interleaved_question(raw_question, visual_indices, num_images)
        rows.append(
            {
                "task_id": f"erqa:{qid}",
                "benchmark_id": benchmark_id,
                "source_revision": HF_REVISION,
                "payload": {
                    "row": idx,
                    "question_id": qid,
                    "question_type": qtype,
                    "num_images": num_images,
                    "visual_indices": visual_indices,
                    "question": formatted_question,
                    "raw_question": raw_question,
                    "question_sha256": _sha256_text(raw_question),
                },
                "reference": {
                    "answer": answer,
                    "question_type": qtype,
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            break

    return rows


def render_jsonl(rows: list[dict]) -> str:
    # ensure_ascii=True escapes U+2028/U+2029 so str.splitlines() in JSONL loaders never splits a row.
    return "".join(json.dumps(r, ensure_ascii=True) + "\n" for r in rows)


def materialize(
    parquet_path: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "erqa-upstream",
    limit: int | None = None,
) -> dict:
    rows = build_rows(parquet_path, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream ERQA tasks found in {parquet_path}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_bytes(target, text.encode("utf-8"))
    return {
        "rows": len(rows),
        "single_image_rows": sum(1 for r in rows if r["payload"]["num_images"] == 1),
        "multi_image_rows": sum(1 for r in rows if r["payload"]["num_images"] > 1),
        "interleaved_rows": sum(1 for r in rows if any(v > 0 for v in r["payload"]["visual_indices"])),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize erqa-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="erqa-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    hf_token = (env.get("HF_TOKEN") or "").strip() or None

    parquet_path = _download_parquet(args.raw_dir, proxy=proxy, hf_token=hf_token)
    summary = materialize(parquet_path, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
