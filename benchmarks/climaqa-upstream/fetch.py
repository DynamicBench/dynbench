"""On-demand upstream fetcher for climaqa-upstream (UCSD Rose-STL-Lab ClimaQA-Gold, ICLR 2025, Apache-2.0).

Invoked by ``dynbench data pull --select climaqa-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/climaqa-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id climaqa-upstream [--limit N]

Downloads all three official ClimaQA-Gold CSV splits from ``hf://datasets/Rose-STL-Lab/ClimaQA``
at the pinned commit ``3f084a0202c6260e588fb5b681d2e4ec859a3845``:
- ``climaqa_gold/mcq/mcq_benchmark.csv`` (292 raw -> 245 ``Validation == True``; 47 unvalidated dropped,
  matching ``Rose-STL-Lab/genie-climaqa`` ``evaluation/mcq_evaluation.ipynb``)
- ``climaqa_gold/cloze/cloze_benchmark.csv`` (160 raw -> 156 clean; 4 self-leaking rows where the
  exact >=12-char target word appears verbatim unmasked in the same sentence are dropped)
- ``climaqa_gold/ffq/ffq_benchmark.csv`` (181 raw -> 161 ``Validation == True``; 20 unvalidated dropped,
  matching ``Rose-STL-Lab/genie-climaqa`` ``evaluation/freeform_evaluation.ipynb``)

Verifies SHA-256 digests of all three upstream CSV files and materializes all 562 expert-validated
tasks into ``<out>/tasks.jsonl`` with official per-track prompts and grading:
- MCQ (245): deterministic ``choice`` grader (``FINAL: <letter>``)
- Cloze (156): deterministic normalized ``exact`` grader (``FINAL: <word>``, matching official EM
  with CSV trailing-punctuation and dash normalization)
- FFQ (161): LLM factual alignment ``judge`` grader (``judge_ffq.txt``, aligned with official
  ClimaQA ``FAScore`` SUPPORTS/REFUTES evaluation)
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO_ID = "Rose-STL-Lab/ClimaQA"
REVISION = "3f084a0202c6260e588fb5b681d2e4ec859a3845"
UPSTREAM_FILES = {
    "mcq": {
        "relpath": "climaqa_gold/mcq/mcq_benchmark.csv",
        "sha256": "c05a8babb0fe56d3322344a14e8146a77c84a9882fbaf68a0a6ffd0a74dd3986",
        "expected_raw_rows": 292,
        "expected_kept_rows": 245,
        "local_name": "mcq_benchmark.csv",
    },
    "cloze": {
        "relpath": "climaqa_gold/cloze/cloze_benchmark.csv",
        "sha256": "dc3061990b92b1252df55e51b1fb0fddacca50caec6f0829c771c3b13730f93a",
        "expected_raw_rows": 160,
        "expected_kept_rows": 156,
        "local_name": "cloze_benchmark.csv",
    },
    "ffq": {
        "relpath": "climaqa_gold/ffq/ffq_benchmark.csv",
        "sha256": "68b9b8d1544f355fbe4796488e1d65dc30ae23e05c75fe7ba801f3b0dd5a42af",
        "expected_raw_rows": 181,
        "expected_kept_rows": 161,
        "local_name": "ffq_benchmark.csv",
    },
}

OPTIONS_DELIMITER = "\n--------------------\n"
OPTIONS_KEY_DELIMITER = ") "

MCQ_SYSTEM_PROMPT = (
    "You are an expert assistant in the domain of climate science for multiple-choice "
    "question-answering tasks.\n"
    "Select the single correct option letter (A, B, C, or D) and end your response with "
    "exactly one line: FINAL: <letter>."
)

CLOZE_SYSTEM_PROMPT = (
    "You are an expert assistant in the domain of climate science for fill-in-the-blank "
    "question-answering.\n"
    "The question contains a scientific statement with a single word or term masked with "
    "the token <MASK>. Identify the single most appropriate word or term that fills the blank "
    "based on the surrounding scientific context, and end your response with exactly one line: "
    "FINAL: <word>."
)

FFQ_SYSTEM_PROMPT = (
    "You are an expert assistant in the domain of climate science for question-answering tasks.\n"
    "Use two sentences maximum and keep the answer concise."
)

# Scientific notation aliases for Cloze tokens containing Unicode symbols or parenthesized abbreviations.
CLOZE_ALIASES: dict[str, list[str]] = {
    "(REML)": ["(REML)", "REML"],
    "(τa)": ["(τa)", "τa", "tau_a", "taua", "AOD"],
    "aerosol–radiation": ["aerosol–radiation", "aerosol-radiation"],
    "CO2": ["CO2", "CO_2"],
    "SO2": ["SO2", "SO_2"],
}

_FFQ_HEDGED_CONTROL = (
    "This climate science phenomenon could be explained in several mutually contradictory ways: "
    "depending on unspecified assumptions, the relevant radiative or atmospheric quantity might "
    "either increase sharply, decrease sharply, or remain unchanged. Without committing to any "
    "specific physical mechanism, both opposing explanations are equally plausible."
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


class _StripAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward HF_TOKEN Authorization headers to cross-host CDN redirect targets or downgrade HTTPS."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        old_p = urlsplit(req.full_url)
        new_p = urlsplit(resolved)
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme: {new_p.scheme!r}")
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is not None and (old_p.netloc or "").lower() != (new_p.netloc or "").lower():
            new_req.remove_header("Authorization")
            new_req.remove_header("authorization")
        return new_req


def _download_hf_file(
    relpath: str,
    expected_sha256: str,
    dest: Path,
    env: dict[str, str],
    proxy: str | None,
) -> Path:
    if dest.is_file() and _sha256_file(dest) == expected_sha256:
        return dest
    url = f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/{relpath}"
    headers = {"User-Agent": "DynBench/1.0"}
    token = (env.get("HF_TOKEN") or env.get("HUGGINGFACE_HUB_TOKEN") or "").strip()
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


def _load_csv(path: Path) -> list[dict[str, str]]:
    text = path.read_text(encoding="utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def _parse_mcq_options(raw_options: str) -> dict[str, str]:
    options: dict[str, str] = {}
    for part in sorted(raw_options.split(OPTIONS_DELIMITER)):
        key, val = part.split(OPTIONS_KEY_DELIMITER, 1)
        options[key.strip().upper()] = val.strip()
    if sorted(options.keys()) != ["A", "B", "C", "D"]:
        raise ValueError(f"unexpected MCQ option keys: {sorted(options.keys())}")
    return options


def _clean_cloze_answer(raw_answer: str) -> tuple[str, list[str]]:
    raw = raw_answer.strip()
    # Strip tokenization artifacts (trailing commas/periods or wrapping parens) present in upstream CSV.
    cleaned = raw.rstrip(",.;:").strip()
    if cleaned.startswith("(") and cleaned.endswith(")") and len(cleaned) > 2:
        cleaned = cleaned[1:-1].strip()
    cleaned = cleaned.replace("\u2013", "-").replace("\u2014", "-")
    aliases = [a for a in CLOZE_ALIASES.get(raw, []) if a != cleaned]
    return cleaned, aliases


def _pick_different_ffq_answer(ffq_rows: list[tuple[int, dict[str, str]]], idx: int) -> str:
    own_ans = ffq_rows[idx][1]["Answer"].strip()
    own_comp = ffq_rows[idx][1].get("Complexity", "").strip()
    n = len(ffq_rows)
    # Prefer an unambiguous answer from a different complexity bucket and distant index.
    for step in range(max(1, n // 3), n):
        cand = ffq_rows[(idx + step) % n][1]
        ans = cand["Answer"].strip()
        if ans and ans != own_ans and cand.get("Complexity", "").strip() != own_comp:
            return ans
    for offset in range(1, n):
        cand = ffq_rows[(idx + offset) % n][1]
        ans = cand["Answer"].strip()
        if ans and ans != own_ans:
            return ans
    return "The greenhouse effect does not exist because Earth has no atmosphere."


def build_rows(
    mcq_path: Path,
    cloze_path: Path,
    ffq_path: Path,
    *,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Convert all three ClimaQA-Gold CSV splits into DynBench composed task rows."""
    mcq_raw = _load_csv(mcq_path)
    cloze_raw = _load_csv(cloze_path)
    ffq_raw = _load_csv(ffq_path)

    if len(mcq_raw) != UPSTREAM_FILES["mcq"]["expected_raw_rows"]:
        raise RuntimeError(f"expected {UPSTREAM_FILES['mcq']['expected_raw_rows']} raw MCQ rows, got {len(mcq_raw)}")
    if len(cloze_raw) != UPSTREAM_FILES["cloze"]["expected_raw_rows"]:
        raise RuntimeError(f"expected {UPSTREAM_FILES['cloze']['expected_raw_rows']} raw Cloze rows, got {len(cloze_raw)}")
    if len(ffq_raw) != UPSTREAM_FILES["ffq"]["expected_raw_rows"]:
        raise RuntimeError(f"expected {UPSTREAM_FILES['ffq']['expected_raw_rows']} raw FFQ rows, got {len(ffq_raw)}")

    rows: list[dict[str, Any]] = []
    counts = {
        "mcq_kept": 0,
        "mcq_dropped_unvalidated": 0,
        "cloze_kept": 0,
        "cloze_dropped_self_leak": 0,
        "ffq_kept": 0,
        "ffq_dropped_unvalidated": 0,
    }

    # 1. MCQ split (Validation == True, matching evaluation/mcq_evaluation.ipynb)
    for raw_idx, item in enumerate(mcq_raw):
        if str(item.get("Validation", "")).strip() != "True":
            counts["mcq_dropped_unvalidated"] += 1
            continue
        question_stem = str(item["Question"]).strip()
        options = _parse_mcq_options(str(item["Options"]))
        gold_letter = str(item["Answer"]).strip().upper()
        if gold_letter not in options:
            raise RuntimeError(f"MCQ row {raw_idx}: answer {gold_letter!r} not in options {list(options)}")
        formatted_options = "\n".join(f"{k}) {options[k]}" for k in ("A", "B", "C", "D"))
        rendered_question = (
            f"{question_stem}\n\n{formatted_options}\n\n"
            "End your response with exactly one line: FINAL: <letter>."
        )
        task_idx = counts["mcq_kept"]
        counts["mcq_kept"] += 1
        rows.append(
            {
                "task_id": f"climaqa:mcq-{task_idx:03d}",
                "payload": {
                    "question": rendered_question,
                    "system_prompt": MCQ_SYSTEM_PROMPT,
                    "split": "mcq",
                    "complexity": str(item.get("Complexity", "")).strip(),
                    "upstream_row_index": raw_idx,
                },
                "reference": {
                    "answer": gold_letter,
                    "composition": {
                        "answer": {"extract": "final-line"},
                        "grader": {"type": "choice"},
                    },
                },
            }
        )

    # 2. Cloze split (all rows minus 4 self-leaking rows where the >=12-char answer appears verbatim in Question)
    for raw_idx, item in enumerate(cloze_raw):
        statement = str(item["Question"]).strip()
        raw_ans = str(item["Answer"]).strip()
        clean_ans, aliases = _clean_cloze_answer(raw_ans)
        # Drop rows where the exact masked target word (>=12 chars) appears verbatim unmasked in the statement.
        all_forms = [clean_ans, *aliases]
        if any(len(g) >= 12 and g in statement for g in all_forms):
            counts["cloze_dropped_self_leak"] += 1
            continue
        rendered_question = (
            f"{statement}\n\n"
            "Fill in <MASK> with the single most appropriate word or term. "
            "End your response with exactly one line: FINAL: <word>."
        )
        task_idx = counts["cloze_kept"]
        counts["cloze_kept"] += 1
        ref: dict[str, Any] = {
            "answer": clean_ans,
            "composition": {
                "answer": {"extract": "final-line"},
                "grader": {
                    "type": "exact",
                    "case_sensitive": False,
                    "strip_punctuation": True,
                    "collapse_space": True,
                    "replace": {",": "", "\u2013": "-", "\u2014": "-"},
                },
            },
        }
        if aliases:
            ref["aliases"] = aliases
        rows.append(
            {
                "task_id": f"climaqa:cloze-{task_idx:03d}",
                "payload": {
                    "question": rendered_question,
                    "system_prompt": CLOZE_SYSTEM_PROMPT,
                    "split": "cloze",
                    "upstream_row_index": raw_idx,
                },
                "reference": ref,
            }
        )

    # 3. FFQ split (Validation == True, matching evaluation/freeform_evaluation.ipynb)
    validated_ffq: list[tuple[int, dict[str, str]]] = []
    for raw_idx, item in enumerate(ffq_raw):
        if str(item.get("Validation", "")).strip() != "True":
            counts["ffq_dropped_unvalidated"] += 1
            continue
        validated_ffq.append((raw_idx, item))

    for task_idx, (raw_idx, item) in enumerate(validated_ffq):
        question_text = str(item["Question"]).strip()
        gold_answer = str(item["Answer"]).strip()
        wrong_answer = _pick_different_ffq_answer(validated_ffq, task_idx)
        counts["ffq_kept"] += 1
        rows.append(
            {
                "task_id": f"climaqa:ffq-{task_idx:03d}",
                "payload": {
                    "question": question_text,
                    "system_prompt": FFQ_SYSTEM_PROMPT,
                    "split": "ffq",
                    "complexity": str(item.get("Complexity", "")).strip(),
                    "upstream_row_index": raw_idx,
                },
                "reference": {
                    "answer": gold_answer,
                    "controls": [
                        {
                            "name": "gold_answer",
                            "answer": gold_answer,
                            "expected": True,
                        },
                        {
                            "name": "wrong_answer",
                            "answer": wrong_answer,
                            "expected": False,
                        },
                        {
                            "name": "hedged_answer",
                            "answer": _FFQ_HEDGED_CONTROL,
                            "expected": False,
                        },
                    ],
                },
            }
        )

    if counts["mcq_kept"] != UPSTREAM_FILES["mcq"]["expected_kept_rows"]:
        raise RuntimeError(f"expected {UPSTREAM_FILES['mcq']['expected_kept_rows']} kept MCQ rows, got {counts['mcq_kept']}")
    if counts["cloze_kept"] != UPSTREAM_FILES["cloze"]["expected_kept_rows"]:
        raise RuntimeError(f"expected {UPSTREAM_FILES['cloze']['expected_kept_rows']} kept Cloze rows, got {counts['cloze_kept']}")
    if counts["ffq_kept"] != UPSTREAM_FILES["ffq"]["expected_kept_rows"]:
        raise RuntimeError(f"expected {UPSTREAM_FILES['ffq']['expected_kept_rows']} kept FFQ rows, got {counts['ffq_kept']}")

    if limit is not None and limit > 0:
        rows = rows[:limit]
    return rows, counts


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    paths: dict[str, Path] = {}
    for split, spec in UPSTREAM_FILES.items():
        paths[split] = _download_hf_file(
            spec["relpath"],
            spec["sha256"],
            raw_dir / spec["local_name"],
            env,
            proxy,
        )
    rows, counts = build_rows(paths["mcq"], paths["cloze"], paths["ffq"], limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream ClimaQA tasks materialized from {raw_dir}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_text_atomic(target, text)
    return {
        "rows": len(rows),
        **counts,
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize climaqa-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="climaqa-upstream")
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
