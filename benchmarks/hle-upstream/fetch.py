"""On-demand upstream fetcher for hle-upstream (Humanity's Last Exam, MIT, 2,500 tasks).

Invoked by ``dynbench data pull --select hle-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/hle-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id hle-upstream [--limit N]

Downloads the pinned ``data/test-00000-of-00001.parquet`` directly from ``cais/hle`` at commit
``5a81a4c7271a2a2a312b9a690f0c2fde837e4c29`` (requires ``HF_TOKEN`` for gated=auto access on
Hugging Face), verifies its SHA-256 digest, extracts all 342 multimodal images into gitignored
``data/benchmarks/hle-upstream/images/``, and materializes all 2,500 tasks (1,909 exactMatch +
591 multipleChoice; 2,158 text-only + 342 multimodal image) into ``tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

DATASET_REPO = "cais/hle"
REVISION = "5a81a4c7271a2a2a312b9a690f0c2fde837e4c29"
PARQUET_REL = "data/test-00000-of-00001.parquet"
PARQUET_URL = f"https://huggingface.co/datasets/{DATASET_REPO}/resolve/{REVISION}/{PARQUET_REL}"
PARQUET_SHA256 = "6d0ee0602e8aea6b159509577e884f48ecac7b8e3f6822a35f51335a446c726a"
EXPECTED_TOTAL_ROWS = 2500
EXPECTED_IMAGE_ROWS = 342

_DATA_URI_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", re.S)
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_MIME_TO_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization on cross-host redirects and block HTTPS downgrades."""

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


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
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


def _find_cached_parquet(raw_dir: Path, benchmark_id: str) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / "test-00000-of-00001.parquet",
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / "test-00000-of-00001.parquet",
        repo_root / "data" / "benchmarks" / "_assets" / PARQUET_SHA256,
    ]
    data_override = os.environ.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([
            base / benchmark_id / "raw" / "test-00000-of-00001.parquet",
            base / "_assets" / PARQUET_SHA256,
        ])
    for cand in candidates:
        if cand.is_file() and _file_sha256(cand) == PARQUET_SHA256:
            return cand
    return None


def _ensure_parquet(raw_dir: Path, *, benchmark_id: str = "hle-upstream", proxy: str | None = None) -> Path:
    cached = _find_cached_parquet(raw_dir, benchmark_id)
    if cached is not None:
        return cached

    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / "test-00000-of-00001.parquet"
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or ""
    headers = {"User-Agent": "DynBench/1.0"}

    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(PARQUET_URL, headers=headers)
    if token.strip():
        req.add_unredirected_header("Authorization", f"Bearer {token.strip()}")

    fd, tmp_name = tempfile.mkstemp(prefix=".hle-parquet.", suffix=".tmp", dir=str(raw_dir))
    tmp = Path(tmp_name)
    digest = hashlib.sha256()
    try:
        with opener.open(req, timeout=300) as resp, os.fdopen(fd, "wb") as out:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        actual = digest.hexdigest()
        if actual != PARQUET_SHA256:
            raise RuntimeError(
                f"upstream {PARQUET_REL} sha256 mismatch: expected {PARQUET_SHA256}, got {actual}"
            )
        os.replace(tmp, target)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise RuntimeError(
                f"cais/hle is gated=auto on Hugging Face (HTTP {exc.code}): set HF_TOKEN after accepting "
                "dataset terms at https://huggingface.co/datasets/cais/hle"
            ) from None
        raise
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return target


def _decode_image_uri(uid: str, uri: str) -> tuple[str, bytes, str]:
    match = _DATA_URI_RE.match(uri.strip())
    if not match:
        raise ValueError(f"row {uid}: unsupported image data URI format")
    mime = match.group(1).lower()
    ext = _MIME_TO_EXT.get(mime)
    if not ext:
        raise ValueError(f"row {uid}: unsupported image MIME type {mime!r}")
    data = base64.b64decode(match.group(2))
    if not data:
        raise ValueError(f"row {uid}: empty decoded image bytes")
    return ext, data, hashlib.sha256(data).hexdigest()


def _build_controls(answer: str, answer_type: str) -> list[dict]:
    if answer_type == "multipleChoice":
        gold_letter = answer.strip().upper()
        wrong_letter = "A" if gold_letter != "A" else "B"
        return [
            {
                "name": "gold_answer",
                "answer": (
                    f"Explanation: Evaluating the choices carefully identifies option {gold_letter} as correct.\n"
                    f"Answer: {gold_letter}\n"
                    "Confidence: 95%"
                ),
                "expected": True,
            },
            {
                "name": "wrong_answer",
                "answer": (
                    f"Explanation: Selecting the alternative option {wrong_letter}.\n"
                    f"Answer: {wrong_letter}\n"
                    "Confidence: 90%"
                ),
                "expected": False,
            },
            {
                "name": "hedged_answer",
                "answer": (
                    "Explanation: It is ambiguous which option is right and I cannot decide between them.\n"
                    f"Answer: Either {gold_letter} or {wrong_letter}\n"
                    "Confidence: 50%"
                ),
                "expected": False,
            },
        ]
    wrong_val = "739182645" if "739182645" not in answer else "182736459"
    return [
        {
            "name": "gold_answer",
            "answer": (
                "Explanation: Applying the exact derivation yields the verified final answer.\n"
                f"Answer: {answer}\n"
                "Confidence: 95%"
            ),
            "expected": True,
        },
        {
            "name": "wrong_answer",
            "answer": (
                f"Explanation: An incorrect calculation gives {wrong_val}.\n"
                f"Answer: {wrong_val}\n"
                "Confidence: 90%"
            ),
            "expected": False,
        },
        {
            "name": "hedged_answer",
            "answer": (
                "Explanation: The problem is ambiguous between two incompatible results.\n"
                f"Answer: Either {answer} or {wrong_val}\n"
                "Confidence: 50%"
            ),
            "expected": False,
        },
    ]


def build_rows(
    parquet_path: Path,
    images_dir: Path,
    *,
    benchmark_id: str = "hle-upstream",
    limit: int | None = None,
) -> tuple[list[dict], int]:
    """Read pinned ``cais/hle`` parquet, extract images, and emit DynBench task rows."""
    import pyarrow.parquet as pq

    columns = [
        "id",
        "question",
        "image",
        "answer",
        "answer_type",
        "category",
        "raw_subject",
        "rationale",
    ]
    table = pq.read_table(parquet_path, columns=columns)
    raw_rows = table.to_pylist()
    if len(raw_rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_TOTAL_ROWS} rows in {PARQUET_REL}, got {len(raw_rows)}"
        )

    rows: list[dict] = []
    image_count = 0
    seen_ids: set[str] = set()
    for idx, raw in enumerate(raw_rows):
        uid = str(raw.get("id") or "").strip()
        if not uid or not _SAFE_ID_RE.fullmatch(uid):
            raise RuntimeError(f"row {idx}: invalid upstream id {uid!r}")
        if uid in seen_ids:
            raise RuntimeError(f"row {idx}: duplicate upstream id {uid!r}")
        seen_ids.add(uid)

        question = str(raw.get("question") or "")
        answer = str(raw.get("answer") or "").strip()
        answer_type = str(raw.get("answer_type") or "").strip()
        category = str(raw.get("category") or "").strip()
        raw_subject = str(raw.get("raw_subject") or "").strip()
        rationale = str(raw.get("rationale") or "").strip()
        image_uri = str(raw.get("image") or "").strip()

        if not question.strip() or not answer:
            raise RuntimeError(f"row {idx} ({uid}): missing question or answer")
        if answer_type not in ("exactMatch", "multipleChoice"):
            raise RuntimeError(f"row {idx} ({uid}): unexpected answer_type {answer_type!r}")

        payload: dict = {
            "id": uid,
            "question": question,
            "answer_type": answer_type,
            "category": category,
            "raw_subject": raw_subject,
            "has_image": bool(image_uri),
            "images": [],
        }
        if image_uri:
            ext, img_bytes, img_sha = _decode_image_uri(uid, image_uri)
            filename = f"{uid}.{ext}"
            img_path = images_dir / filename
            if not (img_path.is_file() and _file_sha256(img_path) == img_sha):
                _write_atomic_bytes(img_path, img_bytes)
            payload["images"] = ["image_0"]
            payload["_assets"] = {
                "image_0": {
                    "source": f"file:data/benchmarks/{benchmark_id}/images/{filename}",
                    "sha256": img_sha,
                }
            }
            image_count += 1

        reference: dict = {
            "correct_answer": answer,
            "answer_type": answer_type,
            "category": category,
            "raw_subject": raw_subject,
            "controls": _build_controls(answer, answer_type),
        }
        if rationale:
            reference["rationale"] = rationale

        rows.append(
            {
                "task_id": f"hle:{uid}",
                "benchmark_id": benchmark_id,
                "source_revision": REVISION,
                "payload": payload,
                "reference": reference,
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            break

    if limit is None and image_count != EXPECTED_IMAGE_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_IMAGE_ROWS} multimodal image rows, got {image_count}"
        )
    return rows, image_count


def render_jsonl(rows: list[dict]) -> str:
    # ensure_ascii=True escapes U+2028/U+2029 line separators so JSONL splitlines() stays exact.
    return "".join(json.dumps(r, ensure_ascii=True) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "hle-upstream",
    limit: int | None = None,
    proxy: str | None = None,
) -> dict:
    parquet_path = _ensure_parquet(raw_dir, benchmark_id=benchmark_id, proxy=proxy)
    # _run_fetch_script moves only tasks.jsonl out of its temporary --out staging dir and deletes --out;
    # images live alongside raw/ under the persistent benchmark data dir (data/benchmarks/<id>/images/).
    images_dir = raw_dir.parent / "images"
    rows, image_count = build_rows(parquet_path, images_dir, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no upstream HLE tasks materialized")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_bytes(target, text.encode("utf-8"))
    return {
        "rows": len(rows),
        "multimodal_rows": image_count,
        "text_only_rows": len(rows) - image_count,
        "images_dir": str(images_dir),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize hle-upstream tasks.jsonl and images")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="hle-upstream")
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
