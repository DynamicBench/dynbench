"""Unit and integration tests for periodic maintenance auditing, budget/ledger hardening, and SOTA dynamic state."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from dynbench.adapters.models.api import APIModelAdapter
from dynbench.cli.main import main as cli_main
from dynbench.core.config import ModelEndpoint
from dynbench.core.contracts import BenchmarkSource, BenchmarkVersion
from dynbench.core.io import file_digest
from dynbench.core.models import ModelResponse, TaskSpec
from dynbench.discovery.service import WorkQueue
from dynbench.maintenance.budget import BudgetAccount, Price, SharedRateLimiter
from dynbench.maintenance.periodic import (
    audit_certified_records,
    audit_sota_state,
    audit_upstream_pins,
    build_maintenance_plan,
    compare_upstream_observation,
    extract_source_pins,
)
from dynbench.maintenance.runner import run_suite
from dynbench.maintenance.scheduler import IncrementalScheduler
from dynbench.maintenance.state import Ledger
from dynbench.selection.dynamic_state import SotaDynamicState
from test_pipeline import problem, suite_file

ROOT = Path(__file__).resolve().parents[1]
SHA_A = "a" * 64
SHA_B = "b" * 64
COMMIT_1 = "1" * 40
COMMIT_2 = "2" * 40


class PeriodicMaintenanceAuditTests(unittest.TestCase):
    def test_extract_source_pins_covers_all_modern_source_schemas_and_oci_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pin_file = root / "benchmarks" / "demo" / "image_digests.json"
            pin_file.parent.mkdir(parents=True)
            pin_file.write_text('{"img": "sha256:' + SHA_A + '"}\n', encoding="utf-8")
            pin_sha = file_digest(pin_file)

            cases = [
                ({"asset_file": "data/test.parquet", "asset_sha256": SHA_A, "revision": COMMIT_1}, {"data/test.parquet": SHA_A}),
                ({"asset_files": {"a.parquet": SHA_A, "b.zip": SHA_B}, "revision": COMMIT_1}, {"a.parquet": SHA_A, "b.zip": SHA_B}),
                ({"upstream_files": {"split": {"path": "eval.jsonl", "sha256": SHA_A}}, "revision": COMMIT_1}, {"eval.jsonl": SHA_A}),
                ({"upstream_files": {"needles.json": SHA_A}, "revision": COMMIT_1}, {"needles.json": SHA_A}),
                ({"parquet_path": "data/fast.parquet", "parquet_sha256": SHA_A, "revision": COMMIT_1}, {"data/fast.parquet": SHA_A}),
                ({"shards": [{"relpath": "data/s0.parquet", "sha256": SHA_A}], "revision": COMMIT_1}, {"data/s0.parquet": SHA_A}),
                ({"assets": {"parquet": "data/p.parquet", "parquet_sha256": SHA_A}, "revision": COMMIT_1}, {"data/p.parquet": SHA_A}),
                ({"assets": {"archive": "bench.zip", "archive_sha256": SHA_B}, "revision": COMMIT_1}, {"bench.zip": SHA_B}),
                ({"assets": [{"file": "data/L1.parquet", "sha256": SHA_A}], "revision": COMMIT_1}, {"data/L1.parquet": SHA_A}),
                ({"media_file": "audio.tar", "media_sha256": SHA_B, "revision": COMMIT_1}, {"audio.tar": SHA_B}),
            ]
            for idx, (src_payload, expected_files) in enumerate(cases):
                with self.subTest(case=idx):
                    src_rel = f"benchmarks/demo/source_{idx}.json"
                    (root / src_rel).write_text(json.dumps(src_payload), encoding="utf-8")
                    extracted = extract_source_pins(root, {"source": src_rel})
                    self.assertEqual(extracted["files"], expected_files)
                    self.assertEqual(extracted["revision"], COMMIT_1)
                    self.assertTrue(extracted["has_pin"])

            # Valid OCI pin manifest passes; corrupted hash fails explicitly
            ok_src = root / "benchmarks" / "demo" / "source_oci.json"
            ok_src.write_text(json.dumps({
                "revision": COMMIT_1,
                "image_digests_file": "benchmarks/demo/image_digests.json",
                "image_digests_sha256": pin_sha,
            }), encoding="utf-8")
            ok_pins = extract_source_pins(root, {"source": "benchmarks/demo/source_oci.json"})
            self.assertEqual(ok_pins["oci_errors"], [])
            self.assertEqual(len(ok_pins["oci_pins"]), 1)

            bad_src = root / "benchmarks" / "demo" / "source_oci_bad.json"
            bad_src.write_text(json.dumps({
                "revision": COMMIT_1,
                "image_digests_file": "benchmarks/demo/image_digests.json",
                "image_digests_sha256": SHA_B,
            }), encoding="utf-8")
            bad_pins = extract_source_pins(root, {"source": "benchmarks/demo/source_oci_bad.json"})
            self.assertEqual(len(bad_pins["oci_errors"]), 1)
            self.assertIn("sha256 mismatch", bad_pins["oci_errors"][0])

    def test_compare_upstream_observation_detects_file_revision_https_and_git_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bdir = root / "benchmarks" / "demo"
            bdir.mkdir(parents=True)

            # 1. HF dataset with asset_file/asset_sha256
            (bdir / "s_hf.json").write_text(json.dumps({"revision": COMMIT_1, "asset_file": "eval.parquet", "asset_sha256": SHA_A}), encoding="utf-8")
            entry_hf = {"benchmark_id": "demo", "source": "benchmarks/demo/s_hf.json"}
            v_same = BenchmarkVersion("demo", COMMIT_2, {"dataset": "org/repo", "files": {"eval.parquet": SHA_A}})
            v_moved = BenchmarkVersion("demo", COMMIT_2, {"dataset": "org/repo", "files": {"eval.parquet": SHA_B}})
            self.assertEqual(compare_upstream_observation(root, entry_hf, v_same)["status"], "ok")
            drift = compare_upstream_observation(root, entry_hf, v_moved)
            self.assertEqual(drift["status"], "review_required")
            self.assertEqual(drift["moved_files"], ["eval.parquet"])

            # 2. HF dataset with revision-only fallback (no file map)
            (bdir / "s_rev.json").write_text(json.dumps({"revision": COMMIT_1}), encoding="utf-8")
            entry_rev = {"benchmark_id": "demo", "source": "benchmarks/demo/s_rev.json"}
            self.assertEqual(compare_upstream_observation(root, entry_rev, BenchmarkVersion("demo", COMMIT_1, {"dataset": "org/r", "files": {"x": SHA_A}}))["status"], "ok")
            self.assertEqual(compare_upstream_observation(root, entry_rev, BenchmarkVersion("demo", COMMIT_2, {"dataset": "org/r", "files": {"x": SHA_A}}))["status"], "review_required")

            # 3. HTTPS file via asset_sha256
            (bdir / "s_http.json").write_text(json.dumps({"asset_sha256": SHA_A}), encoding="utf-8")
            entry_http = {"benchmark_id": "demo", "source": "benchmarks/demo/s_http.json"}
            self.assertEqual(compare_upstream_observation(root, entry_http, BenchmarkVersion("demo", SHA_A[:16], {"url": "https://x/f", "sha256": SHA_A}))["status"], "ok")
            self.assertEqual(compare_upstream_observation(root, entry_http, BenchmarkVersion("demo", SHA_B[:16], {"url": "https://x/f", "sha256": SHA_B}))["status"], "review_required")

            # 4. Git remote commit check
            self.assertEqual(compare_upstream_observation(root, entry_rev, BenchmarkVersion("demo", COMMIT_1, {"repository": "https://github.com/o/r", "ref": "HEAD"}))["status"], "ok")
            self.assertEqual(compare_upstream_observation(root, entry_rev, BenchmarkVersion("demo", COMMIT_2, {"repository": "https://github.com/o/r", "ref": "HEAD"}))["status"], "review_required")

    def test_repo_all_68_certified_and_full_catalog_pins_and_fingerprints_are_clean(self):
        cert_pins = audit_upstream_pins(ROOT, only_certified=True)
        self.assertGreaterEqual(cert_pins["total"], 68)
        self.assertEqual(cert_pins["covered_schema_aware"], cert_pins["total"])
        self.assertTrue(cert_pins["ok"], msg=f"Pin audit issues: {cert_pins}")
        self.assertEqual(cert_pins["untracked_upstream"], [])
        self.assertEqual(cert_pins["unregistered_adapters"], [])
        self.assertEqual(cert_pins["legacy_pinned_blind_spots"], [])
        self.assertEqual(cert_pins["unpinned"], [])
        self.assertEqual(cert_pins["oci_pin_errors"], [])

        all_pins = audit_upstream_pins(ROOT, only_certified=False)
        self.assertEqual(all_pins["covered_schema_aware"], all_pins["total"])
        self.assertEqual(all_pins["unregistered_adapters"], [])
        self.assertTrue(all_pins["ok"])

        cert_records = audit_certified_records(ROOT)
        self.assertGreaterEqual(cert_records["total_certified"], 68)
        self.assertEqual(cert_records["stale_fingerprints"], [])
        self.assertEqual(cert_records["failed_records"], [])
        self.assertEqual(cert_records["orphan_records"], [])
        self.assertTrue(cert_records["ok"])

        with tempfile.TemporaryDirectory() as tmp:
            clean_plan = build_maintenance_plan(ROOT, Path(tmp), only_certified=True)
            self.assertEqual(clean_plan["actions"], [])

    def test_audit_certified_records_detects_stale_fingerprint_expiry_and_failed_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "configs" / "benchmarks" / "entries").mkdir(parents=True)
            (root / "configs" / "benchmarks" / "certified").mkdir(parents=True)
            (root / "benchmarks" / "demo-bench").mkdir(parents=True)

            (root / "configs" / "benchmarks" / "catalog.json").write_text(json.dumps({
                "schema": "dynbench-catalog/v2",
                "entries_dir": "entries",
                "benchmarks": [],
            }), encoding="utf-8")
            (root / "benchmarks" / "demo-bench" / "tasks.jsonl").write_text(
                json.dumps({"task_id": "t1", "payload": {"question": "1+1?"}, "reference": {"answer": "2"}}) + "\n",
                encoding="utf-8",
            )
            (root / "benchmarks" / "demo-bench" / "source.json").write_text(
                json.dumps({"revision": COMMIT_1, "license": "MIT"}), encoding="utf-8"
            )
            (root / "configs" / "benchmarks" / "entries" / "demo-bench.json").write_text(json.dumps({
                "schema": "dynbench-benchmark/v1",
                "catalog": {
                    "benchmark_id": "demo-bench",
                    "task_kind": "math",
                    "provenance": "upstream",
                    "tasks": "benchmarks/demo-bench/tasks.jsonl",
                    "source": "benchmarks/demo-bench/source.json",
                    "roles": {"judge": {"needs": ["text"]}},
                },
            }), encoding="utf-8")
            old_ts = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (root / "configs" / "benchmarks" / "certified" / "demo-bench.json").write_text(json.dumps({
                "schema": "dynbench-certify/v1",
                "benchmark_id": "demo-bench",
                "status": "fail",
                "failed": ["controls"],
                "fingerprint": {"entry": "0" * 64, "tasks": "0" * 64, "source": "0" * 64},
                "run": {"certified_at": old_ts},
            }), encoding="utf-8")
            (root / "configs" / "benchmarks" / "certified" / "ghost.json").write_text("{}", encoding="utf-8")

            report = audit_certified_records(root, max_age_days=90)
            self.assertFalse(report["ok"])
            self.assertEqual(report["orphan_records"], ["ghost"])
            self.assertEqual(len(report["stale_fingerprints"]), 1)
            self.assertEqual(report["stale_fingerprints"][0]["changed_keys"], ["entry", "source", "tasks"])
            self.assertIn("--judge <judge_model>", report["stale_fingerprints"][0]["command"])
            self.assertEqual(len(report["failed_records"]), 1)
            self.assertEqual(len(report["expired_records"]), 1)

    def test_build_maintenance_plan_connects_sota_state_budget_and_work_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            # 1. Populate SOTA dynamic state with 1 stale active task + 1 pending candidate
            sota = SotaDynamicState(state / "sota-state")
            rows = [
                {"benchmark_id": "b1", "task_id": "t_active", "model_config_id": "m1", "attempt": 0, "passed": False, "task_protocol_hash": "p1", "task_source_sha256": "h1"},
                {"benchmark_id": "b1", "task_id": "t_cand", "model_config_id": "m1", "attempt": 0, "passed": False, "task_protocol_hash": "p1", "task_source_sha256": "h2"},
            ]
            sota.ingest_bench_journals(rows, panel=["m1"], min_attempts=1)
            sota.review_task("b1/t_active", "approve", reviewer="alice", reason="verified")

            # Backdate active task updated_at to 45 days ago
            shard = state / "sota-state" / "tasks" / "b1.jsonl"
            records = [json.loads(line) for line in shard.read_text(encoding="utf-8").splitlines() if line.strip()]
            for rec in records:
                if rec["canonical_key"] == "b1/t_active":
                    rec["updated_at"] = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
            shard.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            # 2. Leave an open reservation in BudgetAccount
            with BudgetAccount(state, "run-1", "1.00", {"m1": Price("1", "2")}) as acct:
                self.assertTrue(acct.reserve("res-1", 500000))

            # 3. Record a review_required blocked job in WorkQueue
            q = WorkQueue(state)
            try:
                src = BenchmarkSource("humaneval", "openai", "git+https://github.com/openai/human-eval", observer="git-remote", adapter="pinned-slice")
                ver = BenchmarkVersion("humaneval", COMMIT_2, {"repository": "https://github.com/openai/human-eval", "ref": "HEAD"})
                q.enqueue(src, ver)
                job = q.claim()
                q.finish(job, "blocked", {"reason": "review_required", "detail": "upstream HEAD moved"})
            finally:
                q.close()

            sota_audit = audit_sota_state(state, recheck_days=30)
            self.assertTrue(sota_audit["initialized"])
            self.assertEqual(sota_audit["counts_by_status"]["active"], 1)
            self.assertEqual(sota_audit["counts_by_status"]["candidate"], 1)
            self.assertEqual(len(sota_audit["stale_active_tasks"]), 1)
            self.assertTrue(sota_audit["human_review_required"])
            self.assertFalse(sota_audit["auto_approve_allowed"])
            self.assertEqual(sota_audit["budgets"][0]["open_reservations"], 1)

            plan = build_maintenance_plan(ROOT, state, only_certified=True, sota_recheck_days=30)
            self.assertEqual(plan["paid_model_calls"], 0)
            self.assertTrue(plan["human_review_required"])
            categories = {a["category"] for a in plan["actions"]}
            self.assertIn("upstream_repin_required", categories)
            self.assertIn("sota_active_recheck_due", categories)
            self.assertIn("sota_maintainer_review_queue", categories)
            self.assertIn("budget_guard_attention", categories)

    def test_cli_maintain_audit_certified_and_all_catalog_live_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            out_file = Path(tmp) / "audit.json"
            with patch.dict(os.environ, {"DYNBENCH_ROOT": str(ROOT)}):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main([
                        "--state-dir", str(state),
                        "maintain", "audit",
                        "--only-certified",
                        "--fail-on-issues",
                        "--output", str(out_file),
                    ])
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                self.assertEqual(payload["schema"], "dynbench-maintenance-plan/v1")
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["paid_model_calls"], 0)
                self.assertEqual(payload["summary"]["scope"], "certified")
                self.assertGreaterEqual(payload["summary"]["certified_total"], 68)
                self.assertEqual(
                    payload["summary"]["upstream_pins_covered"],
                    payload["summary"]["upstream_pins_total"],
                )
                self.assertEqual(payload["summary"]["p0_count"], 0)
                self.assertEqual(payload["summary"]["p1_count"], 0)
                self.assertEqual(payload["actions"], [])
                self.assertEqual(json.loads(out_file.read_text(encoding="utf-8")), payload)

                buf_all = io.StringIO()
                with contextlib.redirect_stdout(buf_all):
                    rc_all = cli_main([
                        "--state-dir", str(state),
                        "maintain", "audit",
                        "--all-catalog",
                        "--fail-on-issues",
                    ])
                self.assertEqual(rc_all, 0)
                payload_all = json.loads(buf_all.getvalue())
                self.assertTrue(payload_all["ok"])
                self.assertEqual(payload_all["paid_model_calls"], 0)
                self.assertEqual(payload_all["summary"]["scope"], "catalog")
                self.assertGreaterEqual(
                    payload_all["summary"]["upstream_pins_total"],
                    payload["summary"]["certified_total"],
                )

    def test_cli_maintain_audit_fail_on_issues_sota_state_and_stale_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            custom_sota = Path(tmp) / "custom-sota-state"
            sota = SotaDynamicState(custom_sota)
            sota.ingest_bench_journals(
                [{
                    "benchmark_id": "b1",
                    "task_id": "t1",
                    "model_config_id": "m1",
                    "attempt": 0,
                    "passed": False,
                    "task_protocol_hash": "p1",
                    "task_source_sha256": "h1",
                }],
                panel=["m1"],
                min_attempts=1,
            )

            with patch.dict(os.environ, {"DYNBENCH_ROOT": str(ROOT)}):
                # Without --fail-on-issues: exits 0 while surfacing ok=False and P1 review notice
                buf_warn = io.StringIO()
                with contextlib.redirect_stdout(buf_warn):
                    rc_warn = cli_main([
                        "--state-dir", str(state),
                        "maintain", "audit",
                        "--only-certified",
                        "--sota-state-dir", str(custom_sota),
                    ])
                self.assertEqual(rc_warn, 0)
                warn_doc = json.loads(buf_warn.getvalue())
                self.assertFalse(warn_doc["ok"])
                self.assertEqual(warn_doc["paid_model_calls"], 0)
                self.assertTrue(warn_doc["human_review_required"])
                self.assertGreaterEqual(warn_doc["summary"]["p1_count"], 1)
                self.assertEqual(warn_doc["sota_state"]["pending_candidates_count"], 1)

                # With --fail-on-issues: exits 1 and still prints full JSON report
                buf_fail = io.StringIO()
                with contextlib.redirect_stdout(buf_fail):
                    rc_fail = cli_main([
                        "--state-dir", str(state),
                        "maintain", "audit",
                        "--only-certified",
                        "--sota-state-dir", str(custom_sota),
                        "--fail-on-issues",
                    ])
                self.assertEqual(rc_fail, 1)
                fail_doc = json.loads(buf_fail.getvalue())
                self.assertFalse(fail_doc["ok"])
                self.assertEqual(fail_doc["paid_model_calls"], 0)

                # Invalid --stale-days < 1 returns CLI error exit code 2
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_bad = cli_main([
                        "--state-dir", str(state),
                        "maintain", "audit",
                        "--stale-days", "0",
                    ])
                self.assertEqual(rc_bad, 2)
                self.assertIn("max_age_days", err_buf.getvalue())

            # Synthetic repo with stale fingerprint + aging certified record triggers P0 + P2
            synth = Path(tmp) / "repo"
            (synth / "configs" / "benchmarks" / "entries").mkdir(parents=True)
            (synth / "configs" / "benchmarks" / "certified").mkdir(parents=True)
            (synth / "benchmarks" / "demo-bench").mkdir(parents=True)
            (synth / "configs" / "benchmarks" / "catalog.json").write_text(
                json.dumps({"schema": "dynbench-catalog/v2", "entries_dir": "entries", "benchmarks": []}),
                encoding="utf-8",
            )
            (synth / "benchmarks" / "demo-bench" / "tasks.jsonl").write_text(
                json.dumps({"task_id": "t1", "payload": {"question": "1+1?"}, "reference": {"answer": "2"}}) + "\n",
                encoding="utf-8",
            )
            (synth / "benchmarks" / "demo-bench" / "source.json").write_text(
                json.dumps({"revision": COMMIT_1, "license": "MIT"}),
                encoding="utf-8",
            )
            (synth / "configs" / "benchmarks" / "entries" / "demo-bench.json").write_text(
                json.dumps({
                    "schema": "dynbench-benchmark/v1",
                    "catalog": {
                        "benchmark_id": "demo-bench",
                        "task_kind": "math",
                        "provenance": "authored-fixture",
                        "tasks": "benchmarks/demo-bench/tasks.jsonl",
                        "source": "benchmarks/demo-bench/source.json",
                    },
                }),
                encoding="utf-8",
            )
            old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (synth / "configs" / "benchmarks" / "certified" / "demo-bench.json").write_text(
                json.dumps({
                    "schema": "dynbench-certify/v1",
                    "benchmark_id": "demo-bench",
                    "status": "pass",
                    "failed": [],
                    "fingerprint": {"entry": "0" * 64, "tasks": "0" * 64, "source": "0" * 64},
                    "run": {"certified_at": old_ts},
                }),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"DYNBENCH_ROOT": str(synth)}):
                buf_synth = io.StringIO()
                with contextlib.redirect_stdout(buf_synth):
                    rc_synth = cli_main([
                        "--state-dir", str(state),
                        "maintain", "audit",
                        "--stale-days", "30",
                        "--fail-on-issues",
                    ])
                self.assertEqual(rc_synth, 1)
                synth_doc = json.loads(buf_synth.getvalue())
                self.assertFalse(synth_doc["ok"])
                self.assertEqual(synth_doc["summary"]["p0_count"], 1)
                self.assertEqual(synth_doc["summary"]["p2_count"], 1)
                self.assertEqual(len(synth_doc["certified_records"]["expired_records"]), 1)


class MaintenanceAndDynamicStateBugFixTests(unittest.TestCase):
    def test_budget_and_ledger_context_managers_and_init_error_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                BudgetAccount(root, "bad", "-5", {})
            with BudgetAccount(root, "ok", "1", {"m": Price("1", "1")}) as acct:
                self.assertEqual(acct.summary()["remaining_usd"], "1")
            # SharedRateLimiter must work cleanly and close connections
            limiter = SharedRateLimiter(root)
            limiter.wait("bucket-a", 60000)

            db_path = root / "state.sqlite"
            with Ledger(db_path) as ledger:
                self.assertEqual(ledger.db.execute("SELECT version FROM meta").fetchone()[0], 1)
            with sqlite3.connect(db_path) as conn:
                conn.execute("UPDATE meta SET version = 99")
            with self.assertRaisesRegex(ValueError, "Unsupported"):
                Ledger(db_path)

    def test_runner_budget_settlement_survives_malformed_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = [problem()]
            suite = suite_file(root, tasks)
            models = [ModelEndpoint("target", "m", "openai_compatible", "https://private.example/v1", auth="none", family="f")]
            # Negative / non-int usage should fall back cleanly to reserved cost instead of crashing
            with patch.object(APIModelAdapter, "generate", return_value=ModelResponse("FINAL: B", "rev", {"input_tokens": -1, "output_tokens": 5})):
                res = run_suite(root, suite, models, TaskSpec(max_output_tokens=16), 1, "bad-usage", budget_usd="1", prices={"target": Price("1", "2")})
            self.assertEqual(res["model_calls_this_invocation"], 1)
            self.assertGreater(float(res["budget"]["accounted_usd"]), 0)

    def test_scheduler_handles_mixed_iso_utc_and_naive_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = [problem()]
            suite = suite_file(root, tasks)
            models = [ModelEndpoint("target", "m", "openai_compatible", "https://private.example/v1", auth="none", family="f")]
            with patch.object(APIModelAdapter, "generate", return_value=ModelResponse("FINAL: A", "rev", {"input_tokens": 5, "output_tokens": 5})):
                run_suite(root, suite, models, TaskSpec(), 1, "r1")
            with patch.object(APIModelAdapter, "generate", return_value=ModelResponse("FINAL: B", "rev", {"input_tokens": 5, "output_tokens": 5})):
                run_suite(root, suite, models, TaskSpec(), 1, "r2")
            # Rewrite r1 with 'Z' (later ASCII than '+') and older time, r2 with '+00:00' and newer time
            now_dt = datetime.now(timezone.utc)
            older = (now_dt - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            newer = (now_dt - timedelta(minutes=1)).replace(tzinfo=None).isoformat()  # naive UTC
            with Ledger(root / "state.sqlite") as ledger:
                for rid, ts in (("r1", older), ("r2", newer)):
                    for rec in ledger.latest(rid).values():
                        rec["started_at"] = ts
                        with ledger.db:
                            ledger.db.execute("UPDATE attempts SET record=? WHERE attempt_id=?", (json.dumps(rec), rec["attempt_id"]))
            plan = IncrementalScheduler().plan(root, tasks, models, TaskSpec(), ["r1", "r2"])
            # r2 (solved) is newer than r1 (failed), even though 'Z' > '+' in ASCII
            self.assertEqual(plan["already_solved"], [tasks[0].problem_id])

    def test_dynamic_state_graduation_rejects_output_truncated_and_revision_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = SotaDynamicState(Path(tmp) / "sota-state")
            base_fail = [
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m1", "attempt": 0, "passed": False, "task_protocol_hash": "p1", "source_revision": "rev-v1"},
            ]
            state.ingest_bench_journals(base_fail, panel=["m1"], min_attempts=1)
            state.review_task("b1/t1", "approve", reviewer="alice", reason="verified")

            # 1. Truncated passes (output_truncated=True) must NOT graduate an active task
            trunc_passes = [
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m2", "attempt": 0, "passed": True, "output_truncated": True, "task_protocol_hash": "p1", "source_revision": "rev-v1"},
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m2", "attempt": 1, "passed": True, "output_truncated": True, "task_protocol_hash": "p1", "source_revision": "rev-v1"},
            ]
            res1 = state.ingest_bench_journals(trunc_passes, panel=["m1"], min_attempts=1, confirm_passes=2)
            self.assertEqual(res1["graduated_to_evolving"], 0)
            self.assertEqual(state.load_tasks()["b1/t1"]["status"], "active")

            # 2. Passing rows from a mismatched revision must NOT graduate the active revision
            wrong_rev_passes = [
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m2", "attempt": 0, "passed": True, "output_truncated": False, "task_protocol_hash": "p1", "source_revision": "rev-v2"},
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m2", "attempt": 1, "passed": True, "output_truncated": False, "task_protocol_hash": "p1", "source_revision": "rev-v2"},
            ]
            res2 = state.ingest_bench_journals(wrong_rev_passes, panel=["m1"], min_attempts=1, confirm_passes=2)
            self.assertEqual(res2["graduated_to_evolving"], 0)
            self.assertEqual(state.load_tasks()["b1/t1"]["status"], "active")

            # 3. Matching revision + non-truncated >= confirm_passes DOES graduate cleanly
            valid_passes = [
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m2", "attempt": 0, "passed": True, "output_truncated": False, "task_protocol_hash": "p1", "source_revision": "rev-v1"},
                {"benchmark_id": "b1", "task_id": "t1", "model_config_id": "m2", "attempt": 1, "passed": True, "output_truncated": False, "task_protocol_hash": "p1", "source_revision": "rev-v1"},
            ]
            res3 = state.ingest_bench_journals(valid_passes, panel=["m1"], min_attempts=1, confirm_passes=2)
            self.assertEqual(res3["graduated_to_evolving"], 1)
            self.assertEqual(res3["graduated_keys"], ["b1/t1"])
            self.assertEqual(state.load_tasks()["b1/t1"]["status"], "graduated")


if __name__ == "__main__":
    unittest.main()
