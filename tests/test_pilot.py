import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.benchmarks import pilot
from dynbench.cli.main import parser

ROOT = Path(__file__).parents[1]


class PilotTests(unittest.TestCase):
    def test_catalog_marks_kind_and_provenance(self):
        report = pilot.validate(ROOT)
        ids = {row["benchmark_id"] for row in report["benchmarks"]}
        self.assertTrue({"mmlu_pro", "humaneval", "humaneval-mini"} <= ids)
        self.assertEqual(report["paid_requests"], 0)
        self.assertIn("upstream", {row["provenance"] for row in report["benchmarks"]})

    def test_extract_final(self):
        from dynbench.execution.docker import _SAFE_RUN_ID
        for task_id in ("mbpp:sanitized:11", "HumanEval/0", "mmlu_pro:test:2848", "x" * 300):
            self.assertRegex(pilot.run_id("pilot-real", "20261030T000000", "deepseek-flash", task_id), _SAFE_RUN_ID)
        self.assertEqual(pilot.extract_final("mcq", "reasoning\nFINAL: **c**"), "C")
        self.assertEqual(pilot.extract_final("math", "FINAL: 1\nfix\nFINAL: $1,234"), "1234")
        self.assertIsNone(pilot.extract_final("math", "the answer is 7"))

    def test_reference_leak_detection(self):
        record = pilot.load_records(ROOT, {"benchmark_id": "humaneval", "tasks": "registry/benchmarks/data/humaneval.jsonl",
                                           "source": "registry/benchmarks/humaneval.json"}, 1)[0]
        self.assertFalse(pilot._leaks(record, record.task.payload["prompt"]))
        self.assertTrue(pilot._leaks(record, record.task.payload["prompt"] + record.reference["test"]))

    def test_lock_wins_only_when_context_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            image = "dynbench/python-code-grader@sha256:" + "1" * 64
            ctx = pilot.context_digest(ROOT / pilot.IMAGE_CONTEXTS["python-code-grader"])
            pilot.lock_path(state).write_text(json.dumps({"python-code-grader": {"image": image, "context_sha256": ctx}}))
            with mock.patch.object(pilot, "_image_present", return_value=True):
                self.assertEqual(pilot.resolve_image(pilot.DEFAULT_GRADER, ROOT, state), (image, "local-build-lock"))
                pilot.lock_path(state).write_text(json.dumps({"python-code-grader": {"image": image, "context_sha256": "0"}}))
                self.assertEqual(pilot.resolve_image(pilot.DEFAULT_GRADER, ROOT, state), (pilot.DEFAULT_GRADER, "config-pinned"))
            with mock.patch.object(pilot, "_image_present", return_value=False):
                with self.assertRaises(ValueError):
                    pilot.resolve_image(pilot.DEFAULT_GRADER, ROOT, state)

    def test_cli_requires_explicit_model_config(self):
        with self.assertRaises(SystemExit):
            parser().parse_args(["pilot", "real", "--models", "deepseek-flash"])
        args = parser().parse_args(["pilot", "real", "--config", "x.toml", "--models", "deepseek-flash"])
        self.assertEqual((args.limit, args.max_output_tokens), (1, 2048))

    def test_examples_ship_a_usable_deepseek_entry(self):
        from dynbench.core.config import load_config
        model = load_config(ROOT / "configs/examples/models.example.toml", ["deepseek-flash"])[0]
        self.assertEqual(model.key_env, "DEEPSEEK_API_KEY")
        self.assertIn("DEEPSEEK_API_KEY=", (ROOT / ".env.example").read_text())


class BenchmarkPilotTests(unittest.TestCase):
    def test_catalog_validates_three_benchmarks(self):
        completed = subprocess.run([sys.executable, "scripts/ci/validate_benchmark_pilot.py"], cwd=ROOT,
                                   check=True, capture_output=True, text=True)
        report = json.loads(completed.stdout)
        self.assertEqual(len(report["benchmarks"]), 3)
        self.assertEqual({row["benchmark_id"] for row in report["benchmarks"]}, {"mmlu_pro", "humaneval", "humaneval-mini"})
        self.assertEqual({row["tasks"] for row in report["benchmarks"]}, {2})
        self.assertEqual(len({row["harness_id"] for row in report["benchmarks"]}), 3)


if __name__ == "__main__":
    unittest.main()
