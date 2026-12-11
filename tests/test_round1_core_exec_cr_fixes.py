"""Comprehensive regression tests for Round 1 Core, Execution, Runner, Screening, Privacy & CLI /cr fixes."""
from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dynbench.adapters.models import api
from dynbench.adapters.models.cache import CachingAdapter
from dynbench.benchmarks import capabilities, runner
from dynbench.benchmarks.base import ModelHandle, RunContext, get_kind
from dynbench.cli.main import parser as cli_parser
from dynbench.compose import judges
from dynbench.compose.mcp import McpServer
from dynbench.core.config import ModelEndpoint
from dynbench.core.io import iter_jsonl, utc_now, write_text_atomic
from dynbench.core.layer_contracts import ContainerBaseSpec
from dynbench.core.models import ModelResponse, TaskInput, TaskSpec
from dynbench.core.privacy import read_env_value, scan_text_for_leaks
from dynbench.execution.docker import DockerRunner, DockerTask, HarnessSpec
from dynbench.execution.harness_v2 import (
    ExternalHarnessSpec,
    ProtocolFingerprint,
    TraceEnvelope,
    TraceStore,
    run_external_episode,
)
from dynbench.execution.locality import AsyncImagePrefetcher
from dynbench.execution.pool import ContainerPool
from dynbench.publishing import hf_export
from dynbench.selection.cascade import verify_candidates
from dynbench.selection.dynamic_state import SotaDynamicState
from dynbench.selection.publish_site import _classify_exclusion, publish_site_snapshot
from dynbench.selection.screen import license_class, load_rows, screen
from dynbench.service.tools import Tools
from dynbench.setup import catalog_view

ROOT = Path(__file__).resolve().parents[1]


def _load_script(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RunCascadeAndPublishSiteFixesTests(unittest.TestCase):
    def test_run_cascade_no_personal_email_and_scored_row_not_overwritten(self):
        src = (ROOT / "scripts/sota/run_cascade.py").read_text(encoding="utf-8")
        self.assertNotIn("yazwzay@gmail.com", src)
        self.assertIn("codex:user@example.com", src)

        rc = _load_script("scripts/sota/run_cascade.py", "run_cascade_mod")
        with tempfile.TemporaryDirectory() as td:
            jp = Path(td) / "gate.jsonl"
            rows = [
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m1", "attempt": 0, "passed": False},
                # Later unscored retry on same attempt must NOT clobber the earlier scored verdict.
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m1", "attempt": 0, "passed": None},
                # Earlier unscored followed by later scored pass MUST upgrade to passed.
                {"benchmark_id": "b1", "task_id": "t2", "model_config_id": "m1", "attempt": 0, "passed": None},
                {"benchmark_id": "b1", "task_id": "t2", "model_config_id": "m1", "attempt": 0, "passed": True},
            ]
            jp.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            outcomes = rc._classify_gate_journal(jp, "m1")
            self.assertEqual(outcomes[("b1", "t1")], "scored_fail")
            self.assertEqual(outcomes[("b1", "t2")], "passed")

    def test_publish_site_exclusion_task_units_merge_and_archive_funnel(self):
        self.assertEqual(_classify_exclusion({"flag_reasons": ["all_models_extraction_failed"]}), "extraction")
        self.assertEqual(_classify_exclusion({"flag_reasons": ["judge_truncated"]}), "truncation")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "sota-state"
            (state_dir / "tasks").mkdir(parents=True)
            (state_dir / "tasks" / "b1.jsonl").write_text(
                json.dumps({
                    "canonical_key": "b1/t1", "benchmark_id": "b1", "task_id": "t1",
                    "revision_hash": "rev1", "status": "active",
                    "entered_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-01T00:00:00Z",
                }) + "\n",
                encoding="utf-8",
            )
            (state_dir / "events.jsonl").write_text("", encoding="utf-8")

            screen_path = root / "screen.json"
            screen_path.write_text(json.dumps({
                "panel": ["m1", "m2"], "min_attempts": 3,
                "scorecards": [
                    # 10 tasks, 2 incomplete, 15 unscored attempts across 3 attempts x 2 models
                    {"benchmark_id": "b1", "tasks": 10, "incomplete_panel": 2, "scored": 45, "passed": 30, "unscored": 15, "candidates": 3},
                    # b2 is screened only (NOT audited, no SOTA state rows)
                    {"benchmark_id": "b2", "tasks": 10, "incomplete_panel": 0, "scored": 60, "passed": 60, "unscored": 0, "candidates": 0},
                ],
            }), encoding="utf-8")

            verify_path = root / "verify.json"
            verify_path.write_text(json.dumps({
                "verified_candidates": [{"benchmark_id": "b1", "task_id": "t1"}],
                "flagged_for_audit": [{"benchmark_id": "b1", "task_id": "t2", "flag_reasons": ["all_models_extraction_failed"]}],
            }), encoding="utf-8")

            # Audit summary has no flagged_for_audit list -> must preserve verify's excluded_by_class!
            audit_path = root / "audit.json"
            audit_path.write_text(json.dumps({
                "per_benchmark": {
                    "b1": {"dataset_tasks": 10, "strict_dual_gate_fails": 3, "confirmed_0fn_count": 2, "excluded_count": 1, "unscored_retry_count": 1},
                    "b3": {"dataset_tasks": 20, "strict_dual_gate_fails": 4, "confirmed_0fn_count": 4, "excluded_count": 0, "unscored_retry_count": 5},
                },
            }), encoding="utf-8")

            hf_manifest = root / "hf.json"
            hf_manifest.write_text(json.dumps({"exported_at": "2026-12-10T00:00:00Z"}), encoding="utf-8")

            out_dir = root / "out"
            publish_site_snapshot(
                state_dir,
                output_dir=out_dir,
                screen_path=screen_path,
                verify_path=verify_path,
                audit_summary_path=audit_path,
                hf_bundle_manifest=hf_manifest,
                root=ROOT,
            )
            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            b1 = summary["benchmarks"]["b1"]
            # Task-level units: scored + unscored <= tasks_total (8 + 2 == 10, not 10 + 15)
            self.assertEqual(b1["screening"]["scored"], 8)
            self.assertEqual(b1["screening"]["unscored"], 2)
            self.assertLessEqual(b1["screening"]["scored"] + b1["screening"]["unscored"], b1["screening"]["tasks_total"])
            # Preserved excluded_by_class from --verify even when --audit-summary also supplied
            self.assertEqual(b1["audit"]["excluded_by_class"]["extraction"], 1)
            # b3 task-level units from --audit-summary
            b3 = summary["benchmarks"]["b3"]
            self.assertEqual(b3["screening"]["scored"], 15)
            self.assertEqual(b3["screening"]["unscored"], 5)
            self.assertIn("archive", b3)
            # b2 was only screened (no audit, no SOTA rows) -> must NOT get archive.archived_at
            self.assertNotIn("archive", summary["benchmarks"]["b2"])
            # Accel-only catalog entries from ROOT must NOT be injected as archived without audit/state
            for bid, bm in summary["benchmarks"].items():
                if "archive" in bm:
                    self.assertTrue(bid in {"b1", "b3"}, f"unexpected archived_at on non-audited benchmark {bid}")


class HarnessV2DockerPoolLocalityFixesTests(unittest.TestCase):
    def test_trace_store_rejects_dot_and_dotdot_and_writes_atomically(self):
        with tempfile.TemporaryDirectory() as td:
            store = TraceStore(Path(td))
            for bad in (".", ".."):
                env = TraceEnvelope(benchmark_id=bad, task_id="t1", protocol={}, steps=(), status="answered")
                with self.assertRaises(ValueError):
                    store.save(env)
            good = TraceEnvelope(benchmark_id="b1", task_id="t1", protocol={"a": 1}, steps=(), status="answered")
            p = store.save(good)
            self.assertTrue(p.is_file())
            self.assertEqual(store.load(p).benchmark_id, "b1")

    def test_harness_v2_oserror_early_return_and_binary_pipe(self):
        proto = ProtocolFingerprint(model_id="m1", harness_id="ext", harness_version="1")
        # Child exits immediately before reading stdin -> OSError or EOF -> clean TraceEnvelope
        spec = ExternalHarnessSpec(harness_id="exit-fast", command=(sys.executable, "-c", "import sys; sys.exit(0)"))
        env = run_external_episode(
            spec, benchmark_id="b1", task_id="t1", prompt="hi", tools=[],
            dispatch_tool=lambda n, a: {"ok": True}, protocol=proto,
        )
        self.assertEqual(env.status, "harness_error")
        self.assertIsInstance(env.protocol, dict)
        self.assertEqual(env.protocol["protocol_fingerprint_sha256"], proto.sha256)
        self.assertEqual(env.final_state, {})

        # Multi-line output in single write (would deadlock old select() + TextIOWrapper)
        script = (
            "import json, sys\n"
            "init = json.loads(sys.stdin.readline())\n"
            "sys.stdout.write(json.dumps({'op': 'call', 'name': 'echo', 'arguments': {'x': 1}}) + '\\n')\n"
            "sys.stdout.flush()\n"
            "res = json.loads(sys.stdin.readline())\n"
            "sys.stdout.write(json.dumps({'op': 'final', 'text': str(res['result'])}) + '\\n')\n"
            "sys.stdout.flush()\n"
        )
        spec2 = ExternalHarnessSpec(harness_id="echo-agent", command=(sys.executable, "-c", script))
        env2 = run_external_episode(
            spec2, benchmark_id="b1", task_id="t2", prompt="hi", tools=[],
            dispatch_tool=lambda n, a: {"ok": True, "result": f"{n}:{a['x']}"}, protocol=proto,
        )
        self.assertEqual(env2.status, "answered")
        self.assertEqual(env2.final_text, "echo:1")

    def test_docker_broken_symlink_and_nested_result_and_baseexception_cleanup(self):
        spec = HarnessSpec(harness_id="h1", image="img@sha256:" + "a" * 64, command=("echo",), result_mode="file")
        task = DockerTask("t1", "b1", "r1", {"question": "q"})
        cleaned = []

        def fake_run_symlink(cmd, **kw):
            # Find output_dir mount
            for arg in cmd:
                if isinstance(arg, str) and ":/output" in arg:
                    out_dir = Path(arg.split(":/output")[0])
                    (out_dir / "result.json").write_text('{"ok": true}', encoding="utf-8")
                    (out_dir / "sub").mkdir()
                    (out_dir / "sub" / "result.json").write_text('{"nested": 1}', encoding="utf-8")
                    (out_dir / "dangling").symlink_to("/nonexistent/outside/path")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        runner_obj = DockerRunner(run=fake_run_symlink)
        with mock.patch.object(runner_obj, "_inspect_ids", return_value=("img@sha256:" + "a" * 64, "sha256:" + "a" * 64)):
            ev = runner_obj.run(spec, task)
        self.assertEqual(ev.status, "protocol_error")
        self.assertIn("sub/result.json", ev.artifacts)

        def fake_run_interrupt(cmd, **kw):
            raise KeyboardInterrupt("ctrl-c")

        runner_kb = DockerRunner(run=fake_run_interrupt)
        with (
            mock.patch.object(runner_kb, "_inspect_ids", return_value=("img@sha256:" + "a" * 64, "sha256:" + "a" * 64)),
            mock.patch.object(runner_kb, "_cleanup", side_effect=lambda s, n: cleaned.append(n)),
        ):
            with self.assertRaises(KeyboardInterrupt):
                runner_kb.run(spec, task)
        self.assertEqual(len(cleaned), 1)

    def test_pool_no_negative_cache_and_valueerror_propagates(self):
        calls = []

        def flaky_inspect(cmd, **kw):
            calls.append(cmd)
            if len(calls) <= 2:
                return subprocess.CompletedProcess(cmd, 1, "", "daemon busy")
            return subprocess.CompletedProcess(cmd, 0, '["python3", "/opt/custom.py"]\n' if "Entrypoint" in str(cmd) else "sha256:" + "a" * 64 + "\n", "")

        pool = ContainerPool(run=flaky_inspect)
        try:
            img = "repo/img@sha256:" + "a" * 64
            # First call fails transiently -> must NOT cache failure
            self.assertEqual(pool._resolve_image_ref(img), img)
            self.assertNotIn(img, pool._resolved_images)
            # Subsequent call succeeds -> cached
            pool._resolve_image_ref(img)
            self.assertIn(img, pool._resolved_images)

            # Invalid network raises ValueError directly instead of swallowing as runtime_unavailable
            bad_spec = ContainerBaseSpec(image=img, network="internal")
            with self.assertRaises(ValueError):
                pool.execute_stateless(bad_spec, {}, task_id="t1", timeout=5)
        finally:
            pool.close()

    def test_locality_default_pull_closes_pipes_on_abort(self):
        closed_streams = []

        class _FakeStream:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True
                closed_streams.append(True)

        class _FakeProc:
            def __init__(self, *a, **kw):
                self.stdout = _FakeStream()
                self.stderr = _FakeStream()
                self.returncode = -15

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return -15

        stop = threading.Event()
        stop.set()
        prefetcher = AsyncImagePrefetcher(max_inflight=1, image_present_fn=lambda _: True)
        try:
            with mock.patch("dynbench.execution.locality.subprocess.Popen", _FakeProc):
                ok, err = prefetcher._default_pull("alpine:3.19", stop)
            self.assertFalse(ok)
            self.assertEqual(err, "aborted")
            self.assertEqual(len(closed_streams), 2)
        finally:
            prefetcher.close(wait=False)


class RunnerCapabilitiesJudgesMcpApiFixesTests(unittest.TestCase):
    def test_capabilities_needs_judge_and_video_image_inference(self):
        kind = get_kind("composed")
        entry_v = {
            "benchmark_id": "vid", "task_kind": "composed",
            "composition": {
                "inputs": {"video": "payload.video"},
                "grader": {"type": "all", "of": [{"type": "exact"}, {"type": "rubric-judge"}]},
            },
        }
        self.assertTrue(capabilities.needs_judge(kind, entry_v))
        self.assertIn("image", capabilities.needs(kind, entry_v)["model"])

        entry_no_judge = {
            "benchmark_id": "ex", "task_kind": "composed",
            "composition": {"inputs": {}, "grader": {"type": "exact"}},
        }
        self.assertFalse(capabilities.needs_judge(kind, entry_no_judge))

    def test_runner_limit_zero_judge_truncated_resume_and_fingerprint_external_files(self):
        self.assertIn("judge_truncated", runner.TRANSIENT_STATUSES)
        self.assertTrue(runner.retry_on_resume({"passed": None, "status": "model_response", "judge_truncated": True}))
        self.assertTrue(runner.retry_on_resume({"passed": None, "status": "model_response", "judge_status": "judge_truncated"}))

        class _StubKind:
            def load(self, root, entry, limit, **kw):
                return tuple(SimpleNamespace(task=SimpleNamespace(task_id=f"t{i}")) for i in range(3))

        entry = {"benchmark_id": "b", "only_tasks": ["t0", "t1", "t2"]}
        self.assertEqual(runner.load_records(_StubKind(), ROOT, entry, 0), ())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "grader.py"
            script.write_text("print(1)\n", encoding="utf-8")
            tasks = root / "tasks.jsonl"
            tasks.write_text('{"task_id": "t1", "payload": {"question": "hi"}, "reference": {"answer": "1"}}\n', encoding="utf-8")
            entry_c = {
                "benchmark_id": "b1", "task_kind": "composed", "provenance": "local",
                "tasks": "tasks.jsonl", "revision": "r1",
                "composition": {"grader": {"type": "script", "script": {"source": "file:grader.py"}}},
            }
            ep = ModelEndpoint("m1", "m1", "mock", "")
            handle = ModelHandle.from_endpoint(ep)
            ctx1 = RunContext(root, root / "state", options={"cache": {"salt": "s1"}})
            ctx2 = RunContext(root, root / "state", options={"cache": {"salt": "s2"}})
            kind = get_kind("composed")
            # Cache salt must NOT change resume_fingerprint
            fp1 = runner._resume_fingerprint(ctx1, kind, entry_c, handle)
            fp2 = runner._resume_fingerprint(ctx2, kind, entry_c, handle)
            self.assertEqual(fp1, fp2)
            # Editing external grader.py MUST change resume_fingerprint
            script.write_text("print(2)\n", encoding="utf-8")
            fp3 = runner._resume_fingerprint(ctx1, kind, entry_c, handle)
            self.assertNotEqual(fp1, fp3)

    def test_runner_restores_judge_roles_and_emits_timestamp_and_answer_raw(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tasks = root / "tasks.jsonl"
            tasks.write_text(json.dumps({
                "task_id": "t1",
                "payload": {"question": "2+2?", "options": ["3", "4"]},
                "reference": {"answer": "B"},
            }) + "\n", encoding="utf-8")
            entry = {
                "benchmark_id": "b1", "task_kind": "mcq", "provenance": "local",
                "tasks": "tasks.jsonl", "revision": "r1",
            }
            ep = ModelEndpoint("m1", "m1", "mock", "")
            orig_judge = ModelHandle.from_endpoint(ep)
            orig_role = ModelHandle.from_endpoint(ep)
            ctx = RunContext(
                root, root / "state",
                judge=orig_judge,
                roles={"user_simulator": orig_role},
                options={"cache": {"salt": "test-salt"}, "keep_answers": True},
            )
            journal = root / "run.jsonl"
            fake_resp = ModelResponse("FINAL: B", "m1", {"input_tokens": 5, "output_tokens": 2}, "stop")
            with mock.patch.object(api.APIModelAdapter, "generate", return_value=fake_resp):
                report = runner.run(ctx, {"catalog_id": "c"}, [entry], [ep], limit=1, journal=journal, log=lambda _: None)
            # ctx.judge and ctx.roles restored cleanly in finally
            self.assertIs(ctx.judge, orig_judge)
            self.assertIs(ctx.roles["user_simulator"], orig_role)
            row = report["models"][0]["results"][0]
            self.assertIn("timestamp", row)
            self.assertRegex(row["timestamp"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertEqual(row["answer_raw"], "FINAL: B")

    def test_judges_batch_last_list_all_negative_max_tokens_keep_answers_and_parallel_usage(self):
        captured_specs = []

        class _FakeAdapter:
            def __init__(self, fn):
                self.fn = fn

            def generate(self, task, spec, slot):
                captured_specs.append(spec)
                return self.fn(task.task_id, task.question)

        def _ctx(fn, *, max_out=8192, keep=False, grade_jobs=1):
            ep = ModelEndpoint("j", "j", "mock", "")
            return RunContext(
                ROOT, ROOT / ".local",
                max_output_tokens=max_out,
                judge=ModelHandle(ep, _FakeAdapter(fn), "fp"),
                options={"keep_answers": keep, "grade_jobs": grade_jobs},
            )

        # 1) Explicit max_tokens respected (not inflated to ctx.max_output_tokens=8192) + keep_answers
        res = judges.judge(
            "42", {"answer": "42"}, {"question": "q"},
            {"max_tokens": 256, "verdict": {"format": "word", "pass": ["YES"], "fail": ["NO"]}},
            _ctx(lambda tid, p: ModelResponse("YES", "j", {"input_tokens": 5, "output_tokens": 2}, "stop"), keep=True),
            "t1", "{question} {target} {predicted_answer}",
        )
        self.assertEqual(captured_specs[-1].max_output_tokens, 256)
        self.assertTrue(res["passed"])
        self.assertEqual(res["judge_response"], "YES")

        # 2) Truncation sets judge_status="judge_truncated"
        res_tr = judges.judge(
            "42", {"answer": "42"}, {"question": "q"},
            {"verdict": {"format": "word", "pass": ["YES"], "fail": ["NO"]}},
            _ctx(lambda tid, p: ModelResponse("Y", "j", {"input_tokens": 5, "output_tokens": 1}, "length")),
            "t1", "{question} {target} {predicted_answer}",
        )
        self.assertEqual(res_tr["judge_status"], "judge_truncated")
        self.assertIsNone(res_tr["passed"])

        # 3) Batch mode scans from end (ignores earlier [1] bracket) + all-negative penalty rubric
        res_batch = judges.rubric_judge(
            "safe answer",
            {"rubrics": [{"text": "hallucinated", "weight": -2.0}, {"text": "leaked", "weight": -3.0}]},
            {"question": "q"},
            {"mode": "batch"},
            _ctx(lambda tid, p: ModelResponse("Checking [1] and [2]. Final verdict: [false, false]", "j", {"input_tokens": 10, "output_tokens": 5}, "stop"), keep=True),
            "t2", "{question} {rubric} {predicted_answer}",
        )
        self.assertTrue(res_batch["passed"])
        self.assertEqual(res_batch["score"], 1.0)
        self.assertIn("[false, false]", res_batch["judge_response"])

        # 4) Parallel error merges judge_usage across ALL completed parallel calls without clobbering judge_status
        def _par_fn(tid, p):
            idx = int(tid.rsplit("#", 1)[1])
            return ModelResponse("MAYBE" if idx == 0 else "YES", "j", {"input_tokens": 10, "output_tokens": 5}, "stop")

        res_par = judges.rubric_judge(
            "ans",
            {"rubrics": [{"text": "r0"}, {"text": "r1"}, {"text": "r2"}]},
            {"question": "q"},
            {"mode": "per-item"},
            _ctx(_par_fn, grade_jobs=3),
            "t3", "{question} {rubric} {predicted_answer}",
        )
        self.assertEqual(res_par["judge_status"], "judge_unparsed")
        self.assertEqual(res_par["rubric_items_judged"], 0)
        self.assertEqual(res_par["judge_usage"]["input_tokens"], 30)
        self.assertEqual(res_par["judge_usage"]["output_tokens"], 15)

    def test_mcp_safe_env_and_cyclic_cursor_guard(self):
        with self.assertRaises(ValueError):
            McpServer("srv", "img", ["python"], {"BAD KEY": "1"}, "c1")

        srv = object.__new__(McpServer)
        srv.name = "srv"
        srv.rpc = mock.MagicMock(side_effect=[
            {"tools": [{"name": "a"}], "nextCursor": "c1"},
            {"tools": [{"name": "b"}], "nextCursor": "c1"},
        ])
        with self.assertRaisesRegex(RuntimeError, "cyclic"):
            srv.tools()

    def test_api_empty_user_turns_prompt_cache_no_crash(self):
        ep = ModelEndpoint("a", "claude-test", "anthropic_messages", "https://api.example/v1",
                           key_env="TEST_API_K", prompt_cache=True)
        reply = {
            "model": "claude-test", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "_dynbench_http_requests": 1,
        }
        with mock.patch.dict(os.environ, {"TEST_API_K": "sk-test-1234567890abcdef"}), \
             mock.patch.object(api, "post_json", return_value=reply):
            # Two assistant turns (no user turn) -> must not crash with ValueError: max() iterable argument is empty
            resp = api.APIModelAdapter(ep).chat(
                [{"role": "assistant", "content": "a"}, {"role": "assistant", "content": "b"}],
                TaskSpec(),
            )
            self.assertEqual(resp.text, "ok")


class ScreeningDynamicStatePrivacyServiceCLITests(unittest.TestCase):
    def test_cascade_verify_flags_zero_matching_rows(self):
        screened = {"panel": ["m1"], "min_attempts": 1, "candidates": [{"benchmark_id": "b1", "task_id": "t-missing"}]}
        ver = verify_candidates([], screened)
        self.assertEqual(len(ver["verified_candidates"]), 0)
        self.assertEqual(len(ver["flagged_for_audit"]), 1)
        self.assertIn("no_journal_rows_found", ver["flagged_for_audit"][0]["flag_reasons"])

    def test_screen_empty_panel_and_non_dict_rows_and_license_delegation(self):
        with self.assertRaises(ValueError):
            screen([], panel=[])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "j.jsonl"
            p.write_bytes(b'{"benchmark_id":"b","task_id":"t1","model_config_id":"m1","passed":false}\n[1,2,3]\n"str"\n\xff\n')
            rows = load_rows([p])
            self.assertEqual(len(rows), 1)
        self.assertEqual(license_class("MIT"), "permissive")
        self.assertEqual(license_class("CC-BY-NC-4.0"), "non-commercial")

    def test_dynamic_state_export_filters_candidates_sanitizes_and_repins_before_graduating(self):
        with tempfile.TemporaryDirectory() as td:
            st = SotaDynamicState(Path(td) / "state")
            # Seed trailing-newline-less events file to verify _append_events newline guard
            st.root.mkdir(parents=True, exist_ok=True)
            st.events_path.write_text('{"event_id":"ev-0","timestamp":"2026-01-01T00:00:00Z","event":"init","canonical_key":"b1/t0"}', encoding="utf-8")

            fail_rows = [
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "vps-sg-gpt-6", "attempt": 0, "passed": False, "source_revision": "rev1", "protocol_fingerprint_sha256": "pf1"},
                {"benchmark_id": "b1", "task_id": "t2", "model_config_id": "vps-sg-gpt-6", "attempt": 0, "passed": False, "source_revision": "rev1", "protocol_fingerprint_sha256": "pf1"},
            ]
            st.ingest_bench_journals(fail_rows, panel=["vps-sg-gpt-6"], min_attempts=1)
            # Approve t1 -> active; keep t2 as candidate
            st.review_task("b1/t1", "approve", reviewer="alice", reason="ok")
            # Panel re-evaluates t1 on repinned rev2 and solves it twice -> must repin BEFORE graduation and graduate!
            solve_rows = [
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "vps-sg-gpt-6", "attempt": a, "passed": True, "source_revision": "rev2", "protocol_fingerprint_sha256": "pf-sha-v2", "task_protocol_hash": "legacy-hash"}
                for a in (0, 1)
            ]
            res = st.ingest_bench_journals(solve_rows, panel=["vps-sg-gpt-6"], min_attempts=1, confirm_passes=2)
            self.assertEqual(res["repinned_tasks"], 1)
            self.assertEqual(res["graduated_to_evolving"], 1)
            grad_ev = [e for e in st.load_events() if e.get("event") == "graduate"][-1]
            self.assertEqual(grad_ev["solvers"][0]["protocol_hashes"], ["pf-sha-v2"])

            # Default export excludes candidate t2 and sanitizes vps-sg- prefix
            hf_out = Path(td) / "hf"
            exp = st.export_hf_dataset(hf_out)
            self.assertEqual(exp["manifest"]["excluded_candidates"], 1)
            t_txt = (hf_out / "tasks_state.jsonl").read_text(encoding="utf-8")
            e_txt = (hf_out / "events.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("b1/t2", t_txt)
            self.assertNotIn("b1/t2", e_txt)
            self.assertNotIn("vps-sg-", t_txt)
            self.assertNotIn("vps-sg-", e_txt)

    def test_privacy_io_cache_and_hf_export_preflight_leak_gate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".env").write_text('export TEST_KEY="val#with#hash"\nDYNBENCH_PRIVATE_NAMES=secretbox\n', encoding="utf-8")
            self.assertEqual(read_env_value("TEST_KEY", root=root), "val#with#hash")
            self.assertIn("canary token", scan_text_for_leaks("DYNBENCH_CANARY_abc123", root=root))
            self.assertIn("internal gateway prefix", scan_text_for_leaks("openlux-gpt-6", root=root))
            self.assertIn("proxy port", scan_text_for_leaks("http://localhost:18080/v1", root=root))
            self.assertEqual(scan_text_for_leaks('{"x":18080}', root=root), [])
            self.assertIn("private name", scan_text_for_leaks("host secretbox online", root=root))

            p = root / "a.jsonl"
            write_text_atomic(p, '{"a": 1}\n{"b": 2}\n')
            self.assertEqual(list(iter_jsonl(p)), [{"a": 1}, {"b": 2}])
            self.assertRegex(utc_now(), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

            # CachingAdapter thread-safety & OSError resilience in _load
            ep = ModelEndpoint("m", "m", "mock", "")
            ca = CachingAdapter(mock.MagicMock(), ep, root / "cache", "s")
            with mock.patch.object(Path, "read_text", side_effect=OSError("boom")):
                (root / "cache" / "ab").mkdir(parents=True)
                (root / "cache" / "ab" / "abcd.json").write_text("{}", encoding="utf-8")
                self.assertIsNone(ca._load("abcd"))

            # hf_export rejects leaky hf_org BEFORE writing any files to disk
            out_dir = root / "hf-bad"
            with self.assertRaises(ValueError):
                hf_export.export_hf_bundle(ROOT, out_dir, hf_org="vps-leak-org", hf_repo="dynbench")
            self.assertFalse(out_dir.exists())

    def test_service_tools_screen_confinement_and_proc_reaping(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state"
            state.mkdir()
            outside = Path(td) / "outside.jsonl"
            outside.write_text('{"benchmark_id":"b","task_id":"t","model_config_id":"m","passed":false}\n', encoding="utf-8")
            tools = Tools(state)
            with self.assertRaises(ValueError):
                tools.screen([str(outside)])
            with self.assertRaises(ValueError):
                tools.screen(["../outside.jsonl"])

            inside = state / "ok.jsonl"
            inside.write_text('{"benchmark_id":"b","task_id":"t","model_config_id":"m","passed":false}\n', encoding="utf-8")
            res = tools.screen([str(inside)])
            self.assertEqual(len(res["candidates"]), 1)

            # Finished process reaped on _reap_finished
            done_proc = mock.MagicMock()
            done_proc.poll.return_value = 0
            tools._procs["old-run"] = done_proc
            tools._reap_finished()
            self.assertNotIn("old-run", tools._procs)

    def test_cli_and_catalog_view_fixes(self):
        p = cli_parser()
        # --reasoning-effort ultra accepted on legacy run
        ns = p.parse_args(["run", "--suite", "s", "--config", "c", "--run-id", "r", "--reasoning-effort", "ultra"])
        self.assertEqual(ns.reasoning_effort, "ultra")
        # bench certify does NOT accept --select or --entry
        with self.assertRaises(SystemExit):
            p.parse_args(["bench", "certify", "b1", "--select", "b1"])
        with self.assertRaises(SystemExit):
            p.parse_args(["bench", "certify", "b1", "--entry", "x.json"])
        # image internalize requires --select
        with self.assertRaises(SystemExit):
            p.parse_args(["image", "internalize"])

        # catalog_view adds "gpu" when kernel-opt is in composed grader
        row = catalog_view._describe_row(ROOT, {
            "benchmark_id": "kb-test", "task_kind": "composed", "provenance": "local",
            "composition": {"grader": {"type": "kernel-opt"}},
        }, include_tasks=False)
        self.assertIn("gpu", row["host_needs"])
        self.assertIn("docker", row["host_needs"])

    def test_validate_ro_mounts_blocks_dot_segment_bypass(self):
        from dynbench.execution.docker import validate_ro_mounts

        for bad_target in ("/./input", "/./output", "/./tmp", "/.", "//input", "/input/./sub"):
            with self.subTest(target=bad_target):
                with self.assertRaises(ValueError):
                    validate_ro_mounts([("/tmp/host", bad_target)])
        with self.assertRaises(ValueError):
            validate_ro_mounts([("/tmp/a", "/opt/x"), ("/tmp/b", "/./opt/x")])

    def test_json_judge_handles_latex_backslash_u_commands(self):
        verdict = {"format": "json", "field": "verdict", "pass": ["CORRECT"], "fail": ["INCORRECT"]}
        for latex in (r"\uparrow", r"\underline{x}", r"\underbrace{a+b}", r"\upsilon", r"\u0041"):
            with self.subTest(latex=latex):
                raw = '{"verdict": "CORRECT", "reason": "Matches ' + latex + ' exactly."}'
                self.assertIs(judges.parse(raw, verdict), True)

    def test_t1_fetchers_strip_auth_on_cross_host_redirect_and_block_downgrade(self):
        import importlib.util
        import urllib.request

        for bid, cls_name in (
            ("amo-bench-upstream", "_NoDowngradeRedirect"),
            ("beyond-aime-upstream", "_NoDowngradeRedirect"),
            ("cmphysbench-upstream", "_NoDowngradeRedirect"),
            ("climaqa-upstream", "_StripAuthOnCrossHostRedirect"),
            ("agentif-upstream", "_NoDowngradeRedirect"),
            ("frontierscience-upstream", "_NoDowngradeRedirect"),
            ("matharena-apex-upstream", "_NoDowngradeRedirect"),
            ("screenspot-pro-upstream", "_NoDowngradeRedirect"),
        ):
            with self.subTest(bid=bid):
                fetch_path = ROOT / "benchmarks" / bid / "fetch.py"
                mod_name = f"fetch_{bid.replace('-', '_')}"
                spec = importlib.util.spec_from_file_location(mod_name, fetch_path)
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                try:
                    spec.loader.exec_module(mod)
                finally:
                    sys.modules.pop(mod_name, None)
                handler = getattr(mod, cls_name)()
                req = urllib.request.Request(
                    "https://huggingface.co/datasets/org/repo/resolve/abc/file.parquet",
                    headers={"Authorization": "Bearer hf_secret_token_123456"},
                )
                # Cross-host redirect strips Authorization
                next_req = handler.redirect_request(
                    req, None, 302, "Found", {}, "https://cas-bridge.xethub.hf.co/blob/123"
                )
                self.assertIsNotNone(next_req)
                self.assertIsNone(next_req.get_header("Authorization"))
                # HTTPS -> HTTP downgrade raises
                with self.assertRaises(RuntimeError):
                    handler.redirect_request(
                        req, None, 302, "Found", {}, "http://huggingface.co/insecure"
                    )
        # Repo-wide guard: every benchmark fetch.py attaching Authorization must define an HTTPRedirectHandler
        missing = [
            p.relative_to(ROOT).as_posix()
            for p in sorted((ROOT / "benchmarks").glob("*/fetch.py"))
            if "Authorization" in p.read_text(encoding="utf-8") and "HTTPRedirectHandler" not in p.read_text(encoding="utf-8")
        ]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
