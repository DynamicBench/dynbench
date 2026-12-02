"""Tests for 6-layer contracts, warm ContainerPool, sota-collect releases/validation, DesktopTask adapter/verifier, and HF data recipes."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.core.io import digest, file_digest
from dynbench.core.layer_contracts import (
    ContainerBaseSpec,
    DataRecipe,
    EnvironmentState,
    GradeResult,
    HarnessBudget,
)
from dynbench.core.models import ModelResponse
from dynbench.execution.pool import ContainerPool
from dynbench.platforms.adapters import GradeResult as DesktopGradeResult, LoadedTask
from dynbench.platforms.agent import AdapterModelClient, ModelClient, run_episode
from dynbench.publishing.releases import release
from dynbench.selection.bench_collection import build as build_bench_collection
from dynbench.selection.governance import review
from dynbench.submissions.validation import LocalSubmissionVerifier


class LayerContractsTests(unittest.TestCase):
    def test_grade_result_enforces_unscored_invariant(self) -> None:
        ok = GradeResult(passed=True, grader_status="completed", grader_id="rule/v1", score=1.0)
        self.assertTrue(ok.passed)
        err = GradeResult(passed=None, grader_status="grader_error", grader_id="script/v1", error="boom")
        self.assertIsNone(err.passed)
        with self.assertRaises(ValueError):
            GradeResult(passed=False, grader_status="grader_error")
        with self.assertRaises(ValueError):
            GradeResult(passed=None, grader_status="completed")

    def test_data_recipe_and_budget_validation(self) -> None:
        r = DataRecipe(provider="hf-dataset", uri="hf://datasets/dynbench/benchmark-slices", revision="abc123")
        self.assertEqual(len(r.recipe_sha256), 64)
        with self.assertRaises(ValueError):
            DataRecipe(provider="bad", uri="hf://datasets/a/b", revision="abc")
        with self.assertRaises(ValueError):
            DataRecipe(provider="hf-dataset", uri="hf://datasets/a/b", revision="abc", license_policy="illegal")
        b = HarnessBudget(max_turns=8, max_seconds=60, max_output_tokens=1024, max_tool_calls=20)
        self.assertEqual(b.max_turns, 8)
        with self.assertRaises(ValueError):
            HarnessBudget(max_turns=0)

    def test_container_base_spec_pool_key_and_validation(self) -> None:
        s1 = ContainerBaseSpec(image="dynbench/script-grader@sha256:" + "a" * 64)
        s2 = ContainerBaseSpec(image="dynbench/script-grader@sha256:" + "a" * 64)
        self.assertEqual(s1.pool_key, s2.pool_key)
        with self.assertRaises(ValueError):
            ContainerBaseSpec(image="bad image with space")
        with self.assertRaises(ValueError):
            ContainerBaseSpec(image="--privileged@sha256:" + "a" * 64)
        with self.assertRaises(ValueError):
            ContainerBaseSpec(image="ubuntu:latest")
        with self.assertRaises(ValueError):
            ContainerBaseSpec(image="dynbench/script-grader@sha256:" + "a" * 64, cap_add=("SYS_ADMIN",))
        with self.assertRaises(ValueError):
            ContainerBaseSpec(image="dynbench/script-grader@sha256:" + "a" * 64, cpus=float("nan"))
        env_state = EnvironmentState(session_id="s-1", state={"ok": True}, artifacts=("out.txt",), torn_down=True)
        self.assertEqual(env_state.to_dict()["session_id"], "s-1")


class ContainerPoolTests(unittest.TestCase):
    def test_pool_reuses_warm_container_and_evicts_on_timeout_or_stray_process(self) -> None:
        calls: list[list[str]] = []
        stray_mode = {"fail": False}

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[:3] == ["docker", "image", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, "sha256:" + "b" * 64 + "\n", "")
            if cmd[:2] == ["docker", "run"]:
                self.assertIn("--init", cmd)
                return subprocess.CompletedProcess(cmd, 0, "cid123\n", "")
            if cmd[:2] == ["docker", "rm"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "exec" in cmd and "-c" in cmd and any("keeper_seen" in str(a) for a in cmd):
                return subprocess.CompletedProcess(cmd, 1 if stray_mode["fail"] else 0, "", "")
            if "exec" in cmd and "/opt/script_grader.py" in cmd:
                if kwargs.get("timeout") == 1:
                    raise subprocess.TimeoutExpired(cmd, 1)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "exec" in cmd and any("result.json" in str(a) for a in cmd):
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"passed": True, "score": 1.0, "error": None}).encode("utf-8"), b"")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        spec = ContainerBaseSpec(image="dynbench/script-grader@sha256:" + "b" * 64)
        with ContainerPool(max_per_image=2, run=fake_run) as pool:
            r1 = pool.execute_stateless(spec, {"script": "pass"}, task_id="t1", timeout=30)
            r2 = pool.execute_stateless(spec, {"script": "pass"}, task_id="t2", timeout=30)
            self.assertEqual(r1["status"], "completed")
            self.assertFalse(r1["pool_reused"])
            self.assertEqual(r2["status"], "completed")
            self.assertTrue(r2["pool_reused"])
            self.assertEqual(pool.stats()["launched"], 1)
            self.assertEqual(pool.stats()["reused"], 1)
            # Confirm dotfile-safe find -mindepth 1 -delete is used.
            self.assertTrue(any("find /input /output /tmp -mindepth 1 -delete" in " ".join(c) for c in calls))

            # Timeout must evict and destroy the container instead of returning it to idle queue.
            r3 = pool.execute_stateless(spec, {"script": "sleep"}, task_id="t3", timeout=1)
            self.assertEqual(r3["status"], "environment_timeout_error")
            self.assertEqual(pool.stats()["evicted"], 1)
            self.assertEqual(pool.stats()["live"], 0)

            # Stray background process must trigger protocol_error and immediate eviction.
            stray_mode["fail"] = True
            r4 = pool.execute_stateless(spec, {"script": "fork"}, task_id="t4", timeout=30)
            self.assertEqual(r4["status"], "protocol_error")
            self.assertEqual(pool.stats()["evicted"], 2)
            self.assertEqual(pool.stats()["live"], 0)
        self.assertEqual(pool.stats()["live"], 0)

    def test_compose_run_script_uses_container_pool_option(self) -> None:
        from dynbench.benchmarks.base import RunContext
        from dynbench.compose.runners import run_script

        class FakePool:
            def execute_stateless(self, spec, payload, *, task_id, timeout, max_output_bytes=2_000_000):
                return {
                    "status": "completed",
                    "exit_code": 0,
                    "result": {"passed": True, "score": 1.0, "detail": {"fast": True}, "error": None},
                    "stderr": "",
                    "pool_reused": True,
                }

        with tempfile.TemporaryDirectory() as tmp:
            ctx = RunContext(Path(tmp), Path(tmp), options={"container_pool": FakePool()})
            out = run_script(ctx, "dynbench/script-grader@sha256:" + "c" * 64, {"script": "pass"}, "t1", "rid1", 30)
            self.assertTrue(out["passed"])
            self.assertTrue(out["grader_pool_reused"])
            self.assertEqual(out["grader_status"], "completed")


class SotaCollectReleaseAndValidationTests(unittest.TestCase):
    def test_release_and_submission_validate_support_sota_collect_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            rows = [
                {
                    "benchmark_id": "demo-bench",
                    "task_id": "t1",
                    "source_revision": "rev1",
                    "tasks_file_sha256": "a" * 64,
                    "prompt_sha256": "b" * 64,
                    "task_protocol_hash": "c" * 64,
                    "grader": "rule/v1",
                    "model_config_id": m,
                    "attempt": a,
                    "passed": False,
                    "status": "model_response",
                }
                for m in ("m1", "m2")
                for a in (0, 1)
            ]
            from dynbench.selection.bench_collection import revisions
            rev_hash = revisions(rows)[("demo-bench", "t1")]
            review(state, rev_hash, "approved", "maintainer", "verified hard task", kind="task")
            frozen_meta = {"panel_hash": "e" * 64, "dropped_rows": {}}
            snap = build_bench_collection(state, rows, panel=["m1", "m2"], min_attempts=2, frozen_panel=frozen_meta)
            self.assertEqual(snap["actual_size"], 1)
            snap_path = state / "collections" / f"{snap['snapshot_id']}.json"
            review(state, snap["content_hash"], "approved", "maintainer", "approved release", kind="release")

            pub_dir = state / "public-releases"
            rel_info = release(state, snap_path, pub_dir)
            pub_path = Path(rel_info["release"])
            pub_snap = json.loads(pub_path.read_text(encoding="utf-8"))
            self.assertEqual(pub_snap["source"], "bench-journals")
            self.assertEqual(pub_snap["protocol_hash"], "e" * 64)
            self.assertEqual(pub_snap["frozen_panel_sha256"], "e" * 64)
            self.assertEqual(pub_snap["members"][0]["problem_id"], "demo-bench/t1")

            bundle = {
                "schema_version": 1,
                "snapshot_id": pub_snap["snapshot_id"],
                "protocol_hash": pub_snap["protocol_hash"],
                "model": {"requested_model": "frontier-x", "declared_revision": "2026-12", "family": "frontier"},
                "attempts_per_task": pub_snap["attempts_per_model"],
                "results": [
                    {
                        "problem_id": "demo-bench/t1",
                        "revision_hash": rev_hash,
                        "slot": slot,
                        "status": "scored",
                        "passed": slot == 0,
                        "evidence_sha256": digest(f"ev-{slot}"),
                    }
                    for slot in range(pub_snap["attempts_per_model"])
                ],
            }
            verdict = LocalSubmissionVerifier().validate(bundle, pub_snap)
            self.assertEqual(verdict["successes"], 1)
            self.assertEqual(verdict["failures"], 1)


class DesktopAdapterAndVerifierTests(unittest.TestCase):
    def test_verifier_error_sets_harness_error_and_adapter_client_bridges_handle(self) -> None:
        class FakeEnv:
            os_name = "linux"
            def start(self, run_id): return {"ok": True}
            def observe(self, max_width): return b"\x89PNG", (100, 100), (100, 100)
            def act(self, action, shown): pass
            def stop(self): return {"ok": True}

        class FailingVerifierAdapter:
            def describe(self): return {"adapter": "fake"}
            def check_environment(self, env): pass
            def setup(self, env, task): return {"ok": True}
            def grade(self, env, task, final_action):
                return DesktopGradeResult(0.0, False, "fake", {}, error="bridge timed out")

        task = LoadedTask("t1", "click ok", {}, "f" * 64, "t1.json")
        rec = run_episode(FakeEnv(), FailingVerifierAdapter(), task, model=None, run_id="r1", sleep=lambda _: None)
        self.assertEqual(rec["harness_error"]["phase"], "verifier")
        self.assertIn("timed out", rec["harness_error"]["detail"])

        # AdapterModelClient bridges ModelHandle.adapter.chat with cache_hit + usage normalization.
        fake_adapter = mock.Mock()
        fake_adapter.chat.return_value = ModelResponse(
            text='{"action":"done"}',
            returned_model="demo-v1",
            usage={"input_tokens": 120, "output_tokens": 15, "reasoning_tokens": 5},
            finish_reason="stop",
            cache_hit=True,
        )
        fake_ep = mock.Mock(model_name="demo-v1", config_id="demo", protocol="anthropic_messages", send_system_prompt=True)
        fake_handle = mock.Mock(endpoint=fake_ep, adapter=fake_adapter, fingerprint="a" * 64)
        client = AdapterModelClient(fake_handle, max_tokens=256)
        text, info = client.complete("sys", "usr", b"\x89PNG")
        self.assertEqual(text, '{"action":"done"}')
        self.assertTrue(info["cache_hit"])
        self.assertEqual(info["usage"]["prompt_tokens"], 120)
        self.assertEqual(info["usage"]["completion_tokens"], 15)

        # ModelClient stops retrying when X-Should-Retry: false header is returned on 429.
        calls = {"n": 0}
        def transport(url, headers, payload, timeout):
            calls["n"] += 1
            return 429, b"budget_exhausted", {"x-should-retry": "false"}
        mc = ModelClient(model="m", base_url="https://api.example.com/v1", api_key="k",
                         transport=transport, retries=3, sleep=lambda _: None)
        reply, _ = mc.complete("s", "u", b"\x89PNG")
        self.assertIsNone(reply)
        self.assertEqual(calls["n"], 1)


class OnDemandHFRecipeTests(unittest.TestCase):
    def test_hf_dataset_recipe_and_license_policy(self) -> None:
        from dynbench.core import data as ondemand_data

        self.assertEqual(ondemand_data.classify_license_policy("MIT"), "permissive")
        self.assertEqual(ondemand_data.classify_license_policy("Apache-2.0"), "permissive")
        self.assertEqual(ondemand_data.classify_license_policy("GPL-3.0"), "copyleft")
        self.assertEqual(ondemand_data.classify_license_policy("CC-BY-SA-4.0"), "copyleft")
        self.assertEqual(ondemand_data.classify_license_policy("CC-BY-NC-4.0"), "pointer_only")
        self.assertEqual(ondemand_data.classify_license_policy(None), "pointer_only")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname = 'dynbench'\n", encoding="utf-8")
            state = root / ".local"
            sample = root / "remote.jsonl"
            sample.write_text('{"task_id":"t1","payload":{"q":"hi"},"reference":{"answer":"A"}}\n', encoding="utf-8")
            sha = file_digest(sample)
            entry = {
                "benchmark_id": "demo-hf",
                "tasks": "data/benchmarks/demo-hf/tasks.jsonl",
                "data_recipe": {
                    "provider": "hf-dataset",
                    "uri": "hf://datasets/dynbench/benchmark-slices/slices/demo-hf/tasks.jsonl",
                    "revision": "0123456789abcdef0123456789abcdef01234567",
                    "sha256": sha,
                },
            }
            # check_spec runs unmocked and validates @revision + 64-char hex sha256!
            with mock.patch("dynbench.core.data.asset_store.fetch", return_value=sample):
                res = ondemand_data.pull_benchmark(root, state, entry)
            self.assertTrue(res["materialized"])
            self.assertTrue(res["tasks_present"])
            self.assertTrue(Path(res["tasks_path"]).is_file())
            self.assertEqual(res["materialized_tasks"], 1)


if __name__ == "__main__":
    unittest.main()
