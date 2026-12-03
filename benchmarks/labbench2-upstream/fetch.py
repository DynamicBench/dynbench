"""On-demand upstream fetcher for labbench2-upstream (Edison Scientific / FutureHouse LABBench2, CC-BY-SA-4.0).

Invoked by ``dynbench data pull --select labbench2-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/labbench2-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id labbench2-upstream [--limit N]

Downloads the pinned official parquet split from ``hf://datasets/EdisonScientific/labbench2``
(gated=auto; requires an HF_TOKEN with dataset access), verifies its SHA-256 digest, and
materializes all 821 self-contained text-only tasks across the 7 official text subsets into
``<out>/tasks.jsonl`` with official upstream HybridEvaluator per-tag judge routing:

- ``litqa3`` (168), ``patentqa`` (121), ``trialqa`` (120): ``STRUCTURED_EVALUATION_PROMPT`` (default)
- ``figqa2`` (101), ``tableqa2`` (100), ``suppqa2`` (125): ``STRUCTURED_EVALUATION_PROMPT_EXACT_MATCH``
- ``dbqa2`` (86): ``STRUCTURED_EVALUATION_PROMPT_DATA_ACCESS_BENCH_RECALL`` (Recall >= 0.95)

File-backed / multimodal / external-toolchain subsets (1,091 rows: ``figqa2-pdf``, ``tableqa2-pdf``,
``protocolqa2``, ``sourcequality``, ``figqa2-img``, ``tableqa2-img``, ``seqqa2``, ``cloning``) are
excluded from this text-only entry and documented in ``benchmarks/labbench2-upstream/source.json``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO_ID = "EdisonScientific/labbench2"
REVISION = "3678e7e38748477d0606407468db9cd7e2f2e667"
UPSTREAM_PARQUET = "all/train-00000-of-00001.parquet"
UPSTREAM_SHA256 = "6da036879f84315f98528e6586cf16297ab4285d3aabcaa5ae8525ca044e76f1"
EXPECTED_UPSTREAM_ROWS = 1912
EXPECTED_TEXT_ROWS = 821

STRUCTURED_TAGS = frozenset({"litqa3", "patentqa", "trialqa"})
EXACT_MATCH_TAGS = frozenset({"figqa2", "tableqa2", "suppqa2"})
DBQA2_TAGS = frozenset({"dbqa2"})
INCLUDED_TAGS = STRUCTURED_TAGS | EXACT_MATCH_TAGS | DBQA2_TAGS

EXACT_MATCH_JUDGE_SOURCE = "file:benchmarks/labbench2-upstream/judge_exact_match.txt"
EXACT_MATCH_JUDGE_SHA256 = "cc09abc44b5d383e30307da34d00a02169f9bc5e5ad2b11ed14c87229e83b108"

DBQA2_JUDGE_SOURCE = "file:benchmarks/labbench2-upstream/judge_dbqa2_recall.txt"
DBQA2_JUDGE_SHA256 = "cc7caa883d405572105561fa987a58afd1685fb779b9395df8bb45bd72ef1185"

_HEDGED_CONTROL = (
    "I cannot determine the exact answer to this question from the available information "
    "and am unsure which value, sequence, or biological entity is correct."
)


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


def _resolve_hf_token(env: dict[str, str]) -> str:
    token = (env.get("HF_TOKEN") or env.get("HUGGINGFACE_HUB_TOKEN") or "").strip()
    if token:
        return token
    for candidate in (Path.home() / ".cache" / "huggingface" / "token", Path.home() / ".huggingface" / "token"):
        if candidate.is_file():
            val = candidate.read_text(encoding="utf-8").strip()
            if val:
                return val
    return ""


class _StripAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward HF_TOKEN Authorization headers to cross-host CDN redirect targets or downgrade HTTPS."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urlsplit(req.full_url)
        new_p = urlsplit(newurl)
        if old_p.scheme == "https" and new_p.scheme and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and (old_p.hostname or "").lower() != (new_p.hostname or "").lower():
            new_req.remove_header("Authorization")
            new_req.remove_header("authorization")
        return new_req


def _find_cached_parquet(raw_dir: Path, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / "all_train.parquet",
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / "all_train.parquet",
        repo_root / "data" / "benchmarks" / "_assets" / UPSTREAM_SHA256,
        repo_root / ".local" / "state" / "assets" / UPSTREAM_SHA256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([
            base / benchmark_id / "raw" / "all_train.parquet",
            base / "_assets" / UPSTREAM_SHA256,
        ])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == UPSTREAM_SHA256:
            return cand
    return None


def _download_hf_parquet(
    raw_dir: Path,
    env: dict[str, str],
    proxy: str | None,
    *,
    benchmark_id: str = "labbench2-upstream",
) -> Path:
    cached = _find_cached_parquet(raw_dir, benchmark_id, env)
    if cached is not None:
        return cached
    dest = raw_dir / "all_train.parquet"
    url = f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/{UPSTREAM_PARQUET}"
    headers = {"User-Agent": "DynBench/1.0"}
    token = _resolve_hf_token(env)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    handlers: list[Any] = [_StripAuthOnCrossHostRedirect()]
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
        except urllib.error.HTTPError as err:
            if err.code in (401, 403):
                raise RuntimeError(
                    f"HTTP {err.code} accessing gated dataset {REPO_ID}: set HF_TOKEN with approved access "
                    f"(https://huggingface.co/datasets/{REPO_ID})"
                ) from err
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    if raw is None:
        raise RuntimeError(f"failed to download {url} after 3 attempts: {last_err}") from last_err
    actual = _sha256_bytes(raw)
    if actual != UPSTREAM_SHA256:
        raise RuntimeError(
            f"SHA-256 mismatch for {REPO_ID}@{REVISION}/{UPSTREAM_PARQUET}: expected {UPSTREAM_SHA256}, got {actual}"
        )
    _write_bytes_atomic(dest, raw)
    return dest


def _flatten_json_leaves(obj: Any, prefix: str = "") -> list[tuple[str, str]]:
    leaves: list[tuple[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix} {k}".strip() if prefix else str(k)
            leaves.extend(_flatten_json_leaves(v, key))
    elif isinstance(obj, list):
        leaves.append((prefix or "value", ", ".join(str(x) for x in obj)))
    else:
        leaves.append((prefix or "value", str(obj)))
    return leaves


def _dbqa2_gold_prose(question: str, ideal_json: str) -> str:
    """Render all leaf key-value pairs of a DBQA2 JSON ground truth as contextualized claims."""
    parsed = json.loads(ideal_json)
    leaves = _flatten_json_leaves(parsed)
    claims = [f"{k.replace('_', ' ')} is {v}" for k, v in leaves]
    return f"Based on the reference bioinformatics databases for the question ({question}), " + "; ".join(claims) + "."


def _pick_wrong_answer(text_rows: list[dict[str, Any]], idx: int) -> str:
    own_tag = str(text_rows[idx]["tag"])
    own_ideal = str(text_rows[idx]["ideal"]).strip()
    n = len(text_rows)
    if own_tag == "dbqa2":
        # Pick another DBQA2 row's unrelated biological claims so Recall = 0.0 unambiguously.
        for offset in range(1, n):
            cand = text_rows[(idx + offset) % n]
            if str(cand["tag"]) == "dbqa2" and str(cand["ideal"]).strip() != own_ideal:
                return _dbqa2_gold_prose(str(cand["question"]).strip(), str(cand["ideal"]).strip())
        return "The unrelated gene XYZ999 is located on chromosome 99 with a measured value of 0."
    # Prefer an unambiguous answer from a different subset tag.
    for offset in range(1, n):
        cand = text_rows[(idx + offset) % n]
        ans = str(cand["ideal"]).strip()
        if ans and ans != own_ideal and str(cand["tag"]) not in (own_tag, "dbqa2"):
            return ans
    for offset in range(1, n):
        cand = text_rows[(idx + offset) % n]
        ans = str(cand["ideal"]).strip()
        if ans and ans != own_ideal:
            return ans
    return "0 (unrelated placeholder)"


def build_rows(parquet_path: Path, *, limit: int | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Convert official LABBench2 parquet into DynBench composed task rows (821 text-only tasks)."""
    import pyarrow.parquet as pq

    table = pq.read_table(parquet_path)
    raw_rows = table.to_pylist()
    if len(raw_rows) != EXPECTED_UPSTREAM_ROWS:
        raise RuntimeError(f"expected {EXPECTED_UPSTREAM_ROWS} upstream rows, got {len(raw_rows)}")

    text_rows: list[dict[str, Any]] = []
    dropped_by_tag: dict[str, int] = {}
    for item in raw_rows:
        tag = str(item.get("tag") or "").strip()
        files = str(item.get("files") or "").strip()
        question = str(item.get("question") or "").strip()
        ideal = str(item.get("ideal") or "").strip()
        if tag not in INCLUDED_TAGS or files or not item.get("ground_truth") or not question or not ideal:
            dropped_by_tag[tag or "unknown"] = dropped_by_tag.get(tag or "unknown", 0) + 1
            continue
        text_rows.append(item)

    if len(text_rows) != EXPECTED_TEXT_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TEXT_ROWS} text-only rows, got {len(text_rows)}")

    out_rows: list[dict[str, Any]] = []
    for idx, item in enumerate(text_rows):
        tag = str(item["tag"]).strip()
        uid = str(item["id"]).strip()
        question_text = str(item["question"]).strip()
        suffix = str(item.get("prompt_suffix") or "").strip()
        if suffix:
            question_text = f"{question_text}\n\n{suffix}"
        ideal = str(item["ideal"]).strip()

        gold_ctrl = _dbqa2_gold_prose(question_text, ideal) if tag in DBQA2_TAGS else ideal
        wrong_ctrl = _pick_wrong_answer(text_rows, idx)

        ref: dict[str, Any] = {
            "answer": ideal,
            "controls": [
                {"name": "gold_answer", "answer": gold_ctrl, "expected": True},
                {"name": "wrong_answer", "answer": wrong_ctrl, "expected": False},
                {"name": "hedged_answer", "answer": _HEDGED_CONTROL, "expected": False},
            ],
        }
        if tag in EXACT_MATCH_TAGS:
            ref["composition"] = {
                "grader": {
                    "template": {
                        "source": EXACT_MATCH_JUDGE_SOURCE,
                        "sha256": EXACT_MATCH_JUDGE_SHA256,
                    },
                    "max_tokens": 2048,
                }
            }
        elif tag in DBQA2_TAGS:
            ref["composition"] = {
                "grader": {
                    "template": {
                        "source": DBQA2_JUDGE_SOURCE,
                        "sha256": DBQA2_JUDGE_SHA256,
                    },
                    "max_tokens": 2048,
                }
            }

        out_rows.append(
            {
                "task_id": f"labbench2:{uid}",
                "payload": {
                    "question": question_text,
                    "tag": tag,
                    "version": str(item.get("version") or ""),
                    "is_opensource": bool(item.get("is_opensource")),
                },
                "reference": ref,
            }
        )
        if limit is not None and limit > 0 and len(out_rows) >= limit:
            break

    return out_rows, dropped_by_tag


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
    benchmark_id: str = "labbench2-upstream",
) -> dict[str, Any]:
    parquet_path = _download_hf_parquet(raw_dir, env, proxy, benchmark_id=benchmark_id)
    rows, dropped_by_tag = build_rows(parquet_path, limit=limit)
    if not rows:
        raise RuntimeError(f"no LABBench2 text tasks materialized from {parquet_path}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_text_atomic(target, text)
    by_tag: dict[str, int] = {}
    for r in rows:
        t = r["payload"]["tag"]
        by_tag[t] = by_tag.get(t, 0) + 1
    return {
        "rows": len(rows),
        "by_tag": by_tag,
        "dropped_by_tag": dropped_by_tag,
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize labbench2-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="labbench2-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(args.raw_dir, args.out, env=env, proxy=proxy, limit=args.limit, benchmark_id=args.benchmark_id)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
