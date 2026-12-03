"""Offline unit tests for vsi-bench-upstream fetcher, MCA exact-match, and official MRA:.5:.95:.05 grader."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.core.io import file_digest

ROOT = Path(__file__).resolve().parents[1]
FETCH_PATH = ROOT / "benchmarks" / "vsi-bench-upstream" / "fetch.py"
GRADER_PATH = ROOT / "benchmarks" / "vsi-bench-upstream" / "grader.py"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class VSIBenchUpstreamTests(unittest.TestCase):
    def test_entry_source_hashes_and_pointer_only_compliance(self):
        catalog = load_catalog(ROOT)
        entry = select(catalog, ["vsi-bench-upstream"])[0]
        self.assertEqual(entry["task_kind"], "composed")
        self.assertEqual(entry["tasks"], "data/benchmarks/vsi-bench-upstream/tasks.jsonl")
        self.assertNotIn("t0-probe", entry["tags"])
        self.assertNotIn("roles", entry)
        self.assertFalse((ROOT / "benchmarks" / "vsi-bench-upstream" / "tasks.jsonl").exists())

        source = json.loads((ROOT / "benchmarks" / "vsi-bench-upstream" / "source.json").read_text(encoding="utf-8"))
        self.assertEqual(entry["data_recipe"]["sha256"], source["tasks_sha256"])
        self.assertEqual(entry["composition"]["grader"]["script"]["sha256"], file_digest(GRADER_PATH))
        self.assertEqual(source["grader_sha256"], file_digest(GRADER_PATH))
        self.assertEqual(source["tasks_count"], 5130)
        self.assertEqual(source["debiased_count"] + source["pruned_count"], 5130)

    def test_grader_mcq_exact_and_anti_hedge(self):
        grader = _load_mod("vsibench_grader", GRADER_PATH)
        ref = {"answer": "B", "answer_type": "mcq", "valid_letters": ["A", "B", "C", "D"]}
        self.assertTrue(grader.grade("B", ref, {})["passed"])
        self.assertTrue(grader.grade("B. back-left", ref, {})["passed"])
        self.assertTrue(grader.grade("Answer: (b)", ref, {})["passed"])
        self.assertFalse(grader.grade("A", ref, {})["passed"])
        self.assertFalse(grader.grade("A or B", ref, {})["passed"])
        self.assertFalse(grader.grade("", ref, {})["passed"])

    def test_grader_na_official_mra_thresholds(self):
        grader = _load_mod("vsibench_grader", GRADER_PATH)
        ref = {"answer": "10.0", "answer_type": "na"}

        # Exact match -> 10/10 thresholds -> MRA 1.0 -> pass
        r_exact = grader.grade("10", ref, {})
        self.assertTrue(r_exact["passed"])
        self.assertEqual(r_exact["score"], 1.0)

        # 20% relative error (12.0 vs 10.0) -> passes 0.50..0.80 (7/10 thresholds) -> MRA 0.7 -> pass
        r_20 = grader.grade("12.0", ref, {})
        self.assertTrue(r_20["passed"])
        self.assertAlmostEqual(r_20["score"], 0.7, places=6)

        # 35% relative error (13.5 vs 10.0) -> passes 0.50, 0.55, 0.60, 0.65 (4/10 thresholds) -> MRA 0.4 -> fail
        r_35 = grader.grade("13.5", ref, {})
        self.assertFalse(r_35["passed"])
        self.assertAlmostEqual(r_35["score"], 0.4, places=6)

        # >50% relative error -> MRA 0.0 -> fail
        r_far = grader.grade("25", ref, {})
        self.assertFalse(r_far["passed"])
        self.assertEqual(r_far["score"], 0.0)

        # Hedged / multi-number / empty -> fail
        self.assertFalse(grader.grade("10 or 12", ref, {})["passed"])
        self.assertFalse(grader.grade("between 9 and 11", ref, {})["passed"])
        self.assertFalse(grader.grade("", ref, {})["passed"])

    def test_fetch_build_rows_formats_mca_and_na_prompts_and_controls(self):
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            self.skipTest("pyarrow not installed")

        fetch = _load_mod("vsibench_fetch", FETCH_PATH)
        grader = _load_mod("vsibench_grader", GRADER_PATH)
        sample = [
            {
                "id": 1506, "dataset": "scannetpp", "scene_name": "7b6477cb95",
                "question_type": "object_rel_direction_medium",
                "question": "Is the door left, right, or back?",
                "options": ["A. back", "B. right", "C. left"],
                "ground_truth": "A", "pruned": False,
            },
            {
                "id": 1598, "dataset": "scannetpp", "scene_name": "7b6477cb95",
                "question_type": "object_abs_distance",
                "question": "What is the distance in meters?",
                "options": None,
                "ground_truth": "542.0", "pruned": True,
            },
        ]
        orig = fetch.EXPECTED_TOTAL_ROWS
        fetch.EXPECTED_TOTAL_ROWS = len(sample)
        try:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "sample.parquet"
                pq.write_table(pa.Table.from_pylist(sample), p)
                rows = fetch.build_rows([p])
        finally:
            fetch.EXPECTED_TOTAL_ROWS = orig

        self.assertEqual(len(rows), 2)
        mca_row, na_row = rows[0], rows[1]
        self.assertIn("Options:\nA. back", mca_row["payload"]["prompt"])
        self.assertNotIn("Options:", na_row["payload"]["prompt"])
        self.assertIn(fetch.NA_POST_PROMPT, na_row["payload"]["prompt"])

        # Every supplied control (including large integer gold=542.0) must match expected verdict
        for row in rows:
            for ctrl in row["reference"]["controls"]:
                res = grader.grade(ctrl["answer"], row["reference"], row["payload"])
                self.assertEqual(res["passed"], ctrl["expected"], f"{row['task_id']} {ctrl['name']}: {res}")


if __name__ == "__main__":
    unittest.main()
