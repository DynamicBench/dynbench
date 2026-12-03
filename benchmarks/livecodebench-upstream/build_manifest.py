"""Reproducible pointer-only manifest builder for livecodebench-upstream (LiveCodeBench v6).

Reads the 6 pinned ``livecodebench/code_generation_lite`` JSONL shards
(``test.jsonl`` .. ``test6.jsonl`` at commit ``0fe84c3912ea0c4d4a78037083943e8f0c4dd505``,
official ``release_v6`` / ``release_latest``), verifies every shard's SHA-256 digest and
decodability of all public + private test cases (using ``grader.safe_decode_tests``, never
``pickle.loads``), and writes the pointer-only manifest ``benchmarks/livecodebench-upstream/tasks.jsonl``
with ZERO raw question statements or raw test cases committed to git.

Each task row pins:
- ``payload._assets.shard`` + ``payload.question_sha256`` + ``payload.starter_code_sha256``
  for lazy on-demand prompt hydration (aligned with official ``lcb_runner/prompts/code_generation.py``);
- ``reference._assets.shard_grade`` + ``public_test_cases`` / ``private_test_cases`` / ``metadata``
  resolved lazily on demand during grading;
- deterministic positive and negative controls (from ``controls.json``) for ``certify_tasks``
  (all drawn from the smallest 128 MiB ``test6.jsonl`` shard so routine smoke and control runs
  never force a 4.5 GiB full download).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import urllib.request
from pathlib import Path

REPO_ID = "livecodebench/code_generation_lite"
REVISION = "0fe84c3912ea0c4d4a78037083943e8f0c4dd505"

# Official LiveCodeBench release_v6 (release_latest) shard pins from HF tree API.
SHARDS: list[dict[str, object]] = [
    {
        "release": "v1",
        "file": "test.jsonl",
        "size": 1252609773,
        "sha256": "2bd02b38beb48e8c46b5b9987095d999ff38cd8efc255ea5d58974317c48f63f",
    },
    {
        "release": "v2",
        "file": "test2.jsonl",
        "size": 713377060,
        "sha256": "095df7c5daf15f882c51a9deb84085cff1e073495a5dbcf95015a564d485f3a3",
    },
    {
        "release": "v3",
        "file": "test3.jsonl",
        "size": 623360766,
        "sha256": "28ed26cc83363ce3f1fe2d5fad9f8393077beb1907b167a31bd3b32f80801b79",
    },
    {
        "release": "v4",
        "file": "test4.jsonl",
        "size": 1204644685,
        "sha256": "d711138ddaebfcf5f8ec6a4283ee677298c0f5c5d374a235af92aaf0584510da",
    },
    {
        "release": "v5",
        "file": "test5.jsonl",
        "size": 557699297,
        "sha256": "7f77571c2a6df0c2a72a3277650309f67e01e0008e18117e624633df53f81214",
    },
    {
        "release": "v6",
        "file": "test6.jsonl",
        "size": 134303240,
        "sha256": "bb4c364f71921c4495a6ad15abe1a927350b720009f4933e2e71f8af0f6fd1f5",
    },
]

# Representative certify_tasks from test6.jsonl (3 stdin AtCoder + 3 functional LeetCode).
CERTIFY_ORDER = [
    "abc387_b",
    "3708",
    "abc387_a",
    "3731",
    "abc388_b",
    "3704",
]

# Verbatim official LiveCodeBench PromptConstants (LiveCodeBench/LiveCodeBench@28fef95ea8c9f7a547c8329f2cd3d32b92c1fa24).
FORMAT_WITH_STARTER_CODE = (
    "You will use the following starter code to write the solution to the problem "
    "and enclose your code within delimiters."
)
FORMAT_WITHOUT_STARTER_CODE = (
    "Read the inputs from stdin solve the problem and write the answer to stdout "
    "(do not directly test on the sample inputs). Enclose your code within delimiters "
    "as follows. Ensure that when the python program runs, it reads the inputs, runs "
    "the algorithm and writes output to STDOUT."
)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _load_safe_decoder():
    grader_path = Path(__file__).with_name("grader.py")
    spec = importlib.util.spec_from_file_location("_lcb_grader_build", grader_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.safe_decode_tests


def _ensure_shard(raw_dir: Path, shard: dict[str, object]) -> Path:
    fname = str(shard["file"])
    expected_sha = str(shard["sha256"])
    path = raw_dir / fname
    if path.is_file() and _sha256_file(path) == expected_sha:
        return path
    raw_dir.mkdir(parents=True, exist_ok=True)
    url = f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/{fname}"
    token = os.environ.get("HF_TOKEN")
    cmd = ["curl", "-fL", "-C", "-", "--retry", "5", "--retry-delay", "2", url, "-o", str(path)]
    if token:
        cmd[1:1] = ["-H", f"Authorization: Bearer {token}"]
    subprocess.run(cmd, check=True)
    got = _sha256_file(path)
    if got != expected_sha:
        raise RuntimeError(f"{fname}: sha256 mismatch (expected {expected_sha}, got {got})")
    return path


def build_tasks(
    raw_dir: Path,
    controls_by_id: dict[str, list[dict]],
    *,
    verify_tests: bool = True,
    meta_cache: dict[str, list[dict]] | None = None,
) -> tuple[list[dict], dict]:
    safe_decode_tests = _load_safe_decoder() if verify_tests else None
    all_rows: list[tuple[dict, dict]] = []
    seen_qids: set[str] = set()
    shard_stats: dict[str, dict] = {}
    platforms: dict[str, int] = {}
    difficulties: dict[str, int] = {}
    test_types: dict[str, int] = {}

    for shard in SHARDS:
        release = str(shard["release"])
        fname = str(shard["file"])
        shard_sha = str(shard["sha256"])
        shard_uri = f"hf://datasets/{REPO_ID}@{REVISION}/{fname}"

        count = 0
        stdin_count = 0
        func_count = 0

        if meta_cache and fname in meta_cache:
            parsed_entries = meta_cache[fname]
        else:
            path = _ensure_shard(raw_dir, shard)
            parsed_entries = []
            with path.open("r", encoding="utf-8") as fh:
                for row_idx, line in enumerate(fh):
                    if not line.strip():
                        continue
                    item = json.loads(line)
                    qid = str(item["question_id"]).strip()
                    question = str(item.get("question_content") or "")
                    if not question.strip():
                        raise RuntimeError(f"{fname}[{row_idx}] ({qid}): empty question_content")
                    starter = str(item.get("starter_code") or "")
                    meta_raw = item.get("metadata") or "{}"
                    meta = json.loads(meta_raw) if isinstance(meta_raw, str) else dict(meta_raw)
                    if safe_decode_tests is not None:
                        pub = safe_decode_tests(item.get("public_test_cases"))
                        priv = safe_decode_tests(item.get("private_test_cases"))
                        if len(pub) + len(priv) == 0:
                            raise RuntimeError(f"{fname}[{row_idx}] ({qid}): zero test cases")
                    parsed_entries.append({
                        "row": row_idx,
                        "question_id": qid,
                        "contest_id": str(item.get("contest_id") or ""),
                        "contest_date": str(item.get("contest_date") or ""),
                        "platform": str(item.get("platform") or ""),
                        "difficulty": str(item.get("difficulty") or ""),
                        "question_sha256": _sha256_text(question),
                        "starter_code_sha256": _sha256_text(starter),
                        "has_starter": bool(starter.strip()),
                        "has_fn": bool(meta.get("func_name")),
                    })

        for entry in parsed_entries:
            row_idx = int(entry["row"])
            qid = str(entry["question_id"]).strip()
            if not qid:
                raise RuntimeError(f"{fname}[{row_idx}]: empty question_id")
            if qid in seen_qids:
                raise RuntimeError(f"duplicate question_id across shards: {qid}")
            seen_qids.add(qid)

            has_fn = bool(entry["has_fn"])
            has_starter = bool(entry["has_starter"])
            test_type = "functional" if has_fn else "stdin"
            task_id = f"livecodebench:{qid}"
            platform = str(entry["platform"])
            difficulty = str(entry["difficulty"])
            contest_id = str(entry["contest_id"])
            contest_date = str(entry["contest_date"])

            payload = {
                "row": row_idx,
                "question_id": qid,
                "contest_id": contest_id,
                "contest_date": contest_date,
                "platform": platform,
                "difficulty": difficulty,
                "release_version": release,
                "test_type": test_type,
                "question_sha256": str(entry["question_sha256"]),
                "starter_code_sha256": str(entry["starter_code_sha256"]),
                "format_instruction": FORMAT_WITH_STARTER_CODE if has_starter else FORMAT_WITHOUT_STARTER_CODE,
                "_assets": {
                    "shard": {
                        "source": shard_uri,
                        "sha256": shard_sha,
                    }
                },
            }
            reference: dict = {
                "public_test_cases": {
                    "from": {
                        "asset": "shard",
                        "row": "payload.row",
                        "column": "public_test_cases",
                    }
                },
                "private_test_cases": {
                    "from": {
                        "asset": "shard",
                        "row": "payload.row",
                        "column": "private_test_cases",
                    }
                },
                "metadata": {
                    "from": {
                        "asset": "shard",
                        "row": "payload.row",
                        "column": "metadata",
                    }
                },
            }
            if task_id in controls_by_id:
                reference["controls"] = controls_by_id[task_id]

            sort_meta = {"qid": qid, "release": release, "row": row_idx}
            all_rows.append((sort_meta, {"task_id": task_id, "payload": payload, "reference": reference}))

            count += 1
            stdin_count += int(not has_fn)
            func_count += int(has_fn)
            platforms[platform] = platforms.get(platform, 0) + 1
            difficulties[difficulty] = difficulties.get(difficulty, 0) + 1
            test_types[test_type] = test_types.get(test_type, 0) + 1

        shard_stats[release] = {
            "file": fname,
            "sha256": shard_sha,
            "size_bytes": int(shard["size"]),
            "rows": count,
            "stdin": stdin_count,
            "functional": func_count,
        }

    # Place certify_tasks (all in test6.jsonl) first so default --limit / --controls-limit only fetches test6.jsonl.
    cert_rank = {qid: idx for idx, qid in enumerate(CERTIFY_ORDER)}
    missing_cert = [qid for qid in CERTIFY_ORDER if qid not in seen_qids]
    if missing_cert:
        raise RuntimeError(f"certify_tasks not found in upstream shards: {missing_cert}")
    release_order = {str(s["release"]): idx for idx, s in enumerate(SHARDS)}
    all_rows.sort(
        key=lambda pair: (
            0 if pair[0]["qid"] in cert_rank else 1,
            cert_rank.get(pair[0]["qid"], 999),
            release_order[pair[0]["release"]],
            pair[0]["row"],
        )
    )
    tasks = [row for _, row in all_rows]
    stats = {
        "total_rows": len(tasks),
        "platforms": dict(sorted(platforms.items())),
        "difficulties": dict(sorted(difficulties.items())),
        "test_types": dict(sorted(test_types.items())),
        "shards": shard_stats,
    }
    return tasks, stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Build pointer-only benchmarks/livecodebench-upstream/tasks.jsonl")
    parser.add_argument("--raw-dir", type=Path, required=True, help="Directory holding pinned test*.jsonl shards")
    parser.add_argument("--meta-cache", type=Path, default=None, help="Optional pre-verified shard metadata JSON")
    parser.add_argument("--controls", type=Path, default=Path(__file__).with_name("controls.json"))
    parser.add_argument("--out", type=Path, default=Path(__file__).with_name("tasks.jsonl"))
    parser.add_argument("--skip-test-decode", action="store_true", help="Skip decoding all private_test_cases")
    args = parser.parse_args()

    controls_by_id = json.loads(args.controls.read_text(encoding="utf-8"))
    meta_cache = json.loads(args.meta_cache.read_text(encoding="utf-8")) if args.meta_cache else None
    tasks, stats = build_tasks(
        args.raw_dir,
        controls_by_id,
        verify_tests=not args.skip_test_decode,
        meta_cache=meta_cache,
    )
    text = "".join(json.dumps(t, ensure_ascii=False, separators=(",", ":")) + "\n" for t in tasks)
    args.out.write_text(text, encoding="utf-8")
    summary = {
        "rows": len(tasks),
        "bytes": len(text.encode("utf-8")),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "out": str(args.out),
        "stats": stats,
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
