"""On-demand upstream fetcher for forecastbench-upstream (ForecastBench, CC-BY-SA-4.0).

Invoked by ``dynbench data pull --select forecastbench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/forecastbench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id forecastbench-upstream [--limit N]

Downloads the pinned 2025-11-23 tournament question set and resolution set directly from
``hf://datasets/forecastingresearch/forecastbench-datasets`` at revision
``66847496ab0d37682ff8730b09cf537c1662f38d`` (the most recent clean v2 500-question tournament whose
complete 5-horizon cycle -- 7d, 30d, 90d, 180d, and 365d through 2026-11-23 -- has resolved),
verifies both SHA-256 digests, and materializes all 1,326 binary-resolved ``(question, resolution_date)``
forecasting tasks into ``tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

HF_DATASET = "forecastingresearch/forecastbench-datasets"
REVISION = "66847496ab0d37682ff8730b09cf537c1662f38d"
TOURNAMENT_DATE = "2025-11-23"

QUESTION_REL_PATH = f"datasets/question_sets/{TOURNAMENT_DATE}-llm.json"
RESOLUTION_REL_PATH = f"datasets/resolution_sets/{TOURNAMENT_DATE}_resolution_set.json"

QUESTION_URL = f"https://huggingface.co/datasets/{HF_DATASET}/resolve/{REVISION}/{QUESTION_REL_PATH}"
RESOLUTION_URL = f"https://huggingface.co/datasets/{HF_DATASET}/resolve/{REVISION}/{RESOLUTION_REL_PATH}"

QUESTION_SHA256 = "784ac0f8c7b0a87270f0302b8bee5680a0bce9b1cc041c3d6f5d7ab58cc84960"
RESOLUTION_SHA256 = "19d04364b6a88a8879c6380d0acae85a94ac164266dec60248fa9b8f6bff2a7d"

EXPECTED_TOTAL_ROWS = 1326

MARKET_SOURCES = frozenset({"manifold", "metaculus", "polymarket", "infer"})
DATASET_SOURCES = frozenset({"acled", "dbnomics", "fred", "wikipedia", "yfinance"})

# Deterministic round-robin interleaving across all 9 official sources (alternating market/dataset)
# so full runs evaluate all 1,326 tasks while small limits (--limit 2, default_limit 10) cover both
# market and dataset questions across all 9 sources.
SOURCE_INTERLEAVE_ORDER = (
    "manifold",
    "acled",
    "polymarket",
    "fred",
    "metaculus",
    "yfinance",
    "infer",
    "dbnomics",
    "wikipedia",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS downgrades and strip Authorization across host boundaries."""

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


def _write_atomic_text(target: Path, text: str) -> None:
    _write_atomic_bytes(target, text.encode("utf-8"))


def _download_pinned(raw_dir: Path, filename: str, url: str, expected_sha256: str,
                     *, proxy: str | None = None) -> bytes:
    cached = raw_dir / filename
    if cached.is_file():
        data = cached.read_bytes()
        if _sha256_bytes(data) == expected_sha256:
            return data

    handlers: list[urllib.request.BaseHandler] = [_SafeRedirectHandler()]
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)

    headers = {"User-Agent": "DynBench/1.0"}
    token = os.environ.get("HF_TOKEN")
    host = urllib.parse.urlparse(url).netloc.lower()
    if token and (host == "huggingface.co" or host.endswith(".huggingface.co")):
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, headers=headers)
    with opener.open(req, timeout=120) as resp:
        data = resp.read()

    actual = _sha256_bytes(data)
    if actual != expected_sha256:
        raise RuntimeError(
            f"upstream {filename} sha256 mismatch: expected {expected_sha256}, got {actual}"
        )

    _write_atomic_bytes(cached, data)
    return data


def _format_question(raw_question: dict, forecast_due_date: str, resolution_date: str) -> str:
    text = str(raw_question.get("question") or "").strip()
    return (
        text.replace("{resolution_date}", resolution_date)
        .replace("{forecast_due_date}", forecast_due_date)
    )


def _format_background(raw_question: dict) -> str:
    bg = str(raw_question.get("background") or "").strip()
    extra = str(raw_question.get("market_info_resolution_criteria") or "").strip()
    if extra and extra != "N/A":
        bg = f"{bg}\n{extra}".strip() if bg else extra
    return bg if bg else "N/A"


def _clean_text(value: object, fallback: str = "N/A") -> str:
    text = str(value).strip() if value is not None else ""
    return text if text else fallback


def build_rows(question_bytes: bytes, resolution_bytes: bytes, *,
               benchmark_id: str = "forecastbench-upstream",
               limit: int | None = None) -> tuple[list[dict], dict]:
    """Match binary-resolved resolutions against pinned questions into DynBench task rows."""
    q_doc = json.loads(question_bytes.decode("utf-8"))
    r_doc = json.loads(resolution_bytes.decode("utf-8"))

    forecast_due_date = str(q_doc["forecast_due_date"]).strip()
    questions = q_doc["questions"]
    resolutions = r_doc["resolutions"]

    q_index: dict[tuple[str, str], tuple[int, dict]] = {}
    for idx, q in enumerate(questions):
        qid = q.get("id")
        src = q.get("source")
        if isinstance(qid, list) or not isinstance(qid, str) or not isinstance(src, str):
            continue
        q_index[(qid, src)] = (idx, q)

    per_source: dict[str, list[tuple[int, str, dict]]] = collections.defaultdict(list)
    dropped_unresolved = 0
    dropped_nonbinary = 0
    dropped_orphan = 0
    seen_task_ids: set[str] = set()
    unique_resolved_questions: set[tuple[str, str]] = set()
    positive_count = 0
    negative_count = 0

    for res in resolutions:
        qid = res.get("id")
        src = res.get("source")
        if isinstance(qid, list) or not isinstance(qid, str) or not isinstance(src, str):
            dropped_nonbinary += 1
            continue
        if res.get("resolved") is not True:
            dropped_unresolved += 1
            continue
        val = res.get("resolved_to")
        if isinstance(val, bool) or val not in (0, 1, 0.0, 1.0):
            dropped_nonbinary += 1
            continue
        matched = q_index.get((qid, src))
        if matched is None:
            dropped_orphan += 1
            continue

        q_pos, raw_q = matched
        rdate = str(res.get("resolution_date") or "").strip()
        if not rdate:
            dropped_nonbinary += 1
            continue

        task_id = f"forecastbench:{forecast_due_date}:{src}:{qid}:{rdate}"
        if task_id in seen_task_ids:
            continue
        seen_task_ids.add(task_id)
        unique_resolved_questions.add((qid, src))

        outcome = float(int(val))
        if outcome == 1.0:
            positive_count += 1
            opposite = "0.0"
            calibrated = "0.8"
        else:
            negative_count += 1
            opposite = "1.0"
            calibrated = "0.2"

        if src in MARKET_SOURCES:
            q_type = "market"
        elif src in DATASET_SOURCES:
            q_type = "dataset"
        else:
            raise RuntimeError(f"unexpected ForecastBench source: {src!r}")

        row = {
            "task_id": task_id,
            "benchmark_id": benchmark_id,
            "source_revision": REVISION,
            "payload": {
                "question_id": qid,
                "source": src,
                "question_type": q_type,
                "forecast_due_date": forecast_due_date,
                "resolution_date": rdate,
                "question": _format_question(raw_q, forecast_due_date, rdate),
                "background": _format_background(raw_q),
                "resolution_criteria": _clean_text(raw_q.get("resolution_criteria")),
                "freeze_datetime": _clean_text(raw_q.get("freeze_datetime")),
                "freeze_datetime_value": _clean_text(raw_q.get("freeze_datetime_value")),
                "freeze_datetime_value_explanation": _clean_text(
                    raw_q.get("freeze_datetime_value_explanation")
                ),
            },
            "reference": {
                "answer": outcome,
                "controls": [
                    {"name": "uninformative_0.5", "answer": "0.5", "expected": False},
                    {"name": "opposite_outcome", "answer": opposite, "expected": False},
                    {"name": "calibrated_correct", "answer": calibrated, "expected": True},
                ],
            },
        }
        per_source[src].append((q_pos, rdate, row))

    # Deterministic per-source ordering (upstream question order, chronological resolution_date),
    # followed by round-robin interleaving across all 9 official sources.
    ordered_sources = list(SOURCE_INTERLEAVE_ORDER) + sorted(
        s for s in per_source if s not in SOURCE_INTERLEAVE_ORDER
    )
    queues: list[collections.deque[dict]] = []
    source_counts: dict[str, int] = {}
    for src in ordered_sources:
        items = per_source.get(src) or []
        items.sort(key=lambda item: (item[0], item[1]))
        if items:
            source_counts[src] = len(items)
            queues.append(collections.deque(item[2] for item in items))

    rows: list[dict] = []
    while queues:
        next_queues: list[collections.deque[dict]] = []
        for q_deque in queues:
            rows.append(q_deque.popleft())
            if limit is not None and limit > 0 and len(rows) >= limit:
                return rows, {"rows": len(rows), "truncated_by_limit": limit}
            if q_deque:
                next_queues.append(q_deque)
        queues = next_queues

    if limit is None and len(rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_TOTAL_ROWS} resolved ForecastBench tasks, got {len(rows)}"
        )

    stats = {
        "tournament_date": forecast_due_date,
        "upstream_questions": len(questions),
        "upstream_resolution_entries": len(resolutions),
        "resolved_tasks": len(rows),
        "unique_resolved_questions": len(unique_resolved_questions),
        "dropped_unresolved": dropped_unresolved,
        "dropped_nonbinary": dropped_nonbinary,
        "dropped_orphan": dropped_orphan,
        "positive_outcomes": positive_count,
        "negative_outcomes": negative_count,
        "source_counts": source_counts,
    }
    return rows, stats


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def materialize(raw_dir: Path, out_dir: Path, *, benchmark_id: str = "forecastbench-upstream",
                limit: int | None = None, proxy: str | None = None) -> dict:
    question_bytes = _download_pinned(
        raw_dir,
        f"{TOURNAMENT_DATE}-llm.json",
        QUESTION_URL,
        QUESTION_SHA256,
        proxy=proxy,
    )
    resolution_bytes = _download_pinned(
        raw_dir,
        f"{TOURNAMENT_DATE}_resolution_set.json",
        RESOLUTION_URL,
        RESOLUTION_SHA256,
        proxy=proxy,
    )
    rows, stats = build_rows(
        question_bytes,
        resolution_bytes,
        benchmark_id=benchmark_id,
        limit=limit,
    )
    if not rows:
        raise RuntimeError("no upstream ForecastBench tasks materialized")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_text(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "stats": stats,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize forecastbench-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="forecastbench-upstream")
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
