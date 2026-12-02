"""LaTeX equivalence, IFEval checkers, image multiple choice and the second batch of upstream slices."""
import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dynbench.adapters.models import api
from dynbench.adapters.models.api import APIModelAdapter
from dynbench.benchmarks import images, runner
from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.benchmarks.catalog import load_catalog
from dynbench.benchmarks.kinds.instructions import CHECKERS, SELF_CHECKS, follows
from dynbench.benchmarks.kinds.judge import parse_verdict
from dynbench.benchmarks.kinds.latex import extract_latex, latex_equal, last_boxed
from dynbench.benchmarks.kinds.rule import extract_final
from dynbench.benchmarks.kinds.vision import image_path
from dynbench.core.config import ModelEndpoint
from dynbench.core.models import TaskSpec
from dynbench.selection.screen import license_class

from test_benchmarks import entry, handle

ROOT = Path(__file__).parents[1]
NEW = ("supergpqa-upstream", "omni-math-upstream", "ifeval-upstream", "mmmu-pro-upstream")
PNG = b"\x89PNG\r\n\x1a\nfake"


class LatexTests(unittest.TestCase):
    def test_equivalence_matches_the_hendrycks_rules(self):
        for a, b in (("\\frac12", "\\frac{1}{2}"), ("0.5", "\\frac{1}{2}"), ("\\dfrac{3}{4}", "3/4"),
                     ("\\left( 3, \\frac{\\pi}{2} \\right)", "(3,\\frac{\\pi}{2})"), ("x = 5", "5"),
                     ("90^\\circ", "90"), ("\\sqrt2", "\\sqrt{2}"), ("10\\%", "10"),
                     ("11111111100", "11,\\! 111,\\! 111,\\! 100"), ("1{,}000", "1000")):
            self.assertTrue(latex_equal(a, b), (a, b))
        for a, b in (("\\frac{1}{3}", "\\frac{1}{2}"), ("59", "5"), (None, "5"), ("1,2,3", "123")):
            self.assertFalse(latex_equal(a, b), (a, b))

    def test_extraction(self):
        self.assertEqual(last_boxed("so $\\boxed{\\frac{1}{2}}$ and"), "\\frac{1}{2}")
        self.assertEqual(extract_latex("work \\boxed{3}\nFINAL: $\\boxed{x^{2}}$"), "x^{2}")
        self.assertEqual(extract_latex("**FINAL:** 12."), "12")
        self.assertEqual(extract_latex("FINAL: \\(12\\)"), "12")
        self.assertEqual(extract_latex("FINAL: \\[x+1\\]."), "x+1")
        self.assertIsNone(extract_latex("no answer"))

    def test_omni_math_controls_pass_on_the_whole_slice(self):
        from types import SimpleNamespace
        e = entry("omni-math-upstream")
        kind = get_kind("math-expr")
        ctx = RunContext(ROOT, Path("/nonexistent"))
        records = kind.load(ROOT, e, 100)
        rows = kind.controls(ctx, e, records)
        self.assertEqual([r for r in rows if not r["ok"]], [])
        self.assertEqual(len(records), 100)
        # Keep the upstream_solution control branch covered via a synthetic record with a worked solution.
        with_sol = SimpleNamespace(task=SimpleNamespace(task_id="math:sol", payload={"question": "Compute 1/2."}),
                                   reference={"answer": "\\frac{1}{2}", "solution": "Clearly $\\boxed{0.5}$."})
        sol_rows = kind.controls(ctx, e, [with_sol])
        self.assertEqual([r for r in sol_rows if not r["ok"]], [])
        self.assertEqual(sum(r["control"] == "upstream_solution" for r in sol_rows), 1)


class InstructionTests(unittest.TestCase):
    def test_self_checks_cover_every_checker(self):
        self.assertEqual({c[0] for c in SELF_CHECKS}, set(CHECKERS))
        for instruction_id, kwargs, good, bad in SELF_CHECKS:
            self.assertTrue(follows(instruction_id, good, "", kwargs), (instruction_id, good))
            self.assertFalse(follows(instruction_id, bad, "", kwargs), (instruction_id, bad))

    def test_slice_kwargs_fit_the_checkers_and_empty_fails(self):
        e = entry("ifeval-upstream")
        kind = get_kind("instruction-following")
        records = kind.load(ROOT, e, 100)
        ctx = RunContext(ROOT, Path("/nonexistent"))
        for record in records:
            graded = kind.grade(ctx, e, record, "An answer.")  # TypeError here means a kwargs name drifted
            self.assertEqual(graded["instructions_total"], len(record.reference["instruction_id_list"]))
        self.assertTrue(all(r["ok"] for r in kind.controls(ctx, e, records)))


class ImageChoiceTests(unittest.TestCase):
    def record(self):
        kind = get_kind("mcq-image")
        e = entry("mmmu-pro-upstream")
        return kind, e, kind.load(ROOT, e, 1)[0]

    def test_question_labels_images_and_prompt_hash_covers_them(self):
        kind, e, record = self.record()
        question = kind.question(record.task.payload)
        self.assertNotIn("<image ", question)
        self.assertIn("\nA. ", question)
        self.assertFalse(kind.leaks(record, question))

    def test_send_attaches_pinned_images_and_refuses_changed_bytes(self):
        kind = get_kind("mcq-image")
        image = {"sha256": hashlib.sha256(PNG).hexdigest(), "format": "png", "label": 1}
        payload = {"question": "What is in <image 1>?", "options": ["cat", "dog"], "images": [image],
                   "upstream_id": "test_x_1"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "t.jsonl").write_text(json.dumps({"task_id": "x:1", "benchmark_id": "x", "source_revision": "r",
                                                      "payload": payload, "reference": {"answer": "B"}}) + "\n")
            e = {"benchmark_id": "x", "provenance": "upstream", "tasks": "t.jsonl", "revision": "r"}
            record = kind.load(root, e, 1)[0]
            ctx = RunContext(root, root / "state")
            missing = kind.controls(ctx, e, [record])
            self.assertFalse(missing[-1]["ok"])
            path = image_path(ctx.state_dir, image)
            path.parent.mkdir(parents=True)
            path.write_bytes(PNG)
            model = handle(["FINAL: B"])
            row = kind.run_task(ctx, e, record, model)
            self.assertTrue(row["passed"])
            self.assertEqual(row["input_image_sha256"], [image["sha256"]])
            parts = json.loads(model.adapter.calls[0])[0]["content"]
            self.assertEqual([p["type"] for p in parts], ["text", "text", "image_url"])
            self.assertIn("[image 1]", parts[0]["text"])
            self.assertEqual(parts[2]["image_url"]["url"], "data:image/png;base64," + base64.b64encode(PNG).decode())
            self.assertTrue(all(r["ok"] for r in kind.controls(ctx, e, [record])))
            path.write_bytes(PNG + b"x")
            with self.assertRaisesRegex(ValueError, "changed on disk"):
                kind.image_bytes(ctx, record)

    def test_image_parts_in_each_protocol(self):
        parts = [{"type": "text", "text": "Q"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
        bodies = {}
        for protocol in ("openai_compatible", "openai_responses", "anthropic_messages"):
            endpoint = ModelEndpoint("x", "m", protocol, url="https://example.invalid", auth="none")
            with mock.patch.object(api, "post_json", lambda url, headers, body, **kw: bodies.setdefault(protocol, body)):
                try:
                    APIModelAdapter(endpoint).chat([{"role": "user", "content": parts}], TaskSpec(max_output_tokens=8))
                except Exception:  # the fake reply is not a valid response; only the request body matters
                    pass
        self.assertEqual(bodies["openai_compatible"]["messages"][0]["content"], parts)
        self.assertEqual(bodies["openai_responses"]["input"][0]["content"][1], {"type": "input_image", "image_url": "data:image/png;base64,AAAA"})
        self.assertEqual(bodies["anthropic_messages"]["messages"][0]["content"][1]["source"],
                         {"type": "base64", "media_type": "image/png", "data": "AAAA"})


class SliceTests(unittest.TestCase):
    def test_new_slices_validate_and_match_their_sources(self):
        catalog = load_catalog(ROOT)
        entries = [entry(b) for b in NEW]
        self.assertTrue(all("default" not in e["tags"] for e in entries))
        checked = entries + [entry("mmlu_pro-upstream")]
        report = runner.validate(ROOT, catalog, checked, limit=1000)
        for row in report["benchmarks"]:
            source = json.loads((ROOT / entry(row["benchmark_id"])["source"]).read_text())
            self.assertEqual((row["tasks"], row["tasks_sha256"]), (source["task_count"], source["tasks_sha256"]))

    def test_rule_controls_on_new_text_slices(self):
        ctx = RunContext(ROOT, Path("/nonexistent"))
        for benchmark_id in ("supergpqa-upstream", "omni-math-upstream", "mmlu_pro-upstream"):
            e = entry(benchmark_id)
            kind = get_kind(e["task_kind"])
            self.assertTrue(all(r["ok"] for r in kind.controls(ctx, e, kind.load(ROOT, e, 1))))

    def test_code_slice_keeps_tests_private_and_numpy_grader_pinned(self):
        e = entry("humaneval")
        kind = get_kind("code")
        for record in kind.load(ROOT, e, 100):
            self.assertTrue({"prompt", "entry_point"} <= set(record.task.payload))
            self.assertNotIn("test", record.task.payload)
            self.assertIn("test", record.reference)
        self.assertEqual(get_kind("code-numpy").requirements(ROOT, {})["images"],
                         ["dynbench/python-code-grader-numpy:lock"])

    def test_lock_tag_resolves_through_the_build_lock_only(self):
        name = "python-code-grader-numpy"
        pinned = f"dynbench/{name}@sha256:" + "d" * 64
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(images, "image_present", return_value=True):
            state = Path(tmp)
            with self.assertRaises(ValueError):
                images.resolve_image(images.NUMPY_GRADER, ROOT, state)
            digest = images.context_digest(ROOT / images.IMAGE_CONTEXTS[name])
            images.lock_path(state).write_text(json.dumps({name: {"image": pinned, "context_sha256": digest}}))
            self.assertEqual(images.resolve_image(images.NUMPY_GRADER, ROOT, state), (pinned, "local-build-lock"))


class SymbolicEquivalenceTests(unittest.TestCase):
    def test_equivalent_forms_pass_and_wrong_answers_fail(self):
        from dynbench.benchmarks.kinds.latex import symbolic_equal
        # hmmt-feb2026:9, answered by a real model: string rules said "different"
        self.assertTrue(symbolic_equal("50(1 - \\frac{1}{2^{101} - 1})", "\\frac{100(2^{100}-1)}{2^{101}-1}"))
        self.assertTrue(symbolic_equal("\\frac{7}{2}", "3.5"))
        self.assertFalse(symbolic_equal("\\frac{7}{2}", "\\frac{7}{3}"))
        self.assertFalse(symbolic_equal("420261", "4202619"))


def _hedge_record(gold, question="Find the value."):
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
        grade = lambda text, gold: kind.grade(None, None, _hedge_record(gold), text)["passed"]  # noqa: E731
        self.assertFalse(grade(r"FINAL: 3\text{ or }31415926535897932384626433832795028841971", "3"))
        self.assertFalse(grade("FINAL: 1 或 42", "1"))
        self.assertFalse(grade("FINAL: 1 or 42", "1"))
        self.assertTrue(grade(r"FINAL: \frac{6}{2}", "3"))
        self.assertTrue(grade(r"FINAL: \text{orange}", r"\text{orange}"))
        # a stray percent fails, except where the question asks for a percent (MATH convention)
        self.assertFalse(grade(r"FINAL: 1\%", "1"))
        self.assertTrue(kind.grade(None, None, _hedge_record("10", "What percent of the class passed?"), r"FINAL: 10\%")["passed"])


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
