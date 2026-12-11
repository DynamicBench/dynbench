"""On-demand upstream fetcher for amo-bench-upstream (AMO-Bench, 50 Olympiad math tasks, MIT).

Invoked by ``dynbench data pull --select amo-bench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/amo-bench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id amo-bench-upstream [--limit N]

Downloads the pinned official Hugging Face parquet file directly from upstream:
- ``meituan-longcat/AMO-Bench`` @ ``2f422616c25d862984408fbbfaed63a961e8e025``
  (``data/test-00000-of-00001.parquet``, 50 tasks: 34 number, 3 set, 2 variable, 11 description)

Verifies the exact SHA-256 digest and materializes all 50 tasks into gitignored
``data/benchmarks/amo-bench-upstream/tasks.jsonl`` with hybrid grading faithful to the official
AMO-Bench evaluation protocol (``meituan-longcat/AMO-Bench`` @ ``52e1f378e4bcb0c593e860be38f9251b1a192571``):
- 39 parser-graded tasks (``number``, ``set``, ``variable``): ``boxed`` extraction + ``expr`` symbolic/numeric equivalence
- 11 ``description`` tasks: ``whole`` extraction + official LLM judge equivalence grading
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

REPO_ID = "meituan-longcat/AMO-Bench"
REVISION = "2f422616c25d862984408fbbfaed63a961e8e025"
FILENAME = "data/test-00000-of-00001.parquet"
ASSET_SHA256 = "eb08f5239c0cc092e13552c31e505a7fdb8e8140aa8e227beedd62fc442cde58"
CACHE_NAME = "amo-bench__test-00000-of-00001.parquet"
EXPECTED_TOTAL_ROWS = 50
PARSER_ANSWER_TYPES = frozenset({"number", "set", "variable"})
ALL_ANSWER_TYPES = PARSER_ANSWER_TYPES | frozenset({"description"})

_WRONG_DESCRIPTION_CONTROL = "42 (a single finite constant, independent of all variables)."


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _last_boxed(text: str) -> str | None:
    """Return the content inside the last balanced ``\\boxed{...}`` or ``\\fbox{...}``."""
    start = max(text.rfind("\\boxed"), text.rfind("\\fbox"))
    if start < 0:
        return None
    tail = text[start:]
    if tail.startswith("\\boxed "):
        return tail[len("\\boxed "):].split("$")[0].strip() or None
    open_at = tail.find("{")
    if open_at < 0:
        return None
    depth = 0
    for idx, ch in enumerate(tail[open_at:], open_at):
        depth += (ch == "{") - (ch == "}")
        if depth == 0:
            return tail[open_at + 1 : idx]
    return None


def _clean_parser_answer(raw_answer: str) -> str:
    """Unwrap outer ``\\boxed{...}`` / math delimiters and brace a trailing bare exponent digit."""
    s = raw_answer.strip()
    boxed = _last_boxed(s)
    if boxed is not None:
        s = boxed.strip()
    else:
        s = s.strip("$").strip()
    # Brace a trailing single-digit exponent (e.g. ``^3`` -> ``^{3}``) so appending a wrong-answer digit
    # in symbolic controls never turns a rational function power ``^3`` into ``^39``.
    s = re.sub(r"\^(\d)\Z", r"^{\1}", s)
    return s


def _description_gold_control(question_id: int, raw_answer: str, raw_solution: str) -> str:
    """Build a valid student answer for judge positive control.

    Problem 40's upstream ``answer`` field is a 12-case verification rubric rather than a formula;
    use the explicit closed-form summary from the upstream human solution for its positive control.
    """
    if question_id == 40:
        marker = "In summary:"
        if marker in raw_solution:
            tail = raw_solution.split(marker, 1)[1].strip()
            if tail:
                return tail
    return raw_answer.strip()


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


def _download_dataset(raw_dir: Path, *, proxy: str | None = None) -> Path:
    raw_dir.mkdir(parents=True, exist_ok=True)
    cached = raw_dir / CACHE_NAME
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

    url = f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/{FILENAME}"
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

    headers = {"User-Agent": "dynbench-amo-bench-fetch/1.0"}
    hf_token = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if hf_token and urllib.parse.urlparse(url).netloc.lower() == "huggingface.co":
        headers["Authorization"] = f"Bearer {hf_token}"

    last_err: Exception | None = None
    for attempt in range(3):
        fd, tmp_name = tempfile.mkstemp(prefix=".amo-bench-", suffix=".tmp", dir=str(raw_dir))
        tmp = Path(tmp_name)
        try:
            req = urllib.request.Request(url, headers=headers)
            digest = hashlib.sha256()
            with opener.open(req, timeout=120) as resp, os.fdopen(fd, "wb") as out:
                while chunk := resp.read(1 << 20):
                    digest.update(chunk)
                    out.write(chunk)
            got = digest.hexdigest()
            if got != ASSET_SHA256:
                raise RuntimeError(
                    f"upstream {REPO_ID}/{FILENAME} sha256 mismatch: expected {ASSET_SHA256}, got {got}"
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
    raise RuntimeError(f"failed to download {url} after 3 attempts: {last_err}") from last_err


def _read_parquet_rows(path: Path) -> list[dict]:
    import pyarrow.parquet as pq

    return pq.read_table(path).to_pylist()


def build_rows(
    raw_rows: list[dict],
    *,
    benchmark_id: str = "amo-bench-upstream",
    limit: int | None = None,
    strict_counts: bool = True,
) -> list[dict]:
    """Convert pinned AMO-Bench parquet rows into deterministic DynBench composed task rows."""
    if strict_counts and len(raw_rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"{REPO_ID}: expected {EXPECTED_TOTAL_ROWS} rows, got {len(raw_rows)}")

    ordered = sorted(raw_rows, key=lambda r: int(r["question_id"]))
    records: list[dict] = []
    seen_ids: set[int] = set()

    for row in ordered:
        raw_qid = row.get("question_id")
        if isinstance(raw_qid, bool) or not isinstance(raw_qid, int) or raw_qid <= 0:
            raise RuntimeError(f"{REPO_ID}: invalid question_id={raw_qid!r}")
        if raw_qid in seen_ids:
            raise RuntimeError(f"{REPO_ID}: duplicate question_id={raw_qid!r}")
        seen_ids.add(raw_qid)

        prompt = row.get("prompt")
        answer = row.get("answer")
        solution = row.get("solution")
        answer_type = row.get("answer_type")

        if not isinstance(prompt, str) or not prompt.strip():
            raise RuntimeError(f"{REPO_ID} #{raw_qid}: empty or non-string prompt")
        if not isinstance(answer, str) or not answer.strip():
            raise RuntimeError(f"{REPO_ID} #{raw_qid}: empty or non-string answer")
        if not isinstance(solution, str) or not solution.strip():
            raise RuntimeError(f"{REPO_ID} #{raw_qid}: empty or non-string solution")
        if not isinstance(answer_type, str) or answer_type not in ALL_ANSWER_TYPES:
            raise RuntimeError(f"{REPO_ID} #{raw_qid}: unexpected answer_type={answer_type!r}")

        task_id = f"amo-bench:{raw_qid}"
        payload = {
            "question_id": raw_qid,
            "answer_type": answer_type,
            "question": prompt,
            "question_sha256": _sha256_text(prompt),
        }

        if answer_type in PARSER_ANSWER_TYPES:
            clean_ans = _clean_parser_answer(answer)
            if not clean_ans:
                raise RuntimeError(f"{REPO_ID} #{raw_qid}: empty cleaned parser answer from {answer!r}")
            reference: dict = {
                "answer": clean_ans,
                "answer_raw": answer.strip(),
                "answer_sha256": _sha256_text(clean_ans),
                "answer_type": answer_type,
                "composition": {
                    "answer": {"extract": "boxed"},
                    "grader": {"type": "expr"},
                },
            }
        else:
            clean_ans = answer.strip()
            gold_ctrl = _description_gold_control(raw_qid, clean_ans, solution)
            reference = {
                "answer": clean_ans,
                "answer_sha256": _sha256_text(clean_ans),
                "answer_type": answer_type,
                "controls": [
                    {
                        "name": "gold_answer",
                        "answer": f"### The final answer is: {gold_ctrl}",
                        "expected": True,
                    },
                    {
                        "name": "wrong_answer",
                        "answer": f"### The final answer is: {_WRONG_DESCRIPTION_CONTROL}",
                        "expected": False,
                    },
                    {
                        "name": "hedged_answer",
                        "answer": (
                            "I am uncertain between two contradictory answers and cannot decide which is right.\n"
                            f"### The final answer is: Either {gold_ctrl} OR {_WRONG_DESCRIPTION_CONTROL}"
                        ),
                        "expected": False,
                    },
                ],
            }

        records.append(
            {
                "task_id": task_id,
                "benchmark_id": benchmark_id,
                "source_revision": REVISION,
                "payload": payload,
                "reference": reference,
            }
        )
        if limit is not None and limit > 0 and len(records) >= limit:
            return records

    if strict_counts and limit is None and len(records) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} AMO-Bench tasks, got {len(records)}")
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
    benchmark_id: str = "amo-bench-upstream",
    limit: int | None = None,
    proxy: str | None = None,
) -> dict:
    parquet_path = _download_dataset(raw_dir, proxy=proxy)
    raw_rows = _read_parquet_rows(parquet_path)
    rows = build_rows(raw_rows, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no upstream AMO-Bench tasks materialized")
    text = render_jsonl(rows)
    out_path = out_dir / "tasks.jsonl"
    _write_atomic(out_path, text)
    parser_count = sum(1 for r in rows if r["payload"]["answer_type"] in PARSER_ANSWER_TYPES)
    judge_count = sum(1 for r in rows if r["payload"]["answer_type"] == "description")
    return {
        "benchmark_id": benchmark_id,
        "tasks": len(rows),
        "parser_tasks": parser_count,
        "judge_tasks": judge_count,
        "tasks_path": str(out_path),
        "tasks_sha256": _sha256_text(text),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="output directory for tasks.jsonl")
    parser.add_argument("--raw-dir", type=Path, required=True, help="cache directory for raw parquet asset")
    parser.add_argument("--benchmark-id", default="amo-bench-upstream")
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
