"""Kind-agnostic driver: validate, plan, controls and real-model runs.

Rows are appended to a JSONL journal as they finish, so an interrupted run
can resume (``resume_from``) without paying for finished tasks again. The
final report (``dynbench-run/v1``) aggregates per benchmark and per model.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path

from ..core.io import digest, file_digest, utc_now
from ..core.layer_contracts import GradeResult
from ..environments.agent import agent_fields, protocol_environment
from ..execution.docker import DockerRunner
from ..execution.gpu import GPUAllocator, GradeLimiter
from ..execution.locality import (
    AsyncImagePrefetcher,
    default_locality_key,
    extract_image_refs,
    group_tasks_by_locality,
)
from ..execution.pool import ContainerPool
from . import capabilities
from .base import ModelHandle, RunContext, TaskKind, get_kind
from .capabilities import needs

REPORT_SCHEMA = "dynbench-run/v1"
# Unscored for a reason that can pass on its own (throttling, network, provider 5xx): --resume asks again.
# Final outcomes (auth, policy refusal, spent budget, harness or grader errors) stay as recorded.
# Unscored for reasons outside the model's answer; --resume asks again. (auth_error, configuration_error and the like
# are final: retrying cannot change them.)
TRANSIENT_STATUSES = frozenset({"rate_limited", "transport_error", "api_error", "environment_error", "model_error",
                                "harness_error", "judge_unparsed", "judge_truncated", "timeout"})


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
        fields = agent_fields(ctx, entry)
        for row in rows:
            row.update(fields)
        out.append({**fields, "benchmark_id": entry["benchmark_id"], "task_kind": kind.name, "grader": kind.grader_id,
                    "controls": rows, "ok": bool(rows) and all(r["ok"] for r in rows)})
    paid = (ctx.judge is not None and not getattr(ctx.judge.endpoint, "is_mock", False)
            and any(capabilities.needs_judge(get_kind(e["task_kind"]), e) for e in entries))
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
            "environment_error": detail + (f" errno={errno}" if errno else ""),
            "timestamp": utc_now()}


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
    return tuple(every[t] for t in (wanted[:limit] if limit is not None else wanted))


def retry_on_resume(row: dict) -> bool:
    """Unscored because the model's or the judge's request was throttled or failed in transit."""
    return row.get("passed") is None and (
        row.get("status") in TRANSIENT_STATUSES
        or row.get("judge_status") in TRANSIENT_STATUSES
        or row.get("judge_truncated") is True
    )


def _key(row: dict) -> tuple:
    return (row.get("model_config_id"), row.get("benchmark_id"), row.get("task_id"), row.get("attempt", 0),
            row.get("source_revision"), row.get("resume_fingerprint"))


def _external_file_digests(root: Path, entry: dict) -> dict[str, str]:
    """Hash referenced external script/template files so edits invalidate resumed journal verdicts."""
    digests: dict[str, str] = {}
    root_resolved = root.resolve()

    def _record(label: str, ref: object) -> None:
        raw: str | None = None
        if isinstance(ref, str) and ref and "\n" not in ref:
            raw = ref.removeprefix("file:")
        elif isinstance(ref, dict) and isinstance(ref.get("source"), str) and ref["source"].startswith("file:"):
            raw = ref["source"].removeprefix("file:")
        if not raw:
            return
        candidate = (root_resolved / raw).resolve()
        if candidate.is_relative_to(root_resolved) and candidate.is_file():
            digests[label] = file_digest(candidate)

    for key in ("judge_template", "prompt_template"):
        if key in entry:
            _record(key, entry.get(key))
    comp = entry.get("composition")
    if isinstance(comp, dict):
        inputs = comp.get("inputs")
        if isinstance(inputs, dict):
            for key in ("prompt_template", "template"):
                if key in inputs:
                    _record(f"inputs.{key}", inputs.get(key))
        grader = comp.get("grader")

        def _walk_grader(obj: object, prefix: str) -> None:
            if not isinstance(obj, dict):
                return
            for key in ("script", "template", "judge_template"):
                if key in obj:
                    _record(f"{prefix}.{key}", obj.get(key))
            parts = obj.get("of")
            if isinstance(parts, list):
                for idx, part in enumerate(parts):
                    _walk_grader(part, f"{prefix}.of[{idx}]")

        _walk_grader(grader, "grader")
    return digests


def _resume_fingerprint(ctx, kind, entry, model) -> str:
    """Identity shared by attempts on this entry. Selection and scheduling do not change the task."""
    harness = ctx.options.get("harness")
    spec = kind.task_spec(ctx.max_output_tokens, kind.effective_reasoning_effort(ctx, model))
    roles = {name: handle.fingerprint for name, handle in ctx.roles.items()}
    if ctx.judge:
        roles["judge"] = ctx.judge.fingerprint
    source = ctx.root / entry["source"] if entry.get("source") else None
    return digest({
        "entry": {k: v for k, v in entry.items() if k not in {"only_tasks", "certify_tasks", "default_limit"}},
        "source_sha256": file_digest(source) if source and source.is_file() else None,
        "external_files": _external_file_digests(ctx.root, entry),
        "tasks_sha256": kind.tasks_digest(ctx.root, entry, state_dir=ctx.state_dir),
        "protocol": spec.protocol_hash, "model": model.fingerprint, "roles": roles,
        "harness": asdict(harness) if harness is not None else kind.harness,
        "env_profile": protocol_environment(ctx, entry),
        "swe_images": ctx.options.get("swe_images") or "auto",
        "options": {k: ctx.options.get(k) for k in ("max_steps", "kernel_backend", "emulation_timeout_scale")},
    })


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


def _resolve_grade_jobs(ctx: RunContext) -> int | None:
    raw = ctx.options.get("grade_jobs")
    if raw is None:
        env_raw = os.environ.get("DYNBENCH_GRADE_JOBS")
        if env_raw is not None and env_raw.strip():
            raw = int(env_raw.strip())
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("grade_jobs must be between 1 and 64")
    val = int(raw)
    if not 1 <= val <= 64:
        raise ValueError("grade_jobs must be between 1 and 64")
    return val


def _resolve_prefetch_images(ctx: RunContext) -> bool:
    raw = ctx.options.get("prefetch_images")
    if raw is not None:
        return bool(raw)
    env_raw = (os.environ.get("DYNBENCH_PREFETCH_IMAGES") or "").strip().lower()
    return env_raw in {"1", "true", "yes", "on"}


def _group_image_refs(group, items) -> tuple[str, ...]:
    seen: list[str] = []
    seen_set: set[str] = set()
    for idx in group.items:
        for ref in extract_image_refs(items[idx]):
            if ref not in seen_set:
                seen_set.add(ref)
                seen.append(ref)
    return tuple(seen)


def _maybe_create_prefetcher(ctx: RunContext, groups, items):
    """Create a bounded AsyncImagePrefetcher when enabled and the batch spans >1 distinct image."""
    if not _resolve_prefetch_images(ctx) or len(groups) <= 1:
        return None, None
    group_images = [_group_image_refs(grp, items) for grp in groups]
    distinct = {ref for refs in group_images for ref in refs}
    if len(distinct) <= 1:
        return None, None
    factory = ctx.options.get("image_prefetcher_factory")
    prefetcher = factory(max_inflight=1) if callable(factory) else AsyncImagePrefetcher(max_inflight=1)
    return prefetcher, group_images


def _execute_scheduled(ctx: RunContext, items: list, pending_indices: list[int],
                       run_item, can_parallelize, jobs: int) -> dict[int, object]:
    """Execute ``pending_indices`` with locality grouping, optional async image prefetch, and bounded parallelism."""
    if not pending_indices:
        return {}
    pending_groups = (
        group_tasks_by_locality(pending_indices, key_fn=lambda i: default_locality_key(items[i]))
        if len(pending_indices) > 1
        else []
    )
    prefetcher, group_images = _maybe_create_prefetcher(ctx, pending_groups, items)
    out: dict[int, object] = {}

    def _run_batch(indices) -> None:
        parallel = []
        for idx in indices:
            if can_parallelize(items[idx]):
                parallel.append(idx)
            else:
                out[idx] = run_item(idx)
        if parallel:
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                futures = {pool.submit(run_item, idx): idx for idx in parallel}
                for future in as_completed(futures):
                    out[futures[future]] = future.result()

    if prefetcher is not None:
        # Preserve full --jobs concurrency across locality groups while prefetching upcoming images.
        ordered_indices: list[int] = []
        idx_to_group: dict[int, int] = {}
        for g_idx, grp in enumerate(pending_groups):
            for idx in grp.items:
                ordered_indices.append(idx)
                idx_to_group[idx] = g_idx
        image_fn = lambda grp: group_images[pending_groups.index(grp)]  # noqa: E731

        def _run_with_prefetch(idx: int):
            g_idx = idx_to_group[idx]
            prefetcher.prefetch_next_groups(pending_groups, g_idx, lookahead=1, image_fn=image_fn)
            for ref in group_images[g_idx]:
                if prefetcher.status(ref) is not None:
                    prefetcher.wait_for(ref)
            return run_item(idx)

        try:
            parallel = []
            for idx in ordered_indices:
                if can_parallelize(items[idx]):
                    parallel.append(idx)
                else:
                    out[idx] = _run_with_prefetch(idx)
            if parallel:
                with ThreadPoolExecutor(max_workers=jobs) as pool:
                    futures = {pool.submit(_run_with_prefetch, idx): idx for idx in parallel}
                    for future in as_completed(futures):
                        out[futures[future]] = future.result()
        finally:
            prefetcher.close(wait=False)
    else:
        scheduled = (
            [idx for grp in pending_groups for idx in grp.items]
            if pending_groups
            else list(pending_indices)
        )
        _run_batch(scheduled)
    return out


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
            if not isinstance(row, dict) or not isinstance(row.get("resume_fingerprint"), str):
                continue
            try:
                GradeResult.validate_run_row(row)
            except ValueError:
                done.pop(_key(row), None)
                continue
            if retry_on_resume(row):
                done.pop(_key(row), None)  # a later line may hold the retry's result
                continue
            if not ctx.options.get("keep_answers"):
                row.pop("answer_extracted", None)
                row.pop("answer_raw", None)
                row.pop("judge_response", None)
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
    jobs = int(ctx.options.get("jobs") or 1)
    if not 1 <= jobs <= 64:
        raise ValueError("jobs must be between 1 and 64")
    attempts = int(ctx.options.get("attempts") or 1)
    if not 1 <= attempts <= 32:
        raise ValueError("attempts must be between 1 and 32")
    grade_jobs = _resolve_grade_jobs(ctx)
    prefetch_images = _resolve_prefetch_images(ctx)
    stop_on_pass = bool(ctx.options.get("stop_on_pass"))
    models = [ModelHandle.from_endpoint(e) for e in endpoints]
    orig_judge = ctx.judge
    orig_roles = dict(ctx.roles)
    cache = ctx.options.get("cache")
    agent_envs = {e["benchmark_id"]: fields for e in entries if (fields := agent_fields(ctx, e))}
    if cache and agent_envs:
        cache = {**cache, "salt": cache["salt"] + ":" + digest(agent_envs)}
    reports = []
    write_lock = threading.Lock()
    trace_store = None
    if ctx.options.get("trace_dir"):
        from ..execution.harness_v2 import TraceStore
        trace_store = TraceStore(Path(ctx.options["trace_dir"]))

    def finish(key, row):
        row.setdefault("timestamp", utc_now())
        if key[-1] is not None:
            row["source_revision"], row["resume_fingerprint"] = key[-2:]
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

    def attempt_handle(model, attempt):
        """Attempt N of a model; with the cache on, each attempt has its own salt so attempts stay independent."""
        if not cache or attempt == 0:
            return model
        from ..adapters.models.cache import CachingAdapter
        base = model.adapter.adapter if isinstance(model.adapter, CachingAdapter) else model.adapter
        return ModelHandle(model.endpoint, CachingAdapter(base, model.endpoint, ctx.state_dir / "cache" / "responses",
                                                          f"{cache['salt']}#attempt-{attempt}"), model.fingerprint)

    # Decoupled execution pipeline: install run-scoped GPUAllocator and optional GradeLimiter
    # so high-concurrency LLM API requests (--jobs) are never serialized by hardware grading
    # slots (--grade-jobs or GPU count), while preserving deterministic cleanup on exit.
    created_gpu_alloc = "gpu_allocator" not in ctx.options
    created_grade_limiter = grade_jobs is not None and "grade_limiter" not in ctx.options
    if created_gpu_alloc:
        ctx.options["gpu_allocator"] = GPUAllocator()
    if created_grade_limiter:
        ctx.options["grade_limiter"] = GradeLimiter(grade_jobs)
    gpu_allocator = ctx.options.get("gpu_allocator")
    grade_limiter = ctx.options.get("grade_limiter")

    runner_obj = ctx.runner
    prev_runner_gpu = getattr(runner_obj, "_gpu_allocator", None)
    prev_runner_limiter = getattr(runner_obj, "_grade_limiter", None)
    if isinstance(runner_obj, DockerRunner):
        if prev_runner_gpu is None and gpu_allocator is not None:
            runner_obj._gpu_allocator = gpu_allocator
        if prev_runner_limiter is None and grade_limiter is not None:
            runner_obj._grade_limiter = grade_limiter

    pool_obj = ctx.options.get("container_pool")
    prev_pool_gpu = getattr(pool_obj, "_gpu_allocator", None)
    prev_pool_limiter = getattr(pool_obj, "_grade_limiter", None)
    if isinstance(pool_obj, ContainerPool):
        if prev_pool_gpu is None and gpu_allocator is not None:
            pool_obj._gpu_allocator = gpu_allocator
        if prev_pool_limiter is None and grade_limiter is not None:
            pool_obj._grade_limiter = grade_limiter

    def _can_parallelize(kind) -> bool:
        if jobs <= 1:
            return False
        if kind.environment == "desktop-vm":
            # Desktop VMs stay serial by default; explicit --grade-jobs >= 2 opts into bounded KVM parallelism.
            return grade_jobs is not None and grade_jobs > 1
        return True

    def run_one(kind, entry, record, handle, attempt):
        # For interactive container/VM episodes, hardware lives across the whole episode,
        # so bound concurrent episodes by grade_limiter. For single-shot tasks, LLM generation
        # runs uncapped at --jobs while DockerRunner / ContainerPool / compose/runners acquire
        # grade_limiter only during the hardware grading phase.
        guard = (
            grade_limiter.acquire()
            if (grade_limiter is not None and kind.interactive and kind.environment in ("desktop-vm", "docker-task"))
            else contextlib.nullcontext()
        )
        try:
            with guard:
                row = kind.run_task(ctx, entry, record, handle)
        except (OSError, subprocess.SubprocessError, RuntimeError) as error:
            # The task's environment/container/download failed before grading: keep an unscored row and go on
            # with the rest of the run so in-flight paid results are never discarded; --resume retries it.
            # Reference leaks and sha256 pin mismatches (plain ValueError) still stop the run.
            row = environment_error_row(kind, entry, record, handle, error, max_output_tokens=ctx.max_output_tokens)
        row.update(agent_envs.get(entry["benchmark_id"], {}))
        try:
            GradeResult.validate_run_row(row)
        except ValueError as exc:
            # Preserve the paid attempt and its evidence without counting an invalid verdict.
            row.update(status="protocol_error", passed=None, verdict_error=str(exc))
        row["attempt"] = attempt
        return row

    try:
        if cache:
            # Opt-in: replies keyed by request and salt; rows say cache_hit. See adapters/models/cache.py.
            from ..adapters.models.cache import CachingAdapter
            directory = ctx.state_dir / "cache" / "responses"

            def _wrap_cached(handle: ModelHandle, salt_value: str) -> ModelHandle:
                base = handle.adapter.adapter if isinstance(handle.adapter, CachingAdapter) else handle.adapter
                return ModelHandle(handle.endpoint, CachingAdapter(base, handle.endpoint, directory, salt_value),
                                   handle.fingerprint)

            models = [_wrap_cached(m, cache["salt"]) for m in models]
            if ctx.judge is not None:
                ctx.judge = _wrap_cached(ctx.judge, "judge:" + cache["salt"])
            ctx.roles = {name: _wrap_cached(h, f"{name}:{cache['salt']}") for name, h in ctx.roles.items()}

        # Hoist model-independent record loading outside the multi-model loop (avoids N× tasks.jsonl parsing).
        preloaded_entries: list[tuple[object, dict, tuple]] = []
        for entry in entries:
            kind = get_kind(entry["task_kind"])
            records = load_records(kind, ctx.root, entry, limit, state_dir=ctx.state_dir, auto_pull=True)
            preloaded_entries.append((kind, entry, records))

        for model in models:
            # Work items in catalog order; rows are reported in that order whatever finishes first.
            handles = [attempt_handle(model, a) for a in range(attempts)]
            task_items = []
            fingerprints = {}
            for kind, entry, records in preloaded_entries:
                if (journal or resume_from) and isinstance(kind, TaskKind):
                    fingerprints[entry["benchmark_id"]] = _resume_fingerprint(ctx, kind, entry, model)
                task_items.extend((kind, entry, record) for record in records)

            def resume_key(entry, record, attempt):
                bid = entry["benchmark_id"]
                return (model.endpoint.config_id, bid, record.task.task_id, attempt,
                        getattr(record.task, "source_revision", None), fingerprints.get(bid))

            if stop_on_pass and attempts > 1:
                def run_task_fail_fast(idx: int) -> list[dict]:
                    kind, entry, record = task_items[idx]
                    out_rows = []
                    for attempt in range(attempts):
                        key = resume_key(entry, record, attempt)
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
                pending_task_indices: list[int] = []
                for idx, (_, entry, record) in enumerate(task_items):
                    # On --resume, filter already-passed or fully-completed tasks upfront so image prefetching skips them.
                    passed_at = next(
                        (a for a in range(attempts)
                         if resume_key(entry, record, a) in done and done[resume_key(entry, record, a)].get("passed") is True),
                        None,
                    )
                    if passed_at is not None:
                        task_results[idx] = [
                            {**done[resume_key(entry, record, a)], "resumed": True}
                            for a in range(passed_at + 1)
                            if resume_key(entry, record, a) in done
                        ]
                    elif all(resume_key(entry, record, a) in done for a in range(attempts)):
                        task_results[idx] = [
                            {**done[resume_key(entry, record, a)], "resumed": True}
                            for a in range(attempts)
                        ]
                    else:
                        pending_task_indices.append(idx)
                executed = _execute_scheduled(
                    ctx, task_items, pending_task_indices,
                    run_task_fail_fast, lambda item: _can_parallelize(item[0]), jobs,
                )
                task_results.update(executed)  # type: ignore[arg-type]
                rows = [r for i in range(len(task_items)) for r in task_results[i]]
            else:
                work = []
                for kind, entry, record in task_items:
                    for attempt in range(attempts):
                        key = resume_key(entry, record, attempt)
                        work.append((key, kind, entry, record, handles[attempt], attempt))
                results: dict[int, dict] = {}
                # Resolve resumed items upfront so prefetch groups skip already-completed batches.
                pending_indices = []
                for index in range(len(work)):
                    key = work[index][0]
                    if key in done:
                        results[index] = {**done[key], "resumed": True}
                    else:
                        pending_indices.append(index)

                def _run_work_item(index: int) -> dict:
                    key, kind, entry, record, handle, attempt = work[index]
                    row = run_one(kind, entry, record, handle, attempt)
                    finish(key, row)
                    return row

                executed = _execute_scheduled(
                    ctx, work, pending_indices,
                    _run_work_item, lambda item: _can_parallelize(item[1]), jobs,
                )
                results.update(executed)  # type: ignore[arg-type]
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
    finally:
        ctx.judge = orig_judge
        ctx.roles = orig_roles
        if isinstance(runner_obj, DockerRunner):
            runner_obj._gpu_allocator = prev_runner_gpu
            runner_obj._grade_limiter = prev_runner_limiter
        if isinstance(pool_obj, ContainerPool):
            pool_obj._gpu_allocator = prev_pool_gpu
            pool_obj._grade_limiter = prev_pool_limiter
        if created_gpu_alloc:
            ctx.options.pop("gpu_allocator", None)
        if created_grade_limiter:
            ctx.options.pop("grade_limiter", None)

    extra_meta: dict[str, object] = {}
    if grade_jobs is not None:
        extra_meta["grade_jobs"] = grade_jobs
    if prefetch_images:
        extra_meta["prefetch_images"] = True
    return {"schema": REPORT_SCHEMA, "evidence_class": "real_model", "catalog_id": catalog["catalog_id"],
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "run_stamp": ctx.stamp,
            "max_output_tokens": ctx.max_output_tokens, "limit_per_benchmark": limit, "attempts": attempts,
            **extra_meta,
            "judge": ctx.judge.describe() if ctx.judge else None,
            "benchmarks": [{"benchmark_id": e["benchmark_id"], "task_kind": e["task_kind"], "provenance": e["provenance"],
                            "grader": get_kind(e["task_kind"]).grader_id} for e in entries],
            "note": "prompts, raw responses, extracted answers and credentials are not stored; hashes only",
            "models": reports}
