import unittest

from dynbench.selection.screen import screen


def row(model, task, passed, bench="b", **extra):
    return {"model_config_id": model, "benchmark_id": bench, "task_id": task, "passed": passed, **extra}


class ScreenTests(unittest.TestCase):
    def test_candidate_needs_every_panel_model_scored_and_failing(self):
        rows = [row("a", "t1", False), row("b", "t1", False),      # candidate
                row("a", "t2", False), row("b", "t2", True),       # solved by b
                row("a", "t3", False), row("b", "t3", None),       # b unscored: incomplete
                row("a", "t4", False), row("b", "t4", False, output_truncated=True)]  # truncated: suspect
        report = screen(rows)
        self.assertEqual([c["task_id"] for c in report["candidates"]], ["t1"])
        self.assertEqual([(s["task_id"], s["excluded"]) for s in report["suspect"]], [("t4", "truncated_failure")])
        card = report["scorecards"][0]
        self.assertEqual((card["solved_by_some"], card["incomplete_panel"], card["candidates"]), (1, 1, 1))
        self.assertEqual(card["unscored"], 1)

    def test_cache_hits_are_not_attempts_and_min_attempts_applies(self):
        rows = [row("a", "t1", False, attempt=0), row("a", "t1", False, cache_hit=True, attempt=0)]
        self.assertEqual(screen(rows, min_attempts=2)["candidates"], [])
        self.assertEqual(len(screen(rows + [row("a", "t1", False, attempt=1)], min_attempts=2)["candidates"]), 1)

    def test_a_replay_supplies_the_verdict_of_an_unscored_attempt(self):
        # Paid row lost its judge verdict to throttling; the resumed run replayed the reply from cache and judged it.
        paid = row("a", "t1", None, attempt=0, status="model_response", judge_status="rate_limited")
        replay = row("a", "t1", False, attempt=0, cache_hit=True)
        report = screen([paid, replay])
        self.assertEqual([c["task_id"] for c in report["candidates"]], ["t1"])
        self.assertEqual(report["scorecards"][0]["rows"], 1)
        # A scored attempt is not overwritten by a later unscored copy.
        self.assertEqual(len(screen([replay, paid])["candidates"]), 1)

    def test_failed_grader_controls_exclude_a_benchmark(self):
        report = screen([row("a", "t1", False)], controls={"b": False})
        self.assertEqual(report["candidates"], [])
        self.assertEqual(report["suspect"][0]["excluded"], "grader_controls_failed")
        self.assertEqual(report["scorecards"][0]["rating"], "unreliable-grader")

    def test_small_samples_are_not_called_saturated(self):
        self.assertEqual(screen([row("a", f"t{i}", True) for i in range(5)])["scorecards"][0]["rating"], "too-few-tasks")
        self.assertEqual(screen([row("a", f"t{i}", True) for i in range(25)])["scorecards"][0]["rating"], "saturated")


if __name__ == "__main__":
    unittest.main()


class BenchCollectionTests(unittest.TestCase):
    def test_only_reviewed_candidates_enter_and_snapshot_is_frozen(self):
        import tempfile
        from pathlib import Path
        from dynbench.selection import bench_collection
        from dynbench.selection.governance import load_collection, review
        rows = [row("a", "t1", False, tasks_file_sha256="f", source_revision="r"),
                row("a", "t2", False, tasks_file_sha256="f", source_revision="r"),
                row("a", "t3", True, tasks_file_sha256="f", source_revision="r")]
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            report = screen(rows)
            pending = bench_collection.candidates_for_review(rows, report)
            self.assertEqual([p["task_id"] for p in pending], ["t1", "t2"])
            review(state, pending[0]["revision"], "approved", "maintainer", "checked the grader by hand")
            snap = bench_collection.build(state, rows, target_size=10, max_family_share=1.0)
            self.assertEqual([m["task_id"] for m in snap["members"]], ["t1"])
            self.assertEqual(snap["excluded_counts"], {"review_required": 1})
            self.assertEqual(snap["release_status"], "candidate")
            self.assertEqual(load_collection(Path(snap["snapshot"]))["content_hash"], snap["content_hash"])

    def test_mixed_task_revisions_are_refused(self):
        from dynbench.selection import bench_collection
        with self.assertRaisesRegex(ValueError, "revision"):
            bench_collection.revisions([row("a", "t1", False, tasks_file_sha256="f1"), row("b", "t1", False, tasks_file_sha256="f2")])


class ParallelTests(unittest.TestCase):
    def test_parallel_rows_keep_catalog_order_and_match_serial(self):
        import random
        import time
        from pathlib import Path
        from unittest import mock
        from dynbench.benchmarks import runner
        from dynbench.benchmarks.base import RunContext
        from dynbench.benchmarks.catalog import load_catalog, select
        root = Path(__file__).parents[1]
        catalog = load_catalog(root)
        entries = select(catalog, ["omni-math-upstream", "mmlu_pro-upstream"])

        def fake_run_task(self, ctx, entry, record, model):
            time.sleep(random.random() / 50)
            return {"benchmark_id": entry["benchmark_id"], "task_id": record.task.task_id,
                    "model_config_id": model.endpoint.config_id, "passed": True}

        endpoint = mock.Mock(config_id="m")
        endpoint.identity.return_value = {}
        handle = mock.Mock(endpoint=endpoint)
        handle.describe.return_value = {"model_config_id": "m"}
        out = {}
        for jobs in (1, 6):
            with mock.patch("dynbench.benchmarks.base.TaskKind.run_task", fake_run_task), \
                    mock.patch.object(runner.ModelHandle, "from_endpoint", return_value=handle):
                report = runner.run(RunContext(root, Path("/nonexistent"), options={"jobs": jobs}), catalog, entries,
                                    [endpoint], limit=5, log=lambda *a: None)
            out[jobs] = [(r["benchmark_id"], r["task_id"]) for r in report["models"][0]["results"]]
        self.assertEqual(len(out[1]), 10)
        self.assertEqual(out[1], out[6])

    def test_pacing_is_shared_across_threads(self):
        import threading
        import time
        from unittest import mock
        from dynbench.adapters.models.api import APIModelAdapter
        endpoint = mock.Mock(effective_rpm=600)  # one request per 0.1 s
        adapter = APIModelAdapter(endpoint)
        stamps = []

        def go():
            adapter._pace()
            stamps.append(time.monotonic())
        threads = [threading.Thread(target=go) for _ in range(5)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        stamps.sort()
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        self.assertGreater(min(gaps), 0.08)


class ScorecardFactsTests(unittest.TestCase):
    def test_scorecard_carries_license_family_and_cost(self):
        from pathlib import Path
        from dynbench.selection.screen import benchmark_facts, license_class
        facts = benchmark_facts(Path(__file__).parents[1] / "configs" / "sources.json")
        self.assertEqual(facts["c-eval-upstream"]["license_class"], "non-commercial")
        self.assertEqual(facts["polymath-upstream"]["license_class"], "none-declared")
        self.assertEqual(license_class("MIT"), "permissive")
        rows = [row("a", "t1", True, bench="c-eval-upstream", usage={"input_tokens": 100, "output_tokens": 50}),
                row("a", "t2", False, bench="c-eval-upstream", usage={"input_tokens": 300, "output_tokens": 150})]
        card = screen(rows, facts=facts)["scorecards"][0]
        self.assertEqual((card["family"], card["license_class"]), ("c-eval", "non-commercial"))
        self.assertEqual(card["cost"], {"mean_input_tokens": 200, "mean_output_tokens": 100})


class AttemptTests(unittest.TestCase):
    def test_attempts_are_independent_rows_and_cache_salts_differ(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from dynbench.adapters.models.cache import CachingAdapter
        from dynbench.benchmarks import runner
        from dynbench.benchmarks.base import RunContext, get_kind
        from dynbench.benchmarks.catalog import load_catalog, select
        root = Path(__file__).parents[1]
        catalog = load_catalog(root)
        entries = select(catalog, ["omni-math-upstream"])
        t0, t1 = [r.task.task_id for r in get_kind(entries[0]["task_kind"]).load(root, entries[0], 2)]
        salts = []

        def fake_run_task(self, ctx, entry, record, model):
            salts.append(model.adapter.salt if isinstance(model.adapter, CachingAdapter) else None)
            return {"benchmark_id": entry["benchmark_id"], "task_id": record.task.task_id,
                    "model_config_id": "m", "passed": False}
        endpoint = mock.Mock(config_id="m")
        endpoint.identity.return_value = {}
        handle = mock.Mock(endpoint=endpoint, adapter=object(), fingerprint="f")
        handle.describe.return_value = {"model_config_id": "m"}
        with tempfile.TemporaryDirectory() as tmp:
            ctx = RunContext(root, Path(tmp), options={"attempts": 3, "cache": {"salt": "s"}})
            with mock.patch("dynbench.benchmarks.base.TaskKind.run_task", fake_run_task), \
                    mock.patch.object(runner.ModelHandle, "from_endpoint", return_value=handle):
                report = runner.run(ctx, catalog, entries, [endpoint], limit=2, log=lambda *a: None)
        rows = report["models"][0]["results"]
        self.assertEqual([(r["task_id"], r["attempt"]) for r in rows],
                         [(t0, 0), (t0, 1), (t0, 2), (t1, 0), (t1, 1), (t1, 2)])
        self.assertEqual(sorted(set(salts)), ["s", "s#attempt-1", "s#attempt-2"])
        self.assertEqual(len(screen(rows, min_attempts=3)["candidates"]), 2)


class FrozenPanelTests(unittest.TestCase):
    def rows(self):
        p = dict(model_config_fingerprint="fa", max_output_tokens=4096)
        q = dict(model_config_fingerprint="fb", max_output_tokens=4096)
        return [row("a", "t1", False, **p), row("b", "t1", False, **q),
                row("a", "t2", False, **p), row("b", "t2", True, **q)]

    def test_freeze_records_protocol_and_hash(self):
        from dynbench.selection.frozen_panel import freeze_panel
        manifest = freeze_panel(self.rows(), ["b", "a"], min_attempts=1)
        self.assertEqual([m["model_config_id"] for m in manifest["members"]], ["a", "b"])
        self.assertEqual(manifest["members"][0]["model_config_fingerprint"], "fa")
        self.assertEqual(len(manifest["panel_hash"]), 64)
        with self.assertRaises(ValueError):
            freeze_panel(self.rows(), ["a", "missing"], min_attempts=1)
        mixed = self.rows() + [row("a", "t3", False, model_config_fingerprint="fa", max_output_tokens=8192)]
        with self.assertRaises(ValueError):
            freeze_panel(mixed, ["a"], min_attempts=1)

    def test_rows_under_another_protocol_are_dropped_not_mixed(self):
        from dynbench.selection.frozen_panel import freeze_panel, rows_for_panel
        manifest = freeze_panel(self.rows(), ["a", "b"], min_attempts=1)
        # Later, b's endpoint changed: its new pass on t1 must not remove t1 from the candidates.
        later = self.rows() + [row("b", "t1", True, model_config_fingerprint="fb2", max_output_tokens=4096),
                               row("c", "t1", True, model_config_fingerprint="fc", max_output_tokens=4096)]
        kept, dropped = rows_for_panel(later, manifest)
        self.assertEqual(dropped, {"protocol_mismatch": 1, "not_in_panel": 1})
        report = screen(kept, panel=["a", "b"], min_attempts=manifest["min_attempts"])
        self.assertEqual([c["task_id"] for c in report["candidates"]], ["t1"])

    def test_edited_manifest_is_refused(self):
        import json
        import tempfile
        from pathlib import Path
        from dynbench.selection.frozen_panel import freeze_panel, load_panel
        manifest = freeze_panel(self.rows(), ["a", "b"], min_attempts=1)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "panel.json"
            path.write_text(json.dumps(manifest))
            self.assertEqual(load_panel(path)["panel_hash"], manifest["panel_hash"])
            path.write_text(json.dumps({**manifest, "min_attempts": 0}))
            with self.assertRaises(ValueError):
                load_panel(path)


class FrozenPanelCliTests(unittest.TestCase):
    def test_panel_then_screen_through_the_cli(self):
        import json
        import subprocess
        import sys
        import tempfile
        from pathlib import Path
        rows = [row("a", "t1", False, model_config_fingerprint="fa", max_output_tokens=10),
                row("a", "t2", True, model_config_fingerprint="fa", max_output_tokens=10),
                row("a", "t2", False, model_config_fingerprint="fa", max_output_tokens=99)]
        with tempfile.TemporaryDirectory() as tmp:
            journal, panel = Path(tmp) / "run.jsonl", Path(tmp) / "panel.json"
            journal.write_text("".join(json.dumps(r) + "\n" for r in rows))
            base = [sys.executable, "-m", "dynbench", "--state-dir", tmp, "sota"]
            frozen = subprocess.run(base + ["panel", "--journal", str(journal), "--panel", "a", "--min-attempts", "1",
                                            "--output", str(panel)], capture_output=True, text=True)
            self.assertNotEqual(frozen.returncode, 0)  # two protocols for "a" in one journal
            journal.write_text("".join(json.dumps(r) + "\n" for r in rows[:2]))
            subprocess.run(base + ["panel", "--journal", str(journal), "--panel", "a", "--min-attempts", "1",
                                   "--output", str(panel)], check=True, capture_output=True)
            journal.write_text("".join(json.dumps(r) + "\n" for r in rows))
            done = subprocess.run(base + ["screen", "--journal", str(journal), "--frozen-panel", str(panel)],
                                  check=True, capture_output=True, text=True)
            report = json.loads(done.stdout)
        self.assertEqual(report["frozen_panel"]["dropped_rows"], {"protocol_mismatch": 1})
        self.assertEqual([c["task_id"] for c in report["candidates"]], ["t1"])

    def test_fail_alignment_sample_and_compare(self):
        from dynbench.selection.cascade import compare_fail_alignment, fail_alignment_sample

        dyn_rows = [
            row("muse", "t1", False, attempt=0),
            row("muse", "t1", False, attempt=1),
            row("muse", "t2", False, attempt=0),
            row("muse", "t3", True, attempt=0),
            row("muse", "t4", False, attempt=0),
            row("muse", "t4", True, attempt=1),  # passed on attempt 2 -> PASS
        ]
        sample = fail_alignment_sample(dyn_rows, models=["muse"], fail_per_benchmark=10, pass_per_benchmark=1)
        self.assertEqual(sample["summary"]["sampled_failed"], 2)
        self.assertEqual(sample["summary"]["sampled_passed"], 1)
        self.assertEqual(sample["per_benchmark"]["b"]["sampled_failed"], ["t1", "t2"])

        up_rows = [
            row("muse", "t1", False, attempt=0),  # agreed FAIL
            row("muse", "t2", True, attempt=0),   # false negative!
            row("muse", "t3", True, attempt=0),   # agreed PASS
        ]
        cmp = compare_fail_alignment(dyn_rows, up_rows, models=["muse"])
        self.assertEqual(cmp["summary"]["dynbench_fail_checked"], 2)
        self.assertEqual(cmp["summary"]["false_negatives"], 1)
        self.assertEqual(cmp["summary"]["false_negative_rate"], 0.5)
        self.assertEqual(cmp["summary"]["false_positives"], 0)
        self.assertEqual(cmp["false_negative_tasks"], [{"benchmark_id": "b", "task_id": "t2"}])

    def test_stop_on_pass_fail_fast_attempts(self):
        import tempfile
        from pathlib import Path
        from dynbench.benchmarks import runner
        from dynbench.benchmarks.base import ModelHandle, RunContext
        from dynbench.core.config import ModelEndpoint
        from dynbench.core.models import ModelResponse

        calls = []

        class StubAdapter:
            def chat(self, messages, spec):
                calls.append(len(calls))
                # Task 0 passes on attempt 0 (should skip attempts 1 & 2!)
                # Task 1 fails all 3 attempts (should run all 3!)
                prompt = str(messages)
                if len(calls) == 1:
                    return ModelResponse(text="\\boxed{A}", finish_reason="stop", model_id="stub")
                return ModelResponse(text="\\boxed{WRONG}", finish_reason="stop", model_id="stub")

        with tempfile.TemporaryDirectory() as tmp:
            ep = ModelEndpoint(config_id="stub", model_name="stub", url="http://127.0.0.1", key_env="NONE")
            handle = ModelHandle(ep, StubAdapter(), fingerprint="fp")
            ctx = RunContext(Path(__file__).resolve().parents[1], Path(tmp),
                             options={"attempts": 3, "stop_on_pass": True, "jobs": 1})
            # Patch kind.run_task to return deterministic pass/fail per task
            seen_per_task = {}

            def fake_run(c, entry, record, h):
                tid = record.task.task_id
                seen_per_task[tid] = seen_per_task.get(tid, 0) + 1
                # First task passes on 1st call; second task fails all 3
                is_first = tid == sorted(seen_per_task.keys())[0] or len(seen_per_task) == 1
                return {
                    "benchmark_id": entry["benchmark_id"],
                    "task_id": tid,
                    "model_config_id": h.endpoint.config_id,
                    "passed": True if (is_first and seen_per_task[tid] == 1) else False,
                    "status": "scored",
                }

            from dynbench.benchmarks.base import get_kind
            orig = get_kind("mcq").run_task
            get_kind("mcq").run_task = fake_run
            try:
                report = runner.run(ctx, [handle], ["mmlu_pro"], limit=2)
            finally:
                get_kind("mcq").run_task = orig

            counts = sorted(seen_per_task.values())
            self.assertEqual(counts, [1, 3])
            self.assertEqual(len(report["models"][0]["results"]), 4)
