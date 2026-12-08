"""Reproducible pointer-only manifest builder for aethercode-upstream (m-a-p/AetherCode, CC-BY-4.0).

Reads lightweight metadata columns across all 41 pinned ``v1_2024`` Parquet shards via HTTP Range requests
(avoiding the 12.74 GB full test-case download) and writes the 400-row pointer-only manifest
``benchmarks/aethercode-upstream/tasks.jsonl`` with zero raw dataset text or test cases in git.

Each row pins:
- ``payload._assets.shard`` (``columns: ["description"]``) + ``payload.question_sha256`` for model input;
- ``reference._assets.shard_grade`` (``columns: ["test_cases", "checker"]``) for lazy on-demand grading;
- per-problem official ``time_limit`` (seconds, min 2s) and ``memory_mb`` (MB, 512..2048 MB) overrides.

Upstream ``v1_2025`` (56 problems) is excluded because it is upstream's private held-out split without
public ``test_cases`` or checkers.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import math
import urllib.request
from pathlib import Path

import pyarrow.parquet as pq

REPO_ID = "m-a-p/AetherCode"
REVISION = "54cf241935630d97700addba57807ddc7bca9040"
DEFAULT_TIME_LIMIT_S = 5
DEFAULT_MEMORY_MB = 1024
CERTIFY_ORDER = [60166, 60150, 60185, 60173, 60162]

# Structurally ungradable upstream v1_2024 tasks in standalone stdin/stdout mode (16 dropped; documented in source.json):
# - 6 IOI 2024 interactive/communication/function-linked tasks whose upstream test_cases contain random 32-char IOI secret tokens
# - 8 constructive / multiple-valid-answer tasks missing an upstream special judge (checker == "")
# - 2 upstream-corrupted / missing-figure tasks (60422 mismatched Trains/Fire statement+tests; 60727 omits essential [fig-1]/[fig-2] rule tables)
EXCLUDED_V1_2024_IDS: dict[int, str] = {
    60283: "ioi_grader_harness_missing",
    60284: "ioi_grader_harness_missing",
    60285: "ioi_grader_harness_missing",
    60286: "ioi_grader_harness_missing",
    60287: "ioi_grader_harness_missing",
    60288: "ioi_grader_harness_missing",
    60366: "missing_special_judge_constructive",
    60396: "missing_special_judge_constructive",
    60674: "missing_special_judge_constructive",
    60677: "missing_special_judge_constructive",
    60678: "missing_special_judge_constructive",
    60683: "missing_special_judge_constructive",
    60684: "missing_special_judge_constructive",
    60693: "missing_special_judge_constructive",
    60422: "upstream_corrupted_statement",
    60727: "missing_essential_figures",
}

# Official per-problem floating-point tolerance comparators for the 7 v1_2024 float-output tasks
# whose upstream checker field is empty (prevents false negatives from exact string token compare).
FLOAT_COMPARE_OVERRIDES: dict[int, str] = {
    60252: "float:1e-9",
    60290: "absfloat:1e-6",
    60296: "float:1e-6",
    60477: "float:1e-9",
    60487: "absfloat:1e-3",
    60682: "float:1e-4",
    60694: "float:1e-6",
}
META_COLUMNS = [
    "id",
    "description",
    "time_limit",
    "memory_limit",
    "checker",
    "year",
    "date",
    "difficulty",
    "contest_category",
    "contest_name",
]


class _RangeFile(io.RawIOBase):
    """Minimal seekable HTTP Range reader so PyArrow reads metadata columns without downloading test_cases."""

    def __init__(self, url: str, size: int) -> None:
        self._url = url
        self._size = size
        self._pos = 0
        self._resolved: str | None = None

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self._pos = max(0, offset)
        elif whence == io.SEEK_CUR:
            self._pos = max(0, self._pos + offset)
        elif whence == io.SEEK_END:
            self._pos = max(0, self._size + offset)
        return self._pos

    def read(self, n: int = -1) -> bytes:
        if n == 0 or self._pos >= self._size:
            return b""
        end = self._size - 1 if n < 0 else min(self._size - 1, self._pos + n - 1)
        req = urllib.request.Request(
            self._resolved or self._url,
            headers={"User-Agent": "DynBench/1.0", "Range": f"bytes={self._pos}-{end}"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            if self._resolved is None:
                self._resolved = resp.geturl()
            data = resp.read()
        self._pos += len(data)
        return data

    def readinto(self, b) -> int:
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fetch_all_metadata() -> list[dict]:
    tree_url = f"https://huggingface.co/api/datasets/{REPO_ID}/tree/{REVISION}/v1_2024"
    with urllib.request.urlopen(tree_url, timeout=30) as resp:
        files = sorted(json.loads(resp.read()), key=lambda x: x["path"])

    def _one(item: dict) -> list[dict]:
        path = item["path"]
        size = int(item["size"])
        oid = (item.get("lfs") or {}).get("oid")
        if not oid:
            raise RuntimeError(f"missing LFS sha256 oid for {path}")
        url = f"https://huggingface.co/datasets/{REPO_ID}/resolve/{REVISION}/{path}"
        pf = pq.ParquetFile(_RangeFile(url, size))
        tbl = pf.read(columns=META_COLUMNS)
        out = []
        for i in range(tbl.num_rows):
            row = {c: tbl[c][i].as_py() for c in META_COLUMNS}
            row["_shard"] = path
            row["_shard_sha256"] = oid
            row["_shard_size"] = size
            row["_row_in_shard"] = i
            out.append(row)
        return out

    with ThreadPoolExecutor(max_workers=8) as pool:
        return [r for batch in pool.map(_one, files) for r in batch]


def build_tasks(meta_rows: list[dict], controls_by_id: dict[str, list[dict]]) -> list[dict]:
    if len(meta_rows) != 400:
        raise RuntimeError(f"expected 400 v1_2024 rows, got {len(meta_rows)}")
    # Place the 5 shard-0 certify_tasks first so both --controls-limit 5 and default --limit 5 touch shard 0 only.
    cert_rank = {pid: idx for idx, pid in enumerate(CERTIFY_ORDER)}
    ordered = sorted(
        meta_rows,
        key=lambda r: (
            0 if r["id"] in cert_rank else 1,
            cert_rank.get(r["id"], 999),
            r["_shard"],
            r["_row_in_shard"],
        ),
    )

    tasks: list[dict] = []
    for r in ordered:
        pid = int(r["id"])
        if pid in EXCLUDED_V1_2024_IDS:
            continue
        task_id = f"aethercode:{pid}"
        desc = r["description"] or ""
        if not desc.strip():
            raise RuntimeError(f"empty description for {task_id}")
        shard_uri = f"hf://datasets/{REPO_ID}@{REVISION}/{r['_shard']}"
        shard_sha = r["_shard_sha256"]
        tl_ms = int(r["time_limit"] or 2000)
        ml_mb = int(r["memory_limit"] or 1024)
        tl_s = max(2, min(40, math.ceil(tl_ms / 1000.0)))
        mem_mb = max(512, min(2048, ml_mb))
        has_checker = bool((r.get("checker") or "").strip())

        payload = {
            "row": int(r["_row_in_shard"]),
            "question_sha256": _sha256_text(desc),
            "time_limit_ms": tl_ms,
            "memory_limit_mb": ml_mb,
            "difficulty": str(r.get("difficulty") or ""),
            "contest_category": str(r.get("contest_category") or ""),
            "contest_name": str(r.get("contest_name") or ""),
            "year": int(r.get("year") or 2024),
            "date": str(r.get("date") or ""),
            "has_special_judge": has_checker,
            "_assets": {
                "shard": {
                    "source": shard_uri,
                    "sha256": shard_sha,
                    "columns": ["description"],
                }
            },
        }
        reference: dict = {
            "_assets": {
                "shard_grade": {
                    "source": shard_uri,
                    "sha256": shard_sha,
                    "columns": ["test_cases", "checker"],
                }
            },
            "tests": {
                "from": {
                    "asset": "shard_grade",
                    "row": "payload.row",
                    "column": "test_cases",
                }
            },
            "checker": {
                "from": {
                    "asset": "shard_grade",
                    "row": "payload.row",
                    "column": "checker",
                }
            },
        }
        grader_over: dict = {}
        if tl_s != DEFAULT_TIME_LIMIT_S:
            grader_over["time_limit"] = tl_s
        if mem_mb != DEFAULT_MEMORY_MB:
            grader_over["memory_mb"] = mem_mb
        if not has_checker and pid in FLOAT_COMPARE_OVERRIDES:
            grader_over["compare"] = FLOAT_COMPARE_OVERRIDES[pid]
        if grader_over:
            reference["composition"] = {"grader": grader_over}
        if task_id in controls_by_id:
            reference["controls"] = controls_by_id[task_id]

        tasks.append({"task_id": task_id, "payload": payload, "reference": reference})
    return tasks


def main() -> int:
    parser = argparse.ArgumentParser(description="Build pointer-only benchmarks/aethercode-upstream/tasks.jsonl")
    parser.add_argument("--meta-cache", type=Path, default=None, help="Optional cached metadata JSON")
    parser.add_argument("--controls", type=Path, default=Path(__file__).with_name("controls.json"))
    parser.add_argument("--out", type=Path, default=Path(__file__).with_name("tasks.jsonl"))
    args = parser.parse_args()

    meta_rows = json.loads(args.meta_cache.read_text(encoding="utf-8")) if args.meta_cache else fetch_all_metadata()
    controls_by_id = json.loads(args.controls.read_text(encoding="utf-8"))
    tasks = build_tasks(meta_rows, controls_by_id)
    text = "".join(json.dumps(t, ensure_ascii=False, separators=(",", ":")) + "\n" for t in tasks)
    args.out.write_text(text, encoding="utf-8")
    print(
        json.dumps(
            {
                "rows": len(tasks),
                "bytes": len(text.encode("utf-8")),
                "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "out": str(args.out),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
