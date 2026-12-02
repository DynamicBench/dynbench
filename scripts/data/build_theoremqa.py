"""Build benchmarks/theoremqa-upstream/ from the pinned TheoremQA parquet (TIGER-Lab/TheoremQA, MIT).

Usage: python scripts/data/build_theoremqa.py <path to data/test-00000-of-00001.parquet>

The file is checked against its pinned sha256 before a row is read. The slice is every text-only row
(``Picture`` empty: 747 of 800) in upstream order, task id = upstream row index. It uses the intake
converter's own row selection and field reading (``dynbench.intake.mapping``), so it is byte-identical to
what ``dynbench intake run --mapping`` stages for the same mapping, except for the benchmark id.

Grading is the ``judge-qa`` kind with SimpleQA's grader template. This differs from TheoremQA's own grader
(typed comparison, 4% relative tolerance on numbers), which no existing kind implements; see ``notes``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.core.io import file_digest  # noqa: E402
from dynbench.intake.inspect import plain, read_rows  # noqa: E402
from dynbench.intake.mapping import read, select  # noqa: E402

BENCHMARK_ID = "theoremqa-upstream"
SOURCE = {"dataset": "https://huggingface.co/datasets/TIGER-Lab/TheoremQA",
          "revision": "a340b1782960a712843aae3ed25f1e013cc008a5",
          "file": "data/test-00000-of-00001.parquet",
          "sha256": "9004a864ce2e392be6ded23ed8487fd6f37a564bca1910cd2928a8e8be0ed1ad",
          "license": "mit", "split": "test (the only split)"}
MAPPING = {"task_kind": "judge-qa", "file": SOURCE["file"], "id_field": None,
           "payload": {"question": {"field": "Question"}},
           "reference": {"answer": {"field": "Answer"}, "answer_type": {"field": "Answer_type"}},
           "filter": [{"field": "Picture", "present": False}],
           "selection": {"strategy": "first", "rows": 800}}
NOTES = [
    "53 of 800 upstream rows need a picture (Picture field set); they are left out: no existing kind sends images "
    "for an open-ended answer (mcq-image needs options, and only 2 of the 53 are option questions).",
    "Grading: the judge-qa kind with SimpleQA's grader template (numbers must be right to the gold's last "
    "significant figure). TheoremQA's own grader compares typed answers with a 4% relative tolerance; a typed "
    "rule kind would be closer to upstream and needs shared code (a new kind).",
    "reference.answer_type is kept for analysis; the judge prompt does not use it.",
]


def build(path: Path) -> tuple[list[dict], dict]:
    if file_digest(path) != SOURCE["sha256"]:
        raise ValueError(f"{path} does not match the pinned sha256 {SOURCE['sha256']}")
    records = []
    for upstream, row in select(read_rows(path, SOURCE["file"]), MAPPING):
        payload = {k: read(row, s) for k, s in MAPPING["payload"].items()}
        reference = {k: read(row, s) for k, s in MAPPING["reference"].items()}
        if any(v in (None, "") for v in (*payload.values(), *reference.values())):
            raise ValueError(f"row {upstream}: empty value")
        records.append({"task_id": f"{BENCHMARK_ID}:{upstream}", "benchmark_id": BENCHMARK_ID,
                        "source_revision": SOURCE["revision"], "payload": plain(payload),
                        "reference": plain(reference)})
    selection = {"strategy": "first", "rule": "every row whose Picture field is empty, in upstream order; "
                 "task id suffix = upstream row index", "filter": MAPPING["filter"], "rows": len(records)}
    return records, selection


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("parquet", type=Path)
    args = parser.parse_args()
    records, selection = build(args.parquet)
    out = ROOT / "benchmarks" / BENCHMARK_ID
    out.mkdir(parents=True, exist_ok=True)
    (out / "tasks.jsonl").write_text("".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n"
                                             for r in records), encoding="utf-8")
    source = {"benchmark_id": BENCHMARK_ID, **SOURCE, "selection": selection, "mapping": MAPPING,
              "notes": NOTES, "converted_by": "scripts/data/build_theoremqa.py",
              "tasks_sha256": file_digest(out / "tasks.jsonl"), "task_count": len(records)}
    (out / "source.json").write_text(json.dumps(source, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                                     encoding="utf-8")
    print(json.dumps({"benchmark_id": BENCHMARK_ID, "tasks": len(records)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
