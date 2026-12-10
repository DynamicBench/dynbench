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
    def test_exported_grade_schema_enforces_the_same_verdict_as_python(self):
        from dynbench.core.schema import schema, validate
        spec = schema("GradeResult")
        for status in ("completed", "grader_error", "runtime_unavailable", "unknown", None):
            for passed in (True, False, None, 0):
                row = {"passed": passed}
                if status is not None:
                    row["grader_status"] = status
                with self.subTest(row=row):
                    try:
                        GradeResult(**row)
                    except ValueError:
                        with self.assertRaises(ValueError):
                            validate(row, spec)
                    else:
                        validate(row, spec)
        for row in ({}, {"passed": True, "unexpected": 1}):
            with self.assertRaises(ValueError):
                validate(row, spec)

    def test_grade_result_enforces_unscored_invariant(self) -> None:
        ok = GradeResult(passed=True, grader_status="completed", grader_id="rule/v1", score=1.0)
        self.assertTrue(ok.passed)
        err = GradeResult(passed=None, grader_status="grader_error", grader_id="script/v1", error="boom")
        self.assertIsNone(err.passed)
        with self.assertRaises(ValueError):
            GradeResult(passed=False, grader_status="grader_error")
        with self.assertRaises(ValueError):
            GradeResult(passed=None, grader_status="completed")
        with self.assertRaises(ValueError):
            GradeResult.validate_run_row({"status": "model_response", "grader_status": "environment_timeout_error",
                                      "passed": False})
        GradeResult.validate_run_row({"grader_status": "patch_apply_failed", "passed": False})
        GradeResult.validate_run_row({"status": "environment_error", "passed": None})
        with self.assertRaises(ValueError):
            GradeResult.validate_run_row({"passed": True, "grading": {"passed": False}})

    def test_data_recipe_and_budget_validation(self) -> None:
        r = DataRecipe(provider="hf-dataset", uri="hf://datasets/DynamicBench/sota-fail", revision="abc123")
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
                    "uri": "hf://datasets/DynamicBench/sota-fail/slices/demo-hf/tasks.jsonl",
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


class DynamicSotaStateTests(unittest.TestCase):
    def test_minhash_lsh_scales_above_2000_tasks_and_catches_near_duplicates(self) -> None:
        from types import SimpleNamespace
        from dynbench.selection.governance import TokenSimilarityIndex

        tasks = [
            SimpleNamespace(
                problem_id=f"bench/t{i}",
                question=f"unique math problem number {i} with distinct tokens alpha{i} beta{i} gamma{i} delta{i} epsilon{i}",
                options=[],
            )
            for i in range(2050)
        ]
        # Add an intentional near-duplicate of t10 (differing by 1 token out of 13 -> Jaccard ~0.86)
        tasks.append(
            SimpleNamespace(
                problem_id="bench/t10-dup",
                question="unique math problem number 10 with distinct tokens alpha10 beta10 gamma10 delta10 epsilon10 extra",
                options=[],
            )
        )
        res = TokenSimilarityIndex().analyze(tasks, threshold=0.85)
        self.assertEqual(res["strategy"], "normalized-exact-and-minhash-lsh-jaccard/v2")
        pairs = {(p["left"], p["right"]) for p in res["near_pairs"]}
        self.assertIn(("bench/t10", "bench/t10-dup"), pairs)

    def test_dynamic_state_lifecycle_repin_graduation_hf_export_and_leaderboard_upsert(self) -> None:
        from dynbench.selection.dynamic_state import SotaDynamicState, upsert_leaderboard_release
        from dynbench.selection import bench_collection, pareto
        from dynbench.submissions.validation import LocalSubmissionVerifier

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "sota-state"
            mgr = SotaDynamicState(state_dir)

            base_rows = [
                {
                    "benchmark_id": "omni-math-upstream",
                    "task_id": tid,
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
                for tid in ("t1", "t2")
                for m in ("frontier-a", "frontier-b")
                for a in (1, 2)
            ]
            verify_report = {
                "flagged_for_audit": [{"benchmark_id": "omni-math-upstream", "task_id": "t2", "flag_reasons": ["protocol_error_present"]}],
                "verified_candidates": [{"benchmark_id": "omni-math-upstream", "task_id": "t1"}],
            }
            r1 = mgr.ingest_bench_journals(base_rows, panel=["frontier-a", "frontier-b"], min_attempts=2, verify_report=verify_report)
            self.assertEqual(r1["entered_candidates"], 1)
            self.assertEqual(r1["skipped_verify_flagged"], 1)
            self.assertEqual(r1["summary"]["counts_by_status"]["candidate"], 1)

            # Verify bench_collection also filters flagged candidates
            from dynbench.selection.screen import screen
            scr = screen(base_rows, panel=["frontier-a", "frontier-b"], min_attempts=2)
            cands = bench_collection.candidates_for_review(base_rows, scr, verify_report=verify_report)
            self.assertEqual([c["task_id"] for c in cands], ["t1"])

            # Verify pareto.build_archive_manifest populates non-null panel_attempts
            jpath = root / "run.jsonl"
            jpath.write_text("\n".join(json.dumps(r) for r in base_rows) + "\n", encoding="utf-8")
            arch = pareto.build_archive_manifest([jpath], {"cost_model": "tokens"}, screened=scr)
            self.assertEqual(arch["candidates"][0]["panel_attempts"], {"frontier-a": 2, "frontier-b": 2})

            # Approve t1 -> active
            rev_res = mgr.review_task("omni-math-upstream/t1", "approved", reviewer="alice", reason="verified valid")
            self.assertEqual(rev_res["task"]["status"], "active")

            # Upstream re-pin of t1 should extend lineage instead of crashing
            repin_rows = [{**r, "source_revision": "rev2"} for r in base_rows if r["task_id"] == "t1"]
            r2 = mgr.ingest_bench_journals(repin_rows, panel=["frontier-a", "frontier-b"], min_attempts=2)
            self.assertEqual(r2["repinned_tasks"], 1)
            self.assertEqual(len(mgr.load_tasks()["omni-math-upstream/t1"]["lineage"]), 2)

            # Frontier model solves t1 in 2 independent attempts -> auto-graduates to Evolving!
            solve_rows = [
                {
                    "benchmark_id": "omni-math-upstream",
                    "task_id": "t1",
                    "source_revision": "rev2",
                    "tasks_file_sha256": "a" * 64,
                    "prompt_sha256": "b" * 64,
                    "task_protocol_hash": "c" * 64,
                    "grader": "rule/v1",
                    "model_config_id": "frontier-next",
                    "attempt": a,
                    "passed": True,
                    "status": "model_response",
                }
                for a in (1, 2)
            ]
            r3 = mgr.ingest_bench_journals(solve_rows, confirm_passes=2)
            self.assertEqual(r3["graduated_to_evolving"], 1)
            self.assertEqual(r3["graduated_keys"], ["omni-math-upstream/t1"])
            self.assertEqual(mgr.load_tasks()["omni-math-upstream/t1"]["status"], "graduated")

            # Export HF dataset (Parquet + JSONL + manifest + README)
            hf_out = root / "hf_sota"
            exp = mgr.export_hf_dataset(hf_out)
            self.assertTrue((hf_out / "tasks_state.jsonl").is_file())
            self.assertTrue((hf_out / "manifest.json").is_file())
            self.assertTrue((hf_out / "README.md").is_file())
            if exp["parquet"]:
                self.assertTrue((hf_out / "tasks_state.parquet").is_file())

            # Leaderboard upsert & submission HF artifact pointer validation
            rel_path = root / "sota-fail-abc.json"
            rel_doc = {
                "schema_version": 1,
                "snapshot_id": "sota-fail-0123456789abcdef",
                "content_hash": "d" * 64,
                "track": "sota-fail",
                "protocol_hash": "e" * 64,
                "actual_size": 1,
                "target_size": 1000,
                "attempts_per_model": 1,
                "panel": [{"config_id": "frontier-a"}],
                "members": [{"problem_id": "omni-math-upstream/t1", "revision_hash": "f" * 64}],
            }
            rel_path.write_text(json.dumps(rel_doc), encoding="utf-8")
            lb_path = root / "releases.json"
            up = upsert_leaderboard_release(rel_path, lb_path, issue_id="2026-W49",
                                            hf_dataset_uri="hf://datasets/DynamicBench/sota-fail@main")
            self.assertEqual(up["issue"]["issue_id"], "2026-W49")
            self.assertEqual(len(json.loads(lb_path.read_text())["collections"]["sota-fail"]["issues"]), 1)

            bundle = {
                "schema_version": 1,
                "snapshot_id": rel_doc["snapshot_id"],
                "protocol_hash": rel_doc["protocol_hash"],
                "model": {"requested_model": "community-m1", "declared_revision": "v1", "family": "open"},
                "attempts_per_task": 1,
                "artifact_uri": "hf://datasets/someone/eval-trace@main/run.jsonl",
                "artifact_sha256": "1" * 64,
                "verification_tier": "community_reported",
                "results": [
                    {"problem_id": "omni-math-upstream/t1", "revision_hash": "f" * 64,
                     "slot": 0, "status": "scored", "passed": True, "evidence_sha256": "2" * 64}
                ],
            }
            val = LocalSubmissionVerifier().validate(bundle, rel_doc)
            self.assertEqual(val["verification_tier"], "community_reported")
            self.assertEqual(val["artifact_uri"], bundle["artifact_uri"])


if __name__ == "__main__":
    unittest.main()
