"""On-demand upstream fetcher for browsecomp-upstream (OpenAI BrowseComp, MIT).

Invoked by ``dynbench data pull --select browsecomp-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/browsecomp-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id browsecomp-upstream [--limit N]

Downloads the pinned XOR-encrypted ``browse_comp_test_set.csv`` (1,266 hard open-web browsing
tasks) directly from OpenAI's official blob storage, verifies its SHA-256 digest, decrypts each
row strictly in memory to compute per-row question/answer SHA-256 pins, and materializes
pointer-only ``tasks.jsonl`` into ``data/benchmarks/browsecomp-upstream/tasks.jsonl``.

Anti-contamination guarantee:
- Zero decrypted plaintext is ever committed to git OR written to ``tasks.jsonl`` on disk.
- The CSV remains XOR-encrypted on disk (both in ``raw/`` and ``data/benchmarks/_assets/``).
- At evaluation time, ``composed`` resolves ``payload.row_index`` with ``xor_decrypt: "canary"``
  strictly in memory and checks every decrypted question and answer against its pinned SHA-256.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

CSV_URL = "https://openaipublic.blob.core.windows.net/simple-evals/browse_comp_test_set.csv"
CSV_FILE = "browse_comp_test_set.csv"
CSV_SHA256 = "7b24471cd5b3eb2a46830a14802b5c029ea62f488ff75a0f88af7923d1454abf"
SOURCE_REVISION = CSV_SHA256[:12]
EXPECTED_TOTAL_ROWS = 1266


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _xor_decrypt(ciphertext_b64: str, canary: str) -> str:
    """Decrypt OpenAI BrowseComp base64 XOR ciphertext with SHA-256(canary)."""
    key = hashlib.sha256(canary.encode("utf-8")).digest()
    raw = base64.b64decode(ciphertext_b64)
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(raw)).decode("utf-8")


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS -> HTTP downgrade redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_csv(raw_dir: Path, *, proxy: str | None = None) -> Path:
    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / CSV_FILE
    if target.is_file() and _sha256_file(target) == CSV_SHA256:
        return target

    handlers: list = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": "dynbench-browsecomp-fetch"}

    fd, tmp_name = tempfile.mkstemp(prefix=f".{CSV_FILE}.", suffix=".tmp", dir=str(raw_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        for attempt in range(4):
            try:
                digest = hashlib.sha256()
                req = urllib.request.Request(CSV_URL, headers=headers)
                with opener.open(req, timeout=180) as resp, tmp.open("wb") as out:
                    while chunk := resp.read(1 << 20):
                        digest.update(chunk)
                        out.write(chunk)
                got = digest.hexdigest()
                if got != CSV_SHA256:
                    raise RuntimeError(
                        f"{CSV_FILE} sha256 mismatch (expected {CSV_SHA256}, got {got})"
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


def build_rows(csv_path: Path, *, benchmark_id: str = "browsecomp-upstream",
               limit: int | None = None) -> list[dict]:
    """Convert pinned XOR-encrypted ``browse_comp_test_set.csv`` into pointer-only DynBench task rows."""
    csv.field_size_limit(min(sys.maxsize, 64 * 1024 * 1024))
    raw_rows = list(csv.DictReader(io.StringIO(csv_path.read_text(encoding="utf-8"))))
    if len(raw_rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_TOTAL_ROWS} upstream BrowseComp rows, got {len(raw_rows)}"
        )

    decrypted: list[tuple[int, str, str, str]] = []
    by_topic: dict[str, list[int]] = {}
    for idx, item in enumerate(raw_rows):
        canary = item.get("canary") or ""
        problem_b64 = item.get("problem") or ""
        answer_b64 = item.get("answer") or ""
        topic = (item.get("problem_topic") or "").strip()
        if not canary or not problem_b64 or not answer_b64:
            raise RuntimeError(f"incomplete upstream BrowseComp row at index {idx}")

        # Decrypt strictly in memory to validate non-empty UTF-8 and pin SHA-256 digests.
        question = _xor_decrypt(problem_b64, canary)
        answer = _xor_decrypt(answer_b64, canary)
        if not question.strip() or not answer.strip():
            raise RuntimeError(f"empty decrypted question/answer at BrowseComp row {idx}")

        decrypted.append((idx, topic, question, answer))
        by_topic.setdefault(topic, []).append(idx)

    def _pick_distractor(idx: int, topic: str, question: str, answer: str) -> int:
        ans_l = answer.strip().lower()
        q_l = question.lower()
        pool = by_topic.get(topic) or []
        pos = pool.index(idx) if idx in pool else 0
        ordered = pool[pos + 1:] + pool[:pos]
        for cand_idx in ordered:
            cand_ans = decrypted[cand_idx][3].strip()
            cand_l = cand_ans.lower()
            if cand_l == ans_l or cand_l in ans_l or ans_l in cand_l:
                continue
            if len(cand_l) >= 4 and cand_l in q_l:
                continue
            return cand_idx
        for cand_idx in range(len(decrypted)):
            if cand_idx == idx:
                continue
            cand_l = decrypted[cand_idx][3].strip().lower()
            if cand_l != ans_l and cand_l not in ans_l and ans_l not in cand_l:
                return cand_idx
        raise RuntimeError(f"no distinct distractor answer found for BrowseComp row {idx}")

    rows: list[dict] = []
    for idx, topic, question, answer in decrypted:
        distractor_idx = _pick_distractor(idx, topic, question, answer)
        distractor_answer = decrypted[distractor_idx][3]
        rows.append(
            {
                "task_id": f"browsecomp:{idx:04d}",
                "benchmark_id": benchmark_id,
                "source_revision": SOURCE_REVISION,
                "payload": {
                    "row_index": idx,
                    "problem_topic": topic,
                },
                "reference": {
                    "answer": {
                        "from": {
                            "asset": "dataset",
                            "row": "payload.row_index",
                            "column": "answer",
                            "xor_decrypt": "canary",
                            "sha256": "reference.sha256.answer",
                        }
                    },
                    "wrong_answer": {
                        "from": {
                            "asset": "dataset",
                            "row": distractor_idx,
                            "column": "answer",
                            "xor_decrypt": "canary",
                            "sha256": "reference.sha256.wrong_answer",
                        }
                    },
                    "sha256": {
                        "question": _sha256_bytes(question.encode("utf-8")),
                        "answer": _sha256_bytes(answer.encode("utf-8")),
                        "wrong_answer": _sha256_bytes(distractor_answer.encode("utf-8")),
                    },
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            break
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


def materialize(csv_path: Path, out_dir: Path, *, benchmark_id: str = "browsecomp-upstream",
                limit: int | None = None) -> dict:
    rows = build_rows(csv_path, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream BrowseComp rows materialized from {csv_path}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize pointer-only browsecomp-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="browsecomp-upstream")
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
    csv_path = _download_csv(args.raw_dir, proxy=proxy)
    summary = materialize(csv_path, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
