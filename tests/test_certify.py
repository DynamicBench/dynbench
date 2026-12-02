import json
import shutil
import tempfile
import unittest
from pathlib import Path

from dynbench.benchmarks.base import RunContext
from dynbench.benchmarks.certify import certify

ROOT = Path(__file__).parents[1]


def repo(tmp: Path, *ids: str) -> Path:
    """A minimal checkout holding only the given benchmarks (entry files, task folders, source registry)."""
    root = tmp / "repo"
    (root / "configs/benchmarks/entries").mkdir(parents=True)
    shutil.copy(ROOT / "configs/benchmarks/catalog.json", root / "configs/benchmarks/catalog.json")
    (root / "configs/sources.json").write_text(json.dumps({"schema_version": 1, "sources": []}))
    for bid in ids:
        body = json.loads((ROOT / f"configs/benchmarks/entries/{bid}.json").read_text())
        (root / f"configs/benchmarks/entries/{bid}.json").write_text(json.dumps(body))
        folder = body["catalog"]["tasks"].split("/")[1]
        shutil.copytree(ROOT / "benchmarks" / folder, root / "benchmarks" / folder)
    return root


class CertifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_certify(self, root, bid, **kw):
        return certify(root, RunContext(root, self.dir / "state"), bid, **kw)

    def checks(self, report):
        return {c["check"]: c["status"] for c in report["checks"]}

    def test_a_good_rule_benchmark_passes_every_offline_check(self):
        root = repo(self.dir, "mmlu_pro-upstream")
        report = self.run_certify(root, "mmlu_pro-upstream")
        self.assertEqual(report["status"], "pass-with-skips")
        self.assertEqual(report["skipped"], ["smoke"])
        self.assertEqual(self.checks(report)["controls"], "pass")
        validate = next(c for c in report["checks"] if c["check"] == "validate")
        self.assertEqual(validate["detail"], 100)  # every task, not default_limit

    def test_tampered_tasks_untracked_upstream_and_missing_entry_fail(self):
        root = repo(self.dir, "mmlu_pro-upstream")
        path = root / "configs/benchmarks/entries/mmlu_pro-upstream.json"
        body = json.loads(path.read_text())
        path.write_text(json.dumps({**body, "upstream": None}))
        with (root / "benchmarks/mmlu-pro-upstream/tasks.jsonl").open("a") as stream:
            stream.write("\n")  # changes the hash recorded in source.json
        report = self.run_certify(root, "mmlu_pro-upstream")
        self.assertEqual(report["status"], "fail")
        self.assertEqual(set(report["failed"]), {"files", "upstream"})
        self.assertEqual(self.run_certify(root, "no-such-benchmark")["failed"], ["entry", "catalog"])

    def test_judge_kind_without_judge_skips_controls_instead_of_passing(self):
        root = repo(self.dir, "simpleqa-upstream")
        shutil.copy(ROOT / "benchmarks/simpleqa-upstream/grader_template.txt",
                    root / "benchmarks/simpleqa-upstream/grader_template.txt")
        report = self.run_certify(root, "simpleqa-upstream")
        self.assertEqual(self.checks(report)["controls"], "skipped")
        self.assertIn("controls", report["skipped"])

    def test_a_grader_that_accepts_a_wrong_gold_fails_controls(self):
        root = repo(self.dir, "mmlu_pro-upstream")
        tasks = root / "benchmarks/mmlu-pro-upstream/tasks.jsonl"
        rows = [json.loads(l) for l in tasks.read_text().splitlines()]
        rows[0]["reference"]["answer"] = "not a letter"
        tasks.write_text("".join(json.dumps(r) + "\n" for r in rows))
        report = self.run_certify(root, "mmlu_pro-upstream")
        self.assertEqual(self.checks(report)["controls"], "fail")


if __name__ == "__main__":
    unittest.main()
