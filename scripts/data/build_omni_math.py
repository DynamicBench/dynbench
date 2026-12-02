"""Build the omni-math-upstream slice (Omni-MATH, KbsdJames/Omni-MATH on Hugging Face).

Found through ``dynbench intake`` (candidate ``hf-kbsdjames-omni-math``): the intake agent proposed a
``math-expr`` mapping (question <- problem, answer <- answer, rows with an answer, sha256 order of the row
index). This script reproduces that mapping and adds the part a declarative mapping cannot express: only rows
whose gold answer the ``math-expr`` grader can compare with a model's answer are kept.

Upstream grades with a GPT-4 judge (Omni-Judge); ``math-expr`` grades by string rules plus math-verify. So
the slice keeps closed-form answers only, and every rule below is a reason a correct model answer could
otherwise be graded wrong:

* ``no_answer``: the answer field is empty (9 rows upstream);
* ``figure``: the problem refers to a figure / diagram that the text-only row does not carry;
* ``prose_answer``: the gold contains words (``\\text``, ``or``, ``and``, words of 4+ letters), ellipses,
  ``\\underbrace``, inequalities or quantifiers: answers a judge reads, not a rule;
* ``equation``: the gold is an equation the string rules would compare literally (more than one ``=``, or
  a left side longer than 2 characters, e.g. ``f(n) = n``; ``M=\\frac{..}{..}`` is kept, the rules drop ``M=``);
* ``unparsed_answer``: math-verify cannot parse the gold, so only an exact string match could pass;
* ``controls``: the ``math-expr`` controls fail on the row (gold, boxed gold, inline-math gold accepted;
  wrong answer and missing final line rejected).

Usage (the file is the intake's pinned copy or a download of the pinned revision; its sha256 is checked)::

    PYTHONPATH=src python scripts/data/build_omni_math.py --file <test.jsonl>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from dynbench.benchmarks.kinds.latex import MathExpression  # noqa: E402
from dynbench.core.io import file_digest  # noqa: E402


def write(name: str, records: list[dict], source: dict) -> None:
    out = ROOT / "benchmarks" / name
    out.mkdir(parents=True, exist_ok=True)
    (out / "tasks.jsonl").write_text("".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n"
                                             for r in records), encoding="utf-8")
    (out / "source.json").write_text(json.dumps({**source, "tasks_sha256": file_digest(out / "tasks.jsonl"),
                                                 "task_count": len(records)}, indent=2, sort_keys=True) + "\n",
                                     encoding="utf-8")

BENCHMARK_ID = "omni-math-upstream"
ROWS = 100
SOURCE = {"dataset": "https://huggingface.co/datasets/KbsdJames/Omni-MATH",
          "revision": "40ba231d8f16e29ecd40e6407e2c8640145a8f62",
          "file": "test.jsonl", "files": {"test.jsonl": "git-blob:1a9d46a3a2b52992b010152e8e090f5fb7e7cb4a"},
          "sha256": "7c87be8ee41ac7c7a597ef5a5500e84bd2b639a85a06db3da7f69bf9a32ef168",
          "split": "test (the only split)", "license": "Apache-2.0 (dataset card)",
          "upstream_rows": 4428}

FIGURE = re.compile(r"\b(figure|diagram|picture|pictured|image|shown (below|above|in the|here|on the right|"
                    r"on the left|at right|at left)|as shown|marked with)\b", re.I)
PROSE = {"text": r"\\(text|mbox|textbf|mathrm\{[a-z]{3,})", "conjunction": r"\bor\b|\band\b",
         "ellipsis": r"\\(dots|ldots|cdots)|\.\.\.", "underbrace": r"\\underbrace",
         "inequality": r"\\(le|ge|leq|geq|neq)\b|[<>]", "quantifier": r"\\in\b|\\forall|\\exists",
         "word": r"(?<!\\)\b[A-Za-z]{4,}\b"}


def equation(answer: str) -> bool:
    sides = answer.replace(" ", "").split("=")
    return len(sides) > 2 or (len(sides) == 2 and len(sides[0]) > 2)


def parses(answer: str) -> bool:
    from math_verify import parse
    try:
        return bool(parse("$" + answer + "$", parsing_timeout=None))
    except Exception:  # noqa: BLE001 - any parser failure means "not parseable"
        return False


def controls_pass(kind: MathExpression, task_id: str, answer: str) -> bool:
    record = SimpleNamespace(task=SimpleNamespace(task_id=task_id), reference={"answer": answer})
    return all(row["ok"] for row in kind.controls(None, {}, [record]))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", type=Path, required=True, help="pinned test.jsonl")
    args = parser.parse_args()
    if file_digest(args.file) != SOURCE["sha256"]:
        raise SystemExit(f"{args.file} does not match the pinned sha256")
    rows = [json.loads(line) for line in args.file.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(rows) != SOURCE["upstream_rows"]:
        raise SystemExit(f"expected {SOURCE['upstream_rows']} rows, found {len(rows)}")
    order = sorted(range(len(rows)), key=lambda i: hashlib.sha256(str(i).encode()).hexdigest())
    kind = MathExpression()
    records, dropped, scanned = [], Counter(), 0
    for index in order:
        if len(records) == ROWS:
            break
        scanned += 1
        row = rows[index]
        answer = (row.get("answer") or "").strip()
        if not answer:
            dropped["no_answer"] += 1
        elif FIGURE.search(row["problem"]):
            dropped["figure"] += 1
        elif any(re.search(p, answer) for p in PROSE.values()):
            dropped["prose_answer"] += 1
        elif equation(answer):
            dropped["equation"] += 1
        elif not parses(answer):
            dropped["unparsed_answer"] += 1
        elif not controls_pass(kind, f"omni-math:{index}", answer):
            dropped["controls"] += 1
        else:
            records.append({"task_id": f"omni-math:{index}", "benchmark_id": BENCHMARK_ID,
                            "source_revision": SOURCE["revision"],
                            "payload": {"question": row["problem"].strip(), "difficulty": row["difficulty"],
                                        "domain": row.get("domain") or [], "source": row["source"]},
                            "reference": {"answer": answer}})
    selection = {"strategy": "sha256(str(row index)) order, first rows passing every rule (the intake mapping's "
                             "order and ids), task_id = omni-math:<0-based row index>",
                 "rows": len(records), "rows_scanned": scanned, "dropped": dict(sorted(dropped.items())),
                 "rules": {"figure": FIGURE.pattern, "prose_answer": PROSE,
                           "equation": "more than one '=' or a left side longer than 2 characters",
                           "unparsed_answer": "math-verify 0.9.0 parse('$' + gold + '$') is empty",
                           "controls": "math-expr controls (gold, boxed, inline-math accepted; wrong, no FINAL rejected)"},
                 "not_covered": "rows with prose / set / inequality / equation / figure answers need a judge kind "
                                "(upstream uses Omni-Judge); not onboarded here"}
    write(BENCHMARK_ID, records, {"benchmark_id": BENCHMARK_ID, **SOURCE, "selection": selection,
                                  "found_by": "dynbench intake hf-kbsdjames-omni-math (agent mapping: math-expr, "
                                              "problem -> question, answer -> answer, sha256 order)",
                                  "built_by": "scripts/data/build_omni_math.py"})
    print(json.dumps({"benchmark_id": BENCHMARK_ID, "tasks": len(records), "scanned": scanned,
                      "dropped": dict(dropped)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
