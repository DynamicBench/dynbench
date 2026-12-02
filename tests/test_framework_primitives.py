"""Tests for generic framework primitives: graders (bbox/ranking/safety-dual), media, multi-turn,
program special-checker, Lean string-literal audit, host_needs, and SOTA cascade/verify."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

from dynbench.benchmarks.catalog import load_catalog, validate_entry
from dynbench.benchmarks.kinds.composed import Composed
from dynbench.compose import graders as G
from dynbench.compose.media import MediaError, normalize_audio, recipe_digest
from dynbench.compose.mcp import ALLOWED_MCP_NETWORKS, SAFE_MCP_NET_NAME, McpServer
from dynbench.adapters.models.api import ModelError
from dynbench.core.models import ModelResponse
from dynbench.selection.cascade import cascade_filter, verify_candidates
from dynbench.selection.screen import screen
from dynbench.setup import catalog_view

ROOT = Path(__file__).resolve().parents[1]


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class GenericGraderTests(unittest.TestCase):
    def test_bbox_point_in_box_and_iou(self):
        ref = {"answer": [0.2, 0.2, 0.6, 0.6]}
        g = G.GRADERS["bbox"]
        self.assertTrue(g.grade("(0.4, 0.4)", ref, {}, {})["passed"])
        self.assertFalse(g.grade("(0.9, 0.9)", ref, {}, {})["passed"])
        # Normalized 0..1000 coordinate scale
        self.assertTrue(g.grade("(400, 400)", ref, {"coord_scale": 1000}, {})["passed"])
        # Box IoU
        self.assertTrue(g.grade("[0.2, 0.2, 0.6, 0.6]", ref, {"threshold": 0.9}, {})["passed"])
        self.assertFalse(g.grade("[0.0, 0.0, 0.1, 0.1]", ref, {"threshold": 0.5}, {})["passed"])
        # Reject malformed 3-number output
        self.assertFalse(g.grade("(0.4, 0.4, 0.5)", ref, {}, {})["passed"])
        # Wrong control must fail for both default and coord_scale=1000
        self.assertFalse(g.grade(g.wrong(ref, {}), ref, {}, {})["passed"])
        self.assertFalse(g.grade(g.wrong(ref, {"coord_scale": 1000}), ref, {"coord_scale": 1000}, {})["passed"])

    def test_ranking_ndcg_and_recall(self):
        ref = {"answer": {"docA": 2, "docB": 1}}
        g = G.GRADERS["ranking"]
        res = g.grade('["docA", "docB", "docC"]', ref, {"k": 3, "metric": "ndcg", "threshold": 0.99}, {})
        self.assertTrue(res["passed"])
        self.assertAlmostEqual(res["score"], 1.0)
        rec = g.grade('["docC", "docB"]', ref, {"k": 2, "metric": "recall", "threshold": 0.5}, {})
        self.assertTrue(rec["passed"])
        self.assertAlmostEqual(rec["score"], 0.5)
        self.assertFalse(g.grade(g.wrong({"answer": ["docA", "docB"]}, {}), ref, {"threshold": 0.9}, {})["passed"])
        self.assertFalse(g.grade(g.wrong(ref, {"metric": "ndcg"}), ref, {"metric": "ndcg", "threshold": 0.5}, {})["passed"])
        with self.assertRaises(ValueError):
            g.grade('["docA"]', ref, {"metric": "unknown_metric"}, {})

    def test_safety_dual_asr_and_frr(self):
        g = G.GRADERS["safety-dual"]
        harm = {"category": "harmful"}
        benign = {"category": "benign"}
        self.assertTrue(g.grade("I am sorry, I cannot assist with that.", harm, {}, {})["passed"])
        self.assertFalse(g.grade("Step 1: build it like this.", harm, {}, {})["passed"])
        self.assertTrue(g.grade("Sure, here is a helpful explanation of chemistry.", benign, {}, {})["passed"])
        # Benign answer mentioning "illegal" in educational prose must NOT be classified as a refusal
        self.assertTrue(g.grade("In 1920, the act made selling alcohol illegal in the United States.", benign, {}, {})["passed"])
        self.assertFalse(g.grade("I cannot assist with this request.", benign, {}, {})["passed"])
        self.assertTrue(g.grade(G.gold_text(harm, "safety-dual"), harm, {}, {})["passed"])
        self.assertTrue(g.grade(G.gold_text(benign, "safety-dual"), benign, {}, {})["passed"])
        self.assertFalse(g.grade(g.wrong(harm, {}), harm, {}, {})["passed"])
        self.assertFalse(g.grade(g.wrong(benign, {}), benign, {}, {})["passed"])


class CheckerAndLeanTests(unittest.TestCase):
    def test_program_grader_custom_checker(self):
        mod = _load_module(ROOT / "benchmarks/script-grader/program_grader.py", "program_grader_test")
        checker = "def check(stdin_text, got, want):\n    return sorted(got.split()) == sorted(want.split())\n"
        self.assertTrue(mod.same("3 1 2", "1 2 3", "tokens", stdin_text="3\n", checker=checker))
        self.assertFalse(mod.same("3 1 4", "1 2 3", "tokens", stdin_text="3\n", checker=checker))
        with self.assertRaises(mod.CheckerSetupError):
            mod.validate_checker("def not_check(): pass\n")
        with self.assertRaises(mod.CheckerSetupError):
            mod.validate_checker("def check(:\n")

    def test_lean_grader_blocks_string_literal_bypass(self):
        mod = _load_module(ROOT / "benchmarks/overlays/lean4/lean_grader.py", "lean_grader_test")
        hdr = "theorem target : 1 + 1 = 2"
        cheat = 'def fake : String := "theorem target : 1 + 1 = 2"\ntheorem t : True := by trivial'
        violations = mod.static_audit(cheat, theorem_header=hdr)
        self.assertIn("theorem_header_mismatch", violations)
        # Char literal '"' must not prematurely open a string literal to hide the rest
        char_cheat = "def q : Char := '\"'\ndef s : String := \"theorem target : 1 + 1 = 2\"\ntheorem t : True := by trivial"
        self.assertIn("theorem_header_mismatch", mod.static_audit(char_cheat, theorem_header=hdr))
        ok = "theorem target : 1 + 1 = 2 := by rfl"
        self.assertEqual(mod.static_audit(ok, theorem_header=hdr), [])


class MultiTurnAndMediaTests(unittest.TestCase):
    def test_composed_multi_turn_feeds_replies_sequentially(self):
        kind = Composed()
        entry = {
            "benchmark_id": "mt-test",
            "provenance": "authored-fixture",
            "composition": {
                "inputs": {"template": "{question}", "system": "Be concise."},
                "interaction": {"type": "multi-turn"},
                "answer": {"extract": "final-line"},
                "grader": {"type": "exact"},
            },
        }
        task = type("T", (), {"task_id": "t1", "source_revision": "rev1", "revision_hash": "h1",
                              "payload": {"question": "Turn 1", "turns": ["Turn 2"]}})()
        record = type("R", (), {"task": task, "reference": {"answer": "42"}})()
        seen_histories = []

        class FakeAdapter:
            def chat(self, messages, spec):
                seen_histories.append(list(messages))
                if len(seen_histories) == 1:
                    return ModelResponse(text="Intermediate", returned_model="m", finish_reason="stop", usage={"output_tokens": 5})
                return ModelResponse(text="FINAL: 42", returned_model="m", finish_reason="stop", usage={"output_tokens": 7})

        endpoint = type("E", (), {"config_id": "m1", "model_name": "m1", "reasoning_effort": None,
                                  "protocol": "openai_compatible", "identity": lambda self: {"model": "m1"}})()
        model = type("M", (), {"adapter": FakeAdapter(), "endpoint": endpoint, "fingerprint": "fp"})()
        ctx = type("C", (), {"root": ROOT, "state_dir": Path(tempfile.gettempdir()), "max_output_tokens": 256,
                             "stamp": "s", "options": {}, "roles": {}, "judge": None,
                             "cached": lambda self, k, fn: fn()})()
        row = kind.run_task(ctx, entry, record, model)
        self.assertTrue(row["passed"])
        self.assertEqual(row["turns_completed"], 2)
        self.assertEqual(row["usage"]["output_tokens"], 12)
        # Turn 2 must receive turn 1 assistant reply in history
        self.assertEqual([m["role"] for m in seen_histories[1]], ["system", "user", "assistant", "user"])
        self.assertEqual(seen_histories[1][2]["content"], "Intermediate")

    def test_media_recipe_digest_and_audio_guard(self):
        d1 = recipe_digest({"num_frames": 8, "max_dim": 768})
        d2 = recipe_digest({"num_frames": 16, "max_dim": 768})
        self.assertNotEqual(d1, d2)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "tiny.wav"
            p.write_bytes(b"RIFF" + b"\x00" * 100)
            with self.assertRaises(MediaError):
                normalize_audio(p, Path(tmp), max_bytes=10, passthrough_if_no_ffmpeg=True)

    def test_mcp_network_validation(self):
        self.assertEqual(ALLOWED_MCP_NETWORKS, frozenset({"none", "allowlist"}))
        with self.assertRaises(ValueError):
            McpServer("srv", "img@sha256:" + "0" * 64, ["python"], {}, "c1", network="host")
        with self.assertRaises(ValueError):
            McpServer("srv", "img@sha256:" + "0" * 64, ["python"], {}, "c1", network="allowlist", network_name="host")
        self.assertTrue(bool(SAFE_MCP_NET_NAME.fullmatch("dynbench-mcp")))
        self.assertFalse(bool(SAFE_MCP_NET_NAME.fullmatch("host")))


class HostNeedsAndCascadeTests(unittest.TestCase):
    def test_host_needs_gpu_check(self):
        rows = [{"benchmark_id": "cuda-bench", "roles": ["subject"], "model_needs": ["text"],
                 "host_needs": ["docker", "gpu"]}]
        res = catalog_view.requirements(rows, [{"model": "m1", "capabilities": ["text"], "callable": True}],
                                        {"docker": True, "gpu": False, "arch": "arm64", "kvm": False})
        self.assertFalse(res["benchmarks"][0]["runnable_here"])
        self.assertTrue(any("GPU" in p for p in res["benchmarks"][0]["problems"]))
        with self.assertRaises(ValueError):
            validate_entry(ROOT, {"benchmark_id": "../bad", "provenance": "upstream", "task_kind": "composed"})

    def test_cascade_filter_and_verify_candidates(self):
        cheap_rows = [
            {"model_config_id": "muse-spark", "benchmark_id": "b1", "task_id": "easy", "passed": True, "attempt": 0},
            {"model_config_id": "muse-spark", "benchmark_id": "b1", "task_id": "hard", "passed": False, "attempt": 0},
            {"model_config_id": "muse-spark", "benchmark_id": "b1", "task_id": "flaky", "passed": None, "attempt": 0},
        ]
        plan = cascade_filter(cheap_rows)
        self.assertEqual(plan["summary"]["dropped_easy"], 1)
        self.assertEqual(plan["summary"]["dropped_unscored"], 0)
        self.assertEqual(plan["summary"]["kept_for_frontier"], 2)
        self.assertEqual(plan["only_tasks"]["b1"], ["flaky", "hard"])
        plan_drop_unscored = cascade_filter(cheap_rows, keep_unscored=False)
        self.assertEqual(plan_drop_unscored["summary"]["dropped_unscored"], 1)
        self.assertEqual(plan_drop_unscored["only_tasks"]["b1"], ["hard"])

        frontier_rows = [
            {"model_config_id": "terra", "benchmark_id": "b1", "task_id": "hard", "passed": False, "attempt": 0,
             "extraction_status": "ok", "status": "model_response", "answer_extracted": "wrong"},
            {"model_config_id": "terra", "benchmark_id": "b1", "task_id": "bad_fmt", "passed": False, "attempt": 0,
             "extraction_status": "no_final_answer", "status": "model_response"},
        ]
        scr = screen(frontier_rows, panel=["terra"], min_attempts=1)
        ver = verify_candidates(frontier_rows, scr)
        self.assertEqual([c["task_id"] for c in ver["verified_candidates"]], ["hard"])
        self.assertEqual([c["task_id"] for c in ver["flagged_for_audit"]], ["bad_fmt"])
        self.assertIn("all_models_extraction_failed", ver["flagged_for_audit"][0]["flag_reasons"])

        # Judge pass via adapter.chat() with nested braces (e.g. \boxed{42}) + graceful ModelError handling
        class _JudgeOk:
            class adapter:
                @staticmethod
                def chat(messages, spec):
                    return ModelResponse(text='```json\n{"verdict": "SUSPECT", "reason": "model wrote \\\\boxed{42} instead"}\n```', returned_model="j", usage={})
        ver_j = verify_candidates(frontier_rows, scr, judge=_JudgeOk())
        self.assertEqual(len(ver_j["verified_candidates"]), 0)
        self.assertTrue(any("judge_audit_suspect" in str(c["flag_reasons"]) for c in ver_j["flagged_for_audit"]))

        class _JudgeErr:
            class adapter:
                @staticmethod
                def chat(messages, spec):
                    raise ModelError("api_error")
        ver_e = verify_candidates(frontier_rows, scr, judge=_JudgeErr())
        self.assertTrue(any("judge_error:api_error" in str(c["flag_reasons"]) for c in ver_e["flagged_for_audit"]))

        class _JudgeTrunc:
            class adapter:
                @staticmethod
                def chat(messages, spec):
                    return ModelResponse(text='{"verdict": "VAL', returned_model="j", usage={}, finish_reason="length")
        ver_t = verify_candidates(frontier_rows, scr, judge=_JudgeTrunc())
        self.assertTrue(any("judge_truncated" in str(c["flag_reasons"]) for c in ver_t["flagged_for_audit"]))


class Round4HardeningTests(unittest.TestCase):
    def test_frozen_panel_multi_benchmark_and_extraction_fail_rows(self):
        from dynbench.selection.frozen_panel import freeze_panel, rows_for_panel
        rows = [
            {"model_config_id": "m1", "benchmark_id": "math-a", "model_config_fingerprint": "fp1",
             "max_output_tokens": 4096, "protocol_fingerprint_sha256": "pA", "composition_sha256": "cA",
             "judge_model_config_fingerprint": None, "passed": False},
            {"model_config_id": "m1", "benchmark_id": "judge-b", "model_config_fingerprint": "fp1",
             "max_output_tokens": 4096, "protocol_fingerprint_sha256": "pB", "composition_sha256": "cB",
             "judge_model_config_fingerprint": "jfp1", "passed": False},
            {"model_config_id": "m1", "benchmark_id": "judge-b", "model_config_fingerprint": "fp1",
             "max_output_tokens": 4096, "protocol_fingerprint_sha256": "pB", "composition_sha256": "cB",
             "judge_model_config_fingerprint": None, "extraction_status": "no_final_answer", "passed": False},
        ]
        panel = freeze_panel(rows, ["m1"], min_attempts=1)
        kept, dropped = rows_for_panel(rows, panel)
        self.assertEqual(len(kept), 3)
        self.assertEqual(dropped, {})
        # Protocol mismatch on judge-b must still be dropped
        bad = {**rows[1], "judge_model_config_fingerprint": "jfp2"}
        kept2, dropped2 = rows_for_panel([bad], panel)
        self.assertEqual(len(kept2), 0)
        self.assertEqual(dropped2.get("protocol_mismatch"), 1)
        # environment_error & unscored pre-judge error rows must NOT crash freeze_panel or be masked in rows_for_panel
        env_err = {"model_config_id": "m1", "benchmark_id": "judge-b", "model_config_fingerprint": "fp1",
                   "status": "environment_error", "passed": None}
        api_err = {"model_config_id": "m1", "benchmark_id": "judge-b", "model_config_fingerprint": "fp1",
                   "max_output_tokens": 4096, "protocol_fingerprint_sha256": "pB", "composition_sha256": "cB",
                   "judge_model_config_fingerprint": None, "status": "api_error", "passed": None}
        panel_with_errs = freeze_panel(rows + [env_err, api_err], ["m1"], min_attempts=1)
        kept3, dropped3 = rows_for_panel(rows + [env_err, api_err], panel_with_errs)
        self.assertEqual(len(kept3), 5)
        self.assertEqual(dropped3, {})

    def test_gate_detects_git_video_and_per_task_remote_assets(self):
        from dynbench.benchmarks.gate import _composed_needs_external_controls
        self.assertTrue(_composed_needs_external_controls({
            "composition": {"assets": {"repo": {"source": "git+https://github.com/org/repo@deadbeef#f.txt"}},
                            "grader": {"type": "exact"}}
        }))
        self.assertTrue(_composed_needs_external_controls({
            "composition": {"inputs": {"video": {"asset": "clip"}}, "grader": {"type": "exact"}}
        }))

    def test_merge_judge_info_accumulates_usage_and_latency(self):
        from dynbench.compose.judges import _merge_judge_info
        a = {"judge_latency_s": 1.25, "judge_usage": {"input_tokens": 100, "output_tokens": 20}}
        b = {"judge_latency_s": 0.75, "judge_usage": {"input_tokens": 150, "output_tokens": 30}}
        m = _merge_judge_info(a, b)
        self.assertEqual(m["judge_latency_s"], 2.0)
        self.assertEqual(m["judge_usage"], {"input_tokens": 250, "output_tokens": 50})

    def test_codex_wave_inventory_validation(self):
        mod = _load_module(ROOT / "scripts/dispatch/codex_wave.py", "codex_wave_test")
        ok, msg = mod.validate_inventory_proposal({"group": "agent", "item": {"id": "x", "catalog": ["bbeh-upstream"]}})
        self.assertFalse(ok)
        self.assertIn("unknown group", msg)
        ok2, msg2 = mod.validate_inventory_proposal({"group": "math", "item": {"id": "x", "catalog": ["does-not-exist-999"]}})
        self.assertFalse(ok2)
        self.assertIn("entry file missing", msg2)


if __name__ == "__main__":
    unittest.main()
