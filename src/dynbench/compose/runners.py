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
import os
import re
import subprocess
from pathlib import Path

from ..benchmarks import images
from ..execution.docker import DockerRunner, DockerTask, HarnessSpec
from ..execution.gpu import detect_cuda_arch_list
from ..execution.pool import ContainerPool

DIGEST = re.compile(r".+@sha256:[0-9a-f]{64}")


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


def run_script(ctx, image_ref: str, job: dict, task_id: str, rid: str, timeout: int, *,
               memory_mb: int = 2048, pids_limit: int = 64, cpus: float = 1.0, gpus: bool = False,
               tmpfs_mb: int | None = None, compile_cpus: float | None = None) -> dict:
    mem = max(512, min(16384, int(memory_mb)))
    pids = max(16, min(512, int(pids_limit)))
    cpu = _resolve_compile_cpus(ctx, cpus, compile_cpus=compile_cpus)
    tmp_mb = _resolve_tmpfs_mb(ctx, tmpfs_mb, default_mb=(2048 if gpus else 256))
    opts = ctx.options if hasattr(ctx, "options") else {}
    pool = opts.get("container_pool")
    gpu_allocator = opts.get("gpu_allocator")
    grade_limiter = opts.get("grade_limiter")
    cuda_arch = (opts.get("cuda_arch_list") or detect_cuda_arch_list()) if gpus else None
    compile_env = {"TORCH_CUDA_ARCH_LIST": cuda_arch} if (gpus and cuda_arch) else None
    if pool is not None:
        from ..core.layer_contracts import ContainerBaseSpec
        base_spec = ContainerBaseSpec(
            image=image_ref, network="none", cpus=cpu, memory_mb=mem, pids_limit=pids,
            read_only_root=True, gpus=bool(gpus), tmp_exec=bool(gpus), tmpfs_mb=tmp_mb,
        )
        with (grade_limiter.acquire() if grade_limiter is not None else contextlib.nullcontext()):
            if isinstance(pool, ContainerPool):
                ev = pool.execute_stateless(
                    base_spec, {**job, "memory_mb": mem}, task_id=task_id, timeout=timeout + 30,
                    gpu_allocator=gpu_allocator, grade_limiter=grade_limiter, extra_env=compile_env,
                )
            else:
                ev = pool.execute_stateless(base_spec, {**job, "memory_mb": mem}, task_id=task_id, timeout=timeout + 30)
        result = ev.get("result") or {}
        ok = ev.get("status") == "completed" and result.get("error") is None and isinstance(result.get("passed"), bool)
        out = {"grader_status": ev.get("status") if ok else "grader_error",
               "grader_executed_in_docker": ev.get("exit_code") is not None,
               "grader_image": image_ref, "grader_image_id": None, "grader_network": "none",
               "grader_pool_reused": bool(ev.get("pool_reused")),
               "grader_error": result.get("error") or (None if ok else (ev.get("stderr") or "")[-300:]),
               "score": result.get("score"), "grader_detail": result.get("detail"),
               "passed": result.get("passed") if ok else None}
        if ev.get("gpu_id") is not None:
            out["grader_gpu_id"] = ev["gpu_id"]
        return out
    spec = HarnessSpec("script-grader/v1", image_ref, ("--",), network="none", result_mode="file",
                       max_seconds=timeout + 30, cpus=cpu, memory_mb=mem, pids_limit=pids, read_only_root=True,
                       cap_add=("SETUID", "SETGID", "DAC_READ_SEARCH"), private_input=True, transfer="copy",
                       tmp_exec=bool(gpus), gpus=bool(gpus), tmpfs_mb=tmp_mb)
    with (grade_limiter.acquire() if grade_limiter is not None else contextlib.nullcontext()):
        if isinstance(ctx.runner, DockerRunner):
            evidence = ctx.runner.run(
                spec, DockerTask(task_id, {**job, "memory_mb": mem}), run_id=rid, state_dir=ctx.state_dir,
                gpu_allocator=gpu_allocator, grade_limiter=grade_limiter, compile_env=compile_env,
            )
        else:
            evidence = ctx.runner.run(spec, DockerTask(task_id, {**job, "memory_mb": mem}), run_id=rid, state_dir=ctx.state_dir)
    result = evidence.result or {}
    ok = evidence.status == "completed" and result.get("error") is None and isinstance(result.get("passed"), bool)
    out = {"grader_status": evidence.status if ok else "grader_error", "grader_executed_in_docker": evidence.exit_code is not None,
           "grader_image": evidence.image, "grader_image_id": evidence.image_id, "grader_network": "none",
           "grader_error": result.get("error") or (None if ok else (evidence.stderr or "")[-300:]),
           "score": result.get("score"), "grader_detail": result.get("detail"),
           "passed": result.get("passed") if ok else None}
    if getattr(evidence, "gpu_id", None) is not None:
        out["grader_gpu_id"] = evidence.gpu_id
    return out


def run_program(ctx, image_ref: str, job: dict, task_id: str, rid: str, timeout: int) -> dict:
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
    # Pooled containers mount a 64 MiB /input tmpfs; bypass pooling for large test payloads.
    if pool is not None and tests_mb < 32:
        from ..core.layer_contracts import ContainerBaseSpec
        base_spec = ContainerBaseSpec(
            image=image_ref, network="none", cpus=cpu, memory_mb=mem, pids_limit=128,
            read_only_root=True, tmpfs_mb=tmpfs_mb, tmp_exec=True,
        )
        with (grade_limiter.acquire() if grade_limiter is not None else contextlib.nullcontext()):
            if isinstance(pool, ContainerPool):
                ev = pool.execute_stateless(
                    base_spec, {**job, "mode": "program"}, task_id=task_id, timeout=timeout,
                    grade_limiter=grade_limiter,
                )
            else:
                ev = pool.execute_stateless(base_spec, {**job, "mode": "program"}, task_id=task_id, timeout=timeout)
        result = ev.get("result") or {}
        done = ev.get("status") == "completed" and isinstance(result.get("passed"), bool)
        return {"grader_status": ev.get("status") if done else "grader_error",
                "grader_executed_in_docker": ev.get("exit_code") is not None, "grader_image": image_ref,
                "grader_image_id": None, "grader_network": "none",
                "grader_pool_reused": bool(ev.get("pool_reused")),
                "tests_run": result.get("tests_run"), "tests_passed": result.get("tests_passed"),
                "first_failure": result.get("first_failure"), "passed": result.get("passed") if done else None}
    spec = HarnessSpec("program-grader/v1", image_ref, ("--",), network="none", result_mode="file",
                       max_seconds=timeout, cpus=cpu, memory_mb=mem,
                       pids_limit=128, read_only_root=True, cap_add=("SETUID", "SETGID", "DAC_READ_SEARCH"),
                       private_input=True, transfer="copy", tmp_exec=True, tmpfs_mb=tmpfs_mb)
    with (grade_limiter.acquire() if grade_limiter is not None else contextlib.nullcontext()):
        if isinstance(ctx.runner, DockerRunner):
            evidence = ctx.runner.run(
                spec, DockerTask(task_id, {**job, "mode": "program"}), run_id=rid, state_dir=ctx.state_dir,
                grade_limiter=grade_limiter,
            )
        else:
            evidence = ctx.runner.run(spec, DockerTask(task_id, {**job, "mode": "program"}), run_id=rid, state_dir=ctx.state_dir)
    result = evidence.result or {}
    done = evidence.status == "completed" and isinstance(result.get("passed"), bool)
    return {"grader_status": evidence.status if done else "grader_error",
            "grader_executed_in_docker": evidence.exit_code is not None, "grader_image": evidence.image,
            "grader_image_id": evidence.image_id, "grader_network": "none",
            "tests_run": result.get("tests_run"), "tests_passed": result.get("tests_passed"),
            "first_failure": result.get("first_failure"), "passed": result.get("passed") if done else None}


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
