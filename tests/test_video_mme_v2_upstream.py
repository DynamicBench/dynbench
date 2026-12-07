"""Offline unit tests for video-mme-v2-upstream fetcher, A-H MCQ grader, anti-cheat, and group ratings."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path

from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.core.io import file_digest

ROOT = Path(__file__).resolve().parents[1]
FETCH_PATH = ROOT / "benchmarks" / "video-mme-v2-upstream" / "fetch.py"
GRADER_PATH = ROOT / "benchmarks" / "video-mme-v2-upstream" / "grader.py"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class VideoMMEv2UpstreamTests(unittest.TestCase):
    def test_entry_source_hashes_and_pointer_only_compliance(self):
        catalog = load_catalog(ROOT)
        entry = select(catalog, ["video-mme-v2-upstream"])[0]
        self.assertEqual(entry["task_kind"], "composed")
        self.assertEqual(entry["tasks"], "data/benchmarks/video-mme-v2-upstream/tasks.jsonl")
        self.assertNotIn("t0-probe", entry["tags"])
        self.assertNotIn("roles", entry)
        self.assertFalse((ROOT / "benchmarks" / "video-mme-v2-upstream" / "tasks.jsonl").exists())

        source = json.loads(
            (ROOT / "benchmarks" / "video-mme-v2-upstream" / "source.json").read_text(encoding="utf-8")
        )
        self.assertEqual(entry["data_recipe"]["sha256"], source["tasks_sha256"])
        self.assertEqual(entry["composition"]["grader"]["script"]["sha256"], file_digest(GRADER_PATH))
        self.assertEqual(source["grader_sha256"], file_digest(GRADER_PATH))
        self.assertEqual(source["tasks_count"], 3200)
        self.assertEqual(source["video_archive_count"], 40)
        self.assertEqual(source["video_count"], 800)
        self.assertEqual(source["dropped_rows"], 0)
        self.assertEqual(sum(source["by_group_type"].values()), 3200)
        self.assertEqual(sum(source["by_level"].values()), 3200)

    def test_grader_valid_formats_and_anti_hedging(self):
        grader = _load_mod("videommev2_grader", GRADER_PATH)
        ref = {"answer": "F", "valid_letters": ["A", "B", "C", "D", "E", "F", "G", "H"]}

        for good in (
            "F",
            "f",
            "F.",
            "(F)",
            "[F]",
            "**F**",
            "F. Chinese.",
            "F) Chinese.",
            "F: Chinese.",
            "Final Answer: F",
            "Final Answer: (F)",
            "The best answer is F.",
            "The correct answer is **F**",
            "Answer: F",
            "Option: F",
            r"\boxed{F}",
            "Some reasoning here.\nFinal Answer: F",
        ):
            res = grader.grade(good, ref, {})
            self.assertTrue(res["passed"], f"expected pass for {good!r}: {res}")
            self.assertEqual(res["score"], 1.0)

        for wrong_or_hedged in (
            "A",
            "H",
            "F or G",
            "either F or G",
            "between F and G",
            "maybe F",
            "possibly F",
            "F/G",
            "F, G",
            "F and G",
            "F G",
            "F 或 G",
            r"F \lor G",
            "I",
            "Z",
            "",
            "   \n  ",
        ):
            res = grader.grade(wrong_or_hedged, ref, {})
            self.assertFalse(res["passed"], f"expected fail for {wrong_or_hedged!r}: {res}")
            self.assertEqual(res["score"], 0.0)

    def test_grader_malformed_and_oversized_inputs_never_raise(self):
        grader = _load_mod("videommev2_grader", GRADER_PATH)
        ref = {"answer": "C", "valid_letters": ["A", "B", "C", "D", "E", "F", "G", "H"]}

        for bad in (
            None,
            12345,
            ["C"],
            {"answer": "C"},
            "\x00C",
            "C" * (grader.MAX_ANSWER_CHARS + 100),
        ):
            res = grader.grade(bad, ref, {})
            self.assertIs(res["passed"], False, f"expected deterministic False for {type(bad).__name__}")
            self.assertEqual(res["score"], 0.0)

        # Invalid/corrupt reference must also return deterministic False rather than crashing.
        self.assertIs(grader.grade("C", {}, {})["passed"], False)
        self.assertIs(grader.grade("C", {"answer": "Z"}, {})["passed"], False)

    def test_upstream_group_rating_helpers(self):
        grader = _load_mod("videommev2_grader", GRADER_PATH)
        self.assertAlmostEqual(grader.cal_relevance_rating([1, 0, 1, 0]), 25.0)
        self.assertAlmostEqual(grader.cal_relevance_rating([1, 1, 1, 1]), 100.0)
        self.assertAlmostEqual(grader.cal_logic_rating([1, 1, 0, 1], "[1,2,3,4]"), 25.0)
        self.assertAlmostEqual(grader.cal_logic_rating([1, 0, 1, 0], "[1,[2,3],4]"), 100.0 * 4 / 12)
        self.assertAlmostEqual(grader.cal_logic_rating([0, 1, 0, 0], "[[1,2],3,4]"), 100.0 / 10)

    def test_fetch_archive_mapping_and_security_guards(self):
        fetch = _load_mod("videommev2_fetch", FETCH_PATH)
        self.assertEqual(len(fetch.VIDEO_ZIP_SHA256), 40)

        src1, sha1, mem1 = fetch.video_archive_for_id("001")
        self.assertTrue(src1.endswith("/videos/001.zip"))
        self.assertEqual(sha1, fetch.VIDEO_ZIP_SHA256["001.zip"])
        self.assertEqual(mem1, "001.mp4")

        src20, _, mem20 = fetch.video_archive_for_id("020")
        self.assertTrue(src20.endswith("/videos/001.zip"))
        self.assertEqual(mem20, "020.mp4")

        src21, _, mem21 = fetch.video_archive_for_id("021")
        self.assertTrue(src21.endswith("/videos/002.zip"))
        self.assertEqual(mem21, "021.mp4")

        src800, sha800, mem800 = fetch.video_archive_for_id("800")
        self.assertTrue(src800.endswith("/videos/040.zip"))
        self.assertEqual(sha800, fetch.VIDEO_ZIP_SHA256["040.zip"])
        self.assertEqual(mem800, "800.mp4")

        for unsafe in ("000", "801", "../001", "001.mp4", "abc", "001/002"):
            with self.assertRaises(ValueError):
                fetch.video_archive_for_id(unsafe)

        # Verify HTTPS downgrade block and Authorization stripping on cross-host redirect.
        handler = fetch._NoDowngradeRedirect()
        req = urllib.request.Request(
            "https://huggingface.co/datasets/MME-Benchmarks/Video-MME-v2/resolve/main/test.parquet",
            headers={"Authorization": "Bearer secret-token"},
        )
        with self.assertRaises(RuntimeError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://evil.example/test.parquet")
        redirected = handler.redirect_request(
            req, None, 302, "Found", {}, "https://cdn.example.com/blob"
        )
        self.assertIsNotNone(redirected)
        self.assertFalse(redirected.has_header("Authorization"))

    def test_fetch_build_rows_formats_prompts_and_passes_controls(self):
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            self.skipTest("pyarrow not installed")

        fetch = _load_mod("videommev2_fetch", FETCH_PATH)
        grader = _load_mod("videommev2_grader", GRADER_PATH)
        sample = [
            {
                "video_id": "082",
                "url": "https://www.youtube.com/watch?v=jF__b2pV94E",
                "group_type": "logic",
                "group_structure": "[1,2,3,4]",
                "question_id": "082-1",
                "question": "What is the length of segment AB?",
                "options": "A. 2.\nB. 8.\nC. 6.\nD. 7.\nE. 3.\nF. 1.\nG. 5.\nH. 4.",
                "answer": "H",
                "level": "1",
                "second_head": "Frame-Only",
                "third_head": "Visual Recognition",
            },
            {
                "video_id": "085",
                "url": "https://www.youtube.com/watch?v=example",
                "group_type": "relevance",
                "group_structure": "[1,2,3,4]",
                "question_id": "085-1",
                "question": "What happened next?",
                "options": "A. Opt1.\nB. Opt2.\nC. Opt3.\nD. Opt4.\nE. Opt5.\nF. Opt6.\nG. Opt7.\nH. Opt8.",
                "answer": "C",
                "level": "3",
                "second_head": "Physical World Reasoning",
                "third_head": "Action Prediction",
            },
        ]
        orig = fetch.PARQUET_SPEC["expected_rows"]
        fetch.PARQUET_SPEC["expected_rows"] = len(sample)
        try:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "test.parquet"
                pq.write_table(pa.Table.from_pylist(sample), p)
                rows = fetch.build_rows(p)
        finally:
            fetch.PARQUET_SPEC["expected_rows"] = orig

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["task_id"], "video-mme-v2:082-1")
        self.assertEqual(rows[0]["payload"]["_assets"]["video"]["member"], "082.mp4")
        self.assertTrue(rows[0]["payload"]["_assets"]["video"]["source"].endswith("/videos/005.zip"))
        self.assertIn(fetch.WO_SUB_PROMPT, rows[0]["payload"]["prompt"])
        self.assertIn(fetch.INSTRUCT_PROMPT, rows[0]["payload"]["prompt"])

        for row in rows:
            for ctrl in row["reference"]["controls"]:
                res = grader.grade(ctrl["answer"], row["reference"], row["payload"])
                self.assertEqual(res["passed"], ctrl["expected"], f"{row['task_id']} {ctrl['name']}: {res}")


if __name__ == "__main__":
    unittest.main()
