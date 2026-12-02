"""On-demand upstream fetcher for charxiv-upstream (CharXiv Validation Reasoning, CC-BY-SA-4.0 / Apache-2.0).

Invoked by ``dynbench data pull --select charxiv-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/charxiv-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id charxiv-upstream [--limit N]

Downloads the pinned ``val.parquet`` (1,000 human-curated scientific chart reasoning questions across
1,000 arXiv charts) directly from ``hf://datasets/princeton-nlp/CharXiv`` at commit
``f441eb632fc62f6f777830a0f47619e6e86459b0``, verifies its SHA-256 digest, and materializes
gitignored ``tasks.jsonl`` using the official prompt templates and category-specific grading rules
from ``princeton-nlp/CharXiv`` (commit ``7ebe88f78dee387691551f071abcb2b9e1a8025b``, Apache-2.0).

Images and ground-truth answers are resolved on demand from the pinned ``val.parquet`` asset by row
index with SHA-256 verification; zero raw images or dataset payloads are committed to git.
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

HF_REPO = "princeton-nlp/CharXiv"
HF_REVISION = "f441eb632fc62f6f777830a0f47619e6e86459b0"
ASSET_FILE = "val.parquet"
PARQUET_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}/{ASSET_FILE}"
PARQUET_SHA256 = "ed0613ac7d5c045ac30a63d78529217bf267218948170a2b26ec37eaeea1605d"
UPSTREAM_CODE_COMMIT = "7ebe88f78dee387691551f071abcb2b9e1a8025b"
EXPECTED_TOTAL_ROWS = 1000

# Official prompt instructions from princeton-nlp/CharXiv src/constants.py (REASONING_RESP_INST)
REASONING_RESP_INST: dict[int, str] = {
    1: (
        "{}\n"
        "* Your final answer must be grounded to some text that is explicitly written and relevant to the question in the chart.\n"
        "* If you need to answer multiple terms, separate them with commas.\n"
        "* Unless specified in the question (such as answering with a letter), you are required to answer the full names of subplots and/or labels by default."
    ),
    2: (
        "{}\n"
        "* If there are options in the question, your final answer must conform to one of the options.\n"
        "* If there are additional instructions in the question, follow them accordingly.\n"
        "* If there are neither options nor additional instructions, you are allowed to respond with a short phrase only."
    ),
    3: (
        "{}\n"
        "* Your final answer must be grounded to a number that is explicitly written and relevant to the question in the chart, even if it's an approximate value.\n"
        "* You are allowed to extract numbers within some text when needed."
    ),
    4: "{}\n{}",
}

# Official category-specific grading rules + few-shot examples from princeton-nlp/CharXiv src/constants.py
# (REASONING_GRADING_INST[1..4], without the trailing Your Turn block which lives in judge_prompt.txt).
_NUMBER_GRADING_RULES = r"""### Rules ###
* Give a score of 1 if and only if the two numbers are exactly equal in values. It's acceptable to have different notations (e.g., 0.01 and 10^-2; 1500 and 1.5e3).
* Give a score of 0 if the two numbers are different in values.

### Example 1 Starts ###
* Question: What is the value of the red curve at t=10?
* Ground Truth: 0.01
* Response: The value of the red curve at t=10 is 0.012.

{
    "extracted_answer": "0.012",
    "score": 0
}
### Example 1 Ends ###

### Example 2 Starts ###
* Question: What is the value of the blue curve at t=50?
* Ground Truth: 1500
* Response: The value of the blue curve at t=50 is 1.5e3.

{
    "extracted_answer": "1.5e3",
    "score": 1
}
### Example 2 Ends ###"""

REASONING_GRADING_RULES: dict[int, str] = {
    1: r"""### Rules ###
* Give a score of 1 if and only if the final answer and the ground truth answer are referring to the same term. It's acceptable to have different grammar or form (e.g., α and alpha; $R^2_{t,h,v,m}$ and R^2_t,h,v,m). It's also acceptable to have different orders of the terms when question asks for multiple terms.
* Give a score of 0 if any term (e.g., ACC+ and ACC; P-101 and P=101) is different between the final answer and the ground truth.

### Example 1 Starts ###
* Question: What is the name of the curve that intersects y=\lambda exactly three times?
* Ground Truth: P56962
* Response: There is only one curve that intersects y=\lambda exactly three times. The name of the curve is written as P55762.

{
    "extracted_answer": "P55762",
    "score": 0
}
### Example 1 Ends ###

### Example 2 Starts ###
* Question: What is the letter of the subplot where all bars are above 35?
* Ground Truth: (b)
* Response: The letter of the subplot where all bars are above 35 is b.

{
    "extracted_answer": "b",
    "score": 1
}
### Example 2 Ends ###""",
    2: r"""### Rules ###
* If there are predefined options in the question:
    * Give a score of 1 if the final answer matches the ground truth answer exactly.
    * Give a score of 0 if the final answer does not match the ground truth answer.
* If there are no predefined options in the question:
    * Give a score of 1 if the final answer shares the same semantic meaning with the ground truth answer (e.g., "increasing then decreasing" and "moving up then down"; "converge" and "move closer together").
    * Give a score of 0 if the final answer shares different semantic meanings from the ground truth answer (e.g., "increasing then decreasing" and "remain constant"; "converge" and "diverge").

### Example 1 Starts ###
* Question: What is the trend of the red curve between t=10 and t=25?
* Ground Truth: increasing then decreasing
* Response: The red curve is increasing between t=10 and t=25.

{
    "extracted_answer": "increasing",
    "score": 0
}
### Example 1 Ends ###

### Example 2 Starts ###
* Question: What is the interval where the blue curve achieves the maximum value among [0, 50], [50, 100], [100, 150], and [150, 200]?
* Ground Truth: [50, 100]
* Response: The interval where the blue curve achieves the maximum value is [50, 100].

{
    "extracted_answer": "[50, 100]",
    "score": 1
}
### Example 2 Ends ###""",
    3: _NUMBER_GRADING_RULES,
    4: _NUMBER_GRADING_RULES,
}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _get_number_instruction(answer: str) -> str:
    """Official CharXiv get_number_instruction from src/reasoning_utils.py."""
    base = answer.split(".")
    whole, decimal = base[0], None if len(base) == 1 else base[1]
    if whole is not None and decimal is None:
        return "* Your final answer must be an exact integer."
    if whole is not None and decimal is not None:
        return f"* Your final answer must be a number with {len(decimal)} decimal places."
    raise ValueError(f"Invalid answer for inst_category=4: {answer!r}")


def _format_reasoning_question(raw_question: str, inst_category: int, answer: str) -> str:
    """Official CharXiv build_reasoning_queries formatting from src/reasoning_utils.py."""
    if inst_category in (1, 2, 3):
        return REASONING_RESP_INST[inst_category].format(raw_question)
    if inst_category == 4:
        return REASONING_RESP_INST[4].format(raw_question, _get_number_instruction(answer))
    raise ValueError(f"Invalid CharXiv inst_category: {inst_category!r}")


def _find_cached_parquet(raw_dir: Path) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / ASSET_FILE,
        repo_root / "data" / "benchmarks" / "_assets" / PARQUET_SHA256,
        repo_root / "data" / "benchmarks" / "charxiv-upstream" / "raw" / ASSET_FILE,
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
    hf_token = (os.environ.get("HF_TOKEN") or "").strip()
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    raw_dir.mkdir(parents=True, exist_ok=True)
    target = raw_dir / ASSET_FILE
    fd, tmp_name = tempfile.mkstemp(prefix=".val.parquet.", suffix=".tmp", dir=str(raw_dir))
    tmp = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        req = urllib.request.Request(PARQUET_URL, headers=headers)
        with opener.open(req, timeout=300) as resp, os.fdopen(fd, "wb") as handle:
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


def build_rows(
    parquet_path: Path,
    *,
    benchmark_id: str = "charxiv-upstream",
    limit: int | None = None,
) -> list[dict]:
    """Read pinned ``val.parquet`` metadata columns and build all 1,000 CharXiv reasoning tasks."""
    import pyarrow.parquet as pq

    cols = [
        "figure_path",
        "original_id",
        "category",
        "year",
        "num_subplots",
        "reasoning_q",
        "reasoning_a",
        "reasoning_a_type",
        "reasoning_q_source",
    ]
    records = pq.read_table(parquet_path, columns=cols).to_pylist()
    if len(records) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(
            f"expected {EXPECTED_TOTAL_ROWS} rows in upstream {ASSET_FILE}, got {len(records)}"
        )

    rows: list[dict] = []
    for idx, raw in enumerate(records):
        figure_path = str(raw.get("figure_path") or "").strip()
        figure_id = Path(figure_path).stem if figure_path else str(idx)
        raw_question = str(raw.get("reasoning_q") or "")
        raw_answer = str(raw.get("reasoning_a") or "")
        inst_category = int(raw["reasoning_a_type"])
        qa_source = int(raw["reasoning_q_source"])
        if not raw_question.strip() or not raw_answer.strip() or inst_category not in REASONING_GRADING_RULES:
            raise RuntimeError(f"incomplete upstream CharXiv row {idx} (figure_id={figure_id!r})")

        formatted_question = _format_reasoning_question(raw_question, inst_category, raw_answer.strip())
        rows.append(
            {
                "task_id": f"charxiv:{figure_id}",
                "benchmark_id": benchmark_id,
                "source_revision": HF_REVISION,
                "payload": {
                    "row": idx,
                    "figure_id": figure_id,
                    "original_id": str(raw.get("original_id") or ""),
                    "category": str(raw.get("category") or ""),
                    "year": str(raw.get("year") or ""),
                    "num_subplots": int(raw["num_subplots"]) if raw.get("num_subplots") is not None else 1,
                    "inst_category": inst_category,
                    "qa_source": qa_source,
                    "raw_question": raw_question,
                    "question": formatted_question,
                    "question_sha256": _sha256_text(raw_question),
                },
                "reference": {
                    "answer": {
                        "from": {
                            "asset": "dataset",
                            "row": "payload.row",
                            "column": "reasoning_a",
                            "sha256": "reference.answer_sha256",
                        }
                    },
                    "answer_sha256": _sha256_text(raw_answer),
                    "inst_category": inst_category,
                    "grading_rules": REASONING_GRADING_RULES[inst_category],
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            return rows
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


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
    benchmark_id: str = "charxiv-upstream",
    limit: int | None = None,
    proxy: str | None = None,
) -> dict:
    parquet_path = _download_parquet(raw_dir, proxy=proxy)
    rows = build_rows(parquet_path, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError("no upstream CharXiv tasks materialized")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize charxiv-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="charxiv-upstream")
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
