"""Kind-agnostic driver: validate, plan, controls and real-model runs.

Rows are appended to a JSONL journal as they finish, so an interrupted run
can resume (``resume_from``) without paying for finished tasks again. The
final report (``dynbench-run/v1``) aggregates per benchmark and per model.
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import capabilities
from .base import ModelHandle, RunContext, get_kind, sha
from .capabilities import needs

REPORT_SCHEMA = "dynbench-run/v1"
# Unscored for a reason that can pass on its own (throttling, network, provider 5xx): --resume asks again.
# Final outcomes (auth, policy refusal, spent budget, harness or grader errors) stay as recorded.
# Unscored for reasons outside the model's answer; --resume asks again. (auth_error, configuration_error and the like
# are final: retrying cannot change them.)
TRANSIENT_STATUSES = frozenset({"rate_limited", "transport_error", "api_error", "environment_error", "model_error",
                                "harness_error", "judge_unparsed", "timeout"})


def entry_limit(entry: dict, limit: int | None) -> int:
    return limit if limit is not None else int(entry.get("default_limit", 2))


def validate(root: Path, catalog: dict, entries: list[dict], limit: int | None = None, *,
             state_dir: Path | None = None) -> dict:
    from ..core.data import get_recipe
    rows = []
    skipped = []
    for entry in entries:
        kind = get_kind(entry["task_kind"])
        try:
            records = kind.load(root, entry, entry_limit(entry, limit), state_dir=state_dir)
        except (ValueError, FileNotFoundError) as error:
            if len(entries) > 1 and kind.environment == "desktop-vm":
                skipped.append({"benchmark_id": entry["benchmark_id"], "task_kind": kind.name,
                                "environment": kind.environment, "reason": str(error)[:240]})
                continue
            if isinstance(error, FileNotFoundError) and len(entries) > 1 and get_recipe(root, entry) is not None:
                skipped.append({"benchmark_id": entry["benchmark_id"], "task_kind": kind.name,
                                "environment": kind.environment, "needs_data_pull": True,
                                "reason": str(error)[:240]})
                continue
            raise
        if any("reference" in r.task.payload for r in records) or any(r.reference is None for r in records):
            raise ValueError(f"reference isolation broken for {entry['benchmark_id']}")
        spec = kind.task_spec(2048)
        leaked = [r.task.task_id for r in records if kind.leaks(r, spec.render(kind.task_input(r)) if not kind.interactive else kind.question(r.task.payload))]
        if leaked:
            raise ValueError(f"{entry['benchmark_id']}: reference text appears in model input for {leaked}")
        rows.append({"benchmark_id": entry["benchmark_id"], "task_kind": kind.name, "provenance": entry["provenance"],
                     "tasks": len(records), "grader": kind.grader_id, "environment": kind.environment,
                     "tasks_sha256": kind.tasks_digest(root, entry, state_dir=state_dir), "tags": entry.get("tags", []),
                     "needs": needs(kind, entry)})
    result = {"catalog_id": catalog["catalog_id"], "paid_requests": 0, "benchmarks": rows}
    if skipped:
        result["skipped"] = skipped
    return result


def plan(root: Path, catalog: dict, entries: list[dict], limit: int | None = None, *,
         state_dir: Path | None = None) -> dict:
    rows = []
    for entry in entries:
        kind = get_kind(entry["task_kind"])
        rows.append({"benchmark_id": entry["benchmark_id"], "task_kind": kind.name, "interactive": kind.interactive,
                     "tasks": len(kind.load(root, entry, entry_limit(entry, limit), state_dir=state_dir)),
                     **kind.requirements(root, entry), "needs": needs(kind, entry)})
    return {"catalog_id": catalog["catalog_id"], "paid_requests": 0, "benchmarks": rows}


def prepare(ctx: RunContext, entries: list[dict], limit: int | None = None) -> dict:
    return {"benchmarks": [get_kind(e["task_kind"]).prepare(
        ctx, e, get_kind(e["task_kind"]).load(ctx.root, e, entry_limit(e, limit), state_dir=ctx.state_dir, auto_pull=True)
    ) for e in entries]}


def controls(ctx: RunContext, entries: list[dict], limit: int | None = None) -> dict:
    out = []
    for entry in entries:
        kind = get_kind(entry["task_kind"])
        rows = kind.controls(ctx, entry, load_records(kind, ctx.root, entry, limit, state_dir=ctx.state_dir, auto_pull=True))
        out.append({"benchmark_id": entry["benchmark_id"], "task_kind": kind.name, "grader": kind.grader_id,
                    "controls": rows, "ok": bool(rows) and all(r["ok"] for r in rows)})
    paid = any(get_kind(e["task_kind"]).environment == "model-judge" for e in entries)
    return {"evidence_class": "grader_control", "paid_judge_calls": paid, "benchmarks": out,
            "all_ok": all(b["ok"] or not b["controls"] for b in out),
            "without_controls": [b["benchmark_id"] for b in out if not b["controls"]]}


def environment_error_row(kind, entry: dict, record, model, error: BaseException,
                          max_output_tokens: int | None = None) -> dict:
    """An unscored row for a task whose data or environment could not be reached (no secrets: type and errno only)."""
    reason = getattr(error, "reason", None)
    detail = type(reason if isinstance(reason, BaseException) else error).__name__
    errno = getattr(reason, "errno", None) or getattr(error, "errno", None)
    return {"benchmark_id": entry["benchmark_id"], "provenance": entry["provenance"], "task_kind": kind.name,
            "task_id": record.task.task_id, "source_revision": record.task.source_revision,
            "model_config_id": model.endpoint.config_id, "requested_model": model.endpoint.model_name,
            "model_config_fingerprint": model.fingerprint, "max_output_tokens": max_output_tokens,
            "grader": kind.grader_id, "status": "environment_error", "passed": None,
            "environment_error": detail + (f" errno={errno}" if errno else "")}


def load_records(kind, root, entry: dict, limit: int | None, *, state_dir: Path | None = None, auto_pull: bool = False):
    """The tasks a command works on: the first ``limit`` ones, or exactly ``entry["only_tasks"]`` (in that order)
    when certify is told to use the representative tasks the entry names in ``certify_tasks``."""
    if "only_tasks" not in entry:
        return kind.load(root, entry, entry_limit(entry, limit), state_dir=state_dir, auto_pull=auto_pull)
    wanted = entry["only_tasks"]
    every = {r.task.task_id: r for r in kind.load(root, entry, 100_000, state_dir=state_dir, auto_pull=auto_pull)}
    missing = [t for t in wanted if t not in every]
    if missing:
        raise ValueError(f"{entry['benchmark_id']}: only_tasks (certify_tasks / --task-filter) not in the tasks file: {missing}")
    return tuple(every[t] for t in (wanted[:limit] if limit else wanted))


def retry_on_resume(row: dict) -> bool:
    """Unscored because the model's or the judge's request was throttled or failed in transit."""
    return row.get("passed") is None and (row.get("status") in TRANSIENT_STATUSES
                                          or row.get("judge_status") in TRANSIENT_STATUSES)


def _key(row: dict) -> tuple:
    return (row.get("model_config_id"), row.get("benchmark_id"), row.get("task_id"), row.get("attempt", 0))


def wilson_interval(passed: int, n: int, z: float = 1.959964) -> list[float] | None:
    """95% Wilson score interval for a pass rate; sensible at small n and at 0 or n passes."""
    if n <= 0:
        return None
    p = passed / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / (1 + z * z / n)
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def summarize(rows: list[dict]) -> dict:
    scored = [r for r in rows if r.get("passed") is not None]
    usage, judge_usage = {}, {}
    for row in rows:
        # A cached reply cost nothing this run; its recorded usage belongs to the run that paid for it.
        own = {} if row.get("cache_hit") else (row.get("usage") or {})
        for target, source in ((usage, own), (judge_usage, row.get("judge_usage") or {})):
            for key, value in source.items():
                if isinstance(value, int) and not isinstance(value, bool):
                    target[key] = target.get(key, 0) + value
    passed = sum(r["passed"] is True for r in scored)
    # Unscored rows (model, harness or grader errors) are left out of the rate, not counted as failures.
    rate = {"pass_rate": round(passed / len(scored), 4) if scored else None,
            "pass_rate_ci95": wilson_interval(passed, len(scored))}
    return {"calls": len(rows), "scored": len(scored), "passed": passed, **rate,
            "failed": sum(r["passed"] is False for r in scored), "unscored": len(rows) - len(scored),
            "truncated": sum(r.get("output_truncated") is True for r in rows),
            "failed_truncated": sum(r.get("passed") is False and r.get("output_truncated") is True for r in rows),
            "usage_totals": usage, "judge_usage_totals": judge_usage,
            "cache_hits": sum(r.get("cache_hit") is True for r in rows),
            "returned_models": _models(rows, "returned_model"), "served_models": _models(rows, "served_model")}


def _models(rows: list[dict], field: str) -> list[str]:
    return sorted({m for r in rows for m in ([r[field]] if isinstance(r.get(field), str) else (r.get(field) or []))})


def run(ctx: RunContext, catalog: dict, entries: list[dict], endpoints, *, limit: int | None = None,
        journal: Path | None = None, resume_from: Path | None = None, log=print) -> dict:
    done: dict[tuple, dict] = {}
    if resume_from and resume_from.exists():
        for lineno, line in enumerate(resume_from.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                log(json.dumps({"warning": "skipped_corrupt_journal_line", "line": lineno}))
                continue
            if not isinstance(row, dict):
                continue
            if retry_on_resume(row):
                done.pop(_key(row), None)  # a later line may hold the retry's result
                continue
            done[_key(row)] = row
    # Every role must be filled before the first paid request, not when its benchmark comes up.
    available = {"judge"} if ctx.judge is not None else set()
    available |= {name for name, handle in ctx.roles.items() if handle is not None}
    gaps = capabilities.missing_roles(entries, available)
    if gaps:
        raise ValueError("benchmarks need model roles that are not configured (--role NAME=CONFIG_ID, or --judge): "
                         + json.dumps(gaps, sort_keys=True))
    if journal:
        journal.parent.mkdir(parents=True, exist_ok=True)
    models = [ModelHandle.from_endpoint(e) for e in endpoints]
    cache = ctx.options.get("cache")
    if cache:
        # Opt-in: replies keyed by request and salt; rows say cache_hit. See adapters/models/cache.py.
        from ..adapters.models.cache import CachingAdapter
        directory = ctx.state_dir / "cache" / "responses"
        models = [ModelHandle(m.endpoint, CachingAdapter(m.adapter, m.endpoint, directory, cache["salt"]), m.fingerprint)
                  for m in models]
        if ctx.judge is not None and not isinstance(ctx.judge.adapter, CachingAdapter):
            ctx.judge = ModelHandle(ctx.judge.endpoint, CachingAdapter(ctx.judge.adapter, ctx.judge.endpoint, directory,
                                                                       "judge:" + cache["salt"]), ctx.judge.fingerprint)
        ctx.roles = {name: ModelHandle(h.endpoint, CachingAdapter(h.adapter, h.endpoint, directory, f"{name}:{cache['salt']}"),
                                       h.fingerprint) if not isinstance(h.adapter, CachingAdapter) else h
                     for name, h in ctx.roles.items()}
    reports = []
    jobs = int(ctx.options.get("jobs") or 1)
    if not 1 <= jobs <= 64:
        raise ValueError("jobs must be between 1 and 64")
    write_lock = threading.Lock()
    trace_store = None
    if ctx.options.get("trace_dir"):
        from ..execution.harness_v2 import TraceStore
        trace_store = TraceStore(Path(ctx.options["trace_dir"]))

    def finish(key, row):
        if trace_store is not None and not row.get("resumed"):
            from ..execution.harness_v2 import envelope_from_row
            env = envelope_from_row(row, keep_final_text=bool(ctx.options.get("keep_answers")))
            tpath = trace_store.save(env, keep_final_text=bool(ctx.options.get("keep_answers")))
            row.setdefault("trace_sha256", env.trace_sha256)
            row["trace_file"] = str(tpath)
        with write_lock:
            if journal:
                with journal.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
            log(json.dumps({"model": key[0], "benchmark": key[1], "task": key[2], "passed": row.get("passed"),
                            "status": row.get("status"), "truncated": row.get("output_truncated")}))

    attempts = int(ctx.options.get("attempts") or 1)
    if not 1 <= attempts <= 32:
        raise ValueError("attempts must be between 1 and 32")
    stop_on_pass = bool(ctx.options.get("stop_on_pass"))

    def attempt_handle(model, attempt):
        """Attempt N of a model; with the cache on, each attempt has its own salt so attempts stay independent."""
        if not cache or attempt == 0:
            return model
        from ..adapters.models.cache import CachingAdapter
        base = model.adapter.adapter if isinstance(model.adapter, CachingAdapter) else model.adapter
        return ModelHandle(model.endpoint, CachingAdapter(base, model.endpoint, ctx.state_dir / "cache" / "responses",
                                                          f"{cache['salt']}#attempt-{attempt}"), model.fingerprint)

    import subprocess

    def run_one(kind, entry, record, handle, attempt):
        try:
            row = kind.run_task(ctx, entry, record, handle)
        except (OSError, subprocess.SubprocessError, RuntimeError) as error:
            # The task's environment/container/download failed before grading: keep an unscored row and go on
            # with the rest of the run so in-flight paid results are never discarded; --resume retries it.
            # Reference leaks and sha256 pin mismatches (plain ValueError) still stop the run.
            row = environment_error_row(kind, entry, record, handle, error, max_output_tokens=ctx.max_output_tokens)
        row["attempt"] = attempt
        return row

    for model in models:
        # Work items in catalog order; rows are reported in that order whatever finishes first.
        handles = [attempt_handle(model, a) for a in range(attempts)]
        if stop_on_pass and attempts > 1:
            task_items = []
            for entry in entries:
                kind = get_kind(entry["task_kind"])
                for record in load_records(kind, ctx.root, entry, limit, state_dir=ctx.state_dir, auto_pull=True):
                    task_items.append((kind, entry, record))

            def run_task_fail_fast(kind, entry, record):
                # On --resume, if any recorded attempt for this task already passed, return
                # those recorded rows without re-paying for earlier transient/unscored attempts.
                for attempt in range(attempts):
                    key = (model.endpoint.config_id, entry["benchmark_id"], record.task.task_id, attempt)
                    if key in done and done[key].get("passed") is True:
                        return [{**done[(model.endpoint.config_id, entry["benchmark_id"], record.task.task_id, a)],
                                 "resumed": True}
                                for a in range(attempt + 1)
                                if (model.endpoint.config_id, entry["benchmark_id"], record.task.task_id, a) in done]
                out_rows = []
                for attempt in range(attempts):
                    key = (model.endpoint.config_id, entry["benchmark_id"], record.task.task_id, attempt)
                    if key in done:
                        row = {**done[key], "resumed": True}
                    else:
                        row = run_one(kind, entry, record, handles[attempt], attempt)
                        finish(key, row)
                    out_rows.append(row)
                    if row.get("passed") is True:
                        break
                return out_rows

            task_results: dict[int, list[dict]] = {}
            parallel_tasks = []
            for idx, (kind, entry, record) in enumerate(task_items):
                if jobs > 1 and kind.environment != "desktop-vm":
                    parallel_tasks.append(idx)
                else:
                    task_results[idx] = run_task_fail_fast(kind, entry, record)
            if parallel_tasks:
                with ThreadPoolExecutor(max_workers=jobs) as pool:
                    futures = {pool.submit(run_task_fail_fast, *task_items[i]): i for i in parallel_tasks}
                    for future in as_completed(futures):
                        task_results[futures[future]] = future.result()
            rows = [r for i in range(len(task_items)) for r in task_results[i]]
        else:
            work, rows = [], []
            for entry in entries:
                kind = get_kind(entry["task_kind"])
                for record in load_records(kind, ctx.root, entry, limit, state_dir=ctx.state_dir, auto_pull=True):
                    for attempt in range(attempts):
                        key = (model.endpoint.config_id, entry["benchmark_id"], record.task.task_id, attempt)
                        work.append((key, kind, entry, record, handles[attempt], attempt))
            results: dict[int, dict] = {}
            parallel = []
            for index, (key, kind, entry, record, handle, attempt) in enumerate(work):
                if key in done:
                    results[index] = {**done[key], "resumed": True}
                elif jobs > 1 and kind.environment != "desktop-vm":
                    parallel.append(index)
                else:
                    # Desktop VMs run one at a time on the host; everything else may share the pool.
                    results[index] = run_one(kind, entry, record, handle, attempt)
                    finish(key, results[index])
            if parallel:
                with ThreadPoolExecutor(max_workers=jobs) as pool:
                    futures = {pool.submit(run_one, *work[i][1:]): i for i in parallel}
                    for future in as_completed(futures):
                        index = futures[future]
                        results[index] = future.result()
                        finish(work[index][0], results[index])
            rows = [results[i] for i in range(len(work))]
        per_benchmark = {}
        for entry in entries:
            subset = [r for r in rows if r["benchmark_id"] == entry["benchmark_id"]]
            per_benchmark[entry["benchmark_id"]] = {"task_kind": entry["task_kind"], "provenance": entry["provenance"],
                                                    **summarize(subset)}
        reports.append({**model.describe(), "model": model.endpoint.identity(), **summarize(rows),
                        "per_benchmark": per_benchmark,
                        "reference_in_model_input": any(r.get("reference_in_model_input") for r in rows),
                        "results": rows})
    return {"schema": REPORT_SCHEMA, "evidence_class": "real_model", "catalog_id": catalog["catalog_id"],
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "run_stamp": ctx.stamp,
            "max_output_tokens": ctx.max_output_tokens, "limit_per_benchmark": limit, "attempts": attempts,
            "judge": ctx.judge.describe() if ctx.judge else None,
            "benchmarks": [{"benchmark_id": e["benchmark_id"], "task_kind": e["task_kind"], "provenance": e["provenance"],
                            "grader": get_kind(e["task_kind"]).grader_id} for e in entries],
            "note": "prompts, raw responses, extracted answers and credentials are not stored; hashes only",
            "models": reports}
