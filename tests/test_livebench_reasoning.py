"""livebench-reasoning kind: ported LiveBench scorers, hash-pinned materialisation, controls (no network)."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.benchmarks.kinds import livebench
from dynbench.benchmarks.kinds.livebench import evaluator_for, score_answer

from test_benchmarks import entry, handle

ROOT = Path(__file__).parents[1]
ZEBRA_Q = ("There are 3 people ... answer the following questions:\nAt what position is the person who hikes?\n"
           "What job does the chef have?\nThink step by step ... <solution>answer1, answer2, ...</solution>")


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class ScorerTests(unittest.TestCase):
    """Cases follow the upstream scorers at LiveBench@1d1006a (a 80k-input differential run matched them exactly)."""

    def test_dispatch_follows_the_release_date(self):
        self.assertEqual(evaluator_for("zebra_puzzle", "2024-06-24"), "zebra_puzzle_old")
        self.assertEqual(evaluator_for("zebra_puzzle", "2024-11-25"), "zebra_puzzle")
        self.assertEqual(evaluator_for("spatial", "2024-07-26"), "spatial")
        with self.assertRaises(ValueError):
            evaluator_for("sudoku", "2025-01-01")

    def test_zebra_partial_credit_and_think_blocks(self):
        gold = "1, filmmaking, police-officer"
        self.assertEqual(score_answer("zebra_puzzle", gold, "<solution>1, filmmaking, police officer</solution>")[0], 1)
        self.assertEqual(score_answer("zebra_puzzle", gold, "<solution>1, filmmaking, chef</solution>")[0], (0 + 2 / 3) / 2)
        self.assertEqual(score_answer("zebra_puzzle", gold, "\\boxed{1, filmmaking, police-officer}")[0], 1)
        self.assertEqual(score_answer("zebra_puzzle", gold,
                                      "<think><solution>1, filmmaking, police-officer</solution></think> no idea")[0], 0)

    def test_old_zebra_web_of_lies_spatial(self):
        self.assertEqual(score_answer("zebra_puzzle_old", "thriller movies", "so ***thriller***")[0], 1)
        self.assertEqual(score_answer("zebra_puzzle_old", "3", "***three***")[0], 0)  # upstream maps digits to words only
        self.assertEqual(score_answer("zebra_puzzle_old", "three", "***3***")[0], 1)
        self.assertEqual(score_answer("web_of_lies_v2", "yes, no, yes", "**Yes**, **no**, **yes**.")[0], 1)
        self.assertEqual(score_answer("web_of_lies_v2", "yes, no, yes", "final: no, no, yes")[0], 0)
        self.assertEqual(score_answer("spatial", "3", "**three** pieces")[0], 1)
        self.assertEqual(score_answer("spatial", "triangle", "**a triangle**")[0], 1)
        self.assertEqual(score_answer("spatial", "triangle", "**an equilateral triangle**")[0], 0)  # too long upstream
        self.assertEqual(score_answer("spatial", "3", "**4**")[0], 0)

    def test_scorer_exception_scores_zero(self):
        # Upstream (play_a_match_gt) catches any scorer exception, records eval_error and scores 0.
        def broken(ground_truth, llm_answer):
            raise AssertionError("bad box")
        with mock.patch.dict(livebench.SCORERS, {"spatial": broken}):
            self.assertEqual(score_answer("spatial", "3", "**3**"), (0, "AssertionError"))


class KindTests(unittest.TestCase):
    def setUp(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        self.tmp = Path(tempfile.mkdtemp())
        rows = [{"question_id": "q1", "turns": [ZEBRA_Q], "ground_truth": "2, chef"},
                {"question_id": "q2", "turns": ["Is it? put your answer in **bold** (for example, **yes, no, yes**)."],
                 "ground_truth": "no, no, yes"}]
        parquet = self.tmp / "test.parquet"
        pq.write_table(pa.Table.from_pylist(rows), parquet)
        digest = hashlib.sha256(parquet.read_bytes()).hexdigest()
        (self.tmp / "state" / "cache" / "hf").mkdir(parents=True)
        (self.tmp / "state" / "cache" / "hf" / f"{digest}.parquet").write_bytes(parquet.read_bytes())
        bench = self.tmp / "benchmarks" / "lb"
        bench.mkdir(parents=True)
        tasks = [{"task_id": f"t/{r['question_id']}", "benchmark_id": "lb", "source_revision": "rev",
                  "payload": {"question_id": r["question_id"]},
                  "reference": {"evaluator": ev, "sha256": {"question": sha(r["turns"][0]),
                                                            "ground_truth": sha(r["ground_truth"])}}}
                 for r, ev in zip(rows, ("zebra_puzzle", "web_of_lies_v2"))]
        (bench / "tasks.jsonl").write_text("".join(json.dumps(t) + "\n" for t in tasks))
        (bench / "source.json").write_text(json.dumps({"dataset": "https://example.invalid/d", "revision": "rev",
                                                       "file": "test.parquet", "sha256": digest}))
        self.entry = {"benchmark_id": "lb", "task_kind": "livebench-reasoning", "provenance": "upstream",
                      "tasks": "benchmarks/lb/tasks.jsonl", "source": "benchmarks/lb/source.json"}
        self.kind = get_kind("livebench-reasoning")
        self.ctx = RunContext(self.tmp, self.tmp / "state")
        self.records = self.kind.load(self.tmp, self.entry, 10)

    def test_committed_tasks_hold_no_upstream_text(self):
        self.kind.check_entry(self.tmp, self.entry)
        for record in self.records:
            self.assertNotIn("question", record.task.payload)
            self.assertNotIn("ground_truth", record.reference)

    def test_controls_and_prepare(self):
        rows = self.kind.controls(self.ctx, self.entry, self.records)
        self.assertEqual([r for r in rows if not r["ok"]], [])
        self.assertIn("one_field_wrong", {r["control"] for r in rows})
        self.assertEqual(self.kind.prepare(self.ctx, self.entry, self.records)["materialized"], 2)

    def test_run_task_sends_the_upstream_question_and_grades(self):
        model = handle(["reasoning...\n<solution>2, chef</solution>"])
        row = self.kind.run_task(self.ctx, self.entry, self.records[0], model)
        self.assertEqual(model.adapter.calls, [ZEBRA_Q])
        self.assertTrue(row["passed"])
        self.assertEqual(row["upstream_score"], 1)
        self.assertNotIn(ZEBRA_Q, json.dumps(row))
        partial = self.kind.run_task(self.ctx, self.entry, self.records[0], handle(["<solution>2, cook</solution>"]))
        self.assertFalse(partial["passed"])
        self.assertEqual(partial["upstream_score"], 0.25)

    def test_tampered_upstream_is_refused(self):
        record = self.records[0]
        bad = type(record)(record.task, {**record.reference, "sha256": {"question": "0" * 64, "ground_truth": "0"}})
        with self.assertRaises(ValueError):
            self.kind.materialized(self.ctx, self.entry, bad)

    def test_composite_gold_in_the_question_is_a_leak(self):
        full = self.kind.materialized(self.ctx, self.entry, self.records[0])
        self.assertFalse(self.kind.leaks(full, "the answer is 2, chef"))  # 12 characters or fewer: not checked
        long_gold = type(full)(full.task, {**full.reference, "ground_truth": "1, filmmaking, chef"})
        self.assertTrue(self.kind.leaks(long_gold, "... 1, filmmaking, chef ..."))


class CatalogEntryTests(unittest.TestCase):
    def test_entry_loads_and_is_hash_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench = root / "benchmarks" / "lb-synth"
            bench.mkdir(parents=True)
            tasks = [{"task_id": f"lb/q{i}", "benchmark_id": "lb-synth", "source_revision": "a" * 40,
                      "payload": {"question_id": f"q{i}", "task": task_name},
                      "reference": {"evaluator": ev, "sha256": {"question": sha(f"Q{i}"), "ground_truth": sha(f"A{i}")}}}
                     for i, (task_name, ev) in enumerate((("zebra_puzzle", "zebra_puzzle"),
                                                          ("web_of_lies_v2", "web_of_lies_v2"),
                                                          ("spatial", "spatial")))]
            (bench / "tasks.jsonl").write_text("".join(json.dumps(t) + "\n" for t in tasks))
            (bench / "source.json").write_text(json.dumps({"dataset": "https://huggingface.co/datasets/livebench/reasoning",
                                                           "revision": "a" * 40, "file": "data/test.parquet",
                                                           "sha256": "b" * 64}))
            e = {"benchmark_id": "lb-synth", "task_kind": "livebench-reasoning", "provenance": "upstream",
                 "tasks": "benchmarks/lb-synth/tasks.jsonl", "source": "benchmarks/lb-synth/source.json"}
            kind = get_kind(e["task_kind"])
            kind.check_entry(root, e)
            records = kind.load(root, e, 1000)
        self.assertEqual(len(records), 3)
        self.assertTrue(all(set(r.task.payload) >= {"question_id", "task"} and "question" not in r.task.payload
                            for r in records))


if __name__ == "__main__":
    unittest.main()
