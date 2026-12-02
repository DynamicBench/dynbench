"""Tests for the local-first 4-layer composable environment engine and multi-OS planner."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.api import (
    ComposableEnvSpec,
    ContainerBaseSpec,
    LocalImageBuilder,
    OverlaySpec,
    resolve_host_execution_plan,
)
from dynbench.cli.main import main as cli_main
from dynbench.platforms.composable_env import (
    BASE_SCHEMA,
    PACK_SCHEMA,
    list_bases,
    list_packs,
    load_base,
    load_pack,
)

ROOT = Path(__file__).resolve().parents[1]
FAKE_DIGEST = "sha256:" + "a" * 64


class ComposableEnvTests(unittest.TestCase):
    # ---- 1. Declarative base & pack recipe loading --------------------------------------------------------------

    def test_load_all_builtin_bases_and_packs(self) -> None:
        bases = list_bases(ROOT)
        packs = list_packs(ROOT)

        self.assertEqual(
            {b.id for b in bases},
            {
                "python-3.12-slim",
                "ubuntu-24.04",
                "cuda-12.4",
                "desktop-linux",
                "android-emulator",
                "vm-linux",
                "vm-windows",
                "vm-macos",
            },
        )
        self.assertEqual({p.id for p in packs}, {"media", "code", "science", "browser", "kernel"})

        for base in bases:
            self.assertEqual(base.schema, BASE_SCHEMA)
            self.assertTrue(base.from_image)
            self.assertEqual(load_base(ROOT, base.id), base)

        for pack in packs:
            self.assertEqual(pack.schema, PACK_SCHEMA)
            self.assertEqual(load_pack(ROOT, pack.id), pack)

        self.assertEqual(load_base(ROOT, "desktop-linux").target_os, "linux-desktop")
        self.assertIn("tini", load_base(ROOT, "python-3.12-slim").apt_packages)
        self.assertIn("ffmpeg", load_pack(ROOT, "media").apt_packages)
        self.assertIn("ripgrep", load_pack(ROOT, "code").apt_packages)
        for vm_id in ("vm-linux", "vm-windows", "vm-macos"):
            vm_base = load_base(ROOT, vm_id)
            self.assertIn("environments/vm/dynbench-vm-entry.sh", vm_base.copy_files)
            df = ComposableEnvSpec(base=vm_id, target_os=vm_base.target_os).render_dockerfile(ROOT)
            self.assertIn('COPY ["environments/vm/dynbench-vm-entry.sh", "dynbench-vm-entry.sh"]', df)
        self.assertIn("math-verify", load_pack(ROOT, "science").pip_packages)
        self.assertIn("playwright", load_pack(ROOT, "browser").pip_packages)

    # ---- 2. Deterministic spec_hash & 4-layer Dockerfile rendering ----------------------------------------------

    def test_spec_hash_determinism_and_sensitivity(self) -> None:
        spec_a = ComposableEnvSpec(
            base="python-3.12-slim",
            packs=("media", "code", "media"),  # duplicate pack deduped preserving order
            benchmark_overlay=OverlaySpec(name="bench-a", pip_packages=("pytest==8.3.0",)),
            task_overlay=OverlaySpec(name="task-1", env={"TASK_ID": "t1"}),
        )
        spec_b = ComposableEnvSpec(
            base="python-3.12-slim",
            packs=("media", "code"),
            benchmark_overlay=OverlaySpec(name="bench-a", pip_packages=("pytest==8.3.0",)),
            task_overlay=OverlaySpec(name="task-1", env={"TASK_ID": "t1"}),
        )
        self.assertEqual(spec_a.packs, ("media", "code"))
        hash_a = spec_a.spec_hash(ROOT)
        self.assertEqual(len(hash_a), 64)
        self.assertEqual(hash_a, spec_b.spec_hash(ROOT))

        # Different pack order, GPU flag, or overlay must change hash
        spec_reordered = ComposableEnvSpec(base="python-3.12-slim", packs=("code", "media"))
        spec_gpu = ComposableEnvSpec(base="python-3.12-slim", packs=("media", "code"), gpus=True)
        self.assertNotEqual(spec_reordered.spec_hash(ROOT), hash_a)
        self.assertNotEqual(spec_gpu.spec_hash(ROOT), hash_a)

    def test_render_dockerfile_layer_ordering_and_hygiene(self) -> None:
        spec = ComposableEnvSpec(
            base="ubuntu-24.04",
            packs=("code", "science"),
            benchmark_overlay=OverlaySpec(
                name="my-bench",
                apt_packages=("sqlite3",),
                pip_packages=("pydantic>=2.0",),
                env={"BENCH_MODE": "strict"},
                copy_files={"scripts/grader.py": "grader.py"},
                setup_commands=("chmod +x /workspace/grader.py",),
            ),
            task_overlay=OverlaySpec(
                name="task-42",
                pip_packages=("attrs==24.2.0",),
                env={"TASK_SEED": "42"},
                copy_files={"tasks/input.json": "inputs/input.json"},
                git_repo="https://github.com/example/repo.git",
                git_ref="deadbeef1234",
                setup_commands=("echo ready",),
            ),
        )

        df = spec.render_dockerfile(ROOT)
        self.assertEqual(df, spec.render_dockerfile(ROOT))  # byte-for-byte deterministic
        self.assertTrue(df.startswith("# syntax=docker/dockerfile:1\n"))
        self.assertIn("FROM ubuntu:24.04\n", df)
        self.assertIn("DEBIAN_FRONTEND=noninteractive", df)
        self.assertIn("--no-install-recommends", df)
        self.assertIn("--mount=type=cache,target=/var/cache/apt,sharing=locked", df)
        self.assertIn("--mount=type=cache,target=/root/.cache/pip", df)
        self.assertIn('COPY ["scripts/grader.py", "grader.py"]', df)
        self.assertIn('COPY ["tasks/input.json", "inputs/input.json"]', df)
        self.assertIn(
            "git clone https://github.com/example/repo.git /workspace/repo && git -C /workspace/repo checkout deadbeef1234",
            df,
        )
        self.assertTrue(df.rstrip().endswith('ENTRYPOINT ["/usr/bin/tini", "--"]'))

        # Verify strict Layer A -> Layer B (in declared order) -> Layer C -> Layer D ordering
        idx_a = df.index("# --- Layer A: Base (ubuntu-24.04) ---")
        idx_b1 = df.index("# --- Layer B: Capability Pack (code) ---")
        idx_b2 = df.index("# --- Layer B: Capability Pack (science) ---")
        idx_c = df.index("# --- Layer C: Benchmark Overlay (my-bench) ---")
        idx_d = df.index("# --- Layer D: Task Overlay (task-42) ---")
        self.assertTrue(idx_a < idx_b1 < idx_b2 < idx_c < idx_d)

    # ---- 3. Strict security validation & injection rejection ----------------------------------------------------

    def test_reject_unsafe_apt_packages(self) -> None:
        cases = [
            "curl; rm -rf /",
            "curl && id",
            "curl\nRUN evil",
            "UPPERCASE",
            "-flag",
            "pkg $(whoami)",
        ]
        for bad_apt in cases:
            with self.subTest(bad_apt=bad_apt):
                with self.assertRaises(ValueError):
                    OverlaySpec(apt_packages=(bad_apt,))

    def test_reject_unsafe_pip_packages(self) -> None:
        cases = [
            "numpy $(id)",
            "pytest;rm -rf /",
            "scipy|cat /etc/passwd",
            "sympy && echo pwn",
            "foo`id`",
            "https://evil.test/pkg.whl --extra-index-url http://x",
            "pytest\nRUN evil",
            "-r requirements.txt",
        ]
        for bad_pip in cases:
            with self.subTest(bad_pip=bad_pip):
                with self.assertRaises(ValueError):
                    OverlaySpec(pip_packages=(bad_pip,))

    def test_reject_unsafe_env_vars(self) -> None:
        cases = [
            {"lowercase": "1"},
            {"1INVALID": "1"},
            {"BAD KEY": "1"},
            {"VALID_KEY": "line1\nRUN evil"},
            {"VALID_KEY": "line1\r\nENV X=1"},
            {"VALID_KEY": "null\x00byte"},
        ]
        for bad_env in cases:
            with self.subTest(bad_env=bad_env):
                with self.assertRaises(ValueError):
                    OverlaySpec(env=bad_env)

    def test_reject_unsafe_copy_paths(self) -> None:
        cases = [
            {"../secret.txt": "dest.txt"},
            {"src.txt": "../escape.txt"},
            {"/etc/passwd": "passwd"},
            {"src.txt": "/etc/passwd"},
            {"a/../../b": "dest.txt"},
            {"src\nRUN evil": "dest.txt"},
            {"C:foo.txt": "dest.txt"},
            {"./foo.txt": "dest.txt"},
        ]
        for bad_copy in cases:
            with self.subTest(bad_copy=bad_copy):
                with self.assertRaises(ValueError):
                    OverlaySpec(copy_files=bad_copy)

    def test_reject_unsafe_setup_commands(self) -> None:
        cases = [
            "",
            "   ",
            "echo ok\nRUN evil",
            "echo ok\r\nid",
            "echo continuation \\",
            "--mount=type=bind,source=/,target=/host id",
            "  --network=host curl http://169.254.169.254/",
            "--security=insecure sh",
            "-flag",
            "cat <<EOF",
            "cat <<-EOF > /tmp/pwn",
        ]
        for bad_cmd in cases:
            with self.subTest(bad_cmd=bad_cmd):
                with self.assertRaises(ValueError):
                    OverlaySpec(setup_commands=(bad_cmd,))

    def test_reject_invalid_base_and_pack_ids(self) -> None:
        cases = [
            "../python-3.12-slim",
            "base/sub",
            "a\\b",
            "BAD_UPPER",
            "-leading-dash",
            "",
        ]
        for bad_id in cases:
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    ComposableEnvSpec(base=bad_id)
                with self.assertRaises(ValueError):
                    ComposableEnvSpec(base="python-3.12-slim", packs=(bad_id,))
                with self.assertRaises(ValueError):
                    load_base(ROOT, bad_id)
                with self.assertRaises(ValueError):
                    load_pack(ROOT, bad_id)

    # ---- 4. LocalImageBuilder (mocked docker CLI) ---------------------------------------------------------------

    def test_local_image_builder_cache_hit_skips_build(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            self.assertEqual(cmd[:4], ["docker", "image", "inspect", "--format={{.Id}}"])
            return subprocess.CompletedProcess(cmd, 0, stdout=FAKE_DIGEST + "\n", stderr="")

        spec = ComposableEnvSpec(base="python-3.12-slim", packs=("code",))
        builder = LocalImageBuilder(ROOT, run=fake_run)
        tag = builder.image_tag(spec)
        self.assertEqual(tag, f"dynbench/env:{spec.spec_hash(ROOT)[:16]}")

        image_ref = builder.ensure_built(spec)
        self.assertEqual(image_ref, f"dynbench/env@{FAKE_DIGEST}")
        self.assertEqual(len(calls), 1)  # only inspect, no docker build!

        # Digest-pinned ref plugs directly into ContainerBaseSpec
        cbs = ContainerBaseSpec(image=image_ref, network=spec.network, gpus=spec.gpus)
        self.assertEqual(cbs.image, image_ref)

    def test_local_image_builder_cache_miss_builds_with_buildkit_and_pins_digest(self) -> None:
        calls: list[tuple[list[str], dict | None]] = []
        inspect_count = 0
        captured_dockerfile: list[str] = []

        def fake_run(cmd, **kwargs):
            nonlocal inspect_count
            calls.append((list(cmd), kwargs.get("env")))
            if cmd[:3] == ["docker", "image", "inspect"]:
                inspect_count += 1
                if inspect_count == 1:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="No such image")
                return subprocess.CompletedProcess(cmd, 0, stdout=FAKE_DIGEST + "\n", stderr="")
            if cmd[:2] == ["docker", "build"]:
                df_idx = cmd.index("-f") + 1
                captured_dockerfile.append(Path(cmd[df_idx]).read_text(encoding="utf-8"))
                return subprocess.CompletedProcess(cmd, 0, stdout="Successfully built\n", stderr="")
            raise AssertionError(f"unexpected command: {cmd}")

        spec = ComposableEnvSpec(base="python-3.12-slim", packs=("media",))
        builder = LocalImageBuilder(ROOT, run=fake_run)
        cbs = builder.to_container_base_spec(spec)

        self.assertEqual(cbs.image, f"dynbench/env@{FAKE_DIGEST}")
        self.assertEqual(len(calls), 3)  # inspect (miss) -> build -> inspect (digest)
        build_cmd, build_env = calls[1]
        self.assertEqual(build_cmd[:4], ["docker", "build", "-t", builder.image_tag(spec)])
        self.assertIsNotNone(build_env)
        assert build_env is not None
        self.assertEqual(build_env.get("DOCKER_BUILDKIT"), "1")
        self.assertEqual(len(captured_dockerfile), 1)
        self.assertEqual(captured_dockerfile[0], spec.render_dockerfile(ROOT))

    def test_local_image_builder_requires_context_dir_for_copy_files(self) -> None:
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")

        spec = ComposableEnvSpec(
            base="python-3.12-slim",
            benchmark_overlay=OverlaySpec(copy_files={"grader.py": "grader.py"}),
        )
        builder = LocalImageBuilder(ROOT, run=fake_run)
        with self.assertRaisesRegex(ValueError, "context_dir is required"):
            builder.ensure_built(spec)

    # ---- 5. Unified Multi-OS Host Execution Planner -------------------------------------------------------------

    def test_resolve_host_execution_plan_linux_kvm_gpu_host(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DYNBENCH_MACOS_BACKEND", None)
            host = dict(host_os="linux", host_arch="x86_64", has_docker=True, has_kvm=True, has_gpu=True)

            # 1. Linux CLI / Code / GPU
            p_linux = resolve_host_execution_plan(
                ComposableEnvSpec(base="python-3.12-slim", target_os="linux"),
                **host,
            )
            self.assertIs(p_linux["runnable"], True)
            self.assertEqual(p_linux["backend"], "docker-local")
            self.assertEqual(p_linux["runtime"], "ContainerPool")
            self.assertEqual(p_linux["docker_flags"], [])

            p_gpu = resolve_host_execution_plan(
                ComposableEnvSpec(base="cuda-12.4", target_os="linux", gpus=True),
                **host,
            )
            self.assertIs(p_gpu["runnable"], True)
            self.assertEqual(p_gpu["docker_flags"], ["--gpus", "all"])

            # 2. Linux Desktop (lightweight Docker default + optional KVM VM)
            p_ldesktop = resolve_host_execution_plan(
                ComposableEnvSpec(base="desktop-linux", target_os="linux-desktop"),
                **host,
            )
            self.assertIs(p_ldesktop["runnable"], True)
            self.assertEqual(p_ldesktop["backend"], "docker-linux-desktop")

            p_lkvm = resolve_host_execution_plan(
                ComposableEnvSpec(base="desktop-linux", target_os="linux-desktop"),
                desktop_backend="docker-kvm-linux",
                **host,
            )
            self.assertIs(p_lkvm["runnable"], True)
            self.assertEqual(p_lkvm["backend"], "docker-kvm-linux")
            self.assertIn("--device", p_lkvm["docker_flags"])

            # 3. Windows Desktop (Docker-wrapped KVM)
            p_win = resolve_host_execution_plan(
                ComposableEnvSpec(base="ubuntu-24.04", target_os="windows-desktop"),
                **host,
            )
            self.assertIs(p_win["runnable"], True)
            self.assertEqual(p_win["backend"], "docker-kvm-windows")
            self.assertIs(p_win["user_supplied_image_required"], True)
            self.assertIn("--device", p_win["docker_flags"])

            # 5. Android Emulator (KVM AVD QuickBoot, Redroid lite container, remote ADB runner)
            spec_android = ComposableEnvSpec(base="android-emulator", target_os="android-emulator")
            p_and_kvm = resolve_host_execution_plan(spec_android, **host)
            self.assertIs(p_and_kvm["runnable"], True)
            self.assertEqual(p_and_kvm["backend"], "docker-kvm-android")
            self.assertIn("--device", p_and_kvm["docker_flags"])
            self.assertEqual(p_and_kvm["snapshot_acceleration"], "avd-quickboot-qcow2-overlay")

            p_and_redroid = resolve_host_execution_plan(spec_android, desktop_backend="docker-redroid", **host)
            self.assertIs(p_and_redroid["runnable"], True)
            self.assertEqual(p_and_redroid["backend"], "docker-redroid")
            self.assertIs(p_and_redroid["lite_alignment_required"], True)

            p_and_remote = resolve_host_execution_plan(
                spec_android,
                desktop_backend="ssh://android-worker.internal",
                host_os="darwin",
                host_arch="arm64",
                has_docker=False,
                has_kvm=False,
                has_gpu=False,
            )
            self.assertIs(p_and_remote["runnable"], True)
            self.assertEqual(p_and_remote["backend"], "remote-android-runner")

            p_and_bad = resolve_host_execution_plan(spec_android, desktop_backend="bogus-android", **host)
            self.assertIs(p_and_bad["runnable"], False)
            self.assertEqual(p_and_bad["backend"], "unsupported")

            # 4. macOS Desktop (pluggable contract on Linux KVM)
            spec_mac = ComposableEnvSpec(base="ubuntu-24.04", target_os="macos-desktop")
            p_mac_unconfigured = resolve_host_execution_plan(spec_mac, **host)
            self.assertIs(p_mac_unconfigured["runnable"], False)
            self.assertIn("DYNBENCH_MACOS_BACKEND", p_mac_unconfigured["missing_requirements"])
            self.assertIs(p_mac_unconfigured["user_supplied_image_required"], True)

            p_mac_kvm = resolve_host_execution_plan(spec_mac, desktop_backend="docker-kvm-macos", **host)
            self.assertIs(p_mac_kvm["runnable"], True)
            self.assertEqual(p_mac_kvm["backend"], "docker-kvm-macos")
            self.assertIs(p_mac_kvm["user_supplied_image_required"], True)

            with mock.patch.dict(os.environ, {"DYNBENCH_MACOS_BACKEND": "remote:https://macos-worker.internal"}):
                p_mac_remote = resolve_host_execution_plan(spec_mac, **host)
                self.assertIs(p_mac_remote["runnable"], True)
                self.assertEqual(p_mac_remote["backend"], "remote-macos-runner")
                self.assertIs(p_mac_remote["user_supplied_image_required"], True)

    def test_resolve_host_execution_plan_host_without_kvm_or_gpu(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DYNBENCH_MACOS_BACKEND", None)
            host = dict(host_os="linux", host_arch="x86_64", has_docker=True, has_kvm=False, has_gpu=False)

            # Non-GPU linux and lightweight linux-desktop still work
            self.assertIs(
                resolve_host_execution_plan(
                    ComposableEnvSpec(base="python-3.12-slim", target_os="linux"),
                    **host,
                )["runnable"],
                True,
            )
            self.assertIs(
                resolve_host_execution_plan(
                    ComposableEnvSpec(base="desktop-linux", target_os="linux-desktop"),
                    **host,
                )["runnable"],
                True,
            )

            # GPU linux blocked by default without local GPU, but surfaces explicit fallback options
            p_gpu = resolve_host_execution_plan(
                ComposableEnvSpec(base="cuda-12.4", packs=("kernel",), target_os="linux", gpus=True),
                **host,
            )
            self.assertIs(p_gpu["runnable"], False)
            self.assertIn("gpu", p_gpu["missing_requirements"])
            self.assertEqual(p_gpu["fallback_backends"], ["remote-gpu-runner", "cpu-kernel-precheck"])

            # Explicit CPU-only kernel precheck mode works without a GPU (nvcc + TRITON_INTERPRET=1)
            p_gpu_precheck = resolve_host_execution_plan(
                ComposableEnvSpec(base="cuda-12.4", packs=("kernel",), target_os="linux", gpus=True),
                gpu_backend="cpu-kernel-precheck",
                **host,
            )
            self.assertIs(p_gpu_precheck["runnable"], True)
            self.assertEqual(p_gpu_precheck["backend"], "cpu-kernel-precheck")
            self.assertIs(p_gpu_precheck["gpu_timing_valid"], False)
            self.assertEqual(p_gpu_precheck["docker_env"]["TRITON_INTERPRET"], "1")

            # Remote GPU runner works from CPU-only Linux or macOS hosts
            p_gpu_remote = resolve_host_execution_plan(
                ComposableEnvSpec(base="cuda-12.4", packs=("kernel",), target_os="linux", gpus=True),
                gpu_backend="ssh://gpu-box.internal",
                host_os="darwin",
                host_arch="arm64",
                has_docker=False,
                has_kvm=False,
                has_gpu=False,
            )
            self.assertIs(p_gpu_remote["runnable"], True)
            self.assertEqual(p_gpu_remote["backend"], "remote-gpu-runner")
            self.assertIs(p_gpu_remote["gpu_timing_valid"], True)

            # Invalid gpu_backend fails closed
            p_gpu_bad = resolve_host_execution_plan(
                ComposableEnvSpec(base="cuda-12.4", target_os="linux", gpus=True),
                gpu_backend="bogus-gpu",
                **host,
            )
            self.assertIs(p_gpu_bad["runnable"], False)
            self.assertEqual(p_gpu_bad["backend"], "unsupported")

            # Windows KVM blocked without /dev/kvm
            p_win = resolve_host_execution_plan(
                ComposableEnvSpec(base="ubuntu-24.04", target_os="windows-desktop"),
                **host,
            )
            self.assertIs(p_win["runnable"], False)
            self.assertIn("kvm", p_win["missing_requirements"])

            # macOS KVM blocked without /dev/kvm
            p_mac = resolve_host_execution_plan(
                ComposableEnvSpec(base="ubuntu-24.04", target_os="macos-desktop"),
                desktop_backend="docker-kvm-macos",
                **host,
            )
            self.assertIs(p_mac["runnable"], False)
            self.assertIn("kvm", p_mac["missing_requirements"])

            # Apple Silicon native Tart
            p_tart = resolve_host_execution_plan(
                ComposableEnvSpec(base="ubuntu-24.04", target_os="macos-desktop"),
                host_os="darwin",
                host_arch="arm64",
                has_docker=True,
                has_kvm=False,
                has_gpu=False,
            )
            self.assertIs(p_tart["runnable"], True)
            self.assertEqual(p_tart["backend"], "macos-tart")
            self.assertIs(p_tart["user_supplied_image_required"], True)

    # ---- 6. CLI `dynbench env compose` --------------------------------------------------------------------------

    def test_cli_env_compose_list_render_and_plan(self) -> None:
        def run_cli(argv: list[str]) -> tuple[int, str]:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(argv)
            return rc, buf.getvalue()

        rc, out = run_cli(["env", "compose", "--list"])
        self.assertEqual(rc, 0)
        listed = json.loads(out)
        self.assertEqual(listed["schema"], "dynbench-env-catalog/v1")
        self.assertEqual(
            {b["id"] for b in listed["bases"]},
            {
                "python-3.12-slim",
                "ubuntu-24.04",
                "cuda-12.4",
                "desktop-linux",
                "android-emulator",
                "vm-linux",
                "vm-windows",
                "vm-macos",
            },
        )
        self.assertEqual({p["id"] for p in listed["packs"]}, {"media", "code", "science", "browser", "kernel"})

        rc, out = run_cli([
            "env", "compose",
            "--base", "python-3.12-slim",
            "--pack", "media",
            "--pack", "code",
            "--extra-apt", "jq",
            "--extra-pip", "pydantic==2.9.2",
            "--render",
        ])
        self.assertEqual(rc, 0)
        rendered = json.loads(out)
        self.assertEqual(rendered["base"], "python-3.12-slim")
        self.assertEqual(rendered["packs"], ["media", "code"])
        self.assertEqual(len(rendered["spec_hash"]), 64)
        self.assertEqual(rendered["image_tag"], f"dynbench/env:{rendered['spec_hash'][:16]}")
        self.assertIn("# --- Layer A: Base (python-3.12-slim) ---", rendered["dockerfile"])
        self.assertIn("# --- Layer B: Capability Pack (media) ---", rendered["dockerfile"])
        self.assertIn("# --- Layer B: Capability Pack (code) ---", rendered["dockerfile"])
        self.assertIn("# --- Layer C: Benchmark Overlay (cli-extra) ---", rendered["dockerfile"])
        self.assertIn("pydantic==2.9.2", rendered["dockerfile"])

        rc, out = run_cli(["env", "compose", "--target-os", "windows-desktop", "--plan"])
        self.assertEqual(rc, 0)
        planned = json.loads(out)
        self.assertEqual(planned["plan"]["target_os"], "windows-desktop")
        self.assertEqual(planned["plan"]["backend"], "docker-kvm-windows")
        self.assertNotIn("dockerfile", planned)

        # M10: --desktop-backend forwards to resolve_host_execution_plan
        rc, out = run_cli([
            "env", "compose",
            "--target-os", "linux-desktop",
            "--desktop-backend", "docker-kvm-linux",
            "--plan",
        ])
        self.assertEqual(rc, 0)
        lkvm_planned = json.loads(out)
        self.assertEqual(lkvm_planned["plan"]["backend"], "docker-kvm-linux")

        rc, out = run_cli([
            "env", "compose",
            "--target-os", "macos-desktop",
            "--desktop-backend", "remote:https://macos-worker.internal",
            "--plan",
        ])
        self.assertEqual(rc, 0)
        mac_planned = json.loads(out)
        self.assertEqual(mac_planned["plan"]["backend"], "remote-macos-runner")
        self.assertIs(mac_planned["plan"]["runnable"], True)

    # ---- 7. Regression tests for CR Audit H1, H2, H4, M5, M6, M7, L12 ------------------------------------------

    def test_h4_git_repo_and_git_ref_across_layers(self) -> None:
        # Layer C clones into /workspace/repo; Layer D checks out ref inside /workspace/repo (not /workspace).
        spec = ComposableEnvSpec(
            base="ubuntu-24.04",
            benchmark_overlay=OverlaySpec(name="repo-layer", git_repo="https://github.com/example/project.git"),
            task_overlay=OverlaySpec(name="commit-layer", git_ref="abc123def"),
        )
        df = spec.render_dockerfile(ROOT)
        self.assertIn("RUN git clone https://github.com/example/project.git /workspace/repo", df)
        self.assertIn("RUN git -C /workspace/repo checkout abc123def", df)
        self.assertNotIn("git -C /workspace checkout", df)

        # Setting git_repo on BOTH benchmark_overlay and task_overlay must fail clearly.
        with self.assertRaisesRegex(ValueError, "Only one overlay may set git_repo"):
            ComposableEnvSpec(
                base="ubuntu-24.04",
                benchmark_overlay=OverlaySpec(git_repo="https://github.com/example/a.git"),
                task_overlay=OverlaySpec(git_repo="https://github.com/example/b.git"),
            )

    def test_m5_pep668_pip_and_m6_dollar_escape_and_l12_features(self) -> None:
        spec = ComposableEnvSpec(
            base="python-3.12-slim",
            packs=("browser",),
            benchmark_overlay=OverlaySpec(
                apt_packages=("tini=0.19.0-1",),
                pip_packages=("numpy>=1.24,<2.0", "uvicorn[standard]>=0.20,<1.0"),
                env={"GREETING": 'hello $USER "world" \\path'},
            ),
        )
        df = spec.render_dockerfile(ROOT)

        # M5: PEP 668 check without stderr suppression fallback (BuildKit cache mount enabled)
        self.assertIn("if python3 -m pip install --help 2>&1 | grep -q -- --break-system-packages;", df)
        self.assertIn("python3 -m pip install --break-system-packages", df)
        self.assertNotIn("2>/dev/null ||", df)

        # M6: $ escaped inside double-quoted ENV values
        self.assertIn('ENV GREETING="hello \\$USER \\"world\\" \\\\path"', df)

        # L12: version-pinned tini matches, multi-clause PEP 508 spec rendered, browser pack is t64-safe
        self.assertTrue(df.rstrip().endswith('ENTRYPOINT ["/usr/bin/tini", "--"]'))
        browser_pack = load_pack(ROOT, "browser")
        self.assertEqual(browser_pack.apt_packages, ())
        self.assertIn("python3 -m playwright install --with-deps chromium", browser_pack.setup_commands)

        # L12: api.capabilities() advertises composable_env
        from dynbench.api import capabilities

        caps = {f["name"]: f for f in capabilities()["features"]}
        self.assertIn("composable_env", caps)
        self.assertEqual(caps["composable_env"]["cli"], "env compose")

    def test_h2_repo_name_validation_copy_files_isolation_symlink_and_errors(self) -> None:
        # Invalid repo_name rejected
        for bad_repo in ("-evil", "dynbench/../evil", "UPPER/env", "dynbench//env", "dynbench/", ""):
            with self.subTest(bad_repo=bad_repo):
                with self.assertRaisesRegex(ValueError, "invalid repo_name"):
                    LocalImageBuilder(ROOT, repo_name=bad_repo)

        # copy_files requires context_dir BEFORE inspecting cache (fake_run must not be called)
        called = {"n": 0}

        def fail_if_called(cmd, **kwargs):
            called["n"] += 1
            raise AssertionError("cache inspect should not run before context_dir validation")

        spec_copy = ComposableEnvSpec(
            base="python-3.12-slim",
            benchmark_overlay=OverlaySpec(copy_files={"grader.py": "grader.py"}),
        )
        with self.assertRaisesRegex(ValueError, "context_dir is required"):
            LocalImageBuilder(ROOT, run=fail_if_called).ensure_built(spec_copy)
        self.assertEqual(called["n"], 0)

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)

            # Escaping symlink rejected
            outside = tmp_path / "outside_secret.txt"
            outside.write_text("TOP_SECRET", encoding="utf-8")
            ctx = tmp_path / "ctx"
            ctx.mkdir()
            (ctx / "grader.py").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "escapes context_dir"):
                LocalImageBuilder(ROOT, run=fail_if_called).ensure_built(spec_copy, context_dir=ctx)
            self.assertEqual(called["n"], 0)

            # Replace symlink with real file + add unrelated secret file in ctx
            (ctx / "grader.py").unlink()
            (ctx / "grader.py").write_text("print('v1')\n", encoding="utf-8")
            (ctx / "secrets.env").write_text("API_KEY=do_not_ship\n", encoding="utf-8")

            staged_snapshots: list[set[str]] = []
            built_tags: list[str] = []

            def fake_docker(cmd, **kwargs):
                if cmd[:3] == ["docker", "image", "inspect"]:
                    tag = cmd[-1]
                    if tag in built_tags:
                        return subprocess.CompletedProcess(cmd, 0, stdout=FAKE_DIGEST + "\n", stderr="")
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="No such image")
                if cmd[:2] == ["docker", "build"]:
                    build_ctx = Path(cmd[-1])
                    staged_snapshots.append(
                        {p.relative_to(build_ctx).as_posix() for p in build_ctx.rglob("*") if p.is_file()}
                    )
                    built_tags.append(cmd[cmd.index("-t") + 1])
                    return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
                raise AssertionError(f"unexpected cmd: {cmd}")

            builder = LocalImageBuilder(ROOT, run=fake_docker)
            tag_v1 = builder.image_tag(spec_copy, context_dir=ctx)
            ref_v1 = builder.ensure_built(spec_copy, context_dir=ctx)
            self.assertEqual(ref_v1, f"dynbench/env@{FAKE_DIGEST}")
            self.assertEqual(built_tags, [tag_v1])
            # Only declared grader.py staged inside isolated ctx/; Dockerfile sits outside and secrets.env NEVER shipped!
            self.assertEqual(staged_snapshots, [{"grader.py"}])

            # Modifying grader.py content MUST change tag and trigger a fresh build
            (ctx / "grader.py").write_text("print('v2')\n", encoding="utf-8")
            tag_v2 = builder.image_tag(spec_copy, context_dir=ctx)
            self.assertNotEqual(tag_v2, tag_v1)
            builder.ensure_built(spec_copy, context_dir=ctx)
            self.assertEqual(built_tags, [tag_v1, tag_v2])

        # OSError / TimeoutExpired wrapped cleanly
        def raise_oserror(cmd, **kwargs):
            raise FileNotFoundError("docker not found")

        def raise_timeout(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 30)

        spec_plain = ComposableEnvSpec(base="python-3.12-slim")
        b_err = LocalImageBuilder(ROOT, run=raise_oserror)
        self.assertIsNone(b_err._inspect_image_id("dynbench/env:deadbeef"))
        with self.assertRaisesRegex(RuntimeError, "local docker build error"):
            b_err.ensure_built(spec_plain)

        b_to = LocalImageBuilder(ROOT, run=raise_timeout)
        self.assertIsNone(b_to._inspect_image_id("dynbench/env:deadbeef"))
        with self.assertRaisesRegex(RuntimeError, "local docker build error"):
            b_to.ensure_built(spec_plain)

    def test_m7_host_execution_plan_edge_cases(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DYNBENCH_MACOS_BACKEND", None)

            # Explicit host_os different from local defaults omitted capabilities conservatively to False
            other_os = (
                "windows"
                if resolve_host_execution_plan(ComposableEnvSpec(base="python-3.12-slim"))["host"]["os"] != "windows"
                else "linux"
            )
            p_other = resolve_host_execution_plan(
                ComposableEnvSpec(base="python-3.12-slim"),
                host_os=other_os,
            )
            self.assertIs(p_other["host"]["docker"], False)
            self.assertIs(p_other["host"]["kvm"], False)
            self.assertIs(p_other["host"]["gpu"], False)

            # linux-desktop: unknown backend rejected; docker-linux accepted; docker-kvm-linux checks spec.gpus
            host_no_gpu = dict(host_os="linux", host_arch="x86_64", has_docker=True, has_kvm=True, has_gpu=False)
            p_ld_ok = resolve_host_execution_plan(
                ComposableEnvSpec(base="desktop-linux", target_os="linux-desktop"),
                desktop_backend="docker-linux",
                **host_no_gpu,
            )
            self.assertIs(p_ld_ok["runnable"], True)
            self.assertEqual(p_ld_ok["backend"], "docker-linux-desktop")

            p_ld_bad = resolve_host_execution_plan(
                ComposableEnvSpec(base="desktop-linux", target_os="linux-desktop"),
                desktop_backend="bogus-backend",
                **host_no_gpu,
            )
            self.assertIs(p_ld_bad["runnable"], False)
            self.assertIn("unsupported desktop_backend", p_ld_bad["reason"])

            p_ld_kvm_gpu = resolve_host_execution_plan(
                ComposableEnvSpec(base="desktop-linux", target_os="linux-desktop", gpus=True),
                desktop_backend="docker-kvm-linux",
                **host_no_gpu,
            )
            self.assertIs(p_ld_kvm_gpu["runnable"], False)
            self.assertIn("gpu", p_ld_kvm_gpu["missing_requirements"])
            self.assertIn("--gpus", p_ld_kvm_gpu["docker_flags"])

            # macos-desktop: empty remote URLs and unrecognized desktop_backend rejected explicitly
            spec_mac = ComposableEnvSpec(base="ubuntu-24.04", target_os="macos-desktop")
            host_linux_x64 = dict(host_os="linux", host_arch="x86_64", has_docker=True, has_kvm=True, has_gpu=False)
            for bad_backend in ("remote:", "http://", "https://", "ssh://", "remote:https://", "totally-unknown"):
                with self.subTest(bad_backend=bad_backend):
                    p_bad = resolve_host_execution_plan(spec_mac, desktop_backend=bad_backend, **host_linux_x64)
                    self.assertIs(p_bad["runnable"], False)
                    self.assertIn("unsupported desktop_backend", p_bad["reason"])
                    self.assertNotIn("DYNBENCH_MACOS_BACKEND", p_bad["missing_requirements"])

            # macos-desktop: docker-kvm-macos on Linux ARM64 requires x86_64
            p_mac_arm64 = resolve_host_execution_plan(
                spec_mac,
                desktop_backend="docker-kvm-macos",
                host_os="linux",
                host_arch="arm64",
                has_docker=True,
                has_kvm=True,
                has_gpu=False,
            )
            self.assertIs(p_mac_arm64["runnable"], False)
            self.assertIn("x86_64", p_mac_arm64["missing_requirements"])

    def test_prebuilt_base_registry_reuse_and_offline_fallback(self):
        spec = ComposableEnvSpec(base="ubuntu-24.04", packs=("media",))
        tag = spec.prebuilt_base_tag(ROOT, registry="ghcr.io/dynamicbench")
        self.assertTrue(tag.startswith("ghcr.io/dynamicbench/base-ubuntu-24.04:spec-"))

        # Rendering with prebuilt_base_ref uses it as FROM and skips Layer A apt/setup while keeping Layer B pack
        df_pre = spec.render_dockerfile(ROOT, prebuilt_base_ref=tag)
        self.assertIn(f"FROM {tag}", df_pre)
        self.assertNotIn("apt-get install -y --no-install-recommends ca-certificates", df_pre)
        self.assertIn("ffmpeg", df_pre)

        # When manifest inspect succeeds, LocalImageBuilder builds on top of the prebuilt GHCR base
        rendered_seen: list[str] = []
        manifest_ok = {"val": True}
        built_tags: set[str] = set()

        def fake_docker(cmd, **kwargs):
            if cmd[:3] == ["docker", "manifest", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0 if manifest_ok["val"] else 1, stdout="", stderr="")
            if cmd[:3] == ["docker", "image", "inspect"]:
                if cmd[-1] in built_tags:
                    return subprocess.CompletedProcess(cmd, 0, stdout=FAKE_DIGEST + "\n", stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no image")
            if cmd[:2] == ["docker", "build"]:
                df_file = Path(cmd[cmd.index("-f") + 1])
                rendered_seen.append(df_file.read_text(encoding="utf-8"))
                built_tags.add(cmd[cmd.index("-t") + 1])
                return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
            raise AssertionError(f"unexpected cmd: {cmd}")

        builder = LocalImageBuilder(ROOT, run=fake_docker, prebuilt_base_registry="ghcr.io/dynamicbench")
        ref1 = builder.ensure_built(spec)
        self.assertEqual(ref1, f"dynbench/env@{FAKE_DIGEST}")
        self.assertIn(f"FROM {tag}", rendered_seen[-1])

        # Offline fallback: when manifest inspect fails, gracefully builds Layer A locally from ubuntu:24.04
        built_tags.clear()
        manifest_ok["val"] = False
        ref2 = builder.ensure_built(spec)
        self.assertEqual(ref2, f"dynbench/env@{FAKE_DIGEST}")
        self.assertIn("FROM ubuntu:24.04", rendered_seen[-1])


if __name__ == "__main__":
    unittest.main()
