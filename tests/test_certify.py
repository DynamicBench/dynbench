import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dynbench.benchmarks.base import RunContext
from dynbench.benchmarks.certify import RECORDS_DIR, certify, fingerprint
from dynbench.benchmarks.gate import affected, record_problems, run

ROOT = Path(__file__).parents[1]


def repo(tmp: Path, *ids: str) -> Path:
    """A minimal checkout holding only the given benchmarks (entry files, task folders, source registry)."""
    root = tmp / "repo"
    (root / "configs/benchmarks/entries").mkdir(parents=True)
    shutil.copy(ROOT / "configs/benchmarks/catalog.json", root / "configs/benchmarks/catalog.json")
    (root / "configs/sources.json").write_text(json.dumps({"schema_version": 1, "sources": []}))
    for bid in ids:
        body = json.loads((ROOT / f"configs/benchmarks/entries/{bid}.json").read_text())
        body.pop("unlisted_fixture", None)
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
    def test_shared_grader_rechecks_composed_entries_and_preserves_record_requirements(self):
        entries = [*ENTRIES, {"benchmark_id": "composed-a", "task_kind": "composed"},
                   {"benchmark_id": "composed-b", "task_kind": "composed"}]
        path = "src/dynbench/compose/graders.py"
        rows = affected([path, "configs/benchmarks/entries/composed-a.json"], entries, MODULES)
        self.assertEqual(set(rows), {"composed-a", "composed-b"})
        self.assertTrue(rows["composed-a"]["record_required"])
        self.assertEqual(rows["composed-b"], {"reasons": [path], "record_required": False})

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

    def test_shared_change_checks_pins_and_record_for_unmaterialized_tasks(self):
        bid = "mmlu_pro-upstream"
        entry_path = self.root / f"configs/benchmarks/entries/{bid}.json"
        body = json.loads(entry_path.read_text())
        entry = body["catalog"]
        task_sha = self.offline()["fingerprint"]["tasks"]
        entry["data_recipe"] = {"script": "fetch.py", "sha256": task_sha}
        (self.root / "fetch.py").write_text("raise AssertionError('unexpected pull')")
        entry_path.write_text(json.dumps(body))
        record = passing(self.offline())
        (self.root / entry["tasks"]).unlink()
        record_path = self.root / RECORDS_DIR / f"{bid}.json"
        record_path.parent.mkdir(parents=True)
        with patch("dynbench.benchmarks.gate.changed_paths", return_value=["src/dynbench/benchmarks/kinds/rule.py"]), \
                patch("dynbench.core.data.ensure_tasks", side_effect=AssertionError("unexpected pull")):
            self.assertFalse(run(self.root, self.dir / "state")["ok"])
            record_path.write_text(json.dumps(record))
            report = run(self.root, self.dir / "state")
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["benchmarks"][0]["offline"]["needs_data_pull"])
            self.assertIn("controls", report["benchmarks"][0]["offline"]["skipped"])
            (self.root / "fetch.py").unlink()
            self.assertFalse(run(self.root, self.dir / "state")["ok"])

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
