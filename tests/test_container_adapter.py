import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from dynbench.adapters.benchmarks.container import ContainerBenchmarkAdapter


class ContainerAdapterTests(unittest.TestCase):
    def test_loader_keeps_reference_out_of_model_task(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.jsonl"
            path.write_text(json.dumps({"task_id": "code-1", "benchmark_id": "humaneval-mini",
                                        "source_revision": "v1", "payload": {"prompt": "return 1"},
                                        "reference": {"tests": ["assert f()==1"]}}) + "\n")
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            records = ContainerBenchmarkAdapter().load(path, benchmark_id="humaneval-mini",
                                                       revision="v1", expected_sha256=sha)
            self.assertEqual(records[0].model_task().payload, {"prompt": "return 1"})
            self.assertEqual(records[0].reference["tests"], ["assert f()==1"])

    def test_loader_rejects_revision_and_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.jsonl"
            row = {"task_id": "x", "payload": {}}
            path.write_text(json.dumps(row) + "\n" + json.dumps(row) + "\n")
            with self.assertRaises(ValueError):
                ContainerBenchmarkAdapter().load(path, benchmark_id="b", revision="r")

    def test_checked_in_humaneval_snapshot_has_expected_coverage(self):
        path = Path(__file__).parents[1] / "registry/benchmarks/data/humaneval.jsonl"
        records = ContainerBenchmarkAdapter().load(path, benchmark_id="humaneval",
                                                    revision="openai-human-eval-master-data-v1", limit=164)
        self.assertEqual(len(records), 164)
        self.assertNotIn("canonical_solution", records[0].task.payload)
        self.assertIn("test", records[0].reference)


if __name__ == "__main__":
    unittest.main()
