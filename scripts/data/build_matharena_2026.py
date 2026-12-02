"""Build the 2026 MathArena competition slices (AIME 2026, HMMT February 2026).

Found by ``dynbench discover`` (Hugging Face, MathArena) on 2026-11-11 and converted the same way as
aime2025-upstream: the pinned parquet is checked against its sha256 before a row is read, every row is
kept in problem order, references stay outside ``payload``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/data"))
from build_upstream_slices import write  # noqa: E402
HF = "https://huggingface.co/datasets/"

sys.path.insert(0, str(ROOT / "src"))
from dynbench.core.io import file_digest  # noqa: E402

SOURCES = {
    "aime2026": {"dataset": HF + "MathArena/aime_2026", "revision": "d61f486805306e6e6b5913504c07763a99e1b112",
                 "file": "data/train-00000-of-00001.parquet",
                 "sha256": "ae72853349a46c5f08666feb42db2d09fb4ac4fd4768c726b29702df21c7768e",
                 "license": "CC-BY-NC-SA-4.0 (non-commercial)", "split": "train (the only split)"},
    "hmmt-feb2026": {"dataset": HF + "MathArena/hmmt_feb_2026", "revision": "589a53fe152febc0f4f99f3e561007bf8da8e664",
                     "file": "data/train-00000-of-00001.parquet",
                     "sha256": "0b66a6f02933030bec1785e1e6284eeb633bb101267418b4bc12b5091ed829cb",
                     "license": "CC-BY-NC-SA-4.0 (non-commercial)", "split": "train (the only split)"},
}


def record(benchmark_id: str, name: str, task_id: str, payload: dict, reference: dict) -> dict:
    return {"task_id": task_id, "benchmark_id": benchmark_id, "source_revision": SOURCES[name]["revision"],
            "payload": payload, "reference": reference}


def rows(path: Path, name: str) -> list[dict]:
    import pyarrow.parquet as pq
    if file_digest(path) != SOURCES[name]["sha256"]:
        raise SystemExit(f"{path} does not match the pinned sha256 for {name}")
    return sorted(pq.read_table(path).to_pylist(), key=lambda r: int(r["problem_idx"]))


def source(benchmark_id: str, name: str, count: int) -> dict:
    return {"benchmark_id": benchmark_id, **SOURCES[name], "selection": {"strategy": "all rows", "rows": count},
            "discovered_by": "dynbench discover --site huggingface --query MathArena (2026-11-11)"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--aime2026", type=Path, required=True)
    parser.add_argument("--hmmt-feb2026", type=Path, required=True)
    args = parser.parse_args()
    aime = [record("aime2026-upstream", "aime2026", f"aime2026:{r['problem_idx']}", {"question": r["problem"]},
                   {"answer": str(int(r["answer"]))}) for r in rows(args.aime2026, "aime2026")]
    hmmt = [record("hmmt-feb2026-upstream", "hmmt-feb2026", f"hmmt-feb2026:{r['problem_idx']}", {"question": r["problem"]},
                   {"answer": str(r["answer"])}) for r in rows(args.hmmt_feb2026, "hmmt-feb2026")]
    write("aime2026-upstream", aime, source("aime2026-upstream", "aime2026", len(aime)))
    write("hmmt-feb2026-upstream", hmmt, source("hmmt-feb2026-upstream", "hmmt-feb2026", len(hmmt)))
    print(json.dumps({"aime2026-upstream": len(aime), "hmmt-feb2026-upstream": len(hmmt)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
