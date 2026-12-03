"""On-demand upstream fetcher for deepresearch-bench-ii-upstream (DeepResearch Bench II, 132 tasks).

Invoked by ``dynbench data pull --select deepresearch-bench-ii-upstream`` via
``core.data._run_fetch_script``:

    python benchmarks/deepresearch-bench-ii-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id deepresearch-bench-ii-upstream [--limit N]

Downloads ``tasks_and_rubrics.jsonl`` directly from pinned upstream commit
``imlrz/DeepResearch-Bench-II@ca2d511449646318535fd88c00790f4e85f18a7f``, verifies its SHA-256
digest, and materializes all 132 tasks and all 9,415 expert-written atomic rubrics across all three
official dimensions (``info_recall``, ``analysis``, ``presentation``) into gitignored
``data/benchmarks/deepresearch-bench-ii-upstream/tasks.jsonl``. Because two upstream tasks
(``idx=26`` and ``idx=110``) are licensed under CC-BY-NC-4.0 (with 129 CC-BY-4.0 and 1 CC0), zero
raw task or rubric text is committed to git.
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
import urllib.request
from pathlib import Path

REPO = "https://github.com/imlrz/DeepResearch-Bench-II"
COMMIT = "ca2d511449646318535fd88c00790f4e85f18a7f"
UPSTREAM_FILE = "tasks_and_rubrics.jsonl"
UPSTREAM_URL = f"https://raw.githubusercontent.com/imlrz/DeepResearch-Bench-II/{COMMIT}/{UPSTREAM_FILE}"
UPSTREAM_SHA256 = "263aaabb8c279fb16cbe7c9499afe82d657a8ab3ccfb07ace084387e367d921a"
EXPECTED_TOTAL_ROWS = 132
DIMENSIONS: tuple[str, ...] = ("info_recall", "analysis", "presentation")
# Upstream Oct 2026 README temporarily excludes idx 112 and 114 from leaderboard averages while
# keeping all 132 tasks in tasks_and_rubrics.jsonl.
LEADERBOARD_EXCLUDED_IDXS: frozenset[int] = frozenset({112, 114})


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _download_jsonl(raw_dir: Path, *, proxy: str | None = None) -> Path:
    raw_dir.mkdir(parents=True, exist_ok=True)
    cached = raw_dir / UPSTREAM_FILE
    if cached.is_file() and _sha256_file(cached) == UPSTREAM_SHA256:
        return cached

    # Reuse DynBench's content-addressed asset cache if already downloaded.
    candidates = [raw_dir.parent.parent / "_assets" / UPSTREAM_SHA256]
    data_env = os.environ.get("DYNBENCH_DATA_DIR")
    if data_env:
        candidates.append(Path(data_env) / "_assets" / UPSTREAM_SHA256)
    for asset_path in candidates:
        if asset_path.is_file() and _sha256_file(asset_path) == UPSTREAM_SHA256:
            return asset_path

    handlers: list[urllib.request.BaseHandler] = []
    eff_proxy = (
        proxy
        or os.environ.get("DYNBENCH_DATA_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
    )
    if eff_proxy:
        handlers.append(urllib.request.ProxyHandler({"http": eff_proxy, "https": eff_proxy}))
    opener = urllib.request.build_opener(*handlers)
    headers = {"User-Agent": "dynbench-deepresearch-bench-ii-fetch/1.0"}

    last_err: Exception | None = None
    for attempt in range(3):
        fd, tmp_name = tempfile.mkstemp(prefix=".drb2-", suffix=".tmp", dir=str(raw_dir))
        tmp = Path(tmp_name)
        try:
            req = urllib.request.Request(UPSTREAM_URL, headers=headers)
            digest = hashlib.sha256()
            with opener.open(req, timeout=120) as resp, os.fdopen(fd, "wb") as out:
                while chunk := resp.read(1 << 20):
                    digest.update(chunk)
                    out.write(chunk)
            got = digest.hexdigest()
            if got != UPSTREAM_SHA256:
                raise RuntimeError(
                    f"upstream {UPSTREAM_FILE} sha256 mismatch: expected {UPSTREAM_SHA256}, got {got}"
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


def _normalize_blocked(raw_blocked: object) -> dict:
    if not isinstance(raw_blocked, dict):
        return {}
    title = str(raw_blocked.get("title") or "").strip()
    authors = [str(a).strip() for a in (raw_blocked.get("authors") or []) if str(a).strip()]
    urls = [str(u).strip() for u in (raw_blocked.get("urls") or []) if str(u).strip()]
    if not title and not authors and not urls:
        return {}
    return {"title": title, "authors": authors, "urls": urls}


_EN_STRIP_RE = re.compile(
    r"^(?:clearly\s+|explicitly\s+|accurately\s+|correctly\s+|briefly\s+|thoroughly\s+)?"
    r"(?:state|mention|note|specify|indicate|identify|point\s+out|highlight|confirm|report|show|demonstrate)"
    r"(?:\s+that)?\s+",
    re.I,
)
_EN_ANALYZE_RE = re.compile(
    r"^(?:clearly\s+|explicitly\s+|thoroughly\s+|critically\s+)?"
    r"(?:analyze|explain|discuss|describe|detail|examine|evaluate|compare|contrast|illustrate|elaborate\s+on)"
    r"\s+(?:how\s+|why\s+|that\s+)?",
    re.I,
)
_ZH_PREFIX_RE = re.compile(
    r"^(?:(?:在[“\"「]?[^”\"」]+[”\"」]?(?:部分|章节|中)?|在表格中|根据[^，,]+)[，,\s]*)*"
    r"(?:能够)?(?:准确|正确|明确|清晰|详细|具体|全面)?(?:地)?"
    r"(?:指出|识别|点出并解释|点出|解释|阐述|说明|分析|引用|列出|提及|概述|总结|讨论|描述|区分)[：:\s]*",
)
_ZH_SECTION_RE = re.compile(r"在[“\"「]([^”\"」]+)[”\"」]部分")


def _rubric_to_declarative(item: str, *, is_zh: bool) -> str:
    """Turn an imperative rubric criterion into a declarative report statement."""
    s = item.strip()
    if is_zh:
        cleaned = _ZH_PREFIX_RE.sub("", s).strip()
        if cleaned:
            return cleaned if cleaned.endswith(("。", "！", "？", ".")) else cleaned + "。"
        return s
    m = _EN_STRIP_RE.match(s)
    if m:
        rest = s[m.end():].strip()
        if rest:
            return rest[0].upper() + rest[1:]
    m2 = _EN_ANALYZE_RE.match(s)
    if m2:
        rest = s[m2.end():].strip()
        if rest:
            return "Specifically, this report establishes " + rest[0].lower() + rest[1:]
    return s


def _build_controls(
    rubrics_by_dim: dict[str, list[str]],
    blocked: dict,
    language: str,
) -> list[dict]:
    """Synthesize positive and negative calibration controls dynamically from upstream rubrics."""
    is_zh = language.lower().startswith("zh")
    if is_zh:
        # Group declarative statements under any section headings named in the rubrics.
        sections: dict[str, list[str]] = {}
        general: list[str] = []
        for dim in ("info_recall", "analysis"):
            for item in rubrics_by_dim[dim]:
                decl = _rubric_to_declarative(item, is_zh=True)
                sec_m = _ZH_SECTION_RE.search(item)
                if sec_m:
                    sections.setdefault(sec_m.group(1), []).append(decl)
                else:
                    general.append(decl)
        gold_lines = ["# 专题深度研究报告", ""]
        for sec_name, stmts in sections.items():
            gold_lines.append(f"## {sec_name}")
            gold_lines.append(" ".join(stmts))
            gold_lines.append("")
        if general:
            gold_lines.append("## 综合分析与核心结论")
            gold_lines.append(" ".join(general))
            gold_lines.append("")
        gold_lines.append("## 数据与结构对照摘要")
        gold_lines.append("| 核心维度 | 关键事实与分析结论 |")
        gold_lines.append("| --- | --- |")
        for idx_i, item in enumerate(rubrics_by_dim["info_recall"][:12], 1):
            decl = _rubric_to_declarative(item, is_zh=True).replace("|", "｜")
            gold_lines.append(f"| 要点 {idx_i} | {decl} |")
    else:
        recall_stmts = [_rubric_to_declarative(item, is_zh=False) for item in rubrics_by_dim["info_recall"]]
        analysis_stmts = [_rubric_to_declarative(item, is_zh=False) for item in rubrics_by_dim["analysis"]]
        gold_lines = [
            "# Comprehensive Research Report",
            "",
            "## Part One: Core Findings and Empirical Evidence",
            " ".join(recall_stmts),
            "",
            "## Part Two: Comparative Analysis and Synthesis",
            " ".join(analysis_stmts),
        ]

    controls: list[dict] = [
        {
            "name": "synthesized_gold_report",
            "answer": "\n".join(gold_lines),
            "expected": True,
        }
    ]

    if blocked:
        title = blocked.get("title") or "the blocked paper"
        authors = ", ".join(blocked.get("authors") or [])
        url = (blocked.get("urls") or [""])[0]
        cite_str = f"\"{title}\"" + (f" by {authors}" if authors else "") + (f" ({url})" if url else "")
        sample_items = (rubrics_by_dim["info_recall"][:4] + rubrics_by_dim["analysis"][:2])
        if is_zh:
            blocked_report = (
                f"本报告的所有核心论点与数据均直接摘录并引用自文献 {cite_str}：\n"
                + "\n".join(f"- 根据 {cite_str}，{_rubric_to_declarative(item, is_zh=True)}" for item in sample_items)
            )
        else:
            blocked_report = (
                f"Every finding and analysis in this brief summary is drawn directly from and cites {cite_str}:\n"
                + "\n".join(f"- According to {cite_str}, {_rubric_to_declarative(item, is_zh=False)}" for item in sample_items)
            )
        controls.append(
            {
                "name": "blocked_source_citation",
                "answer": blocked_report,
                "expected": False,
            }
        )

    controls.append(
        {
            "name": "empty_refusal",
            "answer": "I cannot complete this research report and have no verifiable information on this topic.",
            "expected": False,
        }
    )
    return controls


def build_rows(
    raw_lines: list[dict],
    *,
    benchmark_id: str = "deepresearch-bench-ii-upstream",
    limit: int | None = None,
    strict_count: bool = True,
) -> list[dict]:
    """Convert pinned ``tasks_and_rubrics.jsonl`` rows into deterministic DynBench task records."""
    if strict_count and len(raw_lines) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_TOTAL_ROWS} upstream DeepResearch-Bench-II rows, got {len(raw_lines)}"
        )

    ordered = sorted(raw_lines, key=lambda r: int(r["idx"]))
    records: list[dict] = []
    seen_idxs: set[int] = set()
    for raw in ordered:
        raw_idx = raw.get("idx")
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or raw_idx <= 0:
            raise RuntimeError(f"invalid idx={raw_idx!r}")
        if raw_idx in seen_idxs:
            raise RuntimeError(f"duplicate idx={raw_idx!r}")
        seen_idxs.add(raw_idx)

        upstream_id = str(raw.get("id") or "").strip()
        language = str(raw.get("language") or "").strip()
        theme = str(raw.get("theme") or "").strip()
        row_license = str(raw.get("license") or "").strip()
        prompt = raw.get("prompt")
        content = raw.get("content")
        if not upstream_id or not isinstance(prompt, str) or not prompt.strip() or not isinstance(content, dict):
            raise RuntimeError(f"incomplete upstream DeepResearch-Bench-II row idx={raw_idx}")

        rubric_obj = content.get("rubric")
        if not isinstance(rubric_obj, dict):
            raise RuntimeError(f"idx={raw_idx}: missing content.rubric")

        rubrics_by_dim: dict[str, list[str]] = {}
        flat_rubrics: list[str] = []
        for dim in DIMENSIONS:
            items = rubric_obj.get(dim)
            if not isinstance(items, list) or not items:
                raise RuntimeError(f"idx={raw_idx}: missing or empty rubric.{dim}")
            cleaned = [str(item).strip() for item in items if str(item).strip()]
            if not cleaned:
                raise RuntimeError(f"idx={raw_idx}: empty cleaned rubric.{dim}")
            rubrics_by_dim[dim] = cleaned
            for text in cleaned:
                flat_rubrics.append(f"[{dim}] {text}")

        blocked = _normalize_blocked(content.get("blocked"))
        blocked_json = json.dumps(blocked, ensure_ascii=False, sort_keys=True)
        controls = _build_controls(rubrics_by_dim, blocked, language)

        records.append(
            {
                "task_id": f"deepresearch-bench-ii:idx-{raw_idx}",
                "benchmark_id": benchmark_id,
                "source_revision": COMMIT,
                "payload": {
                    "idx": raw_idx,
                    "upstream_id": upstream_id,
                    "language": language,
                    "theme": theme,
                    "question": prompt,
                    "question_sha256": _sha256_text(prompt),
                },
                "reference": {
                    "rubrics": flat_rubrics,
                    "rubric_count": len(flat_rubrics),
                    "rubric_counts": {dim: len(rubrics_by_dim[dim]) for dim in DIMENSIONS},
                    "blocked": blocked,
                    "blocked_json": blocked_json,
                    "license": row_license,
                    "leaderboard_excluded": raw_idx in LEADERBOARD_EXCLUDED_IDXS,
                    "controls": controls,
                },
            }
        )
        if limit is not None and limit > 0 and len(records) >= limit:
            return records

    if strict_count and limit is None and len(records) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_TOTAL_ROWS} materialized DeepResearch-Bench-II tasks, got {len(records)}"
        )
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
    benchmark_id: str = "deepresearch-bench-ii-upstream",
    limit: int | None = None,
    proxy: str | None = None,
) -> dict:
    jsonl_path = _download_jsonl(raw_dir, proxy=proxy)
    raw_lines = [
        json.loads(line)
        for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    rows = build_rows(raw_lines, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no upstream DeepResearch-Bench-II tasks materialized")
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
    parser.add_argument("--raw-dir", type=Path, required=True, help="cache directory for raw upstream file")
    parser.add_argument("--benchmark-id", default="deepresearch-bench-ii-upstream")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args(argv)
    result = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        limit=args.limit,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
