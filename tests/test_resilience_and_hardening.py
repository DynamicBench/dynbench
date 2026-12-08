"""Consolidated regression tests for framework hardening, pre-production fixes, and run resilience."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

from dynbench.benchmarks import board, runner
from dynbench.benchmarks.base import ModelHandle, RunContext, get_kind
from dynbench.benchmarks.catalog import load_catalog, select, select_rows
from dynbench.benchmarks.gate import _composed_needs_external_controls
from dynbench.benchmarks.kinds.composed import Composed
from dynbench.benchmarks.kinds.harbor import HarborTask
from dynbench.benchmarks.kinds.swe import SWEPatchTask
from dynbench.compose.assets import AssetError, _member
from dynbench.compose.web import _redact_url_secrets
from dynbench.core.config import ModelEndpoint
from dynbench.platforms.layered_image import HostProfile, LayeredImageSpec, host_adapt_plan
from dynbench.selection.frozen_panel import freeze_panel, rows_for_panel
from dynbench.selection.screen import license_class
from test_benchmarks import handle

ROOT = Path(__file__).parents[1]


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
        bad = LayeredImageSpec(name="ok-layer", base_image="ubuntu:22.04", target_os="linux\nRUN evil", target_arch="amd64")
        with self.assertRaises(ValueError):
            bad.render_dockerfile()


class PreProductionFixesTests(unittest.TestCase):
    def test_composed_combine_handles_none_score(self):
        out = Composed._combine([
            ("script", {"passed": True, "score": None}),
            ("exact", {"passed": False}),
        ])
        self.assertFalse(out["passed"])
        self.assertAlmostEqual(out["score"], 0.5)

    def test_composed_controls_caps_judge_records_to_two(self):
        kind = Composed()
        entry = {
            "benchmark_id": "big-judge-bench",
            "composition": {
                "inputs": {"template": "{question}"},
                "interaction": {"type": "single"},
                "answer": {"extract": "whole"},
                "grader": {
                    "type": "judge",
                    "template": {"source": "inline", "sha256": "0" * 64},
                    "fields": {"question": "payload.question", "target": "reference.answer"},
                    "verdict": {"format": "letter", "pass": ["A"], "fail": ["B"]},
                },
            },
        }
        records = []
        for i in range(10):
            task = type("T", (), {"task_id": f"t-{i}", "payload": {"question": f"Q{i}"}})()
            records.append(type("R", (), {"task": task, "reference": {"answer": f"A{i}"}})())
        ctx = type("C", (), {"judge": object()})()
        calls = []

        def fake_grade(_ctx, _entry, rec, reply, **_kw):
            calls.append((rec.task.task_id, reply))
            return {"passed": reply == rec.reference["answer"]}

        with mock.patch.object(Composed, "grade", side_effect=fake_grade):
            rows = kind.controls(ctx, entry, records)
        sampled_ids = {r["task_id"] for r in rows}
        self.assertEqual(sampled_ids, {"t-0", "t-1"})

    def test_swe_run_task_routes_injected_harness(self):
        kind = SWEPatchTask()
        ctx = type("C", (), {"options": {"harness": object()}})()
        with mock.patch.object(SWEPatchTask, "run_injected", return_value={"injected": True}) as spy:
            res = kind.run_task(ctx, {}, object(), object())
        self.assertEqual(res, {"injected": True})
        spy.assert_called_once()

    def test_harbor_environment_preserves_profile_and_network(self):
        kind = HarborTask()
        info = {
            "image": "img:1",
            "image_id": "sha256:abc",
            "context_sha256": "def",
            "base_images": [],
            "agent_network": "allowlist",
            "env_profile_selected": "official",
            "env_profile_status": "verified",
        }
        env = kind._environment(info, ctx=None)
        self.assertEqual(env["network"], "allowlist")
        self.assertEqual(env["env_profile_selected"], "official")
        self.assertEqual(env["env_profile_status"], "verified")

    def test_assets_member_blocks_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            zpath = store / "sample.zip"
            with zipfile.ZipFile(zpath, "w") as z:
                z.writestr("safe.txt", "ok")
            with self.assertRaises(AssetError):
                _member(zpath, "../escape.txt", store)
            ok = _member(zpath, "safe.txt", store)
            self.assertEqual(ok.read_text(encoding="utf-8"), "ok")

    def test_web_redact_url_secrets(self):
        url = "https://api.example.com/search?api_key=SECRET123&q=hello+world&token=XYZ"
        redacted = _redact_url_secrets(url)
        self.assertNotIn("SECRET123", redacted)
        self.assertNotIn("XYZ", redacted)
        self.assertIn("q=hello+world", redacted)

    def test_frozen_panel_detects_protocol_and_composition_mismatch(self):
        base_row = {
            "model_config_id": "m1",
            "model_config_fingerprint": "fp-1",
            "max_output_tokens": 4096,
            "protocol_fingerprint_sha256": "proto-A",
            "composition_sha256": "comp-1",
            "judge_model_config_fingerprint": "judge-1",
            "user_simulator_fingerprint": None,
        }
        panel = freeze_panel([base_row], ["m1"], min_attempts=1)
        mismatched = {**base_row, "protocol_fingerprint_sha256": "proto-B"}
        kept, dropped = rows_for_panel([base_row, mismatched], panel)
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped["protocol_mismatch"], 1)

    def test_gate_skips_ci_controls_for_docker_or_remote_composed(self):
        self.assertFalse(_composed_needs_external_controls({
            "composition": {"interaction": {"type": "single"}, "grader": {"type": "exact"}}
        }))
        self.assertTrue(_composed_needs_external_controls({
            "composition": {"interaction": {"type": "single"}, "grader": {"type": "script"}}
        }))
        self.assertTrue(_composed_needs_external_controls({
            "composition": {"interaction": {"type": "tools"}, "grader": {"type": "exact"}}
        }))
        self.assertTrue(_composed_needs_external_controls({
            "composition": {"assets": {"d": {"source": "hf://datasets/foo/bar"}}, "grader": {"type": "exact"}}
        }))

    def test_license_class_handles_no_derivatives_safely(self):
        self.assertEqual(license_class("CC-BY-ND-4.0"), "non-commercial")
        self.assertEqual(license_class("none-declared"), "none-declared")


class EnvironmentErrors(unittest.TestCase):
    def test_unreachable_data_is_an_unscored_row_and_the_run_goes_on(self):
        catalog = load_catalog(ROOT)
        healthy = select(catalog, ["mmlu_pro-upstream"])[0]
        endpoint = ModelEndpoint("fake", "fake-model", "openai_compatible", url="https://example.invalid")
        kind = get_kind("livebench-reasoning")
        timeout = urllib.error.URLError(TimeoutError(60, "Operation timed out"))
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lb_dir = tmp_path / "lb-failing"
            lb_dir.mkdir()
            (lb_dir / "tasks.jsonl").write_text(json.dumps({
                "task_id": "lb-fail/q0", "benchmark_id": "lb-failing-synthetic", "source_revision": "a" * 40,
                "payload": {"question_id": "q0", "task": "spatial"},
                "reference": {"evaluator": "spatial", "sha256": {"question": "0" * 64, "ground_truth": "0" * 64}},
            }) + "\n")
            (lb_dir / "source.json").write_text(json.dumps({
                "dataset": "https://example.invalid/d", "revision": "a" * 40,
                "file": "data/test.parquet", "sha256": "b" * 64,
            }))
            failing = {"benchmark_id": "lb-failing-synthetic", "task_kind": "livebench-reasoning",
                       "provenance": "upstream", "tasks": str(lb_dir / "tasks.jsonl"),
                       "source": str(lb_dir / "source.json")}
            journal = tmp_path / "j.jsonl"
            ctx = RunContext(ROOT, tmp_path)
            with mock.patch.object(ModelHandle, "from_endpoint", return_value=handle(["FINAL: F"])), \
                    mock.patch.object(type(kind), "_parquet", side_effect=timeout):
                report = runner.run(ctx, catalog, [healthy, failing], [endpoint], limit=1, journal=journal,
                                    log=lambda _: None)
            rows = {r["benchmark_id"]: r for r in report["models"][0]["results"]}
            self.assertEqual(rows["mmlu_pro-upstream"]["status"], "model_response")
            bad = rows["lb-failing-synthetic"]
            self.assertEqual((bad["status"], bad["passed"]), ("environment_error", None))
            self.assertEqual(bad["environment_error"], "TimeoutError errno=60")
            self.assertTrue(runner.retry_on_resume(bad))
            self.assertEqual(report["models"][0]["unscored"], 1)

    def test_a_reference_leak_still_stops_the_run(self):
        catalog = load_catalog(ROOT)
        entries = select(catalog, ["omni-math-upstream"])
        endpoint = ModelEndpoint("fake", "fake-model", "openai_compatible", url="https://example.invalid")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(ModelHandle, "from_endpoint", return_value=handle(["FINAL: 18"])), \
                mock.patch.object(type(get_kind("math-expr")), "leaks", return_value=True):
            with self.assertRaises(ValueError):
                runner.run(RunContext(ROOT, Path(tmp)), catalog, entries, [endpoint], limit=1, log=lambda _: None)


class Selection(unittest.TestCase):
    rows = [{"benchmark_id": "a", "tags": ["default", "text"]}, {"benchmark_id": "b", "tags": ["text"]},
            {"benchmark_id": "c", "tags": []}]

    def test_ids_tags_all_and_commas(self):
        pick = lambda *s: [r["benchmark_id"] for r in select_rows(self.rows, list(s))]  # noqa: E731
        self.assertEqual(pick("a,c"), ["a", "c"])
        self.assertEqual(pick("text"), ["a", "b"])
        self.assertEqual(pick("all"), ["a", "b", "c"])
        self.assertEqual(pick(), ["a"])
        with self.assertRaises(ValueError):
            pick("nope")


class FactorialPowers(unittest.TestCase):
    def test_power_of_a_factorial_matches_its_parenthesised_form(self):
        from dynbench.benchmarks.kinds.latex import factorial_powers, latex_equal
        # omni-math:1039, gpt-6.1-terra 2026-11-19: (2014!)^{2014} was graded wrong against 2014!^{2014}.
        self.assertTrue(latex_equal(r"\frac{1}{(2014!)^{2014}}", r"\frac{1}{2014!^{2014}}"))
        self.assertEqual(factorial_powers(r"a!^{2}+3!"), r"(a!)^{2}+3!")
        self.assertFalse(latex_equal(r"\frac{1}{2014!}", r"\frac{1}{2014!^{2014}}"))

    def test_tiny_values_are_compared_relatively(self):
        from dynbench.benchmarks.kinds.latex import symbolic_equal
        # math-verify alone says these are equal (absolute tolerance); they differ by a factor of 9.
        self.assertFalse(symbolic_equal(r"\frac{1}{(20!)^{3}}", r"\frac{9}{(20!)^{3}}"))
        self.assertFalse(symbolic_equal(r"\frac{1}{2014!^{2014}}", r"\frac{1}{2014!^{2014}}9"))
        self.assertTrue(symbolic_equal(r"\frac{\sqrt{2}}{2}", r"\frac{1}{\sqrt{2}}"))
        self.assertTrue(symbolic_equal("x+1", "1+x"))


class CertifyTasks(unittest.TestCase):
    def test_named_tasks_are_used_in_order_and_unknown_ones_fail(self):
        catalog = load_catalog(ROOT)
        entry = select(catalog, ["omni-math-upstream"])[0]
        kind = get_kind("math-expr")
        ids = [r.task.task_id for r in kind.load(ROOT, entry, 5)]
        picked = runner.load_records(kind, ROOT, {**entry, "only_tasks": [ids[3], ids[1]]}, 2)
        self.assertEqual([r.task.task_id for r in picked], [ids[3], ids[1]])
        self.assertEqual(len(runner.load_records(kind, ROOT, {**entry, "only_tasks": [ids[3], ids[1]]}, 1)), 1)
        with self.assertRaises(ValueError):
            runner.load_records(kind, ROOT, {**entry, "only_tasks": ["nope"]}, 1)


@unittest.skipUnless(__import__("importlib.util").util.find_spec("swebench"), "optional dependency dynbench[swe]")
class OfficialSweParsers(unittest.TestCase):
    START, END = ">>>>> Start Test Output", ">>>>> End Test Output"

    def test_cargo_and_go_logs_parse_with_the_pinned_upstream_parsers(self):
        from dynbench.benchmarks.kinds.swe import END, START, status_map
        cargo = f"{START}\ntest flags::parse ... ok\ntest search::regex ... FAILED\n{END}"
        self.assertEqual(status_map(cargo, "swebench:burntsushi/ripgrep", "burntsushi__ripgrep-1"),
                         {"flags::parse": "PASSED", "search::regex": "FAILED"})
        go = f"{START}\n--- PASS: TestA (0.00s)\n--- FAIL: TestB (0.01s)\n{END}"
        parsed = status_map(go, "swebench:caddyserver/caddy", "caddyserver__caddy-1")
        self.assertEqual((parsed.get("TestA"), parsed.get("TestB")), ("PASSED", "FAILED"))
        with self.assertRaises(KeyError):  # a repository the pinned package has no parser for
            status_map(cargo, "swebench:nobody/nothing", "x")


class HuggingFaceToken(unittest.TestCase):
    def test_token_goes_to_huggingface_only_and_not_through_redirects(self):
        import urllib.request
        from dynbench.core.env import hf_auth
        with mock.patch.dict("os.environ", {"HF_TOKEN": "hf_secret"}):
            hf = hf_auth(urllib.request.Request("https://huggingface.co/datasets/x/y/resolve/r/f.json"))
            other = hf_auth(urllib.request.Request("https://example.com/huggingface.co"))
        self.assertEqual(hf.unredirected_hdrs.get("Authorization"), "Bearer hf_secret")
        self.assertNotIn("Authorization", hf.headers)              # not copied onto a redirect
        self.assertNotIn("Authorization", {**other.headers, **other.unredirected_hdrs})
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertNotIn("Authorization", hf_auth(urllib.request.Request("https://huggingface.co/x")).unredirected_hdrs)


class DesktopHostNeeds(unittest.TestCase):
    def test_needs_follow_the_environment_backends(self):
        from dynbench.setup import catalog_view
        needs = {r["benchmark_id"]: r["host_needs"] for r in catalog_view.search(ROOT)}
        self.assertEqual(needs["osworld-linux"], ["docker"])          # container backend: any host with Docker
        self.assertEqual(needs["waa-windows"], ["docker", "kvm", "x86_64"])  # Docker + x86_64 KVM container-VM
        self.assertEqual(needs["macos-ported"], ["kvm-or-tart"])       # VM, or tart on Apple silicon
        report = catalog_view.requirements([r for r in catalog_view.search(ROOT) if r["benchmark_id"] == "macos-ported"],
                                           host={"arch": "arm64", "kvm": False, "docker": True, "tart": False})
        self.assertTrue(report["benchmarks"][0]["problems"])


if __name__ == "__main__":
    unittest.main()
