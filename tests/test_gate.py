import json
import shutil
import tempfile
import unittest
from pathlib import Path

from dynbench.benchmarks.base import RunContext
from dynbench.benchmarks.certify import RECORDS_DIR, certify, fingerprint
from dynbench.benchmarks.gate import affected, record_problems, run

from test_certify import repo

ENTRIES = [
    {"benchmark_id": "a-upstream", "task_kind": "math", "tasks": "benchmarks/a/tasks.jsonl", "source": "benchmarks/a/source.json"},
    {"benchmark_id": "b-upstream", "task_kind": "mcq", "tasks": "benchmarks/b/tasks.jsonl"},
    {"benchmark_id": "c-upstream", "task_kind": "math", "tasks": "benchmarks/c/tasks.jsonl"},
]
MODULES = {"math": "rule.py", "mcq": "rule.py", "judge-qa": "judge.py"}


def passing(record: dict) -> dict:
    """An offline certify report turned into what a real run with --models would record."""
    checks = [{**c, "status": "pass"} if c["check"] == "smoke" else c for c in record["checks"]]
    return {**record, "status": "pass", "skipped": [], "checks": checks}


class AffectedTests(unittest.TestCase):
    def test_entry_task_folder_and_record_changes_need_a_record(self):
        rows = affected(["configs/benchmarks/entries/a-upstream.json", "benchmarks/b/tasks.jsonl",
                         "configs/benchmarks/certified/c-upstream.json", "docs/x.md"], ENTRIES, MODULES)
        self.assertEqual(sorted(rows), ["a-upstream", "b-upstream", "c-upstream"])
        self.assertTrue(all(r["record_required"] for r in rows.values()))

    def test_kind_code_rechecks_its_benchmarks_without_new_records(self):
        rows = affected(["src/dynbench/benchmarks/kinds/rule.py"], ENTRIES, MODULES)
        self.assertEqual(sorted(rows), ["a-upstream", "b-upstream", "c-upstream"])
        self.assertFalse(any(r["record_required"] for r in rows.values()))
        self.assertEqual(affected(["src/dynbench/benchmarks/kinds/judge.py"], ENTRIES, MODULES), {})

    def test_removed_benchmarks_are_not_checked(self):
        self.assertEqual(affected(["configs/benchmarks/entries/gone.json"], ENTRIES, MODULES), {})


class RecordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.root = repo(self.dir, "mmlu_pro-upstream")

    def tearDown(self):
        self.tmp.cleanup()

    def offline(self):
        return certify(self.root, RunContext(self.root, self.dir / "state"), "mmlu_pro-upstream")

    def test_certify_reports_a_fingerprint_and_how_it_ran(self):
        report = self.offline()
        self.assertEqual(set(report["fingerprint"]), {"entry", "tasks", "source"})
        self.assertEqual(report["run"]["models"], [])
        self.assertIsNone(report["run"]["judge"])

    def test_record_needs_smoke_current_files_and_controls(self):
        current = fingerprint(self.root, "mmlu_pro-upstream")
        offline = self.offline()
        self.assertIn("no certify record", record_problems(None, "mmlu_pro-upstream", current, "none")[0])
        self.assertTrue(any("smoke is skipped" in p for p in record_problems(offline, "mmlu_pro-upstream", current, "none")))
        self.assertEqual(record_problems(passing(offline), "mmlu_pro-upstream", current, "none"), [])
        with (self.root / "benchmarks/mmlu-pro-upstream/tasks.jsonl").open("a") as stream:
            stream.write("\n")
        stale = record_problems(passing(offline), "mmlu_pro-upstream", fingerprint(self.root, "mmlu_pro-upstream"), "none")
        self.assertEqual(stale, ["record is stale: tasks changed since it was made; certify again"])

    def test_skipped_controls_pass_only_for_desktop(self):
        record = passing(self.offline())
        record["checks"] = [{**c, "status": "skipped"} if c["check"] == "controls" else c for c in record["checks"]]
        current = record["fingerprint"]
        self.assertEqual(record_problems(record, "mmlu_pro-upstream", current, "desktop-vm"), [])
        self.assertIn("pass --judge", record_problems(record, "mmlu_pro-upstream", current, "model-judge")[0])

    def test_gate_accepts_a_current_record_and_rejects_a_missing_one(self):
        state = self.dir / "state"
        self.assertFalse(run(self.root, state, ids=["mmlu_pro-upstream"])["ok"])
        path = self.root / RECORDS_DIR / "mmlu_pro-upstream.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(passing(self.offline())))
        report = run(self.root, state, ids=["mmlu_pro-upstream"])
        self.assertTrue(report["ok"], report)


if __name__ == "__main__":
    unittest.main()
