"""Container-side parts of composed tasks: images on demand, the ``script`` and ``program`` graders, rendering.

``image`` in a composition is one of:
- omitted: the shared ``script-grader`` image (built from benchmarks/script-grader on first use);
- ``{"build": "benchmarks/<id>/grader", "dockerfile": "Dockerfile"}``: a benchmark's own pinned recipe, built on
  first use and locked by context hash;
- ``{"image": "<repo>@sha256:<digest>"}``: a published image, pulled on first use (digest-pinned only).
"""
from __future__ import annotations

import base64
import contextlib
import logging
import math
import os
import re
import subprocess
from pathlib import Path
from typing import Mapping, Sequence

from ..benchmarks import images
from ..execution.docker import DockerRunner, DockerTask, HarnessSpec, validate_ro_mounts
from ..execution.gpu import detect_cuda_arch_list
from ..execution.pool import ContainerPool
from .compile_cache import (
    DEFAULT_AETHERCODE_FLAGS,
    DEFAULT_TRITON_SEED_MOUNT,
    CachedChecker,
    CachedTritonDriver,
    CheckerCompileCache,
    CheckerCompileError,
    TritonDriverCache,
    default_checker_cache_dir,
    default_triton_driver_cache_dir,
)

logger = logging.getLogger(__name__)

DIGEST = re.compile(r".+@sha256:[0-9a-f]{64}")
DEFAULT_CACHED_CHECKER_PATH = "/opt/cached_checker/checker"
_CPP_CHECKER_HINT = re.compile(r"(?m)^\s*#\s*include\b|\b(?:int|signed)\s+main\s*\(")
_PY_CHECKER_HINT = re.compile(r"(?m)^\s*def\s+check\s*\(")
_PRESERVED_INFRA_STATUSES = frozenset({"environment_timeout_error", "runtime_unavailable", "protocol_error"})


def image(ctx, spec: dict | None, owner: str) -> str:
    spec = spec or {}
    if "base_image" in spec:
        from ..platforms.layered_image import LayeredImageSpec, build_layered_image
        base_ref = spec["base_image"]
        if not DIGEST.fullmatch(base_ref):
            raise ValueError(f"{owner}: base_image {base_ref!r} must be pinned by digest (name@sha256:...)")
        layer_spec = LayeredImageSpec(
            name=re.sub(r"[^a-z0-9-]+", "-", owner.lower()).strip("-") or "overlay",
            base_image=base_ref,
            target_os=str(spec.get("target_os") or "linux"),
            target_arch=spec.get("target_arch"),
            inject_run=tuple(spec.get("inject_run") or ()),
            inject_env=dict(spec.get("inject_env") or {}),
            inject_files=dict(spec.get("inject_files") or {}),
            entrypoint=tuple(spec["entrypoint"]) if spec.get("entrypoint") else None,
        )
        return ctx.cached(f"layered:{layer_spec.name}:{layer_spec.spec_digest()}",
                          lambda: build_layered_image(layer_spec, ctx.state_dir))
    if "image" in spec:
        ref = spec["image"]
        if not DIGEST.fullmatch(ref):
            raise ValueError(f"{owner}: image {ref!r} must be pinned by digest (name@sha256:...)")

        def pull():
            if not images.image_present(ref):
                done = subprocess.run(["docker", "pull", ref], capture_output=True, text=True, timeout=3600)
                if done.returncode != 0:
                    raise RuntimeError(f"docker pull {ref} failed: {done.stderr.strip()[-300:]}")
            return ref
        return ctx.cached("image:" + ref, pull)
    if "build" not in spec:
        # The shared image ships with dynbench, not with the benchmark: build it from dynbench's own data root.
        from ..core.resources import data_root
        base = data_root().resolve()
        return ctx.cached("image:script-grader", lambda: images.ensure_built(
            base, ctx.state_dir, "script-grader", Path("benchmarks/script-grader")))
    context = Path(spec["build"])
    df = spec.get("dockerfile")
    tag_src = f"{context}-{df}" if df else str(context)
    name = "built-" + re.sub(r"[^a-z0-9-]+", "-", tag_src.lower()).strip("-")
    cache_key = f"image:{context}:{df}" if df else f"image:{context}"
    return ctx.cached(cache_key,
                      lambda: images.ensure_built(ctx.root, ctx.state_dir, name, context, dockerfile=df))


def _resolve_compile_cpus(ctx, base_cpus: float, compile_cpus: float | None = None) -> float:
    """Apply optional safe CPU burst for JIT / C++ / CUDA compilation without raising default caps."""
    cpu = max(0.5, min(4.0, float(base_cpus)))
    raw = compile_cpus
    if raw is None and hasattr(ctx, "options"):
        raw = ctx.options.get("compile_cpus")
    if raw is None:
        raw = os.environ.get("DYNBENCH_COMPILE_CPUS")
    if raw is not None and str(raw).strip():
        burst = float(raw)
        if burst > 0:
            cpu = max(cpu, min(16.0, burst))
    return cpu


def _resolve_tmpfs_mb(ctx, tmpfs_mb: int | None, *, default_mb: int) -> int:
    raw = tmpfs_mb
    if raw is None and hasattr(ctx, "options"):
        raw = ctx.options.get("tmpfs_mb")
    if raw is None:
        raw = os.environ.get("DYNBENCH_TMPFS_MB")
    if raw is not None and str(raw).strip():
        return max(64, min(8192, int(raw)))
    return default_mb


def is_cpp_checker_source(source: str | bytes | None) -> bool:
    """Return True when ``source`` looks like a C/C++ special-judge checker (not a Python checker)."""
    if not source:
        return False
    text = source.decode("utf-8", "replace") if isinstance(source, (bytes, bytearray)) else str(source)
    if not text.strip():
        return False
    if _PY_CHECKER_HINT.search(text) and not _CPP_CHECKER_HINT.search(text):
        return False
    return bool(_CPP_CHECKER_HINT.search(text))


def resolve_checker_compile_cache(ctx) -> CheckerCompileCache | None:
    """Resolve an active ``CheckerCompileCache`` from ``ctx.options``, env, or ``state_dir/compile-cache``.

    Activation order:
    1. Explicit ``ctx.options["checker_compile_cache"]`` (``CheckerCompileCache`` instance, or ``False`` to disable).
    2. Explicit directory via ``ctx.options["compile_cache_dir"]`` or ``DYNBENCH_COMPILE_CACHE_DIR``.
    3. Opt-in toggle ``ctx.options["compile_cache"]`` or ``DYNBENCH_COMPILE_CACHE=1`` -> ``default_checker_cache_dir(state_dir)``.
    4. Auto-enabled if ``<state_dir>/compile-cache`` already exists as a directory.
    """
    opts = ctx.options if hasattr(ctx, "options") and isinstance(ctx.options, dict) else {}
    explicit = opts.get("checker_compile_cache")
    if explicit is False:
        return None
    if isinstance(explicit, CheckerCompileCache):
        return explicit

    cache_dir: Path | None = None
    raw_dir = opts.get("compile_cache_dir")
    if raw_dir is None:
        raw_dir = os.environ.get("DYNBENCH_COMPILE_CACHE_DIR")
    if raw_dir is not None and str(raw_dir).strip():
        cache_dir = Path(str(raw_dir).strip())
    else:
        opt_flag = opts.get("compile_cache")
        env_flag = (os.environ.get("DYNBENCH_COMPILE_CACHE") or "").strip().lower() in {"1", "true", "yes", "on"}
        state_dir = getattr(ctx, "state_dir", None)
        if opt_flag is True or (opt_flag is None and env_flag):
            if state_dir is not None:
                cache_dir = default_checker_cache_dir(state_dir)
        elif opt_flag is None and state_dir is not None:
            default_dir = default_checker_cache_dir(state_dir)
            legacy_dir = Path(state_dir) / "compile-cache"
            if default_dir.is_dir():
                cache_dir = default_dir
            elif legacy_dir.is_dir():
                cache_dir = legacy_dir

    if cache_dir is None:
        return None
    resolved = cache_dir.resolve()
    key = f"checker-compile-cache:{resolved}"
    if hasattr(ctx, "cached"):
        return ctx.cached(key, lambda: CheckerCompileCache(resolved))
    return CheckerCompileCache(resolved)


def prepare_cached_checker_mount(
    ctx,
    image_ref: str,
    checker_source: str | bytes,
    *,
    flags: Sequence[str] = DEFAULT_AETHERCODE_FLAGS,
    compiler: str = "g++",
    container_path: str = DEFAULT_CACHED_CHECKER_PATH,
    cache: CheckerCompileCache | None = None,
) -> tuple[CachedChecker | None, tuple[tuple[str, str, str], ...], dict[str, str]]:
    """Compile (or reuse) a trusted C++ checker and return ``(entry, ro_mounts, env)``.

    The compiled ELF binary is mounted single-file read-only (``:ro``) at ``container_path`` and
    advertised via ``DYNBENCH_CACHED_CHECKER``. Graders that support cached checkers consume it
    directly without recompiling; frozen graders that ignore the env var remain bit-for-bit identical.
    """
    active = cache if cache is not None else resolve_checker_compile_cache(ctx)
    if active is None:
        return None, (), {}
    cached = active.get_or_compile_in_docker(
        checker_source,
        docker_image=image_ref,
        flags=flags,
        compiler=compiler,
    )
    mount = cached.docker_ro_mount(container_path)
    return cached, (mount,), {"DYNBENCH_CACHED_CHECKER": container_path}


def _resolve_cuda_compile_env(ctx, cpus: float) -> dict[str, str]:
    """Build safe, zero-leak CUDA compile environment variables for GPU grading containers.

    * ``TORCH_CUDA_ARCH_LIST``: avoids multi-arch nvcc bloat by targeting host GPU compute_cap.
    * ``MAX_JOBS``: matches container CPU quota (prevents ninja from spawning host-core-count threads).
    * ``NVCC_APPEND_FLAGS``: ``--threads=N`` (measured -3.7% faster ``nvcc load_inline`` on CUDA 12.4
      with bit-for-bit identical numerical outputs; disable with ``DYNBENCH_NVCC_THREADS=0``).
    """
    opts = ctx.options if hasattr(ctx, "options") and isinstance(ctx.options, dict) else {}
    env: dict[str, str] = {}
    cuda_arch = opts.get("cuda_arch_list") or detect_cuda_arch_list()
    if cuda_arch:
        env["TORCH_CUDA_ARCH_LIST"] = str(cuda_arch)

    raw_jobs = opts.get("cuda_max_jobs")
    if raw_jobs is None:
        raw_jobs = os.environ.get("DYNBENCH_CUDA_MAX_JOBS")
    max_jobs = int(raw_jobs) if (raw_jobs is not None and str(raw_jobs).strip()) else max(1, min(16, math.ceil(cpus)))
    if max_jobs > 0:
        env["MAX_JOBS"] = str(max(1, min(16, max_jobs)))

    raw_nvcc_threads = opts.get("nvcc_threads")
    if raw_nvcc_threads is None:
        raw_nvcc_threads = os.environ.get("DYNBENCH_NVCC_THREADS")
    nvcc_threads = (
        int(raw_nvcc_threads)
        if (raw_nvcc_threads is not None and str(raw_nvcc_threads).strip())
        else max(1, min(8, math.ceil(cpus)))
    )
    if nvcc_threads > 0:
        env["NVCC_APPEND_FLAGS"] = f"--threads={max(1, min(8, nvcc_threads))}"
    return env


def resolve_triton_driver_cache(ctx) -> TritonDriverCache | None:
    """Resolve an active read-only ``TritonDriverCache`` (static ``cuda_utils.so`` only)."""
    opts = ctx.options if hasattr(ctx, "options") and isinstance(ctx.options, dict) else {}
    explicit = opts.get("triton_driver_cache")
    if explicit is False:
        return None
    if isinstance(explicit, TritonDriverCache):
        return explicit

    cache_dir: Path | None = None
    raw_dir = opts.get("compile_cache_dir")
    if raw_dir is None:
        raw_dir = os.environ.get("DYNBENCH_COMPILE_CACHE_DIR")
    if raw_dir is not None and str(raw_dir).strip():
        cache_dir = Path(str(raw_dir).strip()) / "triton-driver"
    else:
        opt_flag = opts.get("triton_driver_seed")
        env_flag = (os.environ.get("DYNBENCH_TRITON_DRIVER_CACHE") or "").strip().lower() in {"1", "true", "yes", "on"}
        state_dir = getattr(ctx, "state_dir", None)
        if opt_flag is True or (opt_flag is None and env_flag):
            if state_dir is not None:
                cache_dir = default_triton_driver_cache_dir(state_dir)
        elif opt_flag is None and state_dir is not None:
            default_dir = default_triton_driver_cache_dir(state_dir)
            legacy_dir = Path(state_dir) / "compile-cache" / "triton-driver"
            if default_dir.is_dir():
                cache_dir = default_dir
            elif legacy_dir.is_dir():
                cache_dir = legacy_dir

    if cache_dir is None:
        return None
    resolved = cache_dir.resolve()
    key = f"triton-driver-cache:{resolved}"
    if hasattr(ctx, "cached"):
        return ctx.cached(key, lambda: TritonDriverCache(resolved))
    return TritonDriverCache(resolved)


def prepare_triton_driver_seed_mount(
    ctx,
    image_ref: str,
    *,
    cuda_arch_list: str | None = None,
    gpu_allocator=None,
    container_path: str = DEFAULT_TRITON_SEED_MOUNT,
    cache: TritonDriverCache | None = None,
) -> tuple[CachedTritonDriver | None, tuple[tuple[str, str, str], ...]]:
    """Build or reuse the verified read-only static Triton ``cuda_utils.so`` seed mount."""
    active = cache if cache is not None else resolve_triton_driver_cache(ctx)
    if active is None:
        return None, ()
    hit = active.lookup(docker_image=image_ref, cuda_arch_list=cuda_arch_list)
    if hit is not None:
        return hit, (hit.docker_ro_mount(container_path),)
    with (gpu_allocator.acquire() if gpu_allocator is not None else contextlib.nullcontext()) as gpu_dev:
        seed = active.get_or_build(
            docker_image=image_ref,
            cuda_arch_list=cuda_arch_list,
            gpu_device=gpu_dev,
        )
    return seed, (seed.docker_ro_mount(container_path),)


def run_script(ctx, image_ref: str, job: dict, task_id: str, rid: str, timeout: int, *,
               memory_mb: int = 2048, pids_limit: int = 64, cpus: float = 1.0, gpus: bool = False,
               tmp_exec: bool = False, tmpfs_mb: int | None = None, compile_cpus: float | None = None,
               ro_mounts: Sequence[Sequence[str]] | None = None,
               extra_env: Mapping[str, str] | None = None) -> dict:
    mem = max(512, min(16384, int(memory_mb)))
    pids = max(16, min(512, int(pids_limit)))
    cpu = _resolve_compile_cpus(ctx, cpus, compile_cpus=compile_cpus)
    eff_tmp_exec = bool(tmp_exec or gpus)
    tmp_mb = _resolve_tmpfs_mb(ctx, tmpfs_mb, default_mb=(2048 if gpus else (512 if eff_tmp_exec else 256)))
    opts = ctx.options if hasattr(ctx, "options") else {}
    pool = opts.get("container_pool")
    gpu_allocator = opts.get("gpu_allocator")
    grade_limiter = opts.get("grade_limiter")
    merged_env: dict[str, str] = _resolve_cuda_compile_env(ctx, cpu) if gpus else {}
    cuda_arch = merged_env.get("TORCH_CUDA_ARCH_LIST")
    if extra_env:
        merged_env.update(extra_env)
    compile_env = merged_env or None
    eff_mounts: list[tuple[str, str]] = list(validate_ro_mounts(ro_mounts))
    if gpus and pool is not None and not any(t == DEFAULT_TRITON_SEED_MOUNT for _, t in eff_mounts):
        tcache = resolve_triton_driver_cache(ctx)
        if tcache is not None:
            try:
                _, seed_mounts = prepare_triton_driver_seed_mount(
                    ctx, image_ref, cuda_arch_list=cuda_arch, gpu_allocator=gpu_allocator, cache=tcache,
                )
                eff_mounts.extend(validate_ro_mounts(seed_mounts))
            except CheckerCompileError as exc:
                logger.debug("triton driver seed fallback for %s: %s", task_id, exc)
    norm_ro_mounts = validate_ro_mounts(eff_mounts)
    if pool is not None:
        from ..core.layer_contracts import ContainerBaseSpec
        base_spec = ContainerBaseSpec(
            image=image_ref, network="none", cpus=cpu, memory_mb=mem, pids_limit=pids,
            read_only_root=True, gpus=bool(gpus), tmp_exec=eff_tmp_exec, tmpfs_mb=tmp_mb,
        )
        with (grade_limiter.acquire() if grade_limiter is not None else contextlib.nullcontext()):
            if isinstance(pool, ContainerPool):
                pool_kwargs: dict = {
                    "task_id": task_id,
                    "timeout": timeout + 30,
                    "gpu_allocator": gpu_allocator,
                    "grade_limiter": grade_limiter,
                    "extra_env": compile_env,
                }
                if norm_ro_mounts:
                    pool_kwargs["ro_mounts"] = norm_ro_mounts
                ev = pool.execute_stateless(base_spec, {**job, "memory_mb": mem}, **pool_kwargs)
            else:
                ev = pool.execute_stateless(base_spec, {**job, "memory_mb": mem}, task_id=task_id, timeout=timeout + 30)
        result = ev.get("result") or {}
        raw_status = ev.get("status")
        ok = raw_status == "completed" and result.get("error") is None and isinstance(result.get("passed"), bool)
        detail = result.get("detail")
        detail_reason = detail.get("reason") if isinstance(detail, dict) else None
        grader_status = raw_status if (ok or raw_status in _PRESERVED_INFRA_STATUSES) else "grader_error"
        out = {"grader_status": grader_status,
               "grader_executed_in_docker": ev.get("exit_code") is not None,
               "grader_image": image_ref, "grader_image_id": None, "grader_network": "none",
               "grader_pool_reused": bool(ev.get("pool_reused")),
               "grader_error": result.get("error") or (None if ok else (detail_reason or (ev.get("stderr") or "")[-300:])),
               "score": result.get("score"), "grader_detail": detail,
               "passed": result.get("passed") if ok else None}
        if ev.get("gpu_id") is not None:
            out["grader_gpu_id"] = ev["gpu_id"]
        return out
    spec = HarnessSpec("script-grader/v1", image_ref, ("--",), network="none", result_mode="file",
                       max_seconds=timeout + 30, cpus=cpu, memory_mb=mem, pids_limit=pids, read_only_root=True,
                       cap_add=("SETUID", "SETGID", "DAC_READ_SEARCH"), private_input=True, transfer="copy",
                       tmp_exec=eff_tmp_exec, gpus=bool(gpus), tmpfs_mb=tmp_mb)
    with (grade_limiter.acquire() if grade_limiter is not None else contextlib.nullcontext()):
        if isinstance(ctx.runner, DockerRunner):
            run_kwargs: dict = {
                "run_id": rid,
                "state_dir": ctx.state_dir,
                "gpu_allocator": gpu_allocator,
                "grade_limiter": grade_limiter,
                "compile_env": compile_env,
            }
            if norm_ro_mounts:
                run_kwargs["ro_mounts"] = norm_ro_mounts
            evidence = ctx.runner.run(spec, DockerTask(task_id, {**job, "memory_mb": mem}), **run_kwargs)
        else:
            evidence = ctx.runner.run(spec, DockerTask(task_id, {**job, "memory_mb": mem}), run_id=rid, state_dir=ctx.state_dir)
    result = evidence.result or {}
    raw_status = evidence.status
    ok = raw_status == "completed" and result.get("error") is None and isinstance(result.get("passed"), bool)
    detail = result.get("detail")
    detail_reason = detail.get("reason") if isinstance(detail, dict) else None
    grader_status = raw_status if (ok or raw_status in _PRESERVED_INFRA_STATUSES) else "grader_error"
    out = {"grader_status": grader_status, "grader_executed_in_docker": evidence.exit_code is not None,
           "grader_image": evidence.image, "grader_image_id": evidence.image_id, "grader_network": "none",
           "grader_error": result.get("error") or (None if ok else (detail_reason or (evidence.stderr or "")[-300:])),
           "score": result.get("score"), "grader_detail": detail,
           "passed": result.get("passed") if ok else None}
    if getattr(evidence, "gpu_id", None) is not None:
        out["grader_gpu_id"] = evidence.gpu_id
    return out


def run_program(ctx, image_ref: str, job: dict, task_id: str, rid: str, timeout: int, *,
                ro_mounts: Sequence[Sequence[str]] | None = None,
                extra_env: Mapping[str, str] | None = None,
                checker_cache: CheckerCompileCache | None = None,
                checker_flags: Sequence[str] = DEFAULT_AETHERCODE_FLAGS,
                checker_mount_path: str = DEFAULT_CACHED_CHECKER_PATH) -> dict:
    """Candidate code against stdin/stdout tests in the program grader (``mode: program`` of the grader image)."""
    tests_val = job.get("tests")
    tests_bytes = 0
    max_test_bytes = 0
    if isinstance(tests_val, list):
        for item in tests_val:
            if isinstance(item, dict):
                tb = len(item.get("input") or "") + len(item.get("output") or "")
                tests_bytes += tb
                if tb > max_test_bytes:
                    max_test_bytes = tb
    tests_mb = tests_bytes // (1024 * 1024)
    max_test_mb = max_test_bytes // (1024 * 1024)
    cand_mem = int(job.get("memory_mb", 1024))
    base_mem = max(1024, cand_mem + 512)
    # Large test suites (e.g. AetherCode 0.6-1.4 GiB JSON payloads) require container headroom for
    # json.load() in the grader parent; the candidate itself remains bounded by job["memory_mb"].
    mem = min(12288, max(base_mem, cand_mem + 1024 + tests_mb * 4)) if tests_mb > 64 else base_mem
    tmpfs_mb = _resolve_tmpfs_mb(ctx, None, default_mb=max(512, min(2048, max_test_mb * 3 + 256)))
    cpu = _resolve_compile_cpus(ctx, 1.0)
    opts = ctx.options if hasattr(ctx, "options") else {}
    pool = opts.get("container_pool")
    grade_limiter = opts.get("grade_limiter")

    eff_mounts: list[tuple[str, str]] = list(validate_ro_mounts(ro_mounts))
    eff_env: dict[str, str] = dict(extra_env or {})
    cached_checker: CachedChecker | None = None
    checker_src = job.get("checker")
    if isinstance(checker_src, str) and is_cpp_checker_source(checker_src):
        active_cache = checker_cache if checker_cache is not None else resolve_checker_compile_cache(ctx)
        if active_cache is not None:
            try:
                cached_checker, chk_mounts, chk_env = prepare_cached_checker_mount(
                    ctx,
                    image_ref,
                    checker_src,
                    flags=checker_flags,
                    container_path=checker_mount_path,
                    cache=active_cache,
                )
                eff_mounts.extend(validate_ro_mounts(chk_mounts))
                eff_env.update(chk_env)
            except CheckerCompileError as exc:
                if opts.get("strict_checker_cache"):
                    raise
                logger.debug("checker compile cache fallback for %s: %s", task_id, exc)

    norm_ro_mounts = validate_ro_mounts(eff_mounts)
    compile_env = eff_env or None
    cache_meta = (
        {"grader_checker_cache_hit": cached_checker.cache_hit, "grader_checker_cache_key": cached_checker.cache_key}
        if cached_checker is not None
        else {}
    )

    # Pooled containers mount a 64 MiB /input tmpfs; bypass pooling for large test payloads.
    if pool is not None and tests_mb < 32:
        from ..core.layer_contracts import ContainerBaseSpec
        base_spec = ContainerBaseSpec(
            image=image_ref, network="none", cpus=cpu, memory_mb=mem, pids_limit=128,
            read_only_root=True, tmpfs_mb=tmpfs_mb, tmp_exec=True,
        )
        with (grade_limiter.acquire() if grade_limiter is not None else contextlib.nullcontext()):
            if isinstance(pool, ContainerPool):
                pool_kwargs = {
                    "task_id": task_id,
                    "timeout": timeout,
                    "grade_limiter": grade_limiter,
                }
                if compile_env:
                    pool_kwargs["extra_env"] = compile_env
                if norm_ro_mounts:
                    pool_kwargs["ro_mounts"] = norm_ro_mounts
                ev = pool.execute_stateless(base_spec, {**job, "mode": "program"}, **pool_kwargs)
            else:
                ev = pool.execute_stateless(base_spec, {**job, "mode": "program"}, task_id=task_id, timeout=timeout)
        result = ev.get("result") or {}
        raw_status = ev.get("status")
        done = raw_status == "completed" and result.get("error") is None and isinstance(result.get("passed"), bool)
        grader_status = raw_status if (done or raw_status in _PRESERVED_INFRA_STATUSES) else "grader_error"
        detail = result.get("detail")
        detail_reason = detail.get("reason") if isinstance(detail, dict) else None
        grader_error = result.get("error") or (None if done else (detail_reason or (ev.get("stderr") or "")[-300:] or None))
        return {"grader_status": grader_status,
                "grader_executed_in_docker": ev.get("exit_code") is not None, "grader_image": image_ref,
                "grader_image_id": None, "grader_network": "none",
                "grader_pool_reused": bool(ev.get("pool_reused")),
                "grader_error": grader_error,
                "tests_run": result.get("tests_run"), "tests_passed": result.get("tests_passed"),
                "first_failure": result.get("first_failure"), "passed": result.get("passed") if done else None,
                **cache_meta}
    spec = HarnessSpec("program-grader/v1", image_ref, ("--",), network="none", result_mode="file",
                       max_seconds=timeout, cpus=cpu, memory_mb=mem,
                       pids_limit=128, read_only_root=True, cap_add=("SETUID", "SETGID", "DAC_READ_SEARCH"),
                       private_input=True, transfer="copy", tmp_exec=True, tmpfs_mb=tmpfs_mb)
    with (grade_limiter.acquire() if grade_limiter is not None else contextlib.nullcontext()):
        if isinstance(ctx.runner, DockerRunner):
            run_kwargs = {
                "run_id": rid,
                "state_dir": ctx.state_dir,
                "grade_limiter": grade_limiter,
            }
            if compile_env:
                run_kwargs["compile_env"] = compile_env
            if norm_ro_mounts:
                run_kwargs["ro_mounts"] = norm_ro_mounts
            evidence = ctx.runner.run(spec, DockerTask(task_id, {**job, "mode": "program"}), **run_kwargs)
        else:
            evidence = ctx.runner.run(spec, DockerTask(task_id, {**job, "mode": "program"}), run_id=rid, state_dir=ctx.state_dir)
    result = evidence.result or {}
    raw_status = evidence.status
    done = raw_status == "completed" and result.get("error") is None and isinstance(result.get("passed"), bool)
    grader_status = raw_status if (done or raw_status in _PRESERVED_INFRA_STATUSES) else "grader_error"
    detail = result.get("detail")
    detail_reason = detail.get("reason") if isinstance(detail, dict) else None
    grader_error = result.get("error") or (None if done else (detail_reason or (evidence.stderr or "")[-300:] or None))
    return {"grader_status": grader_status,
            "grader_executed_in_docker": evidence.exit_code is not None, "grader_image": evidence.image,
            "grader_image_id": evidence.image_id, "grader_network": "none",
            "grader_error": grader_error,
            "tests_run": result.get("tests_run"), "tests_passed": result.get("tests_passed"),
            "first_failure": result.get("first_failure"), "passed": result.get("passed") if done else None,
            **cache_meta}


def render_files(ctx, image_ref: str, files: dict[str, bytes], task_id: str, rid: str) -> dict:
    """Office files (and text files) as text: ``{name: {"text", "format", "truncated"} | {"error"}}``, rendered
    in the grader image with no network (``mode: render`` of benchmarks/script-grader)."""
    spec = HarnessSpec("render/v1", image_ref, ("--",), network="none", result_mode="file", max_seconds=180,
                       cpus=1.0, memory_mb=1536, pids_limit=32, read_only_root=True,
                       cap_add=("SETUID", "SETGID", "DAC_READ_SEARCH"), private_input=True, transfer="copy")
    job = {"mode": "render", "files": {name: base64.b64encode(data).decode() for name, data in files.items()}}
    grade_limiter = ctx.options.get("grade_limiter") if hasattr(ctx, "options") else None
    with (grade_limiter.acquire() if grade_limiter is not None else contextlib.nullcontext()):
        evidence = ctx.runner.run(spec, DockerTask(task_id, job), run_id=rid, state_dir=ctx.state_dir)
    result = evidence.result or {}
    if evidence.status != "completed" or result.get("error"):
        raise RuntimeError(f"{task_id}: rendering failed: {result.get('error') or (evidence.stderr or '')[-300:]}")
    return result["texts"]
