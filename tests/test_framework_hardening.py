"""Regression tests for framework hardening (unittest-compatible for both CI and pytest):
- LayeredImageSpec & cross-platform host_adapt_plan (including ARM Mac -> Windows/x86_64)
- Official score alignment rung (`configs/benchmarks/aligned/<id>.json`)
- Public/private boundary sanitization (`build_coverage.public_model_id`)
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from dynbench.benchmarks import board
from dynbench.platforms.layered_image import HostProfile, LayeredImageSpec, host_adapt_plan


class FrameworkHardeningTests(unittest.TestCase):
    def test_layered_image_spec_renders_non_intrusive_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            spec = LayeredImageSpec(
                name="demo-win-overlay",
                base_image="mcr.microsoft.com/windows/base@sha256:" + "a" * 64,
                target_os="linux",
                target_arch="x86_64",
                inject_env={"DYNBENCH_MODE": "eval"},
                inject_files={"/opt/dynbench/runner.py": "print('ok')\n"},
                inject_run=("python3 -m pip install --no-cache-dir pytest==8.3.0",),
                entrypoint=("python3", "/opt/dynbench/runner.py"),
            )
            df = spec.render_dockerfile()
            self.assertIn("FROM --platform=linux/amd64 mcr.microsoft.com/windows/base@sha256:", df)
            self.assertIn('ENV DYNBENCH_MODE="eval"', df)
            self.assertIn('COPY ["injected/', df)
            self.assertIn('ENTRYPOINT ["python3", "/opt/dynbench/runner.py"]', df)

            ctx = spec.materialize(tmp_path)
            self.assertEqual(ctx.parent, (tmp_path / "layered_builds").resolve())
            self.assertTrue((ctx / "Dockerfile").is_file())
            self.assertEqual(len(list((ctx / "injected").iterdir())), 1)

            # Reject path traversal & Dockerfile newline injection
            bad_name = LayeredImageSpec(name="../escape", base_image="img@sha256:" + "a" * 64)
            with self.assertRaises(ValueError):
                bad_name.materialize(tmp_path)
            bad_env = LayeredImageSpec(name="ok-name", base_image="img@sha256:" + "a" * 64, inject_env={"BAD": "v\nRUN pwn"})
            with self.assertRaises(ValueError):
                bad_env.render_dockerfile()

    def test_host_adapt_plan_arm_mac_windows_and_x86_linux(self) -> None:
        arm_mac = HostProfile(os_name="darwin", arch="arm64", has_docker=True, has_kvm=False, has_tart=True, has_qemu=True)
        x86_plan = host_adapt_plan("linux", "x86_64", kind="container", host=arm_mac)
        self.assertTrue(x86_plan["runnable_locally"])
        self.assertTrue(x86_plan["emulated"])
        self.assertEqual(x86_plan["docker_platform"], "linux/amd64")
        self.assertEqual(x86_plan["timeout_scale"], 4.0)

        win_plan = host_adapt_plan("windows", "x86_64", kind="desktop-vm", host=arm_mac)
        self.assertFalse(win_plan["runnable_locally"])
        self.assertEqual(win_plan["strategy"], "arm-windows-base-layer-or-remote-x86-kvm")
        self.assertIn("ARM64", win_plan["layer_injection"])
        self.assertIn("remote", win_plan["layer_injection"].lower())

        linux_desktop = host_adapt_plan("linux", "x86_64", kind="desktop-vm", host=arm_mac, available_backends=("container", "vm"))
        self.assertTrue(linux_desktop["runnable_locally"])
        self.assertEqual(linux_desktop["profile"], "linux-container")

        macos_plan = host_adapt_plan("macos", "arm64", kind="desktop-vm", host=arm_mac)
        self.assertTrue(macos_plan["runnable_locally"])
        self.assertEqual(macos_plan["strategy"], "tart-apfs-clone")

    def test_alignment_for_validates_schema_and_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            aligned_dir = tmp_path / "configs" / "benchmarks" / "aligned"
            aligned_dir.mkdir(parents=True)
            fp = {"entry": "abc123", "tasks": "def456"}
            (aligned_dir / "demo-bench.json").write_text(
                json.dumps({
                    "schema": "dynbench-alignment/v1",
                    "benchmark_id": "demo-bench",
                    "status": "aligned",
                    "fingerprint": fp,
                    "official_score": 0.72,
                    "measured_score": 0.71,
                }),
                encoding="utf-8",
            )
            self.assertIsNotNone(board.alignment_for(tmp_path, "demo-bench", fp))
            # Fingerprint drift invalidates alignment honestly
            self.assertIsNone(board.alignment_for(tmp_path, "demo-bench", {"entry": "changed"}))

    def test_public_model_id_strips_private_gateway_prefixes(self) -> None:
        spec = importlib.util.spec_from_file_location("build_coverage", Path("scripts/data/build_coverage.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.public_model_id("vps-gw-model-a"), "model-a")
        self.assertEqual(mod.public_model_id("proxy-claude-4-sonnet"), "claude-4-sonnet")
        self.assertEqual(mod.public_model_id("gateway-gemini-3-pro"), "gemini-3-pro")
        self.assertEqual(mod.public_model_id("frontier-model-a"), "frontier-model-a")

    def test_data_clean_select_does_not_include_all(self) -> None:
        from dynbench.cli.main import parser
        args = parser().parse_args(["data", "clean", "--select", "mmlu_pro-upstream"])
        self.assertEqual(args.select, ["mmlu_pro-upstream"])

    def test_qmp_parse_ppm_rejects_truncated_header_without_hanging(self) -> None:
        from dynbench.platforms.qmp import QMPError, parse_ppm
        with self.assertRaises(QMPError):
            parse_ppm(b"P6 100")

    def test_console_redact_catches_single_quoted_secrets(self) -> None:
        from dynbench.service.console import redact
        out = redact("{'api_key': 'supersecret123456', 'token': 'tok_abcdef123456'}")
        self.assertNotIn("supersecret123456", out)
        self.assertNotIn("tok_abcdef123456", out)

    def test_service_tools_rejects_path_traversal_run_id_and_http_scan_url(self) -> None:
        from dynbench.service.tools import Tools
        with tempfile.TemporaryDirectory() as tmp:
            tools = Tools(Path(tmp))
            with self.assertRaises(ValueError):
                tools.run_status("../etc")
            with self.assertRaises(ValueError):
                tools.scan_models("http://evil.example/v1", "OPENAI_API_KEY")

    def test_pass_pow_k_requires_at_least_k_trials(self) -> None:
        from dynbench.selection.stats import pass_pow_k
        self.assertIsNone(pass_pow_k(1, 1, 3))
        self.assertEqual(pass_pow_k(4, 2, 2), 0.25)

    def test_layered_image_rejects_platform_newline_injection(self) -> None:
        from dynbench.platforms.layered_image import LayeredImageSpec
        bad = LayeredImageSpec(name="ok-layer", base_image="ubuntu:22.04", target_os="linux\nRUN evil", target_arch="amd64")
        with self.assertRaises(ValueError):
            bad.render_dockerfile()


if __name__ == "__main__":
    unittest.main()
