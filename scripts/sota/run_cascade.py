#!/usr/bin/env python3
"""Run a multi-stage fail-fast SOTA-Fail cascade (e.g. muse-spark -> 6.1-terra -> 6.2-sol -> 6.2-astra).

Each stage runs up to ``--attempts`` (default 3) with ``--stop-on-pass`` so any task solved on attempt 1
stops immediately. Only tasks failing ALL attempts in stage k (0/k) advance to stage k+1 via
``dynbench sota cascade`` -> ``--task-filter``.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def _run(cmd: list[str], *, allow_exit_codes: tuple[int, ...] = (0,)) -> int:
    print("+", " ".join(cmd), file=sys.stderr, flush=True)
    proc = subprocess.run(cmd, check=False)
    if proc.returncode not in allow_exit_codes:
        raise subprocess.CalledProcessError(proc.returncode, cmd)
    return proc.returncode


def main() -> int:
    ap = argparse.ArgumentParser(description="Multi-stage fail-fast SOTA-Fail cascade runner")
    ap.add_argument("--config", type=Path, required=True, help="models.toml path")
    ap.add_argument("--stages", required=True,
                    help="comma-separated model config_ids in cascade order (e.g. muse-spark,gpt-6.1-terra,gpt-6.2-sol,gpt-6.2-astra)")
    ap.add_argument("--select", action="append", required=True, help="benchmark id or tag (repeatable)")
    ap.add_argument("--out-dir", type=Path, required=True, help="output directory for stage journals & filter plans")
    ap.add_argument("--attempts", type=int, default=3, help="max fail-fast attempts per stage (default 3)")
    ap.add_argument("--jobs", type=int, default=4, help="parallel tasks per stage")
    ap.add_argument("--limit", type=int, default=None, help="optional per-benchmark task limit for pilots")
    ap.add_argument("--judge", default=None, help="optional judge model config_id")
    ap.add_argument("--max-output-tokens", type=int, default=4096)
    ap.add_argument("--initial-filter", type=Path, default=None,
                    help="optional task-filter JSON applied to stage 1 (for resuming mid-cascade after a prior stage)")
    ap.add_argument("--fail-align-after", default=None,
                    help="optional stage model config_id after which to emit a fail-alignment audit plan")
    args = ap.parse_args()

    stages = [s.strip() for s in args.stages.split(",") if s.strip()]
    if not stages:
        raise SystemExit("--stages must list at least one model config_id")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    task_filter: Path | None = args.initial_filter
    summary: list[dict] = []

    for idx, model_id in enumerate(stages, start=1):
        journal = args.out_dir / f"stage{idx}-{model_id}.jsonl"
        cmd = [
            sys.executable, "-m", "dynbench", "bench", "run",
            "--config", str(args.config),
            "--models", model_id,
            "--attempts", str(args.attempts),
            "--stop-on-pass",
            "--resume",
            "--keep-answers",
            "--jobs", str(args.jobs),
            "--max-output-tokens", str(args.max_output_tokens),
            "--journal", str(journal),
        ]
        for sel in args.select:
            cmd += ["--select", sel]
        if args.limit is not None:
            cmd += ["--limit", str(args.limit)]
        if args.judge:
            cmd += ["--judge", args.judge]
        if task_filter is not None:
            cmd += ["--task-filter", str(task_filter)]
        # Exit code 1 from `bench run` means some rows were unscored (e.g. upstream timeout on a hard task);
        # `sota cascade` keeps unscored rows for the next stage rather than dropping them.
        rc = _run(cmd, allow_exit_codes=(0, 1))
        if rc == 1 and (not journal.is_file() or journal.stat().st_size == 0):
            raise subprocess.CalledProcessError(rc, cmd)

        next_filter = args.out_dir / f"stage{idx}-{model_id}.next-filter.json"
        _run([
            sys.executable, "-m", "dynbench", "sota", "cascade",
            "--journal", str(journal),
            "--models", model_id,
            "--output", str(next_filter),
        ])
        plan = json.loads(next_filter.read_text(encoding="utf-8"))
        kept = int(plan["summary"]["kept_for_frontier"])
        summary.append({
            "stage": idx,
            "model": model_id,
            "journal": str(journal),
            "next_filter": str(next_filter),
            **plan["summary"],
        })

        if args.fail_align_after and model_id == args.fail_align_after:
            align_plan = args.out_dir / f"stage{idx}-{model_id}.fail-align-sample.json"
            _run([
                sys.executable, "-m", "dynbench", "sota", "align-sample",
                "--journal", str(journal),
                "--models", model_id,
                "--output", str(align_plan),
            ])

        if kept == 0:
            print(f"[cascade] 0 residual tasks after stage {idx} ({model_id}); stopping early.", file=sys.stderr)
            break
        task_filter = next_filter

    out_summary = args.out_dir / "cascade-summary.json"
    out_summary.write_text(json.dumps({"stages": summary}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"stages": summary}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
