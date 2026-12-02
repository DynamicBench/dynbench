from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from dynbench.adapters.benchmarks.mmlu_pro import load_suite
from dynbench.core.io import canonical, digest, write_json
from dynbench.core.models import ProblemRevision
from dynbench.graders.imported_choice import align_row, parse_explicit_answer, score_imported
from dynbench.submissions.archives import fetch_archives, load_catalog, read_result_rows, verify_archive
from dynbench.submissions.history import EvidenceLedger, export_history, historical_summary, import_history, inspect_evidence


def task(index=1, options=("one", "two", "three"), answer="B"):
    return ProblemRevision(f"mmlu_pro:test:{index}", str(index), "mmlu_pro", "a" * 40,
                           f"Authored fixture question {index}", options, answer, "math", "test fixture")


def row_for(problem, prediction="A"):
    return {"question_id": int(problem.upstream_id), "question": problem.question, "options": list(problem.options),
            "answer": problem.answer, "answer_index": ord(problem.answer) - 65, "category": problem.category,
            "pred": prediction, "model_outputs": f"Authored private output. The answer is ({prediction})."}


def suite_file(root: Path, tasks):
    body = {"schema_version": 1, "extractor_version": "authored_fixture/v1",
            "source": {"benchmark_id": "mmlu_pro", "dataset": "https://example.org/authored-fixture",
                       "revision": "a" * 40, "sha256": "b" * 64, "split": "test"},
            "selection": {"actual_size": len(tasks), "category_counts": {"math": len(tasks)}},
            "tasks": [asdict(problem) for problem in tasks]}
    path = root / "suite.json"
    write_json(path, {"snapshot_id": "fixture-" + digest(body)[:16], "content_hash": digest(body), **body})
    return path


def artifact(root, artifact_id, rows):
    path = root / f"{artifact_id}.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr("results/math_result.json", json.dumps(rows))
        archive.writestr("results/summary.json", json.dumps({"accuracy": 1.0}))
        archive.writestr("__MACOSX/._math_result.json", b"not JSON")
    body = path.read_bytes()
    return {"artifact_id": artifact_id, "declared_model": f"fixture-{artifact_id}", "family": "test",
            "path": f"eval_results/{artifact_id}.zip", "size": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "git_blob_sha1": hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest(),
            "identity_status": "upstream_declared_unverified", "shot_count_claim": 5,
            "generation_protocol_status": "partial", "generation_protocol_hash": None,
            "inference_executed_at": None}


def catalog_file(root, artifacts):
    path = root / "catalog.json"
    write_json(path, {"schema_version": 1, "benchmark_id": "mmlu_pro",
                      "repository": "https://github.com/TIGER-AI-Lab/MMLU-Pro",
                      "repository_commit": "a" * 40, "available_result_packages": 48, "artifacts": artifacts})
    return path


class ImportedChoiceTests(unittest.TestCase):
    def test_same_id_with_changed_question_is_not_a_failure(self):
        problem = task()
        row = {**row_for(problem), "question": "Changed question"}
        alignment = align_row(row, problem)
        self.assertEqual(alignment["status"], "question_changed")
        self.assertIsNone(score_imported(row, problem, alignment).passed)

    def test_corrected_reference_is_quarantined(self):
        problem = task()
        row = {**row_for(problem), "answer": "A", "answer_index": 0}
        alignment = align_row(row, problem)
        self.assertEqual(alignment["status"], "reference_changed")
        self.assertIsNone(score_imported(row, problem, alignment).passed)

    def test_option_reorder_maps_prediction_and_reference(self):
        problem = task()
        row = {**row_for(problem, "A"), "options": ["two", "one", "three"], "answer": "A", "answer_index": 0}
        alignment = align_row(row, problem)
        self.assertEqual(alignment["mode"], "option_order_mapped")
        self.assertTrue(score_imported(row, problem, alignment).passed)

    def test_removed_na_preserves_original_option_index(self):
        problem = task(options=("one", "N/A", "two"), answer="C")
        row = {**row_for(problem, "B"), "options": ["one", "two"], "answer": "B", "answer_index": 1}
        alignment = align_row(row, problem)
        score = score_imported(row, problem, alignment)
        self.assertEqual(alignment["mode"], "na_padding_removed")
        self.assertTrue(score.passed)
        self.assertEqual(score.evidence["mapped_answer"], "C")

    def test_generated_text_schema_is_supported(self):
        problem = task()
        row = row_for(problem)
        row["generated_text"] = row.pop("model_outputs")
        self.assertFalse(score_imported(row, problem, align_row(row, problem)).passed)

    def test_conflicting_raw_fields_are_unscored(self):
        problem = task()
        row = {**row_for(problem), "generated_text": "The answer is (B)."}
        score = score_imported(row, problem, align_row(row, problem))
        self.assertIsNone(score.passed)
        self.assertEqual(score.evidence["reason"], "conflicting_raw_output_fields")

    def test_missing_output_or_disagreeing_prediction_is_not_failure(self):
        problem = task()
        for row in ({**row_for(problem), "model_outputs": None}, {**row_for(problem), "pred": "B"}):
            self.assertIsNone(score_imported(row, problem, align_row(row, problem)).passed)

    def test_no_last_letter_fallback_or_conflicting_answers(self):
        for text in ("I considered A, B and C", "The answer is (A).\nThe answer is (B).", "The answer is (Z)."):
            self.assertIsNone(parse_explicit_answer(text, 3)[0])
        self.assertEqual(parse_explicit_answer("**The answer is (B).**", 3)[0], "B")

    def test_article_a_is_not_option_a(self):
        for text in ("The answer is a combination of several factors.", "Answer: a difficult issue."):
            self.assertIsNone(parse_explicit_answer(text, 3)[0])


class ArchiveTests(unittest.TestCase):
    def test_mac_metadata_and_summary_are_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            entry = artifact(root, "one", [row_for(task())])
            rows, audit = read_result_rows(root / "one.zip")
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(audit["ignored_members"]), 2)
            verify_archive(root / "one.zip", entry)

    def test_tampered_archive_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            entry = artifact(root, "one", [row_for(task())])
            with (root / "one.zip").open("ab") as stream:
                stream.write(b"changed")
            with self.assertRaisesRegex(ValueError, "SHA256"):
                verify_archive(root / "one.zip", entry)

    def test_archive_is_never_extracted_and_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.zip"
            with ZipFile(path, "w") as archive:
                archive.writestr("../../escape.json", "[]")
            with self.assertRaisesRegex(ValueError, "Unsafe"):
                read_result_rows(path)

    def test_uncompressed_limit_is_enforced(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            artifact(root, "one", [row_for(task())])
            with patch("dynbench.submissions.archives.MAX_ENTRY", 4):
                with self.assertRaisesRegex(ValueError, "size limit"):
                    read_result_rows(root / "one.zip")

    def test_cached_fetch_makes_no_network_call(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = catalog_file(root, [artifact(root, "one", [row_for(task())])])
            with patch("urllib.request.urlopen") as request:
                self.assertTrue(fetch_archives(load_catalog(path), root)[0]["cached"])
                request.assert_not_called()


class HistoryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.tasks = [task(index) for index in range(1, 5)]
        self.suite = suite_file(self.root, self.tasks)
        # Task 1: both fail. Task 2: one succeeds. Task 3: missing second model.
        # Task 4: same ID but changed question in second model.
        first = [row_for(problem) for problem in self.tasks]
        second = [row_for(self.tasks[0]), row_for(self.tasks[1], "B"),
                  {**row_for(self.tasks[3]), "question": "changed"}]
        self.catalog = catalog_file(self.root, [artifact(self.root, "first", first), artifact(self.root, "second", second)])

    def tearDown(self):
        self.temp.cleanup()

    def import_fixture(self):
        return import_history(self.root, self.catalog, self.suite, self.root)

    def test_common_failures_exclude_success_missing_and_changed_tasks(self):
        import_id, reused = self.import_fixture()
        self.assertFalse(reused)
        summary, common, observations = historical_summary(self.root, import_id)
        self.assertEqual([problem.problem_id for problem in common], ["mmlu_pro:test:1"])
        self.assertEqual(summary["incomplete_failure_count"], 2)
        self.assertEqual(summary["official_sota_fail"]["actual_size"], 0)
        self.assertEqual(summary["evolution_events"], [])
        self.assertFalse(summary["generation_protocols_comparable"])

    def test_repeat_import_preserves_records_and_repairs_private_files(self):
        import_id, _ = self.import_fixture()
        (self.root / "imports" / import_id / "suite.json").unlink()
        self.assertEqual(self.import_fixture(), (import_id, True))
        self.assertTrue((self.root / "imports" / import_id / "suite.json").exists())
        ledger = EvidenceLedger(self.root / "state.sqlite")
        try:
            self.assertEqual(ledger.db.execute("SELECT count(*) FROM historical_attempts").fetchone()[0], 7)
            self.assertEqual(ledger.db.execute("SELECT count(*) FROM historical_scores").fetchone()[0], 7)
        finally:
            ledger.close()

    def test_export_has_no_answers_or_raw_outputs_and_retest_suite_loads(self):
        import_id, _ = self.import_fixture()
        result = export_history(self.root, import_id, self.root / "public", retest_limit=10)
        self.assertEqual(result["retest_size"], 1)
        suite, tasks = load_suite(Path(result["retest_suite"]))
        self.assertEqual(tasks[0].problem_id, "mmlu_pro:test:1")
        for file in (self.root / "public").iterdir():
            text = file.read_text()
            for private in ("Authored private output", "Authored fixture question", '"answer"', '"source_row"', '"model_outputs"'):
                self.assertNotIn(private, text)
        self.assertIn("Authored fixture question", Path(result["private_candidates"]).read_text())
        summary = json.loads(Path(result["public_summary"]).read_text())
        export_hash = summary.pop("export_hash")
        self.assertEqual(digest(summary), export_hash)

    def test_duplicate_records_cannot_complete_panel(self):
        duplicate = [row_for(self.tasks[0]), row_for(self.tasks[0])]
        self.catalog = catalog_file(self.root, [artifact(self.root, "first", duplicate)])
        import_id, _ = self.import_fixture()
        summary, common, _ = historical_summary(self.root, import_id)
        self.assertEqual(common, [])
        self.assertEqual(summary["artifacts"][0]["reason_counts"]["duplicate_question_records"], 2)

    def test_invalid_second_archive_rolls_back_database_import(self):
        with ZipFile(self.root / "invalid.zip", "w") as archive:
            archive.writestr("result.json", "not json")
        body = (self.root / "invalid.zip").read_bytes()
        first = json.loads(self.catalog.read_text())["artifacts"][0]
        bad = {**first, "artifact_id": "invalid", "path": "eval_results/invalid.zip", "size": len(body),
               "sha256": hashlib.sha256(body).hexdigest(),
               "git_blob_sha1": hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()}
        self.catalog = catalog_file(self.root, [first, bad])
        with self.assertRaisesRegex(ValueError, "Invalid result"):
            self.import_fixture()
        ledger = EvidenceLedger(self.root / "state.sqlite")
        try:
            self.assertEqual(ledger.db.execute("SELECT count(*) FROM historical_imports").fetchone()[0], 0)
            self.assertEqual(ledger.db.execute("SELECT count(*) FROM historical_attempts").fetchone()[0], 0)
        finally:
            ledger.close()

    def test_empty_pool_does_not_create_unrunnable_empty_suite(self):
        self.catalog = catalog_file(self.root, [artifact(self.root, "first", [row_for(self.tasks[0], "B")])])
        import_id, _ = self.import_fixture()
        result = export_history(self.root, import_id, self.root / "public")
        self.assertEqual(result["common_failure_candidates"], 0)
        self.assertIsNone(result["retest_suite"])

    def test_evidence_inspection_keeps_original_prediction_and_new_score_separate(self):
        import_id, _ = self.import_fixture()
        summary, common, observations = historical_summary(self.root, import_id)
        observed = observations["mmlu_pro:test:1"]["first"]
        self.assertEqual(observed["mapped_answer"], "A")
        result = inspect_evidence(self.root, observed["evidence_id"])
        inspected = json.loads(Path(result["private_output"]).read_text())
        self.assertEqual(inspected["attempt"]["source_row"]["pred"], "A")
        self.assertFalse(inspected["scores"][0]["passed"])
        self.assertIn("Authored private output", inspected["attempt"]["source_row"]["model_outputs"])
        self.assertEqual(Path(result["private_output"]).parent, self.root / "review")


if __name__ == "__main__":
    unittest.main()
