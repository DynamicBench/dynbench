"""Tests for 4-agent harness protocols (Codex, Claude Code, Cursor, Antigravity),
single-source developer skills sync, wave dispatcher multi-agent support, and stdio-v2 adapter."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.benchmarks.base import ModelHandle, RunContext, get_kind
from dynbench.benchmarks.capabilities import HARNESSES
from dynbench.benchmarks.catalog import load_catalog
from dynbench.benchmarks.kinds.terminal import TerminalTask
from dynbench.core.config import ModelEndpoint
from dynbench.execution import (
    antigravity_harness,
    claude_code_harness,
    codex_harness,
    cursor_harness,
)
from dynbench.execution.harness_v2 import (
    ExternalHarnessSpec,
    ProtocolFingerprint,
    load_harness_spec,
    run_external_episode,
)
from dynbench.execution.injection import InjectedHarness, build_harness_env

ROOT = Path(__file__).parents[1]
IMAGE = "dynbench/test-harness@sha256:" + "a" * 64
SECRET = "sk-ant-test-secret-value-987654"


def _load_script(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestFourAgentInjectionAndDockerSpecs(unittest.TestCase):
    def test_injected_harness_api_protocols_and_build_harness_env(self):
        for proto in ("openai", "anthropic", "gemini", "dual"):
            h = InjectedHarness(f"agent-{proto}/1", IMAGE, api_protocol=proto)
            self.assertEqual(h.describe()["api_protocol"], proto)

        with self.assertRaisesRegex(ValueError, "api_protocol"):
            InjectedHarness("bad/1", IMAGE, api_protocol="unknown")

        with self.assertRaisesRegex(ValueError, "api_protocol"):
            build_harness_env("unknown", base_url="https://x", api_key="k", model_name="m")

        ant_env = build_harness_env("anthropic", base_url="https://api.anthropic.com/", api_key="k1", model_name="claude-x")
        self.assertEqual(
            ant_env,
            {"ANTHROPIC_BASE_URL": "https://api.anthropic.com", "ANTHROPIC_API_KEY": "k1", "ANTHROPIC_MODEL": "claude-x"},
        )

        gem_env = build_harness_env("gemini", base_url="https://gem.example/v1/", api_key="k2", model_name="gemini-x")
        self.assertEqual(
            gem_env,
            {"GEMINI_BASE_URL": "https://gem.example/v1", "GEMINI_API_KEY": "k2", "GEMINI_MODEL": "gemini-x"},
        )

        dual_env = build_harness_env("dual", base_url="https://gw.example/v1/", api_key="k3", model_name="dual-m")
        self.assertEqual(
            set(dual_env),
            {
                "OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL",
                "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL",
                "DYNBENCH_MODEL_BASE_URL", "DYNBENCH_MODEL_API_KEY", "DYNBENCH_MODEL_NAME",
            },
        )
        self.assertEqual(dual_env["ANTHROPIC_BASE_URL"], "https://gw.example/v1")
        self.assertEqual(dual_env["DYNBENCH_MODEL_NAME"], "dual-m")

    def test_terminal_harness_access_accepts_anthropic_endpoint(self):
        kind = get_kind("terminal")
        ant_ep = ModelEndpoint(
            "claude-ep", "claude-sonnet-4", "anthropic_messages",
            url="https://api.anthropic.com", key_env="ANTHROPIC_API_KEY",
            family="anthropic", revision="r1",
        )
        ant_model = ModelHandle.from_endpoint(ant_ep)

        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": SECRET}):
            # api_protocol="anthropic" accepts anthropic_messages endpoint
            h_ant = InjectedHarness("claude-code/v1", IMAGE, credential="host-key", api_protocol="anthropic")
            ctx = RunContext(ROOT, Path("/nonexistent"), options={"harness": h_ant})
            net, env = kind.harness_access(ctx, ant_model)
            self.assertEqual(net, "bridge")
            self.assertEqual(
                env,
                {
                    "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
                    "ANTHROPIC_API_KEY": SECRET,
                    "ANTHROPIC_MODEL": "claude-sonnet-4",
                },
            )

            # api_protocol="dual" also accepts anthropic_messages endpoint
            h_dual = InjectedHarness("cursor/v1", IMAGE, credential="host-key", api_protocol="dual")
            ctx_dual = RunContext(ROOT, Path("/nonexistent"), options={"harness": h_dual})
            net2, env2 = kind.harness_access(ctx_dual, ant_model)
            self.assertEqual(net2, "bridge")
            self.assertEqual(env2["ANTHROPIC_API_KEY"], SECRET)
            self.assertEqual(env2["OPENAI_API_KEY"], SECRET)
            self.assertEqual(env2["DYNBENCH_MODEL_API_KEY"], SECRET)

            # gateway-key mode injects ANTHROPIC_* from gateway without touching host key
            h_gw = InjectedHarness("claude-code/v1", IMAGE, credential="gateway-key", api_protocol="anthropic")
            ctx_gw = RunContext(
                ROOT,
                Path("/nonexistent"),
                options={
                    "harness": h_gw,
                    "harness_gateway": {
                        "network": "dynbench-gw",
                        "base_url": "http://gateway:3425",
                        "key": "sk-temp-gw-key",
                    },
                },
            )
            net3, env3 = kind.harness_access(ctx_gw, ant_model)
            self.assertEqual(net3, "dynbench-gw")
            self.assertEqual(env3["ANTHROPIC_API_KEY"], "sk-temp-gw-key")
            self.assertEqual(env3["ANTHROPIC_BASE_URL"], "http://gateway:3425")

            # Incompatible openai-only harness still rejects anthropic_messages endpoint
            h_openai = InjectedHarness("codex/v1", IMAGE, credential="host-key", api_protocol="openai")
            ctx_bad = RunContext(ROOT, Path("/nonexistent"), options={"harness": h_openai})
            with self.assertRaisesRegex(ValueError, "incompatible"):
                kind.harness_access(ctx_bad, ant_model)

    def test_terminal_run_injected_with_anthropic_redacts_secret(self):
        calls, envs = [], []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            envs.append(kwargs.get("env"))
            if "bin/healthcheck" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, b'{"name": "claude-code", "version": "1.0.0"}\n', b"")
            if "bin/run" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, f"done {SECRET}\n".encode(), b"")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        harness = InjectedHarness("claude-code/v1", IMAGE, credential="host-key", api_protocol="anthropic")
        ctx = RunContext(ROOT, Path("/nonexistent"), options={"docker_run": fake_run, "harness": harness})
        entry = next(e for e in load_catalog(ROOT)["benchmarks"] if e["benchmark_id"] == "terminal-bench-upstream")
        kind = get_kind("terminal")
        record = kind.load(ROOT, entry, 1)[0]
        ant_ep = ModelEndpoint(
            "claude-ep", "claude-sonnet-4", "anthropic_messages",
            url="https://api.anthropic.com", key_env="ANTHROPIC_API_KEY",
            family="anthropic", revision="r1",
        )
        info = {"image": "tb/x:1", "image_id": "sha256:" + "b" * 64, "context_sha256": "c" * 64, "base_images": []}
        grading = {"grader_status": "completed", "grader_executed_in_docker": True, "passed": True}
        with mock.patch.object(TerminalTask, "task_image", return_value=info), \
                mock.patch.object(TerminalTask, "_grade_container", return_value=grading), \
                mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": SECRET}):
            row = kind.run_task(ctx, entry, record, ModelHandle.from_endpoint(ant_ep))

        self.assertEqual((row["status"], row["passed"]), ("agent_episode", True))
        self.assertEqual(row["harness"]["api_protocol"], "anthropic")
        self.assertNotIn(SECRET, json.dumps(row))
        run_idx = next(i for i, c in enumerate(calls) if "bin/run" in " ".join(c))
        forwarded = [calls[run_idx][i + 1] for i, a in enumerate(calls[run_idx]) if a == "-e"]
        self.assertEqual(sorted(forwarded), ["ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL"])
        self.assertEqual(envs[run_idx]["ANTHROPIC_API_KEY"], SECRET)

    def test_four_coding_cli_docker_harness_specs_and_capabilities(self):
        c1 = codex_harness(IMAGE)
        c2 = claude_code_harness(IMAGE)
        c3 = cursor_harness(IMAGE)
        c4 = antigravity_harness(IMAGE)

        self.assertEqual(c1.harness_id, "codex/v1")
        self.assertEqual(c2.harness_id, "claude-code/v1")
        self.assertEqual(c3.harness_id, "cursor/v1")
        self.assertEqual(c3.command, ("cursor-agent", "-p", "--output-format", "json"))
        self.assertEqual(c3.result_mode, "stdout-text")
        self.assertEqual(c4.harness_id, "antigravity/v1")
        self.assertEqual(c4.command, ("agy", "run", "--json"))
        self.assertEqual(c4.result_mode, "stdout-text")
        self.assertEqual(len({c1.protocol_hash, c2.protocol_hash, c3.protocol_hash, c4.protocol_hash}), 4)

        coding_proto = HARNESSES["coding-cli"]["protocol"]
        for expected in ("codex/v1", "claude-code/v1", "cursor/v1", "antigravity/v1"):
            self.assertIn(expected, coding_proto)


class TestAgentSkillsSyncAndWaveDispatch(unittest.TestCase):
    def test_sync_agent_skills_check_passes_for_all_four_agent_roots(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/harness/sync_agent_skills.py"), "--check"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["skills"], ["add-benchmark", "sota-fail-screen", "verify-benchmark"])

        for skill in report["skills"]:
            canonical = (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn("gemini-3.8-flash", canonical)
            self.assertNotIn("models.local.toml", canonical)
            for root_rel in (".claude/skills", ".codex/skills", ".agents/skills", ".cursor/skills"):
                mirrored = ROOT / root_rel / skill / "SKILL.md"
                self.assertTrue(mirrored.is_file(), f"missing mirror {mirrored}")
                self.assertEqual(mirrored.read_text(encoding="utf-8"), canonical)

        cursor_rule = ROOT / ".cursor/rules/dynbench.mdc"
        self.assertTrue(cursor_rule.is_file())
        rule_text = cursor_rule.read_text(encoding="utf-8")
        self.assertIn("alwaysApply: true", rule_text)
        self.assertIn("AGENTS.md", rule_text)
        for skill in report["skills"]:
            self.assertIn(f"skills/{skill}/SKILL.md", rule_text)

    def test_sync_agent_skills_check_detects_stale_mirror(self):
        sync_mod = _load_script(ROOT / "scripts/harness/sync_agent_skills.py", "sync_agent_skills_test")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(ROOT / "skills", tmp_root / "skills")
            self.assertTrue(sync_mod.sync(tmp_root, check=False)["ok"])
            self.assertTrue(sync_mod.sync(tmp_root, check=True)["ok"])

            stale_file = tmp_root / ".codex/skills/add-benchmark/SKILL.md"
            stale_file.write_text("# drifted\n", encoding="utf-8")
            check_rep = sync_mod.sync(tmp_root, check=True)
            self.assertFalse(check_rep["ok"])
            self.assertIn(".codex/skills/add-benchmark/SKILL.md", check_rep["stale"])

    def test_codex_wave_supports_four_agents_and_skill_fallback(self):
        wave_mod = _load_script(ROOT / "scripts/dispatch/codex_wave.py", "codex_wave_4agents")
        self.assertEqual(wave_mod.SUPPORTED_AGENTS, ("codex", "claude", "cursor", "antigravity"))
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"
            folder = Path(tmp) / "folder"
            wt.mkdir()
            folder.mkdir()
            # Primary skills/add-benchmark/SKILL.md preferred over .claude fallback
            (wt / ".claude/skills/add-benchmark").mkdir(parents=True)
            (wt / ".claude/skills/add-benchmark/SKILL.md").write_text("fallback", encoding="utf-8")
            self.assertEqual(
                wave_mod.resolve_add_benchmark_skill(wt),
                wt / ".claude/skills/add-benchmark/SKILL.md",
            )
            (wt / "skills/add-benchmark").mkdir(parents=True)
            (wt / "skills/add-benchmark/SKILL.md").write_text("primary", encoding="utf-8")
            self.assertEqual(
                wave_mod.resolve_add_benchmark_skill(wt),
                wt / "skills/add-benchmark/SKILL.md",
            )

            self.assertEqual(wave_mod.agent_cmd("codex", wt, folder, None, "m1")[0], "codex")
            self.assertEqual(wave_mod.agent_cmd("claude", wt, folder, None, "m1")[:2], ["claude", "-p"])
            self.assertEqual(wave_mod.agent_cmd("cursor", wt, folder, None, "m1")[:2], ["cursor-agent", "-p"])
            self.assertEqual(wave_mod.agent_cmd("antigravity", wt, folder, None, "m1")[:2], ["agy", "run"])


class TestExampleHarnessesAndStdioV2Adapter(unittest.TestCase):
    def test_injected_harness_examples_are_valid_and_executable(self):
        expected = {
            "claude-code": ("claude-code/v1", "anthropic", "claude"),
            "cursor": ("cursor/v1", "dual", "cursor-agent"),
            "antigravity": ("antigravity/v1", "dual", "agy"),
        }
        for folder_name, (hid, proto, cli_token) in expected.items():
            base = ROOT / "examples/harnesses" / folder_name
            self.assertTrue((base / "README.md").is_file())
            cfg_path = base / "harness.example.json"
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], "dynbench-injected-harness/v1")
            self.assertEqual(data["harness_id"], hid)
            self.assertEqual(data["api_protocol"], proto)

            # Replacing placeholder with valid 64-hex digest must load cleanly into InjectedHarness
            data["image"] = data["image"].replace("REPLACE_WITH_IMAGE_ID", "0" * 64)
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "h.json"
                p.write_text(json.dumps(data), encoding="utf-8")
                loaded = load_harness_spec(p)
                self.assertIsInstance(loaded, InjectedHarness)
                self.assertEqual(loaded.api_protocol, proto)

            for script_name in ("healthcheck", "run"):
                script_path = base / "bin" / script_name
                self.assertTrue(script_path.is_file())
                mode = script_path.stat().st_mode
                self.assertTrue(bool(mode & stat.S_IXUSR), f"{script_path} must be executable")
                self.assertIn(cli_token, script_path.read_text(encoding="utf-8"))

    def test_stdio_v2_adapter_mock_end_to_end_with_harness_v2(self):
        adapter = ROOT / "examples/harnesses/stdio-v2/adapter.py"
        self.assertTrue(adapter.is_file())
        self.assertTrue(bool(adapter.stat().st_mode & stat.S_IXUSR))
        self.assertTrue((ROOT / "examples/harnesses/stdio-v2/README.md").is_file())

        # Example harness.example.json loads as ExternalHarnessSpec via load_harness_spec
        example_spec = load_harness_spec(ROOT / "examples/harnesses/stdio-v2/harness.example.json")
        self.assertIsInstance(example_spec, ExternalHarnessSpec)

        # End-to-end episode WITH a host tool call -> tool_result -> final
        spec = ExternalHarnessSpec(
            harness_id="stdio-v2-mock",
            command=(sys.executable, str(adapter), "--agent", "mock"),
            version="0.1.0",
            max_turns=5,
            timeout_seconds=30,
        )
        fp = ProtocolFingerprint("mock-model", spec.harness_id, spec.version, "official", None, 5)
        seen_calls: list[tuple[str, dict]] = []

        def dispatch(name: str, arguments: dict) -> dict:
            seen_calls.append((name, arguments))
            return {"ok": True, "result": {"echo": arguments, "sum": int(arguments.get("a", 0)) + int(arguments.get("b", 0))}}

        env = run_external_episode(
            spec,
            benchmark_id="demo-bench",
            task_id="task-42",
            prompt="Compute sum using calculator tool",
            tools=[
                {
                    "name": "calc_add",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "a": {"type": "integer", "default": 4},
                            "b": {"type": "integer", "default": 7},
                        },
                        "required": ["a", "b"],
                    },
                }
            ],
            dispatch_tool=dispatch,
            protocol=fp,
            final_state_fn=lambda: {"tool_invoked": bool(seen_calls)},
        )
        self.assertEqual(env.status, "answered")
        self.assertEqual(seen_calls, [("calc_add", {"a": 4, "b": 7})])
        self.assertEqual(len(env.steps), 2)
        self.assertEqual(env.steps[0].kind, "tool_call")
        self.assertEqual(env.steps[0].name, "calc_add")
        self.assertTrue(env.steps[0].ok)
        self.assertEqual(env.steps[1].kind, "message")
        payload = json.loads(env.final_text)
        self.assertEqual(payload["agent"], "mock")
        self.assertEqual(payload["task_id"], "task-42")
        self.assertEqual(payload["tool"], "calc_add")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["result"]["sum"], 11)
        self.assertEqual(env.final_state, {"tool_invoked": True})
        self.assertGreater(env.usage.get("output_tokens", 0), 0)

        # End-to-end episode WITHOUT tools -> immediate final
        env_no_tools = run_external_episode(
            spec,
            benchmark_id="demo-bench",
            task_id="task-99",
            prompt="Direct answer",
            tools=[],
            dispatch_tool=lambda n, a: {"ok": False, "error": "unexpected"},
            protocol=fp,
        )
        self.assertEqual(env_no_tools.status, "answered")
        self.assertEqual(env_no_tools.final_text, "mock:task-99")
        self.assertEqual(len(env_no_tools.steps), 1)


if __name__ == "__main__":
    unittest.main()
