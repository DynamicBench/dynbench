"""Write results/coverage/summary.json: how much of each benchmark real model runs have covered.

    python scripts/data/build_coverage.py                      # reads .local/runs/**/*.jsonl
    python scripts/data/build_coverage.py --journal run.jsonl  # or given journals

Only counts leave the machine (tasks tested, scored rows, passed rows, models); no prompts, answers or keys.
A journal row counts when it was scored (passed is true or false) and its tasks_file_sha256 matches the
benchmark's current tasks file, so coverage of an older slice does not carry over after a re-pin.
The docs site reads this file: "tested" coverage and verification level 2 (real comparison) come from it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from dynbench.core.io import file_digest  # noqa: E402
OUT = ROOT / "results" / "coverage" / "summary.json"
_GATEWAY_PREFIX = re.compile(
    r"^(?:vps-[a-z0-9]+-(?:web|cli|api)-|vps-[a-z0-9]+-|auto-(?=(?:gpt|claude|gemini|deepseek|o[134]|qwen|kimi|muse)\b)|gateway-|proxy-|openlux-)",
    re.I,
)


def public_model_id(raw: str) -> str:
    """Strip local gateway/VPS aliases before committing public coverage counts."""
    val = raw.strip()
    while True:
        cleaned = _GATEWAY_PREFIX.sub("", val)
        if cleaned == val or not cleaned:
            return val
        val = cleaned


def sha256(path: Path) -> str:
    return file_digest(path)


def _resolve_tasks(entry: dict) -> Path | None:
    rel = entry.get("tasks")
    if not rel:
        return None
    try:
        from dynbench.core.data import resolve_tasks_path
        return resolve_tasks_path(ROOT, entry)
    except (OSError, ValueError, RuntimeError):
        return ROOT / rel


def current_tasks() -> dict[str, tuple[str, str]]:
    """benchmark_id -> (tasks file sha256, tasks path) for every catalog entry with a tasks file."""
    out = {}
    for path in sorted((ROOT / "configs/benchmarks/entries").glob("*.json")):
        entry = json.loads(path.read_text(encoding="utf-8"))["catalog"]
        tasks = _resolve_tasks(entry)
        if tasks and tasks.is_file():
            out[entry["benchmark_id"]] = (sha256(tasks), entry["tasks"])
        elif entry.get("desktop_config"):
            # Same digest the desktop kind writes into rows: the adapter id and its task list.
            config = json.loads((ROOT / entry["desktop_config"]).read_text(encoding="utf-8"))
            spec = {"adapter": entry["adapter"], "tasks": config["adapters"][entry["adapter"]]["tasks"]}
            out[entry["benchmark_id"]] = (hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest(),
                                          entry["desktop_config"])
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--journal", type=Path, action="append", help="run journals (default: .local/runs/**/*.jsonl)")
    args = parser.parse_args()
    journals = args.journal or sorted((ROOT / ".local" / "runs").glob("**/*.jsonl"))
    current = current_tasks()
    tested: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    passed: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for journal in journals:
        for line in journal.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            bid = row.get("benchmark_id")
            raw_model = row.get("model_config_id")
            model = public_model_id(raw_model) if raw_model else None
            if row.get("passed") is None or bid not in current or not model:
                continue
            if row.get("tasks_file_sha256") and row["tasks_file_sha256"] != current[bid][0]:
                continue  # a run on an older slice
            tested[bid][model].add(row.get("task_id"))
            if row["passed"] is True:
                passed[bid][model].add(row.get("task_id"))
    summary = {}
    for bid, by_model in sorted(tested.items()):
        union = set().union(*by_model.values())
        summary[bid] = {"tasks_sha256": current[bid][0], "tasks_tested": len(union),
                        "models": [{"model": m, "tasks": len(t), "passed": len(passed[bid][m])}
                                   for m, t in sorted(by_model.items())]}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"schema": "dynbench-coverage/v1",
                               "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                               "note": "scored rows of real model runs on the current task files; not a leaderboard",
                               "benchmarks": summary}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(OUT.relative_to(ROOT)), "benchmarks": len(summary),
                      "journals": len(journals)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
