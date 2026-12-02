"""Build the SWE-bench Verified slice: instance ids, image digests and hashes only.

The dataset card declares no license, so nothing upstream wrote (problem
statements, patches, tests, eval scripts) is committed. Each row pins the
sha256 of those fields; ``bench prepare`` downloads the pinned parquet and
refuses any field that does not match.

Selection: Python repositories whose tests the ported ``parse_log_pytest``
parser reads (pytest-dev/pytest, pallets/flask), difficulty below "1-4 hours",
ordered by the sha256 of the instance id, first N kept. Each image is pinned by
the digest ``docker pull`` resolved when the slice was cut (``--images``: one
``repo@sha256:...`` per line, as ``docker image inspect --format
'{{index .RepoDigests 0}}'`` prints it).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts/data"))

from build_upstream_slices import write  # noqa: E402
from dynbench.benchmarks.kinds.swe import FIELDS, PARSERS  # noqa: E402
from dynbench.core.io import file_digest  # noqa: E402

BENCHMARK_ID = "swe-bench-verified-upstream"
SOURCE = {"dataset": "https://huggingface.co/datasets/SWE-bench/SWE-bench_Verified",
          "revision": "78f471bf655a3137b2e8a75af1501690ec009ec3", "file": "data/test-00000-of-00001.parquet",
          "sha256": "030cfd7f2a704c4c0226e7f104c725a3b41230b1d3517f9c915ad7ea5be3fa25", "split": "test",
          "license": "none declared on the dataset card; only ids, image digests and sha256 hashes are committed, "
                     "upstream text is fetched by bench prepare",
          "harness_reference": "SWE-bench/SWE-bench swebench 4.1.0 (harness/run_evaluation.py, harness/grading.py)"}
REPOS = ("pytest-dev/pytest", "pallets/flask")


def sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def field(row: dict, key: str) -> str:
    value = row[key]
    return value if isinstance(value, str) else json.dumps(list(value))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--parquet", type=Path, required=True)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    if file_digest(args.parquet) != SOURCE["sha256"]:
        raise SystemExit(f"{args.parquet} does not match the pinned sha256")
    import pyarrow.parquet as pq
    digests = {line.split("@")[0]: line.strip() for line in args.images.read_text().splitlines() if "@sha256:" in line}
    rows = [r for r in pq.read_table(args.parquet).to_pylist()
            if r["repo"] in REPOS and r["difficulty"] != "1-4 hours" and r["log_parser"] in PARSERS]
    rows = sorted(rows, key=lambda r: sha(r["instance_id"]))[:args.limit]
    records = []
    for row in rows:
        repo = row["image"].rsplit(":", 1)[0]
        if repo not in digests:
            raise SystemExit(f"no pinned digest for {repo}; pull it and add it to {args.images}")
        records.append({
            "task_id": f"swe-bench-verified:{row['instance_id']}", "benchmark_id": BENCHMARK_ID,
            "source_revision": SOURCE["revision"],
            "payload": {"instance_id": row["instance_id"], "repo": row["repo"], "version": row["version"],
                        "difficulty": row["difficulty"], "image": digests[repo]},
            "reference": {"base_commit": row["base_commit"], "log_parser": row["log_parser"],
                          "eval_type": row["eval_type"], "fail_to_pass_count": len(row["FAIL_TO_PASS"]),
                          "pass_to_pass_count": len(row["PASS_TO_PASS"]),
                          "sha256": {key: sha(field(row, key)) for key in FIELDS}}})
    selection = {"repos": list(REPOS), "exclude_difficulty": ["1-4 hours"], "order": "sha256(instance_id)",
                 "limit": args.limit, "instances": [r["instance_id"] for r in rows]}
    write("swe-bench-verified-upstream", records, {"benchmark_id": BENCHMARK_ID, **SOURCE, "selection": selection})
    print(json.dumps(selection["instances"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
