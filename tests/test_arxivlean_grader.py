"""Unit tests for arxivlean-upstream fetch and Lean 4.34.1 + Comparator grader."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _load_module(rel_path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GRADER = _load_module("benchmarks/arxivlean-upstream/grader.py", "arxivlean_grader")
FETCH = _load_module("benchmarks/arxivlean-upstream/fetch.py", "arxivlean_fetch")

SAMPLE_FORMAL = (
    "import Mathlib\n\n"
    "def arxivleanConjecture : Prop :=\n"
    "  ∀ n : ℕ, n + 0 = n"
)


class ArXivLeanGraderTests(unittest.TestCase):
    def test_lean_tokens_masks_nested_comments_and_strings(self):
        masked = GRADER.lean_tokens('/- nested /- sorry -/ x -/\n-- axiom foo\n#check "native_decide"')
        self.assertNotIn("sorry", masked)
        self.assertNotIn("axiom", masked)
        self.assertNotIn("native_decide", masked)
        with self.assertRaises(ValueError):
            GRADER.lean_tokens("/- unterminated")

    def test_validate_statement_accepts_closed_conjecture_and_rejects_unsafe(self):
        GRADER.validate_statement(SAMPLE_FORMAL)
        for bad in (
            "import Mathlib\naxiom x : False\ndef arxivleanConjecture : Prop := False",
            "import Mathlib\ndef arxivleanConjecture : Prop := by sorry",
            "import Mathlib\nvariable (n : ℕ)\ndef arxivleanConjecture : Prop := n = n",
            "import Challenge\ndef arxivleanConjecture : Prop := True",
            "import Mathlib\ndef arxivleanConjecture : Prop := True\ntheorem arxivlean_proof : True := by trivial",
        ):
            with self.assertRaises(ValueError):
                GRADER.validate_statement(bad)

    def test_submission_code_and_verdict(self):
        code = f"{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := by\n  intro n; rfl"
        self.assertEqual(GRADER.submission_code(f"Here is the proof:\n```lean\n{code}\n```").strip(), code)
        self.assertEqual(GRADER.submission_verdict(code), "prove")
        disproof = f"{SAMPLE_FORMAL}\n\ntheorem arxivlean_disproof : Not arxivleanConjecture := by\n  intro h; exact h"
        self.assertEqual(GRADER.submission_verdict(disproof), "disprove")
        with self.assertRaises(ValueError):
            GRADER.submission_code("```lean\nfoo\n```\n```lean\nbar\n```")
        for bad in (
            "theorem arxivlean_or : Or P (Not P) := Classical.em P",
            "-- theorem arxivlean_proof : True := by trivial",
            "theorem arxivlean_proof : True := by trivial\ntheorem arxivlean_disproof : False := by sorry",
        ):
            with self.assertRaises(ValueError):
                GRADER.submission_verdict(bad)

    def test_target_statement_negates_whole_closed_conjecture(self):
        neg = GRADER.target_statement(SAMPLE_FORMAL, "disprove")
        self.assertIn("theorem arxivlean_disproof : Not arxivleanConjecture := by\n  sorry", neg)
        pos = GRADER.target_statement(SAMPLE_FORMAL, "prove")
        self.assertIn("theorem arxivlean_proof : arxivleanConjecture := by\n  sorry", pos)

    def test_grade_rejects_forbidden_tokens_before_comparator(self):
        with patch.object(GRADER, "runtime_identity", return_value=GRADER.EXPECTED_RUNTIME_IDENTITY):
            with patch.object(GRADER, "_run_comparator", side_effect=AssertionError("must not invoke comparator")):
                for body in ("by sorry", "by admit", "by native_decide"):
                    sub = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := {body}\n```"
                    res = GRADER.grade(sub, {"formal_statement": SAMPLE_FORMAL}, {})
                    self.assertIs(res["passed"], False)
                    self.assertEqual(res["detail"]["status"], "rejected")

    def test_grade_positive_and_disproof_via_comparator(self):
        with patch.object(GRADER, "runtime_identity", return_value=GRADER.EXPECTED_RUNTIME_IDENTITY):
            with patch.object(GRADER, "_run_comparator", return_value=("verified", "")) as mock_cmp:
                sub = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := by\n  intro n; rfl\n```"
                res = GRADER.grade(sub, {"formal_statement": SAMPLE_FORMAL}, {})
                self.assertIs(res["passed"], True)
                self.assertEqual(res["score"], 1.0)
                self.assertEqual(res["detail"], {"status": "verified", "verdict": "prove"})
                self.assertEqual(mock_cmp.call_args.args[2], "arxivlean_proof")

            with patch.object(GRADER, "_run_comparator", return_value=("verified", "")) as mock_cmp:
                sub = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_disproof : Not arxivleanConjecture := by\n  intro h; exact h\n```"
                res = GRADER.grade(sub, {"formal_statement": SAMPLE_FORMAL}, {})
                self.assertIs(res["passed"], True)
                self.assertEqual(res["detail"], {"status": "verified", "verdict": "disprove"})
                self.assertEqual(mock_cmp.call_args.args[2], "arxivlean_disproof")

    def test_grade_runtime_mismatch_or_unavailable_is_unscored(self):
        bad_id = {**GRADER.EXPECTED_RUNTIME_IDENTITY, "mathlib_revision": "0" * 40}
        with patch.object(GRADER, "runtime_identity", return_value=bad_id):
            sub = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := by\n  intro n; rfl\n```"
            res = GRADER.grade(sub, {"formal_statement": SAMPLE_FORMAL}, {})
            self.assertIsNone(res["passed"])
            self.assertEqual(res["detail"]["status"], "unverified")

        with patch.object(GRADER, "runtime_identity", return_value=GRADER.EXPECTED_RUNTIME_IDENTITY):
            with patch.object(GRADER, "_run_comparator", return_value=("unverified", "Comparator timed out")):
                sub = f"```lean\n{SAMPLE_FORMAL}\n\ntheorem arxivlean_proof : arxivleanConjecture := by\n  intro n; rfl\n```"
                res = GRADER.grade(sub, {"formal_statement": SAMPLE_FORMAL}, {})
                self.assertIsNone(res["passed"])
                self.assertIn("timed out", res["error"])

    def test_fetch_controls_shape(self):
        controls = FETCH._controls_for(SAMPLE_FORMAL)
        names = [c["name"] for c in controls]
        self.assertEqual(names, ["sorry_proof", "axiom_cheat", "excluded_middle", "changed_definition"])
        self.assertTrue(all(c["expected"] is False for c in controls))


if __name__ == "__main__":
    unittest.main()
