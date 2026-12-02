#!/usr/bin/env python3
"""Summarise repeated `dynbench pilot real` rounds into per-benchmark stability numbers.

Reads only the hash-only round reports; no prompts or raw answers are involved.
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rounds", nargs="+", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    rounds = [json.loads(p.read_text()) for p in args.rounds]
    per_task: dict[tuple[str, str], list] = defaultdict(list)
    per_bench: dict[str, list] = defaultdict(lambda: [None] * len(rounds))
    meta = {"requested_models": set(), "returned_models": set(), "fingerprints": set(),
            "max_output_tokens": set(), "reference_leaks": 0, "code_rows": 0, "docker_graded": 0}
    round_rows = []
    for index, report in enumerate(rounds):
        model = report["models"][0]
        meta["fingerprints"].add(model["model_config_fingerprint"])
        meta["returned_models"].update(model["returned_models"])
        round_rows.append({"file": str(args.rounds[index]), "generated_at": report["generated_at"],
                           **{k: model[k] for k in ("calls", "scored", "passed", "failed", "unscored",
                                                    "truncated", "usage_totals")},
                           "negative_control_all_rejected": (report.get("grader_negative_control") or {}).get("all_rejected")})
        for row in model["results"]:
            meta["requested_models"].add(row["requested_model"])
            meta["max_output_tokens"].add(row["max_output_tokens"])
            meta["reference_leaks"] += bool(row["reference_in_model_input"])
            if row["task_kind"] == "code":
                meta["code_rows"] += 1
                meta["docker_graded"] += bool((row.get("grading") or {}).get("grader_executed_in_docker"))
            bench = row["benchmark_id"]
            if per_bench[bench][index] is None:
                per_bench[bench][index] = {"tasks": 0, "passed": 0, "failed": 0, "unscored": 0, "truncated": 0,
                                           "output_tokens": 0, "reasoning_tokens": 0}
            cell = per_bench[bench][index]
            cell["tasks"] += 1
            cell["passed" if row.get("passed") is True else "failed" if row.get("passed") is False else "unscored"] += 1
            cell["truncated"] += row.get("output_truncated") is True
            usage = row.get("usage") or {}
            cell["output_tokens"] += usage.get("output_tokens") or 0
            cell["reasoning_tokens"] += usage.get("reasoning_tokens") or 0
            outcome = ("pass" if row.get("passed") is True else "fail" if row.get("passed") is False
                       else row.get("status", "unscored"))
            if row.get("output_truncated"):
                outcome += "+truncated"
            per_task[(bench, row["task_id"])].append(outcome)

    benchmarks = {}
    for bench, cells in per_bench.items():
        tasks = {tid: seq for (b, tid), seq in per_task.items() if b == bench}
        stable_pass = [t for t, s in tasks.items() if all(x == "pass" for x in s)]
        stable_fail = [t for t, s in tasks.items() if not any(x.startswith("pass") for x in s)]
        flaky = {t: s for t, s in tasks.items() if t not in stable_pass and t not in stable_fail}
        rates = [c["passed"] / c["tasks"] for c in cells if c and c["tasks"]]
        benchmarks[bench] = {"per_round": cells, "pass_rate_per_round": [round(r, 3) for r in rates],
                             "pass_rate_spread": round(max(rates) - min(rates), 3) if rates else None,
                             "always_pass": len(stable_pass), "never_pass": stable_fail, "flaky": flaky}
    totals = {k: sum(r[k] for r in round_rows) for k in ("calls", "scored", "passed", "failed", "unscored", "truncated")}
    summary = {
        "schema": "dynbench-stability-summary/v1", "evidence_class": "real_model",
        "note": "aggregated from hash-only round reports; small sample, not a leaderboard score",
        "requested_models": sorted(meta["requested_models"]), "returned_models": sorted(meta["returned_models"]),
        "model_config_fingerprints": sorted(meta["fingerprints"]),
        "max_output_tokens": sorted(meta["max_output_tokens"]),
        "reference_in_model_input_count": meta["reference_leaks"],
        "code_rows": meta["code_rows"], "code_rows_graded_in_docker": meta["docker_graded"],
        "rounds": round_rows, "totals": totals, "benchmarks": benchmarks,
    }
    args.output.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"totals": totals, "per_benchmark": {b: v["pass_rate_per_round"] for b, v in benchmarks.items()}},
                     indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
