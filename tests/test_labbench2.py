"""Unit tests for labbench2-upstream fetcher, per-tag official judge routing, and verdict parsing."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.compose import judges
from dynbench.core.io import file_digest

ROOT = Path(__file__).resolve().parents[1]
FETCH_PATH = ROOT / "benchmarks" / "labbench2-upstream" / "fetch.py"


def _load_fetch():
    spec = importlib.util.spec_from_file_location("labbench2_fetch", FETCH_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LabBench2Tests(unittest.TestCase):
    def test_entry_and_judge_template_hashes_match(self):
        catalog = load_catalog(ROOT)
        entry = select(catalog, ["labbench2-upstream"])[0]
        self.assertEqual(entry["task_kind"], "composed")
        self.assertEqual(entry["tasks"], "data/benchmarks/labbench2-upstream/tasks.jsonl")
        source = json.loads((ROOT / "benchmarks" / "labbench2-upstream" / "source.json").read_text(encoding="utf-8"))
        self.assertEqual(entry["data_recipe"]["sha256"], source["tasks_sha256"])

        mod = _load_fetch()
        for rel, expected in (
            ("benchmarks/labbench2-upstream/judge_structured.txt", entry["composition"]["grader"]["template"]["sha256"]),
            ("benchmarks/labbench2-upstream/judge_exact_match.txt", mod.EXACT_MATCH_JUDGE_SHA256),
            ("benchmarks/labbench2-upstream/judge_dbqa2_recall.txt", mod.DBQA2_JUDGE_SHA256),
        ):
            p = ROOT / rel
            self.assertEqual(file_digest(p), expected)
            rendered = p.read_text(encoding="utf-8").format(question="Q", target="T", predicted_answer="P")
            self.assertIn("Q", rendered)
            self.assertIn("T", rendered)
            self.assertIn("P", rendered)

    def test_verdict_json_parsing_matches_upstream_correct_incorrect_unsure(self):
        verdict = {"format": "json", "field": "result", "pass": ["correct"], "fail": ["incorrect", "unsure"]}
        self.assertTrue(judges.parse('{"rationale": "matches ideal", "result": "correct"}', verdict))
        self.assertFalse(judges.parse('{"rationale": "wrong value", "result": "incorrect"}', verdict))
        self.assertFalse(judges.parse('{"rationale": "cannot verify", "result": "unsure"}', verdict))
        self.assertIsNone(judges.parse("not json at all", verdict))

    def test_build_rows_routes_all_three_judge_templates_and_excludes_file_tags(self):
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            self.skipTest("pyarrow not installed")

        mod = _load_fetch()
        sample_rows = [
            {"id": "u1", "tag": "litqa3", "version": "1.0", "question": "Q litqa3?", "ideal": "ciprofloxacin",
             "files": "", "ground_truth": True, "is_opensource": True, "prompt_suffix": ""},
            {"id": "u2", "tag": "figqa2", "version": "1.0", "question": "Q figqa2?", "ideal": "0.42",
             "files": "", "ground_truth": True, "is_opensource": False, "prompt_suffix": ""},
            {"id": "u3", "tag": "dbqa2", "version": "1.0", "question": "Q dbqa2?",
             "ideal": '{"APOE_gc_content": "0.61", "APOC1_gc_content": "0.53"}',
             "files": "", "ground_truth": True, "is_opensource": False, "prompt_suffix": ""},
            {"id": "u4", "tag": "dbqa2", "version": "1.0", "question": "Q dbqa2 other?",
             "ideal": '{"BRCA1_chromosome": "17"}',
             "files": "", "ground_truth": True, "is_opensource": False, "prompt_suffix": ""},
            # File-backed rows that must be dropped
            {"id": "u5", "tag": "seqqa2", "version": "1.0", "question": "Q seq?", "ideal": "ACGT",
             "files": "/seqs/u5/", "ground_truth": True, "is_opensource": True, "prompt_suffix": ""},
            {"id": "u6", "tag": "protocolqa2", "version": "1.0", "question": "Q proto?", "ideal": "step 1",
             "files": "/protocols/u6/", "ground_truth": True, "is_opensource": True, "prompt_suffix": ""},
        ]
        orig_up, orig_txt = mod.EXPECTED_UPSTREAM_ROWS, mod.EXPECTED_TEXT_ROWS
        mod.EXPECTED_UPSTREAM_ROWS, mod.EXPECTED_TEXT_ROWS = len(sample_rows), 4
        try:
            with tempfile.TemporaryDirectory() as td:
                pq_path = Path(td) / "all.parquet"
                pq.write_table(pa.Table.from_pylist(sample_rows), pq_path)
                rows, dropped = mod.build_rows(pq_path)
        finally:
            mod.EXPECTED_UPSTREAM_ROWS, mod.EXPECTED_TEXT_ROWS = orig_up, orig_txt

        self.assertEqual(len(rows), 4)
        self.assertEqual(dropped, {"seqqa2": 1, "protocolqa2": 1})
        by_id = {r["task_id"]: r for r in rows}

        # litqa3 uses default structured judge (no override)
        self.assertNotIn("composition", by_id["labbench2:u1"]["reference"])
        # figqa2 uses exact_match judge override
        self.assertEqual(
            by_id["labbench2:u2"]["reference"]["composition"]["grader"]["template"]["source"],
            mod.EXACT_MATCH_JUDGE_SOURCE,
        )
        # dbqa2 uses dbqa2_recall judge override and renders prose gold control
        self.assertEqual(
            by_id["labbench2:u3"]["reference"]["composition"]["grader"]["template"]["source"],
            mod.DBQA2_JUDGE_SOURCE,
        )
        gold_u3 = by_id["labbench2:u3"]["reference"]["controls"][0]["answer"]
        self.assertIn("0.61", gold_u3)
        self.assertIn("0.53", gold_u3)
        # No raw reference inside payload
        for r in rows:
            self.assertNotIn("reference", r["payload"])


if __name__ == "__main__":
    unittest.main()
