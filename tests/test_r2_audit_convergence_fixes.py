"""Regression tests for Round-2 independent three-pillar audit fixes."""
from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dynbench.adapters.models.api import ModelError, post_json
from dynbench.benchmarks.kinds.harbor import _parse_dockerfile_froms
from dynbench.benchmarks.kinds.livecve import LiveCVETask
from dynbench.benchmarks.kinds.swe import SWEPatchTask
from dynbench.benchmarks.kinds.terminal import TerminalTask
from dynbench.benchmarks.kinds.webarena import _EXTRACT_ANSWER_PY, WebArenaTask
from dynbench.compose import graders as G
from dynbench.core.layer_contracts import GradeResult
from dynbench.publishing import hf_export
from dynbench.selection import cascade, frozen_panel, handoff
from dynbench.selection.dynamic_state import SotaDynamicState, canonical_task_key
from dynbench.selection.quarantine import CascadeHardHaltError, QuarantinePolicy
from dynbench.setup.cli import run_sota


def _base_journal_row(
    *,
    bid: str = "bench-a",
    tid: str = "t1",
    model: str = "panel-m1",
    attempt: int = 0,
    passed: bool | None = False,
    status: str = "model_response",
    pfp: str = "pfp-panel-m1",
    comp: str = "comp-v1",
    jfp: str | None = "jfp-v1",
    tasks_sha: str | None = "sha-tasks-v1",
    rev: str = "rev-1",
    mot: int = 4096,
) -> dict:
    row = {
        "benchmark_id": bid,
        "task_id": tid,
        "model_config_id": model,
        "model_config_fingerprint": f"fp-{model}",
        "max_output_tokens": mot,
        "protocol_fingerprint_sha256": pfp,
        "composition_sha256": comp,
        "judge_model_config_fingerprint": jfp,
        "source_revision": rev,
        "attempt": attempt,
        "passed": passed,
        "status": status,
        "output_truncated": False,
    }
    if tasks_sha is not None:
        row["tasks_file_sha256"] = tasks_sha
    return row


class Round2Pillar1FixesTests(unittest.TestCase):
    def test_post_json_catches_http_exception_on_error_peek_and_closes_socket(self):
        closed = {"count": 0}

        class BrokenError(urllib.error.HTTPError):
            def __init__(self):
                super().__init__("https://example.com/v1", 502, "Bad Gateway", {}, None)

            def read(self, amt=None):
                raise http.client.IncompleteRead(b"partial")

            def close(self):
                closed["count"] += 1

        fake_opener = mock.MagicMock()
        fake_opener.open.side_effect = BrokenError()
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            with self.assertRaises(ModelError) as ctx:
                post_json(
                    "https://example.com/v1",
                    {},
                    {},
                    timeout=5,
                    retries=0,
                    retry_base_delay_s=0.0,
                    retry_max_delay_s=0.0,
                )
        self.assertEqual(ctx.exception.status, "api_error")
        self.assertEqual(closed["count"], 1)


class Round2Pillar2FixesTests(unittest.TestCase):
    def test_sync_state_frozen_panel_graduates_challenger_and_panel_and_rejects_unfrozen_bench(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            sota_dir = state_dir / "sota-state"

            # Freeze panel on bench-a for panel-m1 (protocol_fingerprint_sha256 embeds panel-m1).
            panel_fail_0 = _base_journal_row(bid="bench-a", tid="t1", model="panel-m1", attempt=0, passed=False, pfp="pfp-m1")
            panel_fail_1 = _base_journal_row(bid="bench-a", tid="t2", model="panel-m1", attempt=0, passed=False, pfp="pfp-m1")
            panel = frozen_panel.freeze_panel([panel_fail_0, panel_fail_1], ["panel-m1"], min_attempts=1)
            panel_path = root / "panel.json"
            panel_path.write_text(json.dumps(panel), encoding="utf-8")

            # Seed state with active tasks on bench-a (t1, t2) and unfrozen bench-b (t9).
            mgr = SotaDynamicState(sota_dir)
            mgr.ingest_bench_journals([
                panel_fail_0,
                panel_fail_1,
                _base_journal_row(bid="bench-b", tid="t9", model="panel-m1", attempt=0, passed=False, pfp="pfp-m1-b", comp="comp-b"),
            ], panel=["panel-m1"], min_attempts=1)
            for bid, tid in (("bench-a", "t1"), ("bench-a", "t2"), ("bench-b", "t9")):
                mgr.review_task(canonical_task_key(bid, tid), "approve", reviewer="maintainer", reason="verified")

            # Now run sync-state --frozen-panel with:
            # 1) Real non-panel challenger-next with DISTINCT protocol_fingerprint_sha256 solving bench-a/t1 (2 attempts) -> MUST graduate!
            # 2) Frozen panel model panel-m1 solving bench-a/t2 (2 attempts) -> MUST graduate!
            # 3) Non-panel challenger-next solving unfrozen bench-b/t9 with tampered comp -> MUST be dropped fail-closed!
            # 4) Malformed non-panel row missing benchmark_id/task_id -> MUST be dropped without crashing!
            # 5) Non-panel challenger with mismatched composition_sha256 -> MUST NOT graduate!
            journal = root / "run.jsonl"
            rows = [
                _base_journal_row(bid="bench-a", tid="t1", model="challenger-next", attempt=0, passed=True, pfp="pfp-challenger-distinct", comp="comp-v1", jfp="jfp-v1"),
                _base_journal_row(bid="bench-a", tid="t1", model="challenger-next", attempt=1, passed=True, pfp="pfp-challenger-distinct", comp="comp-v1", jfp="jfp-v1"),
                _base_journal_row(bid="bench-a", tid="t2", model="panel-m1", attempt=0, passed=True, pfp="pfp-m1", comp="comp-v1", jfp="jfp-v1"),
                _base_journal_row(bid="bench-a", tid="t2", model="panel-m1", attempt=1, passed=True, pfp="pfp-m1", comp="comp-v1", jfp="jfp-v1"),
                _base_journal_row(bid="bench-b", tid="t9", model="challenger-next", attempt=0, passed=True, pfp="pfp-tampered", comp="comp-tampered", jfp="jfp-tampered"),
                _base_journal_row(bid="bench-b", tid="t9", model="challenger-next", attempt=1, passed=True, pfp="pfp-tampered", comp="comp-tampered", jfp="jfp-tampered"),
                {"model_config_id": "challenger-next", "passed": True, "status": "model_response"},
            ]
            journal.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            args = SimpleNamespace(
                sota_command="sync-state",
                journal=[journal],
                state_dir=state_dir,
                sota_state_dir=sota_dir,
                panel=None,
                min_attempts=1,
                controls=None,
                frozen_panel=panel_path,
                verify=None,
                confirm_passes=2,
                export_hf_dir=None,
                hf_org="DynamicBench",
                hf_repo="sota-fail",
            )
            with mock.patch("builtins.print"):
                self.assertEqual(run_sota(args), 0)

            tasks = mgr.load_tasks()
            self.assertEqual(tasks[canonical_task_key("bench-a", "t1")]["status"], "graduated")
            self.assertEqual(tasks[canonical_task_key("bench-a", "t2")]["status"], "graduated")
            self.assertEqual(tasks[canonical_task_key("bench-b", "t9")]["status"], "active")

    def test_pre_exec_environment_error_never_overwrites_latest_rev_or_triggers_bogus_repin(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SotaDynamicState(Path(tmp) / "state")
            r_m1_fail = _base_journal_row(bid="b1", tid="t1", model="m1", attempt=0, passed=False, tasks_sha="sha_real", rev="rev1")
            r_m2_fail = _base_journal_row(bid="b1", tid="t1", model="m2", attempt=0, passed=False, tasks_sha="sha_real", rev="rev1")
            mgr.ingest_bench_journals([r_m1_fail, r_m2_fail], panel=["m1", "m2"], min_attempts=1)
            k = canonical_task_key("b1", "t1")
            mgr.review_task(k, "approve", reviewer="maintainer", reason="verified")
            orig_rev = mgr.load_tasks()[k]["revision_hash"]

            # Re-run: m1 fails on real revision, m2 hits pre-execution environment_error (no tasks_file_sha256).
            r_m2_env_err = _base_journal_row(
                bid="b1", tid="t1", model="m2", attempt=0, passed=None,
                status="environment_error", tasks_sha=None, rev="rev1",
            )
            res = mgr.ingest_bench_journals([r_m1_fail, r_m2_env_err], panel=["m1", "m2"], min_attempts=1)
            self.assertEqual(res["repinned_tasks"], 0)
            self.assertEqual(mgr.load_tasks()[k]["revision_hash"], orig_rev)

            # Subsequent passing attempts on real revision must still graduate cleanly!
            p0 = _base_journal_row(bid="b1", tid="t1", model="m3", attempt=0, passed=True, tasks_sha="sha_real", rev="rev1")
            p1 = _base_journal_row(bid="b1", tid="t1", model="m3", attempt=1, passed=True, tasks_sha="sha_real", rev="rev1")
            res2 = mgr.ingest_bench_journals([r_m1_fail, r_m2_env_err, p0, p1], panel=["m1", "m2"], min_attempts=1, confirm_passes=2)
            self.assertEqual(res2["graduated_to_evolving"], 1)
            self.assertEqual(mgr.load_tasks()[k]["status"], "graduated")

    def test_cascade_filter_allows_resume_recovered_transient_burst_while_halting_hard_status(self):
        policy = QuarantinePolicy(max_consecutive_errors=5, min_tasks=3, max_error_rate=0.5)
        # 5 transient errors followed by 5 --resume retries that all succeed/fail cleanly.
        recovered_rows = [
            _base_journal_row(bid="b1", tid=f"t{i}", model="cheap-m1", attempt=0, passed=None, status="rate_limited")
            for i in range(5)
        ] + [
            _base_journal_row(bid="b1", tid=f"t{i}", model="cheap-m1", attempt=0, passed=False, status="model_response")
            for i in range(5)
        ]
        plan = cascade.cascade_filter(recovered_rows, models=["cheap-m1"], quarantine_policy=policy)
        self.assertEqual(plan["summary"]["quarantined_benchmarks"], 0)
        self.assertEqual(plan["summary"]["kept_for_frontier"], 5)

        # Hard-halt status (auth_error) MUST STILL halt even if later retried!
        hard_halt_rows = [
            _base_journal_row(bid="b1", tid="t0", model="cheap-m1", attempt=0, passed=None, status="auth_error"),
            _base_journal_row(bid="b1", tid="t0", model="cheap-m1", attempt=0, passed=True, status="model_response"),
        ]
        with self.assertRaises(CascadeHardHaltError):
            cascade.cascade_filter(hard_halt_rows, models=["cheap-m1"], quarantine_policy=policy)

    def test_handoff_protocol_parity_fails_closed_on_missing_protocol_fingerprint_sha256(self):
        manifest = {
            "benchmark_id": "aime-2026-upstream",
            "tasks_sha256": "sha-tasks-v1",
            "max_output_tokens": [4096],
            "protocol_fingerprints": {
                "task_protocol_hash": ["tph-1"],
                "composition_sha256": ["comp-v1"],
                "grader": ["exact"],
                "source_revision": ["rev-1"],
                "by_model": {"m1": ["pfp-m1-locked"]},
                "judge_models": [],
                "judge_model_config_fingerprints": [],
            },
        }
        remote_row = {
            "benchmark_id": "aime-2026-upstream",
            "task_id": "t1",
            "model_config_id": "m1",
            "tasks_file_sha256": "sha-tasks-v1",
            "max_output_tokens": 4096,
            "task_protocol_hash": "tph-1",
            "composition_sha256": "comp-v1",
            "grader": "exact",
            "source_revision": "rev-1",
            # protocol_fingerprint_sha256 intentionally omitted!
            "passed": False,
            "status": "model_response",
        }
        drifts = handoff._check_protocol_parity("aime-2026-upstream", manifest, [remote_row])
        self.assertTrue(any(d["field"] == "protocol_fingerprint_sha256" for d in drifts))

    def test_hf_exporters_prune_stale_parquet_on_fallback_and_stage_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) SotaDynamicState.export_hf_dataset prunes stale .parquet when falling back to JSONL.
            mgr = SotaDynamicState(root / "sota-state")
            out_sota = root / "sota-export"
            out_sota.mkdir()
            (out_sota / "tasks_state.parquet").write_bytes(b"stale-parquet-bytes")
            (out_sota / "events.parquet").write_bytes(b"stale-parquet-bytes")
            with mock.patch("dynbench.selection.dynamic_state._write_parquet_atomic", return_value=False):
                res = mgr.export_hf_dataset(out_sota)
            self.assertFalse(res["parquet"])
            self.assertFalse((out_sota / "tasks_state.parquet").exists())
            self.assertFalse((out_sota / "events.parquet").exists())
            self.assertTrue((out_sota / "tasks_state.jsonl").is_file())

            # 2) hf_export.export_hf_bundle stages atomically and prunes stale .parquet on fallback.
            out_bundle = root / "hf-bundle"
            stale_pq = out_bundle / "data" / "benchmarks_status" / "benchmarks_status.parquet"
            stale_pq.parent.mkdir(parents=True)
            stale_pq.write_bytes(b"stale-bundle-parquet")

            repo = Path(__file__).resolve().parents[1]
            with mock.patch("dynbench.publishing.hf_export._write_parquet_atomic", side_effect=ValueError("arrow fail")):
                bres = hf_export.export_hf_bundle(repo, out_bundle, include_candidates=False)
            self.assertFalse(bres["parquet"])
            self.assertEqual(bres["format"], "jsonl")
            self.assertFalse(stale_pq.exists())
            self.assertTrue((out_bundle / "manifest.json").is_file())


class Round2Pillar3FixesTests(unittest.TestCase):
    def test_swe_grade_patch_timeout_and_run_task_model_error_sync_grading_passed(self):
        task = SWEPatchTask()
        record = SimpleNamespace(
            task=SimpleNamespace(task_id="django__django-1", payload={"instance_id": "django__django-1"}),
            reference={"log_parser": "parse_log_pytest"},
        )
        entry = {"benchmark_id": "swe-bench-verified"}
        data = {
            "problem_statement": "Fix bug",
            "patch": "diff --git a/x.py b/x.py\n",
            "test_patch": "",
            "eval_script": "pytest",
            "FAIL_TO_PASS": ["test_a"],
            "PASS_TO_PASS": ["test_b"],
        }
        ctx = SimpleNamespace(
            root=Path("/tmp"),
            state_dir=Path("/tmp"),
            stamp="20261216T000000Z",
            max_output_tokens=4096,
            options={},
            _cache={},
            cached=lambda key, fn: fn(),
        )
        model = SimpleNamespace(endpoint=SimpleNamespace(config_id="m1", model_name="m1", fingerprint=lambda: "fp"))

        # 1) grade_patch timeout on applied patch -> passed must be None (not False).
        def fake_docker(*args, **kwargs):
            if "apply" in " ".join(str(a) for a in args):
                return SimpleNamespace(returncode=0, stdout=b"")
            if "timeout" in args:
                raise subprocess.TimeoutExpired(cmd="timeout", timeout=10)
            return SimpleNamespace(returncode=0, stdout=b"")

        with mock.patch.object(task, "task_image", return_value={"image_id": "img", "platform": None}), \
             mock.patch.object(task, "materialized", return_value=data), \
             mock.patch.object(task, "_start"), \
             mock.patch.object(task, "_stop"), \
             mock.patch.object(task, "_copy_in"), \
             mock.patch.object(task, "_docker", return_value=fake_docker):
            g = task.grade_patch(ctx, entry, record, b"diff --git a/x.py b/x.py\n+x\n")
        self.assertEqual(g["grader_status"], "grader_timeout")
        self.assertIsNone(g["passed"])

        # 1b) Empty patch fast-paths without Docker (grader_status="empty_patch", passed=False),
        #     while empty patch with run_tests_on_empty=True that times out returns passed=None!
        with mock.patch.object(task, "task_image", return_value={"image_id": "img", "platform": None}), \
             mock.patch.object(task, "materialized", return_value=data), \
             mock.patch.object(task, "_start", side_effect=AssertionError("must not boot Docker on empty patch")):
            g_empty = task.grade_patch(ctx, entry, record, b"")
        self.assertEqual(g_empty["grader_status"], "empty_patch")
        self.assertIs(g_empty["passed"], False)
        self.assertTrue(task.injected_scored(g_empty, b""))
        GradeResult.validate_run_row({"passed": False, "status": "agent_episode", "grading": g_empty})

        with mock.patch.object(task, "task_image", return_value={"image_id": "img", "platform": None}), \
             mock.patch.object(task, "materialized", return_value=data), \
             mock.patch.object(task, "_start"), \
             mock.patch.object(task, "_stop"), \
             mock.patch.object(task, "_copy_in"), \
             mock.patch.object(task, "_docker", return_value=fake_docker):
            g_empty_to = task.grade_patch(ctx, entry, record, b"", run_tests_on_empty=True)
        self.assertEqual(g_empty_to["grader_status"], "grader_timeout")
        self.assertIsNone(g_empty_to["passed"])
        self.assertFalse(task.injected_scored(g_empty_to, b""))
        GradeResult.validate_run_row({"passed": None, "status": "agent_episode", "grading": g_empty_to})

        # 2) run_task model_error skips collect_patch & grade_patch, emits abstained with passed=None, passes GradeResult validation!
        fake_base = {"benchmark_id": "swe-bench-verified", "task_id": "django__django-1", "attempt": 0}
        with mock.patch.object(task, "task_image", return_value={"image_id": "img", "platform": None}), \
             mock.patch.object(task, "materialized", return_value=data), \
             mock.patch.object(task, "base_row", return_value=dict(fake_base)), \
             mock.patch.object(task, "_environment", return_value={}), \
             mock.patch.object(task, "_start"), \
             mock.patch.object(task, "_stop"), \
             mock.patch.object(task, "_docker", return_value=lambda *a, **kw: SimpleNamespace(stdout=b"abc123\n")), \
             mock.patch.object(task, "episode", return_value={"final": "model_error", "trace": [{"step": 0, "status": "rate_limited"}], "usage": {}, "returned": set(), "served": set(), "cached": 0}), \
             mock.patch.object(task, "collect_patch", side_effect=AssertionError("must not collect_patch on model_error")), \
             mock.patch.object(task, "grade_patch", side_effect=AssertionError("must not grade_patch on model_error")):
            row = task.run_task(ctx, entry, record, model)
        self.assertEqual(row["status"], "model_error")
        self.assertIsNone(row["passed"])
        self.assertEqual(row["grading"]["grader_status"], "abstained")
        self.assertIsNone(row["grading"]["passed"])
        GradeResult.validate_run_row(row)

    def test_terminal_run_injected_cut_and_unscored_sync_grading_passed(self):
        task = TerminalTask()
        record = SimpleNamespace(task=SimpleNamespace(task_id="t1", payload={"instruction": "hi"}), reference={})
        entry = {"benchmark_id": "tb-test"}
        harness = SimpleNamespace(describe=lambda: {"name": "h"}, credential="host-key", api_protocol="openai")
        ctx = SimpleNamespace(
            root=Path("/tmp"),
            state_dir=Path("/tmp"),
            stamp="20261216T000000Z",
            max_output_tokens=4096,
            options={"harness": harness},
            _cache={},
        )
        model = SimpleNamespace(endpoint=SimpleNamespace(config_id="m1", model_name="m1", url="https://x", protocol="openai", key=lambda: "k"))

        with mock.patch.object(task, "task_image", return_value={"image_id": "img", "platform": None, "limits": {}}), \
             mock.patch.object(task, "base_row", return_value={"benchmark_id": "tb-test", "task_id": "t1", "attempt": 0}), \
             mock.patch.object(task, "harness_access", return_value=("none", {})), \
             mock.patch.object(task, "_environment", return_value={}), \
             mock.patch.object(task, "_start"), \
             mock.patch.object(task, "_stop"), \
             mock.patch.object(task, "_docker", return_value=mock.MagicMock()), \
             mock.patch("dynbench.execution.injection.inject", return_value={"injected": True}), \
             mock.patch("dynbench.execution.injection.healthcheck", return_value={"healthy": True}), \
             mock.patch("dynbench.execution.injection.run", return_value={"agent_timed_out": False, "trace": [{"step": 0, "status": "model_error"}]}), \
             mock.patch.object(task, "grade_injected", side_effect=AssertionError("must not grade when cut")):
            row = task.run_injected(ctx, entry, record, model)
        self.assertEqual(row["status"], "model_error")
        self.assertIsNone(row["passed"])
        self.assertEqual(row["grading"]["grader_status"], "abstained")
        self.assertIsNone(row["grading"]["passed"])
        GradeResult.validate_run_row(row)

        # Unscored injected grading (grader_executed_in_docker=False, passed=False) must sync grading["passed"]=None.
        with mock.patch.object(task, "task_image", return_value={"image_id": "img", "platform": None, "limits": {}}), \
             mock.patch.object(task, "base_row", return_value={"benchmark_id": "tb-test", "task_id": "t1", "attempt": 0}), \
             mock.patch.object(task, "harness_access", return_value=("none", {})), \
             mock.patch.object(task, "_environment", return_value={}), \
             mock.patch.object(task, "_start"), \
             mock.patch.object(task, "_stop"), \
             mock.patch.object(task, "_docker", return_value=mock.MagicMock()), \
             mock.patch("dynbench.execution.injection.inject", return_value={"injected": True}), \
             mock.patch("dynbench.execution.injection.healthcheck", return_value={"healthy": True}), \
             mock.patch("dynbench.execution.injection.run", return_value={"agent_timed_out": False, "trace": [{"step": 0, "action": "done"}]}), \
             mock.patch.object(task, "grade_injected", return_value={"grader_status": "grader_timeout", "grader_executed_in_docker": False, "passed": False}):
            row2 = task.run_injected(ctx, entry, record, model)
        self.assertIsNone(row2["passed"])
        self.assertIsNone(row2["grading"]["passed"])
        GradeResult.validate_run_row(row2)

    def test_harbor_parse_dockerfile_froms_continuations_and_heredocs(self):
        sha = "a" * 64
        # 1) Unpinned image split across continuation MUST be caught.
        bases, unpinned = _parse_dockerfile_froms("FROM ubuntu:22.04 \\\n  AS builder\n")
        self.assertEqual(bases, ["ubuntu:22.04"])
        self.assertEqual(unpinned, ["ubuntu:22.04"])

        # 2) Valid pinned multi-stage with continuation + comments inside continuation.
        df_ok = (
            f"FROM --platform=linux/amd64 \\\n"
            f"# comment in continuation\n"
            f"  python@sha256:{sha} \\\n"
            f"  AS builder\n"
            f"FROM builder\n"
            f'RUN psql -c "SELECT * \\\n  FROM users"\n'
            f"COPY <<EOF /app/q.sql\nSELECT *\nFROM users\nEOF\n"
            f"RUN cat <<EOF > /app/q2.sql\nFROM bogus\nEOF\n"
        )
        bases2, unpinned2 = _parse_dockerfile_froms(df_ok)
        self.assertEqual(bases2, [f"python@sha256:{sha}", "builder"])
        self.assertEqual(unpinned2, [])

        # 3) Bitshift `<<` inside RUN without closing heredoc line must NOT swallow subsequent FROM!
        df_shift = 'RUN python3 -c "print(a << b)"\nFROM ubuntu:22.04\n'
        bases3, unpinned3 = _parse_dockerfile_froms(df_shift)
        self.assertEqual(bases3, ["ubuntu:22.04"])
        self.assertEqual(unpinned3, ["ubuntu:22.04"])

        # 4) Blank line inside `FROM \` continuation MUST still catch unpinned base image!
        bases4, unpinned4 = _parse_dockerfile_froms("FROM \\\n\nubuntu:22.04\n")
        self.assertEqual(bases4, ["ubuntu:22.04"])
        self.assertEqual(unpinned4, ["ubuntu:22.04"])

        # 5) POSIX `<<\EOF` and hyphenated delimiters like `<<'END-OF-FILE'` MUST NOT falsely flag body lines!
        df_posix = (
            f"FROM python@sha256:{sha}\n"
            f"RUN cat <<\\EOF > /app/q.sql\nSELECT *\nFROM users\nEOF\n"
            f"COPY <<'END-OF-FILE' /app/q2.sql\nFROM other\nEND-OF-FILE\n"
        )
        bases5, unpinned5 = _parse_dockerfile_froms(df_posix)
        self.assertEqual(bases5, [f"python@sha256:{sha}"])
        self.assertEqual(unpinned5, [])

    def test_livecve_probe_grader_binaries_catches_timeout(self):
        task = LiveCVETask()
        ctx = SimpleNamespace()
        with mock.patch.object(task, "_docker", return_value=mock.MagicMock(side_effect=subprocess.TimeoutExpired(cmd="exec", timeout=30))):
            self.assertIsNone(task._probe_grader_binaries(ctx, "ctr"))

    def test_webarena_extract_answer_uses_nonblock_and_catches_timeout(self):
        self.assertIn("O_NONBLOCK", _EXTRACT_ANSWER_PY)
        task = WebArenaTask()
        ctx = SimpleNamespace()
        with mock.patch.object(task, "_docker", return_value=mock.MagicMock(side_effect=subprocess.TimeoutExpired(cmd="exec", timeout=15))):
            self.assertEqual(task._extract_answer(ctx, "agent-ctr"), "")

    def test_graders_number_and_bbox_leading_decimals_and_leading_zero_commas(self):
        self.assertEqual(G._numbers("-.5"), [-0.5])
        self.assertEqual(G._numbers(".5"), [0.5])
        self.assertEqual(G._numbers("0,500"), [0.0, 500.0])
        self.assertEqual(G._numbers("-1,234,567.89"), [-1234567.89])
        self.assertEqual(G._numbers("1,2345"), [1.0, 2345.0])
        self.assertEqual(G._numbers("1234,567"), [1234.0, 567.0])
        self.assertEqual(G._numbers("-.5e2"), [-50.0])

        self.assertFalse(G.GRADERS["number"].grade("-.5", {"answer": 5}, {}, {})["passed"])
        self.assertTrue(G.GRADERS["number"].grade(".5", {"answer": 0.5}, {}, {})["passed"])
        self.assertTrue(G.GRADERS["bbox"].grade("(.5, .5)", {"answer": [0.2, 0.2, 0.8, 0.8]}, {}, {})["passed"])
        self.assertFalse(G.GRADERS["bbox"].grade("(-.5, .5)", {"answer": [0.2, 0.2, 0.8, 0.8]}, {}, {})["passed"])


if __name__ == "__main__":
    unittest.main()
