"""Unit & equivalence tests for multi-GPU slot allocation, decoupled LLM/grading pipeline,
and alignment-safe CUDA compile optimizations."""
from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dynbench.benchmarks import runner as bench_runner
from dynbench.benchmarks.base import ModelHandle, RunContext, TaskKind
from dynbench.benchmarks.kinds.phibench import PhiBenchTask
from dynbench.cli.main import parser as cli_parser
from dynbench.compose.kernels import detect_kernel_backend, normalize_kernel_result
from dynbench.compose.runners import run_program, run_script
from dynbench.core.config import ModelEndpoint
from dynbench.core.layer_contracts import ContainerBaseSpec
from dynbench.core.models import ModelResponse
from dynbench.execution.docker import DockerRunner, DockerTask, HarnessSpec
from dynbench.execution.gpu import (
    GPUAllocator,
    GradeLimiter,
    detect_cuda_arch_list,
    detect_gpu_ids,
    gpu_docker_flags,
)
from dynbench.execution.pool import ContainerPool


def _fake_smi(stdout: str, returncode: int = 0):
    def _run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, returncode, stdout, "")
    return _run


class GPUAllocatorAndArchTests(unittest.TestCase):
    def test_detect_gpu_ids_env_and_nvidia_smi_and_validation(self) -> None:
        self.assertEqual(detect_gpu_ids(env={"DYNBENCH_GPU_IDS": "0, 1, 2, 3, 1"}), ("0", "1", "2", "3"))
        self.assertEqual(detect_gpu_ids(env={"DYNBENCH_GPU_IDS": "2"}), ("2",))
        with self.assertRaises(ValueError):
            detect_gpu_ids(env={"DYNBENCH_GPU_IDS": "0;rm -rf /"})
        self.assertEqual(detect_gpu_ids(env={}, run=_fake_smi("0\n1\n2\n3\n")), ("0", "1", "2", "3"))
        self.assertEqual(detect_gpu_ids(env={}, run=_fake_smi("", returncode=1)), ())

    def test_detect_cuda_arch_list_precedence_and_validation(self) -> None:
        self.assertEqual(
            detect_cuda_arch_list(env={"DYNBENCH_CUDA_ARCH_LIST": "8.9", "TORCH_CUDA_ARCH_LIST": "8.0"}),
            "8.9",
        )
        self.assertEqual(detect_cuda_arch_list(env={"TORCH_CUDA_ARCH_LIST": "8.9+PTX"}), "8.9+PTX")
        self.assertEqual(detect_cuda_arch_list(env={}, run=_fake_smi("8.9\n8.9\n8.9\n8.9\n")), "8.9")
        self.assertEqual(detect_cuda_arch_list(env={}, run=_fake_smi("8.9\n9.0\n8.9\n")), "8.9;9.0")
        self.assertIsNone(detect_cuda_arch_list(env={}, run=_fake_smi("", returncode=1)))
        with self.assertRaises(ValueError):
            detect_cuda_arch_list(env={"DYNBENCH_CUDA_ARCH_LIST": "8.9;echo pwn"})

    def test_gpu_docker_flags_formats_exclusive_and_fallback(self) -> None:
        self.assertEqual(gpu_docker_flags(None), ["--gpus", "all"])
        self.assertEqual(gpu_docker_flags("0"), ["--gpus", '"device=0"'])
        self.assertEqual(gpu_docker_flags("1,3"), ["--gpus", '"device=1,3"'])
        with self.assertRaises(ValueError):
            gpu_docker_flags("0 --privileged")

    def test_single_auto_gpu_serializes_and_falls_back_to_all(self) -> None:
        alloc = GPUAllocator(env={}, run=_fake_smi("0\n"))
        self.assertFalse(alloc.exclusive_enabled)
        self.assertEqual(alloc.count, 1)
        active = {"n": 0, "peak": 0}
        lock = threading.Lock()
        seen = []

        def worker():
            with alloc.acquire() as dev:
                with lock:
                    active["n"] += 1
                    active["peak"] = max(active["peak"], active["n"])
                    seen.append(dev)
                time.sleep(0.03)
                with lock:
                    active["n"] -= 1

        with ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(lambda _: worker(), range(3)))
        self.assertEqual(active["peak"], 1)
        self.assertEqual(seen, [None, None, None])
        self.assertEqual(alloc.stats()["in_use"], 0)

    def test_explicit_single_gpu_pins_exact_device(self) -> None:
        alloc = GPUAllocator(env={"DYNBENCH_GPU_IDS": "2"})
        self.assertTrue(alloc.exclusive_enabled)
        with alloc.acquire() as dev:
            self.assertEqual(dev, "2")
        self.assertEqual(alloc.stats()["in_use"], 0)

    def test_four_gpu_exclusive_checkout_zero_collision_and_release_on_error(self) -> None:
        alloc = GPUAllocator(gpu_ids=("0", "1", "2", "3"))
        self.assertTrue(alloc.exclusive_enabled)
        lock = threading.Lock()
        live_set: set[str] = set()
        collisions: list[str] = []
        assigned: list[str] = []

        def job(idx: int) -> None:
            with alloc.acquire() as dev:
                self.assertIsNotNone(dev)
                with lock:
                    if dev in live_set:
                        collisions.append(dev)
                    live_set.add(dev)
                    assigned.append(dev)
                try:
                    time.sleep(0.04)
                    if idx == 2:
                        raise RuntimeError("boom")
                finally:
                    with lock:
                        live_set.discard(dev)

        errors = []
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(job, i) for i in range(8)]
            for f in futs:
                try:
                    f.result()
                except RuntimeError as exc:
                    errors.append(str(exc))

        self.assertEqual(errors, ["boom"])
        self.assertEqual(collisions, [])
        self.assertEqual(set(assigned), {"0", "1", "2", "3"})
        self.assertEqual(alloc.stats()["in_use"], 0)
        self.assertEqual(alloc.stats()["available"], 4)
        self.assertEqual(alloc.stats()["peak_in_use"], 4)

    def test_preferred_gpu_affinity_and_multi_gpu_count(self) -> None:
        alloc = GPUAllocator(gpu_ids=("0", "1", "2", "3"))
        with alloc.acquire(preferred=("2",)) as dev:
            self.assertEqual(dev, "2")
        with alloc.acquire(count=2) as dev2:
            self.assertIsNotNone(dev2)
            self.assertEqual(len(dev2.split(",")), 2)
        self.assertEqual(alloc.stats()["in_use"], 0)


class DockerRunnerAndPoolGPUTests(unittest.TestCase):
    def test_docker_runner_exclusive_gpu_arch_injection_tmpfs_and_timeout_release(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[1:4] == ["image", "inspect", "--format={{.Id}}"]:
                return subprocess.CompletedProcess(cmd, 0, "sha256:" + "a" * 64 + "\n", "")
            if "--format={{json .RepoDigests}}" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps([cmd[-1]]), "")
            if cmd[1] == "run" and kwargs.get("timeout") == 1:
                raise subprocess.TimeoutExpired(cmd, 1)
            if cmd[1] == "run":
                out_mount = next(x for x in cmd if x.endswith(":/output:rw"))
                Path(out_mount.rsplit(":", 2)[0], "result.json").write_text('{"passed": true}', encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        alloc = GPUAllocator(gpu_ids=("0", "1"))
        runner = DockerRunner(run=fake_run, gpu_allocator=alloc)
        spec = HarnessSpec(
            "script-grader/v1",
            "example/kernel@sha256:" + "a" * 64,
            ("--",),
            gpus=True,
            tmp_exec=True,
            read_only_root=False,
            tmpfs_mb=1536,
            max_seconds=10,
        )
        with mock.patch("dynbench.execution.docker.detect_cuda_arch_list", return_value="8.9"):
            ev = runner.run(spec, DockerTask("t1", {}))
        self.assertEqual(ev.status, "completed")
        self.assertEqual(ev.gpu_id, "0")
        run_cmd = next(c for c in calls if c[1] == "run")
        self.assertIn("--gpus", run_cmd)
        self.assertEqual(run_cmd[run_cmd.index("--gpus") + 1], '"device=0"')
        self.assertIn("TORCH_CUDA_ARCH_LIST=8.9", run_cmd)
        self.assertIn("/tmp:rw,exec,nosuid,size=1536m", run_cmd)
        self.assertEqual(alloc.stats()["in_use"], 0)

        # Timeout must still release GPU slot cleanly!
        spec_to = HarnessSpec(
            "script-grader/v1",
            "example/kernel@sha256:" + "a" * 64,
            ("--",),
            gpus=True,
            max_seconds=1,
        )
        with mock.patch("dynbench.execution.docker.detect_cuda_arch_list", return_value="8.9"):
            ev_to = runner.run(spec_to, DockerTask("t2", {}))
        self.assertEqual(ev_to.status, "environment_timeout_error")
        self.assertEqual(alloc.stats()["in_use"], 0)

    def test_container_pool_maintains_per_gpu_warm_slots_and_resolves_custom_entrypoint(self) -> None:
        lock = threading.Lock()
        spawn_cmds: list[list[str]] = []
        exec_cmds: list[list[str]] = []
        active_gpus: set[str] = set()
        collisions: list[str] = []
        ctr_gpu: dict[str, str] = {}

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["docker", "image", "inspect"]:
                if "--format={{json .Config.Entrypoint}}" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, '["python", "/opt/sol_execbench_grader.py"]\n', "")
                return subprocess.CompletedProcess(cmd, 0, "sha256:" + "d" * 64 + "\n", "")
            if cmd[:2] == ["docker", "run"]:
                name = cmd[cmd.index("--name") + 1]
                gpu_val = cmd[cmd.index("--gpus") + 1]
                with lock:
                    spawn_cmds.append(list(cmd))
                    ctr_gpu[name] = gpu_val
                return subprocess.CompletedProcess(cmd, 0, "cid\n", "")
            if cmd[:2] == ["docker", "rm"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:2] == ["docker", "exec"]:
                if "/opt/sol_execbench_grader.py" in cmd:
                    name = cmd[cmd.index("/opt/sol_execbench_grader.py") - 2]
                    g = ctr_gpu[name]
                    with lock:
                        exec_cmds.append(list(cmd))
                        if g in active_gpus:
                            collisions.append(g)
                        active_gpus.add(g)
                    time.sleep(0.05)
                    with lock:
                        active_gpus.discard(g)
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if any("result.json" in str(a) for a in cmd):
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"passed": True, "score": 1.0, "error": None}).encode("utf-8"), b"",
                    )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        alloc = GPUAllocator(gpu_ids=("0", "1", "2", "3"))
        spec = ContainerBaseSpec(
            image="dynbench/sol-execbench@sha256:" + "d" * 64,
            gpus=True,
            tmp_exec=True,
            tmpfs_mb=2048,
        )
        with mock.patch("dynbench.execution.pool.detect_cuda_arch_list", return_value="8.9"):
            with ContainerPool(max_per_image=4, run=fake_run, gpu_allocator=alloc) as pool:
                with ThreadPoolExecutor(max_workers=8) as ex:
                    results = list(
                        ex.map(
                            lambda i: pool.execute_stateless(spec, {"i": i}, task_id=f"t{i}", timeout=30),
                            range(8),
                        )
                    )
                self.assertEqual(collisions, [])
                self.assertTrue(all(r["status"] == "completed" for r in results))
                assigned_gpus = {r["gpu_id"] for r in results}
                self.assertEqual(assigned_gpus, {"0", "1", "2", "3"})
                self.assertEqual(pool.stats()["launched"], 4)
                self.assertEqual(pool.stats()["reused"], 4)
                # Every spawned container got an exclusive device and TORCH_CUDA_ARCH_LIST=8.9
                self.assertEqual(len(spawn_cmds), 4)
                for cmd in spawn_cmds:
                    self.assertIn("TORCH_CUDA_ARCH_LIST=8.9", cmd)
                    self.assertIn(cmd[cmd.index("--gpus") + 1], {'"device=0"', '"device=1"', '"device=2"', '"device=3"'})
                # Custom image ENTRYPOINT was resolved and used
                self.assertEqual(len(exec_cmds), 8)
                self.assertEqual(alloc.stats()["in_use"], 0)

    def test_sequential_gpu_pool_prefers_warm_gpu_slot(self) -> None:
        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["docker", "image", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, "sha256:" + "e" * 64 + "\n", "")
            if cmd[:2] == ["docker", "exec"] and any("result.json" in str(a) for a in cmd):
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"passed": True, "score": 1.0, "error": None}).encode("utf-8"), b"",
                )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        alloc = GPUAllocator(gpu_ids=("0", "1", "2", "3"))
        spec = ContainerBaseSpec(image="dynbench/kernel@sha256:" + "e" * 64, gpus=True, tmp_exec=True)
        with mock.patch("dynbench.execution.pool.detect_cuda_arch_list", return_value="8.9"):
            with ContainerPool(max_per_image=4, run=fake_run, gpu_allocator=alloc) as pool:
                r1 = pool.execute_stateless(spec, {"i": 1}, task_id="t1", timeout=30)
                r2 = pool.execute_stateless(spec, {"i": 2}, task_id="t2", timeout=30)
                self.assertEqual(r1["gpu_id"], "0")
                self.assertEqual(r2["gpu_id"], "0")
                self.assertFalse(r1["pool_reused"])
                self.assertTrue(r2["pool_reused"])
                self.assertEqual(pool.stats()["launched"], 1)

    def test_pool_scrub_script_wipes_nonroot_0700_subdirs(self) -> None:
        from dynbench.execution.pool import _SCRUB_EPHEMERAL_PY
        self.assertIn("os.setuid(uid)", _SCRUB_EPHEMERAL_PY)
        self.assertIn("os.chmod", _SCRUB_EPHEMERAL_PY)
        self.assertIn("leftover", _SCRUB_EPHEMERAL_PY)
        # Verify the embedded scrub script parses cleanly as valid Python.
        compile(_SCRUB_EPHEMERAL_PY, "<pool_scrub>", "exec")


class ComposeRunnersAndPhiBenchTests(unittest.TestCase):
    def test_run_script_compile_cpus_and_cuda_arch_and_kernel_metadata(self) -> None:
        seen_specs: list[HarnessSpec] = []
        seen_compile_env: list[dict | None] = []

        class InspectRunner(DockerRunner):
            def run(self, spec, task, *, run_id=None, state_dir=None, env=None,
                    gpu_allocator=None, gpu_device=None, grade_limiter=None, compile_env=None):
                seen_specs.append(spec)
                seen_compile_env.append(dict(compile_env or {}))
                from dynbench.execution.docker import RunEvidence
                return RunEvidence(
                    "completed", task.task_id, spec.harness_id, spec.protocol_hash, spec.image,
                    "sha256:" + "f" * 64, 0.0, 0.1, 0,
                    result={"passed": True, "score": 1.0, "detail": {"speedup": 1.5}, "error": None},
                    gpu_id="2",
                )

        with tempfile.TemporaryDirectory() as tmp:
            ctx = RunContext(Path(tmp), Path(tmp), options={"compile_cpus": 8.0, "cuda_arch_list": "8.9"})
            ctx._runner = InspectRunner()
            out = run_script(
                ctx, "dynbench/kernel@sha256:" + "f" * 64, {"script": "pass"},
                "t1", "rid1", 60, cpus=4.0, gpus=True,
            )
            self.assertTrue(out["passed"])
            self.assertEqual(out["grader_gpu_id"], "2")
            self.assertEqual(seen_specs[0].cpus, 8.0)
            self.assertEqual(
                seen_compile_env[0],
                {
                    "TORCH_CUDA_ARCH_LIST": "8.9",
                    "MAX_JOBS": "8",
                    "NVCC_APPEND_FLAGS": "--threads=8",
                },
            )

            # Respect explicit disable of NVCC_APPEND_FLAGS and custom cuda_max_jobs override.
            ctx_custom = RunContext(
                Path(tmp),
                Path(tmp),
                options={"compile_cpus": 4.0, "cuda_arch_list": "8.9", "cuda_max_jobs": 2, "nvcc_threads": 0},
            )
            ctx_custom._runner = InspectRunner()
            seen_compile_env.clear()
            run_script(
                ctx_custom, "dynbench/kernel@sha256:" + "f" * 64, {"script": "pass"},
                "t2", "rid2", 60, cpus=4.0, gpus=True,
            )
            self.assertEqual(seen_compile_env[0], {"TORCH_CUDA_ARCH_LIST": "8.9", "MAX_JOBS": "2"})

            norm = normalize_kernel_result(out, {"backend": "cuda", "gpu_available": True, "gpu_name": "RTX 4090", "cuda_arch_list": "8.9"})
            self.assertEqual(norm["gpu_id"], "2")
            self.assertEqual(norm["cuda_arch_list"], "8.9")
            self.assertEqual(norm["speedup"], 1.5)

    def test_triton_driver_cache_allowlist_tamper_detection_and_pool_seeding(self) -> None:
        from dynbench.compose.compile_cache import DEFAULT_TRITON_SEED_MOUNT, TritonDriverCache

        img = "dynbench/sol-execbench@sha256:" + "c" * 64
        build_cmds: list[list[str]] = []

        def fake_build_run(cmd, **kwargs):
            build_cmds.append(list(cmd))
            if cmd[:3] == ["docker", "image", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, "sha256:" + "c" * 64 + "\n", "")
            if cmd[:2] == ["docker", "run"]:
                for idx, arg in enumerate(cmd):
                    if arg == "-v" and cmd[idx + 1].endswith(":/seed_out:rw"):
                        out_dir = Path(cmd[idx + 1].split(":", 1)[0])
                        # Write allowlisted cuda_utils.so AND a decoy non-allowlisted candidate file.
                        hdir = out_dir / "q4oIpkjOtdHHfi8xBkm4jC4JWIk5AjKtN8WRkZb8MD8"
                        hdir.mkdir(parents=True, exist_ok=True)
                        (hdir / "cuda_utils.so").write_bytes(b"\x7fELF-static-triton-driver")
                        (hdir / "unexpected_candidate.so").write_bytes(b"should-be-dropped")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            tcache = TritonDriverCache(td / "triton-cache", run_fn=fake_build_run)
            seed = tcache.get_or_build(docker_image=img, cuda_arch_list="8.9", gpu_device="3")
            self.assertFalse(seed.cache_hit)
            # Only allowlisted cuda_utils.so is retained (decoy dropped).
            self.assertEqual(list(seed.files.keys()), ["q4oIpkjOtdHHfi8xBkm4jC4JWIk5AjKtN8WRkZb8MD8/cuda_utils.so"])
            self.assertFalse((seed.seed_dir / "q4oIpkjOtdHHfi8xBkm4jC4JWIk5AjKtN8WRkZb8MD8" / "unexpected_candidate.so").exists())
            build_run = next(c for c in build_cmds if c[:2] == ["docker", "run"])
            self.assertIn("--network", build_run)
            self.assertIn("--read-only", build_run)
            self.assertIn("--cap-drop=ALL", build_run)
            self.assertIn('"device=3"', build_run)

            # Warm lookup hits without invoking docker run again.
            calls_before = len(build_cmds)
            hit = tcache.lookup(docker_image=img, cuda_arch_list="8.9")
            self.assertIsNotNone(hit)
            self.assertTrue(hit.cache_hit)
            self.assertEqual(len(build_cmds), calls_before)

            # Tampering with seed binary triggers SHA-256 mismatch and clean rebuild.
            target_so = seed.seed_dir / "q4oIpkjOtdHHfi8xBkm4jC4JWIk5AjKtN8WRkZb8MD8" / "cuda_utils.so"
            target_so.parent.chmod(0o755)
            target_so.chmod(0o644)
            target_so.write_bytes(b"TAMPERED")
            rebuilt = tcache.get_or_build(docker_image=img, cuda_arch_list="8.9", gpu_device="3")
            self.assertFalse(rebuilt.cache_hit)
            self.assertEqual(tcache.stats()["corrupt_rebuilds"], 1)
            self.assertEqual(
                (rebuilt.seed_dir / "q4oIpkjOtdHHfi8xBkm4jC4JWIk5AjKtN8WRkZb8MD8" / "cuda_utils.so").read_bytes(),
                b"\x7fELF-static-triton-driver",
            )

            # Pool + run_script wiring mounts :ro seed and copies into /tmp/triton_cache AFTER wiping /tmp.
            pool_cmds: list[list[str]] = []

            def fake_pool_run(cmd, **kwargs):
                pool_cmds.append(list(cmd))
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 0, "sha256:" + "c" * 64 + "\n", "")
                if cmd[:2] == ["docker", "exec"] and any("result.json" in str(a) for a in cmd):
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"passed": True, "score": 1.0, "error": None}).encode("utf-8"), b"",
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            alloc = GPUAllocator(gpu_ids=("0", "1"))
            with ContainerPool(max_per_image=2, run=fake_pool_run, gpu_allocator=alloc) as pool:
                ctx = RunContext(
                    td, td,
                    options={
                        "container_pool": pool,
                        "gpu_allocator": alloc,
                        "cuda_arch_list": "8.9",
                        "triton_driver_cache": tcache,
                    },
                )
                out = run_script(ctx, img, {"script": "pass"}, "t-triton", "rid-t", 60, cpus=4.0, gpus=True)
                self.assertTrue(out["passed"])
                spawn = next(c for c in pool_cmds if c[:2] == ["docker", "run"])
                self.assertIn(f"{rebuilt.seed_dir}:{DEFAULT_TRITON_SEED_MOUNT}:ro", spawn)
                prep = next(c for c in pool_cmds if c[:2] == ["docker", "exec"] and "-i" in c)
                prep_sh = prep[-1]
                self.assertIn("find /input /output /tmp -mindepth 1 -delete", prep_sh)
                self.assertIn("cp -r /opt/triton_driver_seed/. /tmp/triton_cache/", prep_sh)
                self.assertLess(
                    prep_sh.index("find /input /output /tmp -mindepth 1 -delete"),
                    prep_sh.index("cp -r /opt/triton_driver_seed/. /tmp/triton_cache/"),
                )

    def test_phibench_concurrent_controls_allocate_distinct_gpus_and_arch(self) -> None:
        kind = PhiBenchTask()
        alloc = GPUAllocator(gpu_ids=("0", "1", "2", "3"))
        lock = threading.Lock()
        start_gpus: dict[str, str] = {}
        verify_gpus: dict[str, str] = {}
        arch_seen: list[str] = []

        def fake_docker(*args, **kwargs):
            if args and args[0] == "run":
                name = args[args.index("--name") + 1]
                g = args[args.index("--gpus") + 1]
                with lock:
                    if "-d" in args:
                        start_gpus[name] = g
                    else:
                        verify_gpus[name] = g
                    if "TORCH_CUDA_ARCH_LIST=8.9" in args:
                        arch_seen.append(name)
                time.sleep(0.04)
            return subprocess.CompletedProcess(args, 0, b"", b"")

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            (td / "tests").mkdir()
            (td / "task.toml").write_text("[verifier]\ntimeout_sec = 60\n[environment]\ncpus = 4\nmemory_mb = 4096\n", encoding="utf-8")

            def run_one(idx: int):
                ctx = RunContext(td, td, options={"gpu_allocator": alloc, "cuda_arch_list": "8.9"})
                rec = SimpleNamespace(
                    task=SimpleNamespace(task_id=f"phi-bench:kfc/t{idx}", payload={}),
                    reference={"gpus": 1, "reward_class": "implementation", "has_negative_control": False},
                )
                with (
                    mock.patch.object(kind, "_docker", return_value=fake_docker),
                    mock.patch.object(kind, "_gpu_info", return_value={"available": True, "compute_cap": "8.9"}),
                    mock.patch.object(kind, "task_image", return_value={"image_id": "img-gpu", "limits": kind.limits, "gpus": 1}),
                    mock.patch.object(kind, "_task_dir", return_value=td),
                    mock.patch.object(kind, "task_limits", return_value=kind.limits),
                    mock.patch.object(kind, "_assert_zero_leak_and_fingerprint", return_value={"digests": {"/bin/bash": {"exists": True}}, "hooks": {}}),
                    mock.patch.object(kind, "_verify_binaries_unchanged", return_value=True),
                    mock.patch.object(kind, "_apply_solve_variant", return_value=None),
                ):
                    return kind.controls(ctx, {"benchmark_id": "phi-bench-upstream"}, [rec])

            with ThreadPoolExecutor(max_workers=4) as ex:
                list(ex.map(run_one, range(4)))

        self.assertEqual(set(start_gpus.values()), {'"device=0"', '"device=1"', '"device=2"', '"device=3"'})
        # Every verify container reused the exact GPU slot assigned to its agent container!
        for cname, g in start_gpus.items():
            self.assertEqual(verify_gpus[f"{cname}-verify"], g)
        self.assertGreaterEqual(len(arch_seen), 8)
        self.assertEqual(alloc.stats()["in_use"], 0)


class DecoupledPipelineTests(unittest.TestCase):
    def test_grade_limiter_is_thread_reentrant_and_bounds_concurrency(self) -> None:
        limiter = GradeLimiter(2)
        with limiter.acquire() as outer:
            self.assertTrue(outer)
            with limiter.acquire() as inner:
                self.assertFalse(inner)
        self.assertEqual(limiter.stats()["active"], 0)
        self.assertEqual(limiter.stats()["peak"], 1)

    def test_decoupled_llm_jobs_vs_grade_jobs_and_parity(self) -> None:
        """With jobs=8 and grade_jobs=2, LLM calls run concurrently (>2) while Docker grading caps at <=2."""
        llm_lock = threading.Lock()
        llm_active = {"n": 0, "peak": 0}
        grade_lock = threading.Lock()
        grade_active = {"n": 0, "peak": 0}

        class SlowAdapter:
            def generate(self, task, spec, slot):
                with llm_lock:
                    llm_active["n"] += 1
                    llm_active["peak"] = max(llm_active["peak"], llm_active["n"])
                time.sleep(0.08)
                with llm_lock:
                    llm_active["n"] -= 1
                return ModelResponse(f"```python\nFINAL: {task.task_id}\n```", "fake-model", {"input_tokens": 10, "output_tokens": 5}, "stop")

        class FakeDockerGraderKind(TaskKind):
            name = "test-decoupled-docker"
            grader_id = "docker/test-decoupled/v1"
            environment = "docker-grader"

            def load(self, root, entry, limit, *, state_dir=None, auto_pull=False):
                return tuple(
                    SimpleNamespace(
                        task=SimpleNamespace(task_id=f"t-{i}", benchmark_id=entry["benchmark_id"],
                                             source_revision="rev1", payload={"question": f"Q{i}"}),
                        reference={"answer": f"t-{i}"},
                    )
                    for i in range(limit)
                )

            def grade(self, ctx, entry, record, text, *, model=None):
                spec = HarnessSpec("test/v1", "example/grader@sha256:" + "1" * 64, ("--",))
                ev = ctx.runner.run(spec, DockerTask(record.task.task_id, {"text": text}))
                return {"passed": ev.result["passed"], "grader_status": ev.status}

        def fake_docker_run(cmd, **kwargs):
            if cmd[1] == "image":
                return subprocess.CompletedProcess(cmd, 0, "sha256:" + "1" * 64 + "\n", "")
            if cmd[1] == "run":
                with grade_lock:
                    grade_active["n"] += 1
                    grade_active["peak"] = max(grade_active["peak"], grade_active["n"])
                time.sleep(0.06)
                with grade_lock:
                    grade_active["n"] -= 1
                out_mount = next(x for x in cmd if x.endswith(":/output:rw"))
                Path(out_mount.rsplit(":", 2)[0], "result.json").write_text('{"passed": true}', encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        kind = FakeDockerGraderKind()
        entry = {"benchmark_id": "decoupled-demo", "task_kind": kind.name, "provenance": "control", "default_limit": 8}
        catalog = {"catalog_id": "test", "benchmarks": [entry]}
        ep = ModelEndpoint("fake-m1", "fake-model", "openai_compatible", url="https://example.invalid")

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            journal = td / "run.jsonl"
            ctx = RunContext(td, td, options={"jobs": 8, "grade_jobs": 2})
            ctx._runner = DockerRunner(run=fake_docker_run)
            with (
                mock.patch.dict("dynbench.benchmarks.base.KINDS", {kind.name: kind}),
                mock.patch.object(ModelHandle, "from_endpoint", side_effect=lambda e: ModelHandle(e, SlowAdapter(), "fp")),
            ):
                report = bench_runner.run(ctx, catalog, [entry], [ep], limit=8, journal=journal, log=lambda _: None)

            self.assertEqual(report["grade_jobs"], 2)
            rows = report["models"][0]["results"]
            self.assertEqual([r["task_id"] for r in rows], [f"t-{i}" for i in range(8)])
            self.assertTrue(all(r["passed"] is True for r in rows))
            # LLM concurrency exceeded grade_jobs (not serialized by hardware cap!)
            self.assertGreater(llm_active["peak"], 2)
            # Hardware grading strictly respected grade_jobs=2
            self.assertLessEqual(grade_active["peak"], 2)
            self.assertEqual(grade_active["peak"], 2)
            # Journal has all 8 valid JSON lines
            jrows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(jrows), 8)
            # Context options & runner attributes cleanly restored
            self.assertNotIn("grade_limiter", ctx.options)
            self.assertIsNone(ctx._runner._grade_limiter)

            # Verify --resume skips all 8 completed rows cleanly
            with (
                mock.patch.dict("dynbench.benchmarks.base.KINDS", {kind.name: kind}),
                mock.patch.object(ModelHandle, "from_endpoint", side_effect=lambda e: ModelHandle(e, SlowAdapter(), "fp")),
            ):
                resumed = bench_runner.run(ctx, catalog, [entry], [ep], limit=8, journal=journal, resume_from=journal, log=lambda _: None)
            self.assertTrue(all(r.get("resumed") is True for r in resumed["models"][0]["results"]))

            # Verify --stop-on-pass + --cache + --grade-jobs preserves fail-fast & deterministic order
            sop_journal = td / "sop.jsonl"
            ctx_sop = RunContext(td, td, options={"jobs": 4, "grade_jobs": 2, "attempts": 3, "stop_on_pass": True, "cache": {"salt": "s1"}})
            ctx_sop._runner = DockerRunner(run=fake_docker_run)
            with (
                mock.patch.dict("dynbench.benchmarks.base.KINDS", {kind.name: kind}),
                mock.patch.object(ModelHandle, "from_endpoint", side_effect=lambda e: ModelHandle(e, SlowAdapter(), "fp")),
            ):
                sop_report = bench_runner.run(ctx_sop, catalog, [entry], [ep], limit=4, journal=sop_journal, log=lambda _: None)
            sop_rows = sop_report["models"][0]["results"]
            # Every task passes on attempt 0 -> stop_on_pass skips attempts 1 and 2!
            self.assertEqual(len(sop_rows), 4)
            self.assertEqual([r["task_id"] for r in sop_rows], [f"t-{i}" for i in range(4)])
            self.assertTrue(all(r["attempt"] == 0 and r["passed"] is True for r in sop_rows))

    def test_cli_parses_grade_jobs_and_rejects_invalid_values(self) -> None:
        args = cli_parser().parse_args([
            "bench", "run", "--models", "m1", "--jobs", "16", "--grade-jobs", "4",
        ])
        self.assertEqual(args.jobs, 16)
        self.assertEqual(args.grade_jobs, 4)

        with tempfile.TemporaryDirectory() as tmp:
            ctx = RunContext(Path(tmp), Path(tmp), options={"jobs": 4, "grade_jobs": 0})
            with self.assertRaises(ValueError):
                bench_runner.run(ctx, {"catalog_id": "t", "benchmarks": []}, [], [], log=lambda _: None)


if __name__ == "__main__":
    unittest.main()
