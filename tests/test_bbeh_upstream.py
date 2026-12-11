"""Tests for bbeh-upstream official BBEH grader alignment (google-deepmind/bbeh@80d12ca9)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.compose import graders as G
from dynbench.execution.docker import DockerTask

REPO_ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = REPO_ROOT / "configs" / "benchmarks" / "entries" / "bbeh-upstream.json"


def _record(task_id: str, question: str, answer: str) -> ContainerTaskRecord:
    return ContainerTaskRecord(
        DockerTask(task_id, {"input": question}, source_revision="80d12ca916b7158f22293fcf3144f4d3d854d4be"),
        {"answer": answer},
    )


class BbehEntryContractTests(unittest.TestCase):
    def test_entry_uses_bbeh_grader_with_no_host_needs(self) -> None:
        entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
        catalog = entry["catalog"]
        self.assertEqual(catalog["task_kind"], "composed")
        self.assertEqual(catalog["composition"]["answer"], {"extract": "final-line"})
        self.assertEqual(catalog["composition"]["grader"], {"type": "bbeh"})
        self.assertEqual(catalog.get("host_needs", []), [])
        self.assertNotIn("roles", catalog)

        kind = get_kind("composed")
        kind.check_entry(REPO_ROOT, catalog)
        self.assertFalse(kind.needs_judge(catalog))


class BbehGraderUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.grade = G.GRADERS["bbeh"].grade

    def test_numeric_equivalence_buggy_tables_and_arithmetic(self) -> None:
        positive_cases = [
            ("323", "323.0"),
            ("323.00", "323.0"),
            ("391.40", "391.4"),
            ("6.00", "6.0"),
            ("0.00", "0"),
            ("-10038.0", "-10038"),
            ("9430.00", "9430.0"),
            ("+42", "42"),
            ("1.500", "1.5"),
        ]
        for pred, gold in positive_cases:
            with self.subTest(pred=pred, gold=gold):
                self.assertTrue(self.grade(pred, {"answer": gold}, {}, {})["passed"])

        negative_cases = [
            ("512.00", "539.0"),
            ("234.00", "393.0"),
            ("323.01", "323.0"),
            ("102", "10, 2"),  # comma-separated list must NOT collapse to integer 102
            ("nan", "323.0"),
            ("inf", "+inf"),
            ("inf", "323.0"),
        ]
        for pred, gold in negative_cases:
            with self.subTest(pred=pred, gold=gold):
                self.assertFalse(self.grade(pred, {"answer": gold}, {}, {})["passed"])

    def test_parenthesised_mcq_letters_bidirectional(self) -> None:
        for pred, gold in [
            ("A", "(A)"),
            ("a", "(A)"),
            ("(A)", "A"),
            ("(a)", "A"),
            ("(d)", "(D)"),
            ("D", "(D)"),
            ("The answer is: (B)", "b"),
            ("(C)?", "(C)"),
        ]:
            with self.subTest(pred=pred, gold=gold):
                self.assertTrue(self.grade(pred, {"answer": gold}, {}, {})["passed"])

        for pred, gold in [("B", "(A)"), ("(B)", "A"), ("(AB)", "A"), ("A", "(AB)")]:
            with self.subTest(pred=pred, gold=gold):
                self.assertFalse(self.grade(pred, {"answer": gold}, {}, {})["passed"])

    def test_latex_prefixes_markdown_and_punctuation(self) -> None:
        cases = [
            (r"\boxed{4}", "4"),
            (r"$\boxed{323}$", "323.0"),
            (r"$$\boxed{391.40}$$", "391.4"),
            (r"\boxed{\text{yes}}", "Yes"),
            (r"\texttt{no, no, yes}", "no, no, yes"),
            (r"$\boxed{(A)}$", "A"),
            (r"Ok The final answer is: \boxed{4}.", "4"),
            ("The answer is: **25**\nHere's why.", "25.0"),
            ("Alright! The final answer is: 2, 3, 4", "2,3,4"),
            ("**proved**.", "proved"),
            ("Ambiguous?", "Ambiguous"),
            ("He really cried", "He really cried."),
            ("He really cried.", "He really cried."),
        ]
        for pred, gold in cases:
            with self.subTest(pred=pred, gold=gold):
                self.assertTrue(self.grade(pred, {"answer": gold}, {}, {})["passed"])

    def test_comma_lists_quotes_and_brackets(self) -> None:
        cases = [
            ("0, 1, 0", "0,1,0"),
            ("a,a,b", "A, A, B"),
            ("10,2", "10, 2"),
            ("no,no,yes", "no, no, yes"),
            ("+1,03:38:24", "+1, 03:38:24"),
            ("thursday", "[thursday]"),
            ("[thursday]", "thursday"),
            ("emma, lily", "[emma, lily]"),
            ("['emma', 'lily']", "[emma, lily]"),
            ('["emma", "lily"]', "[emma, lily]"),
            ("Oy abatzi na", "'Oy abatz'i na."),
            ("'Oy abatz'i na.", "'Oy abatz'i na."),
            ("the strangers dog", "the stranger's dog"),
            ("ətkəbox", "[ətkəbox]"),
            ('"proved"', "proved"),
        ]
        for pred, gold in cases:
            with self.subTest(pred=pred, gold=gold):
                self.assertTrue(self.grade(pred, {"answer": gold}, {}, {})["passed"])

        negative_cases = [
            ("yes, no, no", "no, no, yes"),
            ("2, 3, 4", "2,3,5"),
            ("friday", "[thursday]"),
            ("", "proved"),
            (".", "proved"),
            (r"\boxed{}", "4"),
            ("''", "proved"),
        ]
        for pred, gold in negative_cases:
            with self.subTest(pred=pred, gold=gold):
                self.assertFalse(self.grade(pred, {"answer": gold}, {}, {})["passed"])

    def test_hedging_is_rejected(self) -> None:
        hedged_cases = [
            ("323 or 324", "323.0"),
            ("(A) or (B)", "(A)"),
            ("proved or disproved", "proved"),
            ("either yes or no", "Yes"),
            (r"\boxed{3} \lor \boxed{4}", "3"),
        ]
        for pred, gold in hedged_cases:
            with self.subTest(pred=pred, gold=gold):
                out = self.grade(pred, {"answer": gold}, {}, {})
                self.assertFalse(out["passed"])
                self.assertEqual(out.get("equivalence"), "hedged")


class BbehComposedEndToEndTests(unittest.TestCase):
    """End-to-end Composed.grade and Composed.controls covering all 23 BBEH subtask target formats."""

    ALL_23_SUBTASK_SAMPLES = [
        ("bbeh_boardgame_qa-0000", "proved", "FINAL: **Proved**."),
        ("bbeh_boolean_expressions-0000", "(A)", "FINAL: a"),
        ("bbeh_buggy_tables-0005", "323.0", r"FINAL: $\boxed{323}$."),
        ("bbeh_causal_understanding-0000", "Ambiguous", "FINAL: ambiguous."),
        ("bbeh_disambiguation_qa-0000", "(C)", "FINAL: (c)"),
        ("bbeh_dyck_languages-0000", "12", "FINAL: 12.0"),
        ("bbeh_geometric_shapes-0000", "(D)", r"FINAL: \boxed{D}"),
        ("bbeh_hyperbaton-0000", "B", "FINAL: (B)"),
        ("bbeh_linguini-0148", "'Oy abatz'i na.", "FINAL: 'Oy abatz'i na."),
        ("bbeh_movie_recommendation-0000", "(A)", "FINAL: The answer is: (A)."),
        ("bbeh_multistep_arithmetic-0000", "-10882", "FINAL: -10882.0"),
        ("bbeh_nycc-0000", "(B)", "FINAL: b"),
        ("bbeh_object_counting-0000", "1044", r"FINAL: \boxed{1044}"),
        ("bbeh_object_properties-0000", "13", "FINAL: 13.00"),
        ("bbeh_sarc_triples-0000", "0,1,0", "FINAL: 0, 1, 0"),
        ("bbeh_shuffled_objects-0000", "(C)", "FINAL: C"),
        ("bbeh_spatial_reasoning-0000", "African bush elephant", "FINAL: african bush elephant."),
        ("bbeh_sportqa-0000", "A, A, B", "FINAL: a,a,b"),
        ("bbeh_temporal_sequence-0000", "110, 2", "FINAL: 110,2"),
        ("bbeh_time_arithmetic-0000", "[emma, lily]", "FINAL: emma, lily"),
        ("bbeh_web_of_lies-0000", "no, unknown, yes", "FINAL: no,unknown,yes"),
        ("bbeh_word_sorting-0000", "15", "FINAL: 15.0"),
        ("bbeh_zebra_puzzles-0000", "4", r"FINAL: $\boxed{4.0}$"),
    ]

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.kind = get_kind("composed")
        self.ctx = RunContext(self.root, self.root / "state")
        self.entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_all_23_subtask_formats_grade_and_controls(self) -> None:
        self.assertEqual(len({tid.rsplit("-", 1)[0] for tid, _, _ in self.ALL_23_SUBTASK_SAMPLES}), 23)
        records = []
        for tid, gold, reply in self.ALL_23_SUBTASK_SAMPLES:
            rec = _record(tid, "Sample BBEH prompt", gold)
            records.append(rec)
            with self.subTest(task_id=tid):
                graded = self.kind.grade(self.ctx, self.entry, rec, f"Reasoning...\n{reply}")
                self.assertEqual(graded["extraction_status"], "ok")
                self.assertTrue(graded["passed"], f"{tid}: {reply!r} vs {gold!r}")

        # Missing FINAL: line fails cleanly as no_final_answer
        no_final = self.kind.grade(self.ctx, self.entry, records[2], "The answer is 323.")
        self.assertEqual((no_final["extraction_status"], no_final["passed"]), ("no_final_answer", False))

        # Model-free controls (no_answer, gold_answer, wrong_answer, hedged) must pass 100% across all 23 subtasks
        controls = self.kind.controls(self.ctx, self.entry, records)
        self.assertEqual(len(controls), 23 * 4)
        failed = [c for c in controls if not c["ok"]]
        self.assertEqual(failed, [])


if __name__ == "__main__":
    unittest.main()
