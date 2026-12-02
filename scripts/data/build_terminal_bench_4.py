"""Build benchmarks/terminal-bench-4-upstream/tasks.jsonl: the 66 Terminal-Bench 4.1.0 tasks (Harbor format).

    DYNBENCH_DATA_PROXY=http://proxy.example:8080 python scripts/data/build_terminal_bench_4.py

Only ids, task paths and hashes are written (tree sha256 of each task directory, instruction sha256); the tasks
are fetched from the pinned dataset revision when a run needs them.
"""
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
import tomllib  # noqa: E402
import urllib.parse  # noqa: E402

from dynbench.benchmarks.kinds.harbor import _get, build_tasks, unsupported  # noqa: E402

DATASET, REVISION = "hf://datasets/harborframework/terminal-bench", "2dc5ad9bae243bbfb8b50b728193bed0912afb00"  # v4.1.0
OUT = Path(__file__).resolve().parents[2] / "benchmarks" / "terminal-bench-4-upstream"

ENTRY = Path(__file__).resolve().parents[2] / "configs" / "benchmarks" / "entries" / "terminal-bench-4-upstream.json"
REVIEWED = json.loads(ENTRY.read_text())["catalog"]["harbor"]["offline_reviewed"]

rows, dropped = [], {}
for row in build_tasks(DATASET, REVISION):
    task = row["payload"]["harbor_task"]
    toml = _get(f"https://huggingface.co/datasets/harborframework/terminal-bench/resolve/{REVISION}/"
                f"{urllib.parse.quote(task + '/task.toml')}").decode()
    test_script = _get(f"https://huggingface.co/datasets/harborframework/terminal-bench/resolve/{REVISION}/"
                       f"{urllib.parse.quote(task + '/tests/test.sh')}").decode()
    # The same rule the harbor kind applies at run time: GPU tasks and verifiers that install packages wait.
    reason = unsupported(tomllib.loads(toml), test_script, row["task_id"] in REVIEWED)
    if reason:
        dropped[row["task_id"]] = reason
    else:
        rows.append(row)
# Smallest task directories first, so default small runs (certify smoke, --limit) stay cheap; order is not a score.
rows.sort(key=lambda r: (r["reference"]["bytes"], r["task_id"]))
OUT.mkdir(parents=True, exist_ok=True)
text = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
(OUT / "tasks.jsonl").write_text(text)
(OUT / "source.json").write_text(json.dumps({
    "benchmark_id": "terminal-bench-4-upstream", "dataset": DATASET, "revision": REVISION, "version": "4.1.0",
    "license": "Apache-2.0", "format": "harbor",
    "selection": {"rule": "every task of the v4.1.0 tag the harbor kind can run here (no GPU, a verifier that needs no "
                          "network; compose stacks included); "
                          "ordered by task directory size, smallest first",
                  "rows": len(rows), "dropped": len(dropped), "dropped_tasks": dropped},
    "built_by": "scripts/data/build_terminal_bench_4.py",
    "tasks_sha256": hashlib.sha256(text.encode()).hexdigest()}, indent=2) + "\n")
print(len(rows))
