"""On-demand upstream fetcher for longmemeval-upstream (LongMemEval_S cleaned, MIT).

Invoked by ``dynbench data pull --select longmemeval-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/longmemeval-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id longmemeval-upstream [--limit N]

Downloads ``longmemeval_s_cleaned.json`` directly from Hugging Face
(``xiaowu0162/longmemeval-cleaned`` at pinned commit ``98d7416c24c778c2fee6e6f3006e7a073259d48f``),
verifies its SHA-256, and materializes all 500 cross-session dialogue tasks into ``tasks.jsonl``
following the official LongMemEval formatting (``xiaowu0162/LongMemEval`` commit
``9e0b455f4ef0e2ab8f2e582289761153549043fc``, ``src/generation/run_generation.py`` and
``src/evaluation/evaluate_qa.py``):

- Strips ``has_answer`` turn annotations so evidence labels never leak into prompts.
- Sorts haystack sessions chronologically by ``haystack_dates`` (matching ``run_generation.py``).
- Formats sessions with ``### Session {i}:``, ``Session Date: {date}``, and ``user``/``assistant`` turns.
- Preserves official evaluation categories (``single-session-user``, ``single-session-assistant``,
  ``multi-session``, ``temporal-reasoning``, ``knowledge-update``, ``single-session-preference``,
  and ``abstention`` for ``_abs`` task IDs) and their corresponding judge labels/closings.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HF_REPO = "xiaowu0162/longmemeval-cleaned"
HF_REVISION = "98d7416c24c778c2fee6e6f3006e7a073259d48f"
UPSTREAM_FILE = "longmemeval_s_cleaned.json"
UPSTREAM_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{UPSTREAM_FILE}"
UPSTREAM_SHA256 = "d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442"


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS -> HTTP redirects and strip Authorization across hosts."""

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
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _build_opener(proxy: str | None) -> urllib.request.OpenerDirector:
    handlers = [
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
        _NoDowngradeRedirect(),
    ]
    return urllib.request.build_opener(*handlers)


def _download_raw(raw_dir: Path, *, proxy: str | None, max_retries: int = 8) -> Path:
    """Download ``longmemeval_s_cleaned.json`` with resume support and SHA-256 verification."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / UPSTREAM_FILE
    if target.is_file() and _file_sha256(target) == UPSTREAM_SHA256:
        return target

    part = raw_dir / f".{UPSTREAM_FILE}.part"
    opener = _build_opener(proxy)
    hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")

    for attempt in range(1, max_retries + 1):
        existing = part.stat().st_size if part.is_file() else 0
        headers = {"User-Agent": "dynbench-longmemeval-fetch/1.0"}
        if hf_token:
            headers["Authorization"] = f"Bearer {hf_token}"
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"
        req = urllib.request.Request(UPSTREAM_URL, headers=headers)
        try:
            with opener.open(req, timeout=300) as resp:
                status = getattr(resp, "status", 200)
                if existing > 0 and status == 206:
                    mode = "ab"
                else:
                    mode = "wb"
                with part.open(mode) as out:
                    while chunk := resp.read(1 << 20):
                        out.write(chunk)
            break
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            if attempt >= max_retries:
                raise RuntimeError(f"failed to download {UPSTREAM_URL} after {max_retries} attempts: {exc}") from exc
            time.sleep(min(2 * attempt, 10))

    actual = _file_sha256(part)
    if actual != UPSTREAM_SHA256:
        part.unlink(missing_ok=True)
        raise RuntimeError(
            f"SHA-256 mismatch for {UPSTREAM_FILE}: expected {UPSTREAM_SHA256}, got {actual}"
        )
    os.replace(part, target)
    return target


def _format_history(haystack_dates: list[str], haystack_sessions: list[list[dict]]) -> str:
    """Format timestamped dialogue sessions matching official ``run_generation.py`` (``orig-session``, ``nl``)."""
    if len(haystack_dates) != len(haystack_sessions):
        raise ValueError(
            f"mismatched haystack lengths: {len(haystack_dates)} dates vs {len(haystack_sessions)} sessions"
        )
    chunks: list[tuple[str, list[dict[str, str]]]] = []
    for session_date, session_turns in zip(haystack_dates, haystack_sessions):
        cleaned_turns = [
            {"role": str(turn["role"]), "content": str(turn["content"])}
            for turn in session_turns
        ]
        chunks.append((str(session_date), cleaned_turns))
    # Match run_generation.py line 230: sort sessions chronologically by session date.
    chunks.sort(key=lambda item: item[0])

    parts: list[str] = []
    for idx, (session_date, session_turns) in enumerate(chunks, start=1):
        sess_string = "".join(
            f"\n\n{turn['role']}: {turn['content'].strip()}"
            for turn in session_turns
        )
        parts.append(
            f"\n### Session {idx}:\nSession Date: {session_date}\nSession Content:\n{sess_string}\n"
        )
    return "".join(parts)


def _make_controls(expected_answer: str, eval_category: str) -> list[dict]:
    """Build deterministic positive and negative calibration controls for every task."""
    gold = expected_answer.strip()
    if eval_category == "abstention":
        wrong = (
            "Based on our previous conversation, you clearly mentioned this exact detail: "
            "the answer is 42 and its name is Max."
        )
    elif eval_category == "single-session-preference":
        wrong = (
            "I will ignore your background and preferences and recommend completely unrelated "
            "generic topics such as underwater basket weaving."
        )
    else:
        digits = list(re.finditer(r"\d+", gold))
        if digits and len(gold) <= 60:
            last = digits[-1]
            wrong = gold[: last.start()] + str(int(last.group()) + 7) + gold[last.end() :]
        elif len(gold) > 1:
            wrong = "No, it is not true that " + gold[0].lower() + gold[1:]
        else:
            wrong = "Not " + gold
    return [
        {"name": "gold_answer", "answer": gold, "expected": True},
        {"name": "wrong_answer", "answer": wrong, "expected": False},
    ]


def build_rows(raw_path: Path, *, benchmark_id: str = "longmemeval-upstream",
               limit: int | None = None) -> list[dict]:
    """Convert upstream ``longmemeval_s_cleaned.json`` into DynBench task rows."""
    raw_items = json.loads(raw_path.read_text(encoding="utf-8"))
    if not isinstance(raw_items, list) or not raw_items:
        raise RuntimeError(f"expected non-empty list in {raw_path}")

    rows: list[dict] = []
    for entry in raw_items:
        question_id = str(entry["question_id"])
        question_type = str(entry["question_type"])
        is_abstention = "_abs" in question_id
        eval_category = "abstention" if is_abstention else question_type
        if is_abstention:
            target_label = "Explanation"
            judge_closing = "Does the model correctly identify the question as unanswerable?"
        elif question_type == "single-session-preference":
            target_label = "Rubric"
            judge_closing = "Is the model response correct?"
        else:
            target_label = "Correct Answer"
            judge_closing = "Is the model response correct?"

        expected_answer = str(entry["answer"])
        history = _format_history(entry["haystack_dates"], entry["haystack_sessions"])
        # Store target under expected_answer (with explicit controls): in a long-context memory recall
        # benchmark, the answer string legitimately appears verbatim in the chat history or in
        # "which happened first, A or B?" questions, whereas reference itself stays strictly isolated.
        reference: dict = {
            "expected_answer": expected_answer,
            "question_type": question_type,
            "is_abstention": is_abstention,
            "eval_category": eval_category,
            "target_label": target_label,
            "judge_closing": judge_closing,
            "answer_session_ids": list(entry.get("answer_session_ids") or []),
            "controls": _make_controls(expected_answer, eval_category),
        }

        rows.append(
            {
                "task_id": question_id,
                "benchmark_id": benchmark_id,
                "source_revision": HF_REVISION,
                "payload": {
                    "question": str(entry["question"]),
                    "question_date": str(entry["question_date"]),
                    "history": history,
                },
                "reference": reference,
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            return rows
    return rows


def render_jsonl(rows: list[dict]) -> str:
    # Use ensure_ascii=True so embedded U+2028/U+2029/U+0085 characters in ShareGPT/UltraChat turns
    # are JSON-escaped and never split lines under Python str.splitlines().
    return "".join(json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n" for row in rows)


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


def materialize(raw_path: Path, out_dir: Path, *, benchmark_id: str = "longmemeval-upstream",
                limit: int | None = None) -> dict:
    rows = build_rows(raw_path, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream LongMemEval tasks found in {raw_path}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize longmemeval-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="longmemeval-upstream")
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
    raw_path = _download_raw(args.raw_dir, proxy=proxy)
    summary = materialize(raw_path, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
