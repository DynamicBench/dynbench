"""Build the second batch of hash-pinned upstream slices (QA, math, instructions, code, images).

Every input file is checked against its pinned content sha256 before a row is
read. Selection is deterministic: rows are ordered by the sha256 of their
upstream id and the first N kept, so a rebuild from the same files is
byte-identical. References stay outside ``payload``; MMMU-Pro images stay out
of the repository and are pinned by sha256 (``bench prepare`` fetches them).
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.benchmarks.kinds.instructions import CHECKERS, follows  # noqa: E402
from dynbench.benchmarks.kinds.latex import extract_latex, latex_equal  # noqa: E402
from dynbench.core.io import file_digest  # noqa: E402

sys.path.insert(0, str(ROOT / "scripts/data"))
from build_upstream_slices import write  # noqa: E402

HF = "https://huggingface.co/datasets/"
SOURCES = {
    "supergpqa": {"dataset": HF + "m-a-p/SuperGPQA", "revision": "4430d4458112c7d4497fdcf94d7cc223313d6acf",
                  "file": "SuperGPQA-all.jsonl",
                  "sha256": "28b998e70205ee95e540317b5adc06a06552a3961fb50b153df126b833f7a910",
                  "license": "ODC-BY", "split": "train (the only split)"},
    "aime2025": {"dataset": HF + "MathArena/aime_2025", "revision": "c94da77eb22bbd6439e62a323bec18493a421302",
                 "file": "data/train-00000-of-00001.parquet",
                 "sha256": "9f9066ff48ad2e31f9bf1b1ac6d5e80693195f987985f2859f89dd25ffa51c2d",
                 "license": "CC-BY-NC-SA-4.0 (non-commercial)", "split": "train (the only split)"},
    # Plain git files, not LFS: the observer sees their git blob id, the builder checks content.
    "math500": {"dataset": HF + "HuggingFaceH4/MATH-500", "revision": "6e4ed1a2a79af7d8630a6b768ec859cb5af4d3be",
                "file": "test.jsonl", "files": {"test.jsonl": "git-blob:2376b9a194b46c0790e197c91b7249e5f88ac09b"},
                "content_sha256": "35dc41080a3680858b27fa7e0533d2d547825316fc5dafe5d316f4ccc5a06132",
                "license": "MIT (hendrycks/math, via PRM800K; the dataset card states none)", "split": "test"},
    "ifeval": {"dataset": HF + "google/IFEval", "revision": "966cd89545d6b6acfd7638bc708b98261ca58e84",
               "file": "ifeval_input_data.jsonl",
               "files": {"ifeval_input_data.jsonl": "git-blob:7c875005c09550bc3fd94c7f42867f78490bc554"},
               "content_sha256": "6a85310ca8ce15eff755aa08a3a4ff931c7e273e7515ebb3c492ea85fd8288f2",
               "license": "Apache-2.0", "split": "train (the only split)"},
    "humanevalplus": {"dataset": HF + "evalplus/humanevalplus", "revision": "d32357cf319e50e9c8d8dab5ea876c72b0fd321b",
                      "file": "test.jsonl",
                      "sha256": "908377f1daf28dcb36846db73a5662b2e05a9907407c2696c89ad9d3b0b04492",
                      "license": "Apache-2.0", "split": "test"},
    "mmmu-pro": {"dataset": HF + "MMMU/MMMU_Pro", "revision": "0d7426df4ccb3d8704a992fe6850abee7c262127",
                 "file": "standard (10 options)/test-00000-of-00002.parquet",
                 "sha256": "1a4e66a232e89fd3f3b4cb8090ca429c046b0cd00c8171a8c38b31ad518ea957",
                 "license": "Apache-2.0 (questions; images are not redistributed here)",
                 "split": "test, standard (10 options), shard 0 of 2"},
}
MAX_TEST_BYTES = 20_000  # the grader's payload budget; longer HumanEval+ test files are left out
# Tasks the grader cannot judge even with the upstream solution (found by the canonical_solution control).
HUMANEVAL_SKIP = {"HumanEval/130": "returns ~10^6 floats per call, over the grader's 16 MiB value budget"}


def checked(path: Path, name: str) -> Path:
    expected = SOURCES[name].get("content_sha256") or SOURCES[name]["sha256"]
    if file_digest(path) != expected:
        raise ValueError(f"{path} does not match the pinned sha256 for {name}")
    return path


def jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def listed(value):
    return ast.literal_eval(value) if isinstance(value, str) else list(value)


def by_hash(rows: list[dict], key) -> list[dict]:
    return sorted(rows, key=lambda r: hashlib.sha256(str(key(r)).encode()).hexdigest())


def record(benchmark_id: str, name: str, task_id: str, payload: dict, reference: dict) -> dict:
    return {"task_id": task_id, "benchmark_id": benchmark_id, "source_revision": SOURCES[name]["revision"],
            "payload": payload, "reference": reference}


def source(benchmark_id: str, name: str, selection: dict, **extra) -> dict:
    return {"benchmark_id": benchmark_id, **SOURCES[name], "selection": selection, **extra}


def supergpqa(path: Path, per_difficulty: int) -> tuple[list, dict]:
    rows = by_hash(jsonl(checked(path, "supergpqa")), lambda r: r["uuid"])
    chosen = []
    for level in ("easy", "middle", "hard"):
        chosen += [r for r in rows if r["difficulty"] == level][:per_difficulty]
    out = [record("supergpqa-upstream", "supergpqa", f"supergpqa:{r['uuid']}",
                  {"question": r["question"], "options": listed(r["options"]), "discipline": r["discipline"],
                   "field": r["field"], "difficulty": r["difficulty"]},
                  {"answer": r["answer_letter"]}) for r in chosen]
    for r, task in zip(chosen, out):
        options = task["payload"]["options"]
        if not 2 <= len(options) <= 10 or options[ord(r["answer_letter"]) - 65] != r["answer"]:
            raise ValueError(f"SuperGPQA {r['uuid']}: answer letter does not point at the answer text")
    return out, {"strategy": "sha256(uuid) order, first rows per difficulty", "per_difficulty": per_difficulty,
                 "difficulties": ["easy", "middle", "hard"]}


def aime2025(path: Path) -> tuple[list, dict]:
    import pyarrow.parquet as pq
    rows = pq.read_table(checked(path, "aime2025")).to_pylist()
    out = [record("aime2025-upstream", "aime2025", f"aime2025:{r['problem_idx']}", {"question": r["problem"]},
                  {"answer": str(int(r["answer"]))}) for r in sorted(rows, key=lambda r: int(r["problem_idx"]))]
    return out, {"strategy": "all rows", "rows": len(out)}


def math500(path: Path, limit: int) -> tuple[list, dict]:
    out, dropped = [], []
    for r in by_hash(jsonl(checked(path, "math500")), lambda r: r["unique_id"]):
        if len(out) == limit:
            break
        # The grader is conservative; keep only tasks whose own worked solution it scores correct.
        if not latex_equal(extract_latex(r["solution"]), r["answer"]) or latex_equal(r["answer"] + "9", r["answer"]):
            dropped.append(r["unique_id"])
            continue
        out.append(record("math500-upstream", "math500", f"math500:{r['unique_id']}", {"question": r["problem"],
                          "subject": r["subject"], "level": int(r["level"])},
                          {"answer": r["answer"], "solution": r["solution"]}))
    return out, {"strategy": "sha256(unique_id) order, first rows whose upstream solution grades correct",
                 "rows": len(out), "skipped_unverifiable": dropped}


def ifeval(path: Path, limit: int) -> tuple[list, dict]:
    out, skipped = [], 0
    for r in by_hash(jsonl(checked(path, "ifeval")), lambda r: r["key"]):
        ids, kwargs = listed(r["instruction_id_list"]), listed(r["kwargs"])
        if any(i not in CHECKERS for i in ids):
            skipped += 1
            continue
        if len(out) == limit:
            continue
        for i, kw in zip(ids, kwargs):
            follows(i, "x", r["prompt"], kw)  # raises TypeError if upstream kwargs drift from the checkers
        out.append(record("ifeval-upstream", "ifeval", f"ifeval:{r['key']}", {"prompt": r["prompt"]},
                          {"instruction_id_list": ids, "kwargs": kwargs}))
    return out, {"strategy": "sha256(key) order, first prompts whose instructions are all supported",
                 "rows": len(out), "prompts_with_unsupported_instructions": skipped}


def humanevalplus(path: Path) -> tuple[list, dict]:
    rows = jsonl(checked(path, "humanevalplus"))
    chosen = [r for r in rows if len(r["test"].encode()) < MAX_TEST_BYTES and r["task_id"] not in HUMANEVAL_SKIP]
    out = [record("humanevalplus-upstream", "humanevalplus", f"humanevalplus:{r['task_id']}",
                  {"prompt": r["prompt"], "entry_point": r["entry_point"]},
                  {"test": r["test"], "entry_point": r["entry_point"], "canonical_solution": r["canonical_solution"]})
           for r in chosen]
    return out, {"strategy": f"every task whose upstream test file is under {MAX_TEST_BYTES} bytes",
                 "rows": len(out), "upstream_rows": len(rows), "skipped_ungradable": HUMANEVAL_SKIP}


def image_format(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "png"
    if data.startswith(b"\xff\xd8"):
        return "jpeg"
    raise ValueError("unknown image format")


def mmmu_pro(path: Path, limit: int) -> tuple[list, dict]:
    import pyarrow.parquet as pq
    table = pq.read_table(checked(path, "mmmu-pro"))
    rows = by_hash(table.to_pylist(), lambda r: r["id"])
    out, too_many = [], []
    for r in rows:
        if len(out) == limit:
            break
        options = listed(r["options"])
        if len(options) > 10:  # the final-letter grader reads A-J
            too_many.append(r["id"])
            continue
        images = [{"sha256": hashlib.sha256(r[f"image_{n}"]["bytes"]).hexdigest(), "label": n,
                   "format": image_format(r[f"image_{n}"]["bytes"])} for n in range(1, 8) if r[f"image_{n}"]]
        if not images or r["answer"] not in [chr(65 + i) for i in range(len(options))]:
            raise ValueError(f"MMMU-Pro {r['id']}: no images or answer outside the options")
        out.append(record("mmmu-pro-upstream", "mmmu-pro", f"mmmu-pro:{r['id']}",
                          {"question": r["question"], "options": options, "images": images, "upstream_id": r["id"],
                           "subject": r["subject"]}, {"answer": r["answer"]}))
    return out, {"strategy": "sha256(id) order, first rows with at most 10 options", "rows": len(out),
                 "upstream_rows": len(rows), "skipped_over_10_options": too_many}


def main() -> int:
    parser = argparse.ArgumentParser()
    for name in SOURCES:
        parser.add_argument(f"--{name}", type=Path, required=True, help=f"local copy of the pinned {name} file")
    # Slice sizes. Selection is a fixed order, so a larger size keeps the smaller slice as its prefix.
    parser.add_argument("--supergpqa-per-difficulty", type=int, default=20)
    parser.add_argument("--math500-rows", type=int, default=50)
    parser.add_argument("--ifeval-rows", type=int, default=60)
    parser.add_argument("--mmmu-pro-rows", type=int, default=30)
    args = parser.parse_args()
    built = {
        "supergpqa-upstream": ("supergpqa", *supergpqa(args.supergpqa, args.supergpqa_per_difficulty)),
        "aime2025-upstream": ("aime2025", *aime2025(args.aime2025)),
        "math500-upstream": ("math500", *math500(args.math500, args.math500_rows)),
        "ifeval-upstream": ("ifeval", *ifeval(args.ifeval, args.ifeval_rows)),
        "humanevalplus-upstream": ("humanevalplus", *humanevalplus(args.humanevalplus)),
        "mmmu-pro-upstream": ("mmmu-pro", *mmmu_pro(args.mmmu_pro, args.mmmu_pro_rows)),
    }
    extra = {"humanevalplus-upstream": {"prompt_protocol": "HumanEval prompt; HumanEval+ tests and solution withheld"},
             "mmmu-pro-upstream": {"prompt_protocol": "question, lettered options, then each image labelled [image N]"}}
    for benchmark_id, (name, records, selection) in built.items():
        write(benchmark_id, records, source(benchmark_id, name, selection, **extra.get(benchmark_id, {})))
    print(json.dumps({k: len(v[1]) for k, v in built.items()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
