"""Tests for universal framework v2 upgrades: multi-source scout, audio inputs, judge bias detection,
capabilities, Harness v2 + ATIF TraceEnvelope, statistical experiment engine, and env align CLI."""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from dynbench.adapters.models.api import content_for
from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.benchmarks.capabilities import check_entry, needs
from dynbench.cli.main import main as cli_main
from dynbench.compose import assets as asset_store
from dynbench.compose.judges import pairwise_judge
from dynbench.core.models import ModelResponse
from dynbench.discovery.scout import scout, tracked_locations, tracker_proposals
from dynbench.execution.harness_v2 import (
    ExternalHarnessSpec,
    ProtocolFingerprint,
    TraceEnvelope,
    TraceStep,
    TraceStore,
    run_external_episode,
)
from dynbench.selection.stats import (
    compare_models,
    judge_audit,
    mcnemar_exact_pvalue,
    paired_bootstrap_ci,
    pareto_frontier,
    pass_at_k,
    pass_pow_k,
    summarize_experiment,
    temporal_split,
)

ROOT = Path(__file__).parents[1]
WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"


class _FakeModel:
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen_messages = []

    def chat(self, messages, spec, tools=None):
        self.seen_messages.append(messages)
        return ModelResponse(self.replies.pop(0), "fake", {"input_tokens": 10, "output_tokens": 5}, "stop")

    def generate(self, task_input, spec, seed):
        return ModelResponse(self.replies.pop(0), "fake", {"input_tokens": 10, "output_tokens": 5}, "stop")


def _handle(replies):
    m = _FakeModel(replies)
    return SimpleNamespace(
        adapter=m,
        endpoint=SimpleNamespace(config_id="fake", model_name="fake-model", reasoning_effort=None),
        fingerprint="fp-fake",
        describe=lambda: {"config_id": "fake", "model_name": "fake-model"},
    )


class TestDiscoveryV2(unittest.TestCase):
    def test_tracked_locations_includes_tracker_json_and_multi_source_scout(self):
        known = tracked_locations(ROOT / "configs/sources.json", ROOT / "configs/benchmarks/tracker.json")
        # Both onboarded (sources.json) and tracked-only (tracker.json) slugs are deduplicated
        self.assertIn("tiger-lab/mmlu-pro", known)
        self.assertIn("eureka-lab/phybench", known)
        self.assertIn("harborframework/terminal-bench-2.1", known)

        def fake_fetch(url):
            if "papers/search" in url:
                return [{"paper": {"id": "2609.99999", "publishedAt": "2026-09-01T00:00:00Z",
                                   "title": "UltraNovelBench: A 2026 Benchmark for LLM Agents",
                                   "upvotes": 42, "githubRepo": "https://github.com/org/UltraNovelBench",
                                   "githubStars": 120}}]
            if "contents/datasets" in url:
                return [{"name": "brand_new_harbor_eval", "type": "dir", "html_url": "https://github.com/x/y"},
                        {"name": "bountybench-detect", "type": "dir"}]
            if "api.github.com/repos/" in url:
                return []
            if "huggingface.co/api/datasets" in url:
                return [{"id": "Eureka-Lab/PHYBench", "tags": ["license:mit", "benchmark"]},
                        {"id": "neworg/AudioReasonBench", "gated": "auto",
                         "tags": ["license:apache-2.0", "audio", "benchmark"], "likes": 55, "downloads": 900}]
            return {"items": []}

        rep = scout(
            sources_path=ROOT / "configs/sources.json",
            tracker_path=ROOT / "configs/benchmarks/tracker.json",
            queries=("benchmark",),
            sites=("huggingface", "arxiv", "registries"),
            include_gated=True,
            fetch=fake_fetch,
        )
        cids = {c["id"] for c in rep["candidates"]}
        self.assertIn("Eureka-Lab/PHYBench", rep["already_tracked"])
        self.assertIn("neworg/AudioReasonBench", cids)
        self.assertIn("org/ultranovelbench", cids)
        self.assertIn("harbor-datasets/brand_new_harbor_eval", cids)
        proposals = tracker_proposals(rep, max_items=5)
        self.assertTrue(proposals and all(p["stage"] == "found" for p in proposals))


class TestAudioAndCapabilities(unittest.TestCase):
    def test_audio_content_encoding_and_protocol_translation(self):
        parts = asset_store.content("Listen closely.", [], [WAV_BYTES])
        self.assertEqual([p["type"] for p in parts], ["text", "input_audio"])
        self.assertEqual(parts[1]["input_audio"]["format"], "wav")

        # OpenAI compatible & responses both accept input_audio
        self.assertEqual(content_for("openai_compatible", parts)[1]["type"], "input_audio")
        resp_parts = content_for("openai_responses", parts)
        self.assertEqual([p["type"] for p in resp_parts], ["input_text", "input_audio"])
        # Anthropic raises a clear ValueError instead of KeyError
        with self.assertRaisesRegex(ValueError, "input_audio"):
            content_for("anthropic_messages", parts)

    def test_composed_audio_inputs_and_protocol_fingerprint_in_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "clip.wav").write_bytes(WAV_BYTES)
            (root / "tasks.jsonl").write_text("{}\n", encoding="utf-8")
            clip_sha = hashlib.sha256(WAV_BYTES).hexdigest()
            entry = {
                "benchmark_id": "audio-fixture",
                "provenance": "test",
                "task_kind": "composed",
                "tasks": "tasks.jsonl",
                "requires": {"model": ["audio"]},
                "composition": {
                    "assets": {"clip": {"source": "file:clip.wav", "sha256": clip_sha}},
                    "inputs": {"template": "{question}", "audio": ["clip"]},
                    "answer": {"extract": "whole"},
                    "grader": {"type": "exact", "metric_kind": "binary"},
                },
            }
            kind = get_kind("composed")
            check_entry(kind, entry)
            kind.check_entry(root, entry)
            rec = SimpleNamespace(
                task=SimpleNamespace(task_id="a1", benchmark_id="audio-fixture", source_revision="r1",
                                     payload={"question": "What sound is this?"}),
                reference={"answer": "beep"},
            )
            ctx = RunContext(root, root / "state", options={"env_profile": "lite", "reasoning_effort": "low"})
            ctx.state_dir.mkdir()
            h = _handle(["beep"])
            row = kind.run_task(ctx, entry, rec, h)
            self.assertIs(row["passed"], True)
            self.assertEqual(row["input_audio_sha256"], [clip_sha])
            self.assertEqual(row["metric_kind"], "binary")
            self.assertIn("protocol_fingerprint_sha256", row)
            self.assertEqual(h.adapter.seen_messages[0][0]["content"][1]["type"], "input_audio")

    def test_composed_agent_capabilities_accept_mcp_and_browser(self):
        kind = get_kind("composed")
        entry = {
            "benchmark_id": "mcp-browser-bench",
            "task_kind": "composed",
            "requires": {"model": ["text", "tools"], "actions": ["mcp", "browser"]},
            "composition": {"interaction": {"type": "tools"}},
        }
        self.assertEqual(needs(kind, entry)["harness"], "composed-agent")
        check_entry(kind, entry)


class TestJudgeDebiasing(unittest.TestCase):
    def test_pairwise_position_bias_flagged_and_strict_mode_unscores(self):
        ctx = SimpleNamespace(judge=_handle(["A", "A"]), max_output_tokens=256)
        tpl = "Q:{question}\nA:{response_a}\nB:{response_b}"
        res = pairwise_judge("cand", {"answer": "base"}, {"question": "q"}, {}, ctx, "t1", tpl)
        self.assertFalse(res["position_consistent"])
        self.assertTrue(res["position_bias_detected"])
        self.assertEqual(res["score"], 0.5)
        self.assertEqual(res["metric_kind"], "pairwise")

        ctx_strict = SimpleNamespace(judge=_handle(["A", "A"]), max_output_tokens=256)
        res_strict = pairwise_judge("cand", {"answer": "base"}, {"question": "q"},
                                    {"strict_consistency": True}, ctx_strict, "t1", tpl)
        self.assertIsNone(res_strict["passed"])
        self.assertEqual(res_strict["judge_status"], "judge_position_bias")
        self.assertTrue(res_strict["position_bias_detected"])


class TestHarnessV2AndTraces(unittest.TestCase):
    def test_protocol_fingerprint_and_trace_store(self):
        fp1 = ProtocolFingerprint("m1", "composed-agent", "v2", "lite", "low", 20)
        fp2 = ProtocolFingerprint("m1", "composed-agent", "v2", "official", "low", 20)
        self.assertNotEqual(fp1.sha256, fp2.sha256)

        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(Path(tmp))
            env = TraceEnvelope(
                benchmark_id="bench-x",
                task_id="task:1",
                protocol=fp1.describe(),
                steps=(TraceStep(index=0, role="assistant", kind="tool_call", name="search", ok=True, latency_s=0.12),),
                status="answered",
                final_text="42",
                final_state={"done": True},
            )
            saved = store.save(env, keep_final_text=True)
            loaded = store.load(saved)
            self.assertEqual(loaded.trace_sha256, env.trace_sha256)
            self.assertEqual(loaded.final_text, "42")
            self.assertEqual(loaded.final_state, {"done": True})

    def test_external_harness_v2_subprocess_episode(self):
        agent_script = (
            "import json, sys\n"
            "init = json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'op': 'call', 'name': 'add', 'arguments': {'a': 2, 'b': 3}}), flush=True)\n"
            "res = json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'op': 'final', 'text': str(res['result']), 'usage': {'output_tokens': 4}}), flush=True)\n"
        )
        spec = ExternalHarnessSpec(
            harness_id="demo-agent",
            command=(sys.executable, "-c", agent_script),
            version="1.0.0",
        )
        fp = ProtocolFingerprint("fake", spec.harness_id, spec.version, "lite", None, 10)
        env = run_external_episode(
            spec,
            benchmark_id="demo",
            task_id="t1",
            prompt="Add 2 and 3",
            tools=[{"name": "add", "parameters": {"type": "object"}}],
            dispatch_tool=lambda name, args: {"ok": True, "result": args["a"] + args["b"]},
            protocol=fp,
            final_state_fn=lambda: {"sum_computed": True},
        )
        self.assertEqual(env.status, "answered")
        self.assertEqual(env.final_text, "5")
        self.assertEqual(len(env.steps), 2)
        self.assertEqual(env.steps[0].name, "add")
        self.assertEqual(env.final_state, {"sum_computed": True})


class TestExperimentStatsAndCLI(unittest.TestCase):
    def test_stats_reliability_compare_pareto_and_temporal(self):
        self.assertEqual(pass_at_k(4, 2, 1), 0.5)
        self.assertAlmostEqual(pass_at_k(4, 2, 2), 1.0 - 1 / 6, places=5)
        self.assertEqual(pass_pow_k(4, 2, 2), 0.25)
        self.assertLess(mcnemar_exact_pvalue(12, 0), 0.001)
        self.assertEqual(mcnemar_exact_pvalue(5, 5), 1.0)
        ci = paired_bootstrap_ci([1.0] * 10 + [0.0] * 2)
        self.assertGreater(ci[0], 0.5)

        rows = []
        for i in range(12):
            date = "2024-06-01" if i < 6 else "2026-03-01"
            rows.append({
                "model_config_id": "mA", "benchmark_id": "b1", "task_id": f"t{i}", "attempt": 0,
                "passed": True, "score": 0.9, "metric_kind": "rubric", "release_date": date,
                "usage": {"input_tokens": 100, "output_tokens": 50}, "latency_s": 1.2,
                "judge_status": "judge_response", "position_consistent": True, "position_bias_detected": False,
            })
            rows.append({
                "model_config_id": "mB", "benchmark_id": "b1", "task_id": f"t{i}", "attempt": 0,
                "passed": i < 2, "score": 0.2, "metric_kind": "rubric", "release_date": date,
                "usage": {"input_tokens": 200, "output_tokens": 100}, "latency_s": 2.5,
                "judge_status": "judge_response", "position_consistent": False, "position_bias_detected": True,
            })

        summary = summarize_experiment(rows, k_values=(1,), cutoff="2025-12-31")
        by_m = {m["model_config_id"]: m for m in summary["models"]}
        self.assertTrue(by_m["mA"]["pareto_optimal"])
        self.assertFalse(by_m["mB"]["pareto_optimal"])
        self.assertEqual(by_m["mA"]["continuous"]["mean_score"], 0.9)
        self.assertEqual(by_m["mA"]["temporal"]["buckets"]["post_cutoff"]["scored"], 6)
        self.assertEqual(summary["judge_audit"]["position_bias_detected"], 12)

        cmp = compare_models(rows, "mA", "mB")
        self.assertEqual(cmp["shared_pairs"], 12)
        self.assertEqual(cmp["contingency"]["a_only"], 10)
        self.assertTrue(cmp["significant_at_0_05"])
        self.assertAlmostEqual(cmp["continuous_delta"]["mean_delta"], 0.7, places=5)

    def test_cli_env_align_and_sota_stats_compare(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            journal = Path(tmp) / "run.jsonl"
            journal.write_text(
                json.dumps({"model_config_id": "m1", "benchmark_id": "b", "task_id": "1", "attempt": 0, "passed": True, "score": 1.0}) + "\n"
                + json.dumps({"model_config_id": "m2", "benchmark_id": "b", "task_id": "1", "attempt": 0, "passed": False, "score": 0.0}) + "\n",
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--state-dir", str(state), "env", "align", "win-lite",
                               "--manifest-ok", "--oracle-parity", "--noop-parity", "--tasks-checked", "3",
                               "--ram-gb", "6.0"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["recorded"]["aligned"])

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["--state-dir", str(state), "sota", "stats", "--journal", str(journal)])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue())["schema"], "dynbench-experiment-stats/v1")

            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = cli_main(["--state-dir", str(state), "sota", "compare", "--journal", str(journal),
                                "--model-a", "m1", "--model-b", "m2"])
            self.assertEqual(rc3, 0)
            self.assertEqual(json.loads(buf3.getvalue())["delta"], 1.0)


class TestReviewRound2HardeningAndEndToEndWiring(unittest.TestCase):
    def test_web_allowlist_blocks_prefix_bypass_and_ipv6_mapped_loopback(self):
        from dynbench.compose.web import _host_allowed, _is_disallowed_ip
        self.assertTrue(_host_allowed("https://example.com/docs/a", "example.com", ["https://example.com/docs"]))
        self.assertFalse(_host_allowed("https://example.com.evil.com/docs/a", "example.com.evil.com", ["https://example.com"]))
        self.assertFalse(_host_allowed("https://example.com/docs2/a", "example.com", ["https://example.com/docs"]))
        self.assertTrue(_is_disallowed_ip("::ffff:127.0.0.1"))
        self.assertTrue(_is_disallowed_ip("::ffff:10.0.0.1"))

    def test_mcnemar_large_n_no_overflow_and_bool_score_ignored(self):
        # n = 3000 would overflow 2**3000 -> float without log-space calculation
        p_equal = mcnemar_exact_pvalue(1500, 1500)
        self.assertEqual(p_equal, 1.0)
        p_skew = mcnemar_exact_pvalue(1600, 1400)
        self.assertGreater(p_skew, 0.0)
        self.assertLess(p_skew, 0.001)
        summary = summarize_experiment([
            {"model_config_id": "m1", "benchmark_id": "b", "task_id": "1", "attempt": 0, "passed": True, "score": True},
        ])
        self.assertNotIn("continuous", summary["models"][0])

    def test_external_harness_v2_timeout_interrupts_hung_subprocess(self):
        import time
        spec = ExternalHarnessSpec(
            harness_id="hung-agent",
            command=(sys.executable, "-c", "import sys, time; sys.stdin.readline(); time.sleep(30)"),
            version="0.1",
            timeout_seconds=1,
        )
        fp = ProtocolFingerprint("fake", spec.harness_id, spec.version, "official", None, 1)
        t0 = time.monotonic()
        env = run_external_episode(
            spec, benchmark_id="b", task_id="t", prompt="hi", tools=[],
            dispatch_tool=lambda n, a: {"ok": True}, protocol=fp,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(env.status, "timeout")
        self.assertLess(elapsed, 6.0)

    def test_runner_end_to_end_v2_harness_trace_store_and_corrupt_resume(self):
        from dynbench.benchmarks import runner
        from dynbench.benchmarks.base import RunContext
        from dynbench.core.config import ModelEndpoint
        from dynbench.execution.harness_v2 import load_harness_spec
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            trace_dir = root / "traces-root"
            tasks_path = root / "tasks.jsonl"
            tasks_path.write_text(
                json.dumps({"benchmark_id": "demo-v2", "task_id": "t1", "source_revision": "r1",
                            "payload": {"question": "What is 2+2?"}, "reference": {"answer": "4"}}) + "\n",
                encoding="utf-8",
            )
            agent_script = (
                "import json, sys\n"
                "init = json.loads(sys.stdin.readline())\n"
                "print(json.dumps({'op': 'final', 'text': '\\\\boxed{4}', 'usage': {'output_tokens': 3}}), flush=True)\n"
            )
            harness_json = root / "h2.json"
            harness_json.write_text(json.dumps({
                "schema": "dynbench-harness/v2",
                "harness_id": "echo-v2",
                "version": "2.0.0",
                "command": [sys.executable, "-c", agent_script],
            }), encoding="utf-8")
            loaded_h = load_harness_spec(harness_json)
            self.assertIsInstance(loaded_h, ExternalHarnessSpec)

            entry = {
                "benchmark_id": "demo-v2",
                "task_kind": "composed",
                "provenance": "authored-fixture",
                "tasks": "tasks.jsonl",
                "revision": "r1",
                "composition": {
                    "inputs": {"template": "{question}"},
                    "answer": {"extract": "boxed"},
                    "grader": {"type": "exact"},
                },
            }
            catalog = {"catalog_id": "test", "benchmarks": [entry]}
            ep = ModelEndpoint(config_id="m1", protocol="openai_compatible",
                               url="https://example.invalid/v1", model_name="fake-model", key_env="FAKE_KEY")
            journal = root / "run.jsonl"
            # Seed a truncated corrupt line to verify --resume resilience
            journal.write_text('{"corrupt": true\n', encoding="utf-8")
            ctx = RunContext(root, state, options={"harness": loaded_h, "trace_dir": trace_dir, "env_profile": "lite"})
            report = runner.run(ctx, catalog, [entry], [ep], limit=1, journal=journal, resume_from=journal, log=lambda _: None)
            row = report["models"][0]["results"][0]
            self.assertTrue(row["passed"])
            self.assertEqual(row["agent_protocol"], "dynbench-harness/v2")
            self.assertIn("protocol_fingerprint_sha256", row)
            self.assertTrue(Path(row["trace_file"]).is_file())
            reloaded = TraceStore(trace_dir).load(Path(row["trace_file"]))
            self.assertEqual(reloaded.benchmark_id, "demo-v2")

    def test_dispatch_harbor_agentic_and_scout_since_year_filtering(self):
        from dynbench.benchmarks import dispatch
        from dynbench.discovery.scout import gh_candidates, hf_candidates
        b = dispatch.brief({"id": "tb-test", "name": "TB", "kind": "harbor", "access": "public"})
        self.assertEqual(b["path"], "B hand-built")
        self.assertEqual(b["budget"]["smoke_requests"], 60)

        hf_rows = hf_candidates(
            "bench", 10,
            lambda url: [
                {"id": "org/old-bench", "createdAt": "2023-05-01T00:00:00Z", "tags": []},
                {"id": "org/new-bench", "createdAt": "2026-03-01T00:00:00Z", "tags": []},
            ],
            since_year=2025,
        )
        self.assertEqual([r["id"] for r in hf_rows], ["org/new-bench"])

        seen_urls = []
        gh_candidates("bench", 10, lambda url: (seen_urls.append(url), {"items": []})[1], 30, since_year=2025)
        self.assertIn("created%3A%3E%3D2025-01-01", seen_urls[0])

    def test_env_profile_wiring_in_swe_and_desktop(self):
        from dynbench.benchmarks.base import RunContext
        from dynbench.benchmarks.kinds.desktop import DesktopTask
        from dynbench.benchmarks.kinds.swe import SWEPatchTask
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            ctx_off = RunContext(Path("."), state, options={"env_profile": "official"})
            res_swe = SWEPatchTask()._profile_resolution(ctx_off)
            self.assertEqual(res_swe["selected"], "swe-official")
            self.assertEqual(res_swe["status"], "official")

            ctx_lite = RunContext(Path("."), state, options={"env_profile": "lite"})
            res_desk, backend = DesktopTask()._resolve_desktop_profile(
                ctx_lite, {"os": "linux", "backends": ["vm", "container"]}
            )
            self.assertEqual(res_desk["selected"], "linux-container")
            self.assertEqual(res_desk["status"], "lite-unverified")
            self.assertEqual(backend, "container")

    def test_lean4_overlay_grader_anti_cheat_and_comment_stripping(self):
        import importlib.util
        mod_path = Path(__file__).resolve().parents[1] / "benchmarks/overlays/lean4/lean_grader.py"
        spec = importlib.util.spec_from_file_location("lean_grader", mod_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        hdr = "theorem add_zero_eq (n : Nat) : n + 0 = n := by"
        # Clean proof (with "sorry" only inside nested comment) passes static audit
        good = "```lean4\n/- not a sorry -/\n-- sorry in comment\ntheorem add_zero_eq (n : Nat) : n + 0 = n := by\n  rfl\n```"
        self.assertEqual(mod.static_audit(mod.extract_lean_code(good), theorem_header=hdr), [])

        # Cheating proofs rejected deterministically before invoking kernel
        self.assertIn("forbidden:sorry", mod.static_audit("theorem add_zero_eq (n : Nat) : n + 0 = n := by\n  sorry", theorem_header=hdr))
        self.assertIn("forbidden:axiom", mod.static_audit("axiom cheat : False\ntheorem add_zero_eq (n : Nat) : n + 0 = n := by exact cheat.elim", theorem_header=hdr))
        self.assertIn("theorem_header_mismatch", mod.static_audit("theorem different (n : Nat) : True := by trivial", theorem_header=hdr))

        out = mod.grade("```lean\ntheorem add_zero_eq (n : Nat) : n + 0 = n := by sorry\n```", {"theorem_header": hdr})
        self.assertFalse(out["passed"])
        self.assertEqual(out["detail"]["stage"], "static_audit")
        self.assertEqual(mod.check_axioms_output("'thm' depends on axioms: [propext, Classical.choice, Quot.sound]"), [])
        self.assertEqual(mod.check_axioms_output("'thm' depends on axioms: [propext, sorryAx, Lean.ofReduceBool]"),
                         ["Lean.ofReduceBool", "sorryAx"])


if __name__ == "__main__":
    unittest.main()
