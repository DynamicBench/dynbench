#!/usr/bin/env python3
"""Run a multi-stage fail-fast SOTA-Fail cascade (e.g. muse-spark:3 -> terra:3 -> gemini:1 -> kimi:1 -> astra:1).

Each stage runs up to its configured attempts (``model_id[:attempts]``, defaulting to ``--attempts``)
with ``--stop-on-pass`` so any task solved on attempt 1 stops immediately. Only tasks failing ALL
attempts in stage k (0/k) advance to stage k+1 via ``dynbench sota cascade`` -> ``--task-filter``.

Optionally queries Magpie's ``GET <base_url>/magpie/quotas`` before each stage to log remaining
quotas and cleanly skip exhausted stages (e.g. ``--skip-exhausted kimi-k3.1-pro``) straight to the
next stage without losing any residual tasks.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _run(cmd: list[str], *, allow_exit_codes: tuple[int, ...] = (0,)) -> int:
    print("+", " ".join(cmd), file=sys.stderr, flush=True)
    proc = subprocess.run(cmd, check=False)
    if proc.returncode not in allow_exit_codes:
        raise subprocess.CalledProcessError(proc.returncode, cmd)
    return proc.returncode


def _parse_stages(spec: str, default_attempts: int) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for raw in spec.split(","):
        item = raw.strip()
        if not item:
            continue
        if ":" in item:
            mid, att_s = item.rsplit(":", 1)
            att = max(1, int(att_s.strip()))
            out.append((mid.strip(), att))
        else:
            out.append((item, max(1, int(default_attempts))))
    return out


def _load_models_meta(config_path: Path) -> dict[str, dict[str, Any]]:
    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    return {str(m["config_id"]): dict(m) for m in data.get("models", []) if isinstance(m, dict) and m.get("config_id")}


def _fetch_magpie_quotas(base_url: str, key_env: str) -> list[dict[str, Any]] | None:
    key = os.environ.get(key_env, "") if key_env else ""
    if not base_url or not key:
        return None
    url = base_url.rstrip("/") + "/magpie/quotas"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {key}", "User-Agent": "dynbench/0.4"},
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        rows = payload.get("data")
        return rows if isinstance(rows, list) else None
    except Exception as exc:
        print(f"[quota] unable to read {url}: {type(exc).__name__}", file=sys.stderr, flush=True)
        return None


def _account_remaining(row: dict[str, Any], provider: str, model_name: str) -> float | None:
    """Return conservative remaining percentage (0-100) for one account row, or None if unavailable/errored."""
    if row.get("error"):
        return 0.0
    wins = [w for w in (row.get("windows") or []) if isinstance(w, dict) and not w.get("text")]
    if provider == "deepseek":
        bal = str(row.get("balance") or "")
        digits = "".join(ch for ch in bal if ch.isdigit() or ch == ".")
        try:
            return 100.0 if float(digits) > 0.2 else 0.0
        except ValueError:
            return None
    if not wins:
        return None
    if provider == "agy-cli":
        family = "gemini" if "gemini" in model_name.lower() else "claude"
        relevant = [w for w in wins if family in str(w.get("name", "")).lower()]
        wins = relevant or wins
    elif provider == "codex":
        relevant = [w for w in wins if "image" not in str(w.get("name", "")).lower()]
        wins = relevant or wins
    elif provider == "muse-web":
        # muse-web accounts have both free tier + extra token pool; account is usable if ANY window has remaining > 0.
        vals = [float(w["remaining"]) for w in wins if w.get("remaining") is not None]
        return max(vals) if vals else None
    vals = [float(w["remaining"]) for w in wins if w.get("remaining") is not None]
    return min(vals) if vals else None


def _provider_has_quota(
    quotas: list[dict[str, Any]],
    provider: str,
    model_name: str,
    min_remaining: float = 1.0,
) -> tuple[bool, str]:
    matches = [r for r in quotas if str(r.get("provider") or "") == provider]
    if not matches:
        return True, f"{provider}: no quota rows (assuming available)"
    rems: list[float] = []
    for row in matches:
        rem = _account_remaining(row, provider, model_name)
        if rem is not None:
            rems.append(rem)
    if not rems:
        return True, f"{provider}: {len(matches)} acct(s) (no numeric windows)"
    best = max(rems)
    active = sum(1 for v in rems if v > min_remaining)
    summary = f"{provider}: {active}/{len(matches)} acct(s) >{min_remaining:.0f}% (best remaining {best:.1f}%)"
    return best > min_remaining, summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Multi-stage fail-fast SOTA-Fail cascade runner")
    ap.add_argument("--config", type=Path, required=True, help="models.toml path")
    ap.add_argument(
        "--stages",
        required=True,
        help="comma-separated model[:attempts] specs in cascade order "
             "(e.g. muse-spark:3,gpt-6.1-terra:3,gemini-4-hydrogen:1,kimi-k3.1-pro:1,gpt-6.2-astra:1)",
    )
    ap.add_argument("--select", action="append", required=True, help="benchmark id or tag (repeatable)")
    ap.add_argument("--out-dir", type=Path, required=True, help="output directory for stage journals & filter plans")
    ap.add_argument("--attempts", type=int, default=3, help="default max fail-fast attempts per stage (default 3)")
    ap.add_argument("--jobs", type=int, default=4, help="parallel tasks per stage")
    ap.add_argument("--limit", type=int, default=None, help="optional per-benchmark task limit for pilots")
    ap.add_argument("--judge", default=None, help="optional judge model config_id")
    ap.add_argument("--max-output-tokens", type=int, default=4096)
    ap.add_argument(
        "--initial-filter",
        type=Path,
        default=None,
        help="optional task-filter JSON applied to stage 1 (for resuming mid-cascade after a prior stage)",
    )
    ap.add_argument(
        "--fail-align-after",
        default=None,
        help="optional stage model config_id after which to emit a fail-alignment audit plan",
    )
    ap.add_argument(
        "--check-quota",
        action="store_true",
        help="query Magpie /v1/magpie/quotas before each stage and log remaining provider allowance",
    )
    ap.add_argument(
        "--skip-exhausted",
        default="",
        help="comma-separated stage config_ids (or 'all') to automatically skip when their provider quota is exhausted",
    )
    ap.add_argument(
        "--quota-min-remaining",
        type=float,
        default=1.0,
        help="minimum remaining percentage (0-100) required to run a quota-checked stage (default 1.0)",
    )
    args = ap.parse_args()

    stages = _parse_stages(args.stages, args.attempts)
    if not stages:
        raise SystemExit("--stages must list at least one model config_id")

    skip_set = {s.strip() for s in args.skip_exhausted.split(",") if s.strip()}
    models_meta = _load_models_meta(args.config)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    task_filter: Path | None = args.initial_filter
    summary: list[dict[str, Any]] = []

    for idx, (model_id, stage_attempts) in enumerate(stages, start=1):
        meta = models_meta.get(model_id, {})
        model_name = str(meta.get("model_name") or model_id)
        provider = model_name.split("/", 1)[0] if "/" in model_name else ""
        can_skip = ("all" in skip_set) or (model_id in skip_set)

        if args.check_quota and provider:
            quotas = _fetch_magpie_quotas(str(meta.get("url") or ""), str(meta.get("key_env") or ""))
            if quotas is not None:
                ok_q, q_msg = _provider_has_quota(quotas, provider, model_name, args.quota_min_remaining)
                print(f"[quota] stage {idx} ({model_id}, {stage_attempts}x) -> {q_msg}", file=sys.stderr, flush=True)
                if not ok_q and can_skip:
                    print(
                        f"[cascade] skipping stage {idx} ({model_id}): {q_msg}; forwarding residual tasks to next stage.",
                        file=sys.stderr,
                        flush=True,
                    )
                    summary.append({
                        "stage": idx,
                        "model": model_id,
                        "attempts": stage_attempts,
                        "skipped": True,
                        "skip_reason": f"quota_exhausted: {q_msg}",
                    })
                    continue

        journal = args.out_dir / f"stage{idx}-{model_id}.jsonl"
        next_filter = args.out_dir / f"stage{idx}-{model_id}.next-filter.json"
        if next_filter.is_file() and journal.is_file() and journal.stat().st_size > 0:
            plan = json.loads(next_filter.read_text(encoding="utf-8"))
            kept = int(plan["summary"]["kept_for_frontier"])
            print(f"[cascade] reusing completed stage {idx} ({model_id}): kept={kept}", file=sys.stderr, flush=True)
            summary.append({
                "stage": idx,
                "model": model_id,
                "attempts": stage_attempts,
                "journal": str(journal),
                "next_filter": str(next_filter),
                "reused": True,
                **plan["summary"],
            })
            if kept == 0:
                print(f"[cascade] 0 residual tasks after reused stage {idx} ({model_id}); stopping early.", file=sys.stderr)
                break
            task_filter = next_filter
            continue
        cmd = [
            sys.executable, "-m", "dynbench", "bench", "run",
            "--config", str(args.config),
            "--models", model_id,
            "--attempts", str(stage_attempts),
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

        # Exit code 1 from `bench run` means some rows were unscored (e.g. upstream timeout or quota hit);
        # `sota cascade` keeps unscored rows for the next stage rather than dropping them.
        rc = _run(cmd, allow_exit_codes=(0, 1))
        if rc != 0 and (not journal.is_file() or journal.stat().st_size == 0):
            if can_skip:
                print(
                    f"[cascade] stage {idx} ({model_id}) exited {rc} with empty journal; skipping to next stage.",
                    file=sys.stderr,
                    flush=True,
                )
                summary.append({
                    "stage": idx,
                    "model": model_id,
                    "attempts": stage_attempts,
                    "skipped": True,
                    "skip_reason": f"empty_journal_rc_{rc}",
                })
                continue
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
            "attempts": stage_attempts,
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
