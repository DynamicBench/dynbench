"""Hedged, prefixed and over-precise answers found by the 2026-11-20 dispatch round (MMLU, BBQ, MGSM, IMO-AnswerBench,
ArXivMath, TruthfulQA, AA-LCR audits). Each must be graded as what it is, never as the gold it happens to start with."""
import unittest
from types import SimpleNamespace

from dynbench.benchmarks.base import get_kind
from dynbench.benchmarks.kinds.judge import parse_verdict
from dynbench.benchmarks.kinds.rule import extract_final
from dynbench.selection.screen import license_class


def record(gold, question="Find the value."):
    return SimpleNamespace(reference={"answer": gold}, task=SimpleNamespace(task_id="t", payload={"question": question}))


class MultipleChoice(unittest.TestCase):
    def test_one_letter_only(self):
        for text, want in [("FINAL: B", "B"), ("FINAL: **B**", "B"), ("FINAL: (C)", "C"), ("FINAL: B. Paris", "B"),
                           ("final: b", "B"), ("FINAL: (B) A large dog", "B"), ("FINAL: I think C", "C")]:
            self.assertEqual(extract_final("mcq", text), want, text)
        for text in ["FINAL: B or A", "FINAL: A or B", "FINAL: A, C", "FINAL: A and C", "no final line"]:
            self.assertIsNone(extract_final("mcq", text), text)


class IntegerMath(unittest.TestCase):
    def test_one_integer_only(self):
        for text, want in [("FINAL: 18", "18"), ("FINAL: $1,000", "1000"), ("FINAL: 18 cents", "18"),
                           ("FINAL: 18.0", "18"), ("FINAL: **42**", "42"), ("FINAL: -7.", "-7")]:
            self.assertEqual(extract_final("math", text), want, text)
        self.assertEqual(extract_final("math", "FINAL: 18.5"), "18.5")   # never equals an integer gold
        self.assertIsNone(extract_final("math", "FINAL: 18 or 19"))


class MathExpression(unittest.TestCase):
    def test_hedges_fail_and_equivalents_pass(self):
        kind = get_kind("math-expr")
        grade = lambda text, gold: kind.grade(None, None, record(gold), text)["passed"]  # noqa: E731
        self.assertFalse(grade(r"FINAL: 3\text{ or }31415926535897932384626433832795028841971", "3"))
        self.assertFalse(grade("FINAL: 1 或 42", "1"))
        self.assertFalse(grade("FINAL: 1 or 42", "1"))
        self.assertTrue(grade(r"FINAL: \frac{6}{2}", "3"))
        self.assertTrue(grade(r"FINAL: \text{orange}", r"\text{orange}"))
        # a stray percent fails, except where the question asks for a percent (MATH convention)
        self.assertFalse(grade(r"FINAL: 1\%", "1"))
        self.assertTrue(kind.grade(None, None, record("10", "What percent of the class passed?"), r"FINAL: 10\%")["passed"])


class JudgeVerdicts(unittest.TestCase):
    def test_only_a_clear_verdict_counts(self):
        for text, want in [("A", "A"), ("B", "B"), ("(B)", "B"), ("**A**", "A"), ("Grade: B", "B"),
                           ("Answer: B", "B"), ("B: INCORRECT", "B"), ("CORRECT", "A"), ("not_attempted", "C"),
                           ('{"verdict": "CORRECT"}', "A"), ('{"verdict": "INCORRECT"}', "B")]:
            self.assertEqual(parse_verdict(text), want, text)
        # The upstream parser read the first two as A (CORRECT) and the JSON INCORRECT as C.
        for text in ["The answer is B", "B: NOT correct, A is wrong", "A: INCORRECT", "", '{"x": 1}']:
            self.assertIsNone(parse_verdict(text), text)


class Licenses(unittest.TestCase):
    def test_cdla_permissive(self):
        self.assertEqual(license_class("CDLA-Permissive-2.0"), "permissive")
        self.assertEqual(license_class("CDLA-Sharing-1.0"), "unknown")


if __name__ == "__main__":
    unittest.main()
