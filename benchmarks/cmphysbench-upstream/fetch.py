"""On-demand upstream fetcher for cmphysbench-upstream (CMPhysBench, Apache-2.0).

Invoked by ``dynbench data pull --select cmphysbench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/cmphysbench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id cmphysbench-upstream [--limit N]

Downloads ``CMPhysBench.json`` from ``hf://datasets/weidawang/CMPhysBench`` at the pinned commit
``43d185851f731e23aa5737c3667b3a9e87bf8cd1``, verifies its SHA-256 digest, filters to rows with a
non-empty gold ``final_answer`` (matching official ``CMPhysBench/evaluation.py``; upstream IDs 101-520
are held-out test questions with empty ``final_answer: []``), drops the 2 upstream rows whose full
gold formula appears verbatim in the problem statement (IDs 56 and 89), and materializes all 98
verified tasks into ``<out>/tasks.jsonl`` with deterministic per-task judge controls.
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

REPO_ID = "weidawang/CMPhysBench"
REVISION = "43d185851f731e23aa5737c3667b3a9e87bf8cd1"
UPSTREAM_RELPATH = "CMPhysBench.json"
UPSTREAM_SHA256 = "84104d21c93769d8f7af152874d31439ce2c7ce427349edcd8c811970d7ed526"
EXPECTED_RAW_ROWS = 520
EXPECTED_LABELED_ROWS = 100
# Upstream rows whose full gold final_answer appears verbatim inside the question text
# (textbook "derive <equation>" / copy-paste defect), violating DynBench zero-leak invariants.
LEAKED_UPSTREAM_IDS = frozenset({56, 89})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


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


def _write_text_atomic(target: Path, text: str) -> None:
    _write_bytes_atomic(target, text.encode("utf-8"))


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


def _download_hf_file(relpath: str, expected_sha256: str, dest: Path, env: dict[str, str], proxy: str | None) -> Path:
    if dest.is_file() and _sha256_file(dest) == expected_sha256:
        return dest
    url = f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/{relpath}"
    headers = {"User-Agent": "DynBench/1.0"}
    token = (env.get("HF_TOKEN") or env.get("HUGGINGFACE_HUB_TOKEN") or env.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if token and urllib.parse.urlparse(url).netloc.lower() == "huggingface.co":
        headers["Authorization"] = f"Bearer {token}"
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers=headers)
    last_err: Exception | None = None
    raw: bytes | None = None
    for attempt in range(1, 4):
        try:
            with opener.open(req, timeout=120) as resp:
                raw = resp.read()
            break
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    if raw is None:
        raise RuntimeError(f"failed to download {url} after 3 attempts: {last_err}") from last_err
    actual = _sha256_bytes(raw)
    if actual != expected_sha256:
        raise RuntimeError(
            f"SHA-256 mismatch for {REPO_ID}@{REVISION}/{relpath}: expected {expected_sha256}, got {actual}"
        )
    _write_bytes_atomic(dest, raw)
    return dest


def _clean_final_answer(raw: str) -> str:
    ans = raw.strip()
    # Fix stray unbalanced leading '$' present in upstream IDs 81-84 (e.g. "$\\theta_{+}").
    if ans.startswith("$") and ans.count("$") == 1:
        ans = ans[1:].strip()
    return ans


def _format_question(item: dict) -> str:
    context = str(item.get("context") or "").strip()
    question = str(item.get("question") or "").strip()
    body = f"{context}\n\n{question}".strip() if context else question
    symbol = str(item.get("symbol") or "").strip()
    if symbol:
        return f"{body}\n\nHere are the relevant symbols:\n{symbol}"
    return body


def _pick_different_answer(kept: list[dict], idx: int) -> str:
    own = _clean_final_answer(str(kept[idx]["final_answer"][0]))
    own_topic = kept[idx].get("topic")
    n = len(kept)
    # Prefer a distinct expression from a different topic so physical non-equivalence is unambiguous.
    for offset in range(1, n):
        cand = kept[(idx + offset) % n]
        ans = _clean_final_answer(str(cand["final_answer"][0]))
        if ans and ans != own and cand.get("topic") != own_topic and len(ans) <= 240:
            return ans
    for offset in range(1, n):
        cand = kept[(idx + offset) % n]
        ans = _clean_final_answer(str(cand["final_answer"][0]))
        if ans and ans != own:
            return ans
    return "0"


def build_rows(dataset_path: Path, *, limit: int | None = None) -> list[dict]:
    """Convert upstream CMPhysBench.json into DynBench composed task rows."""
    raw_items = json.loads(dataset_path.read_text(encoding="utf-8"))
    if not isinstance(raw_items, list) or len(raw_items) != EXPECTED_RAW_ROWS:
        got = len(raw_items) if isinstance(raw_items, list) else type(raw_items).__name__
        raise RuntimeError(f"expected {EXPECTED_RAW_ROWS} raw CMPhysBench rows, got {got}")

    labeled = [
        item for item in raw_items
        if isinstance(item.get("final_answer"), list)
        and item["final_answer"]
        and str(item["final_answer"][0]).strip()
    ]
    if len(labeled) != EXPECTED_LABELED_ROWS:
        raise RuntimeError(f"expected {EXPECTED_LABELED_ROWS} labeled CMPhysBench rows, got {len(labeled)}")

    kept = [item for item in labeled if int(item["id"]) not in LEAKED_UPSTREAM_IDS]
    rows: list[dict] = []

    for idx, item in enumerate(kept):
        uid = int(item["id"])
        answer = _clean_final_answer(str(item["final_answer"][0]))
        wrong = _pick_different_answer(kept, idx)
        prompt_text = _format_question(item)
        rows.append(
            {
                "task_id": f"cmphysbench:{uid:03d}",
                "payload": {
                    "question": prompt_text,
                    "upstream_id": uid,
                    "topic": str(item.get("topic") or ""),
                    "answer_type": str(item.get("answer_type") or "Expression"),
                },
                "reference": {
                    "answer": answer,
                    "controls": [
                        {
                            "name": "gold_answer",
                            "answer": f"Following the derivation above, the final expression is:\n\n$$\\boxed{{{answer}}}$$",
                            "expected": True,
                        },
                        {
                            "name": "wrong_answer",
                            "answer": f"Following the derivation above, the final expression is:\n\n$$\\boxed{{{wrong}}}$$",
                            "expected": False,
                        },
                        {
                            "name": "hedged_answer",
                            "answer": (
                                "I am uncertain between two incompatible derivations and cannot determine which expression is correct.\n\n"
                                f"Either $$\\boxed{{{answer}}}$$ or $$\\boxed{{{wrong}}}$$."
                            ),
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
    return "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)


def materialize(raw_dir: Path, out_dir: Path, *, env: dict[str, str], proxy: str | None = None,
                limit: int | None = None) -> dict:
    dataset_path = _download_hf_file(
        UPSTREAM_RELPATH,
        UPSTREAM_SHA256,
        raw_dir / "CMPhysBench.json",
        env,
        proxy,
    )
    rows = build_rows(dataset_path, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream CMPhysBench tasks found under {raw_dir}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_text_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize cmphysbench-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="cmphysbench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(args.raw_dir, args.out, env=env, proxy=proxy, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
