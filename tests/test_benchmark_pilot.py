import json
import subprocess
import sys
import unittest
from pathlib import Path


class BenchmarkPilotTests(unittest.TestCase):
    def test_catalog_validates_three_benchmarks(self):
        root = Path(__file__).parents[1]
        completed = subprocess.run([sys.executable, "scripts/ci/validate_benchmark_pilot.py"], cwd=root,
                                   check=True, capture_output=True, text=True)
        report = json.loads(completed.stdout)
        self.assertEqual(len(report["benchmarks"]), 3)
        self.assertEqual({row["benchmark_id"] for row in report["benchmarks"]}, {"mmlu_pro", "humaneval", "humaneval-mini"})
        self.assertEqual({row["tasks"] for row in report["benchmarks"]}, {2})
        self.assertEqual(len({row["harness_id"] for row in report["benchmarks"]}), 3)


if __name__ == "__main__":
    unittest.main()
