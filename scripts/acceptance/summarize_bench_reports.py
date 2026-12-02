"""Fold ``dynbench bench run`` / ``bench controls`` reports in a directory into one summary.

Usage: python3 scripts/acceptance/summarize_bench_reports.py results/acceptance/plugins-20261031
Reads ``*.json`` reports (schema dynbench-run/v1 or controls reports) and writes ``summary.json``.
Only counts and hashes are copied; reports never hold prompts or raw answers.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path


def main(directory: str) -> int:
    root = Path(directory)
    runs, controls = {}, {}
    for path in sorted(root.glob("*.json")):
        if path.name == "summary.json":
            continue
        report = json.loads(path.read_text(encoding="utf-8"))
        if report.get("schema") == "dynbench-run/v1":
            for model in report["models"]:
                for benchmark_id, b in model["per_benchmark"].items():
                    rows = [r for r in model["results"] if r["benchmark_id"] == benchmark_id]
                    graded_in_docker = sum(bool((r.get("grading") or {}).get("grader_executed_in_docker")) for r in rows)
                    runs[f"{benchmark_id}|{model['model_config_id']}"] = {
                        "report": path.name, "benchmark_id": benchmark_id, "task_kind": b["task_kind"],
                        "provenance": b["provenance"], "requested_model": model["requested_model"],
                        "returned_models": b["returned_models"], "judge": report.get("judge"),
                        "max_output_tokens": report["max_output_tokens"],
                        **{k: b[k] for k in ("calls", "scored", "passed", "failed", "unscored", "truncated",
                                             "usage_totals", "judge_usage_totals")},
                        "graded_in_docker": graded_in_docker,
                        "reference_in_model_input": any(r.get("reference_in_model_input") for r in rows),
                        "tasks": [{"task_id": r["task_id"], "passed": r.get("passed"), "status": r.get("status"),
                                   "truncated": r.get("output_truncated"), "verdict": r.get("verdict"),
                                   "agent_steps": r.get("agent_steps")} for r in rows]}
        elif "benchmarks" in report and report.get("evidence_class") == "grader_control":
            for b in report["benchmarks"]:
                controls[f"{b['benchmark_id']}|{(report.get('judge') or {}).get('model_config_id') or 'no-model'}"] = {
                    "report": path.name, "benchmark_id": b["benchmark_id"], "task_kind": b["task_kind"],
                    "judge": report.get("judge"), "controls": len(b["controls"]),
                    "ok": sum(c["ok"] for c in b["controls"]),
                    "by_control": sorted({c["control"] for c in b["controls"]})}
    summary = {"schema": "dynbench-bench-summary/v1", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "note": "real_model rows come from paid API calls; controls are model-free grader checks "
                       "(judge controls do call the judge model). Small n: not a leaderboard score.",
               "real_model": runs, "controls": controls,
               "totals": {"real_model_calls": sum(r["calls"] for r in runs.values()),
                          "real_model_passed": sum(r["passed"] for r in runs.values()),
                          "real_model_failed": sum(r["failed"] for r in runs.values()),
                          "real_model_unscored": sum(r["unscored"] for r in runs.values()),
                          "controls": sum(c["controls"] for c in controls.values()),
                          "controls_ok": sum(c["ok"] for c in controls.values()),
                          "reference_in_model_input": any(r["reference_in_model_input"] for r in runs.values())}}
    (root / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                                      encoding="utf-8")
    print(json.dumps(summary["totals"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
