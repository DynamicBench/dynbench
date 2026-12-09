"""Offline unit tests for intphys2-upstream pointer-only fetcher, zero-leak schema, and deterministic yes/no grading."""
from __future__ import annotations

import csv
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.compose import graders as G
from dynbench.compose import media as M

ROOT = Path(__file__).resolve().parents[1]
FETCH_PATH = ROOT / "benchmarks" / "intphys2-upstream" / "fetch.py"


def _load_fetch():
    spec = importlib.util.spec_from_file_location("intphys2_fetch", FETCH_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class IntPhys2UpstreamTests(unittest.TestCase):
    def test_entry_source_hashes_and_pointer_only_compliance(self):
        catalog = load_catalog(ROOT)
        entry = select(catalog, ["intphys2-upstream"])[0]
        self.assertEqual(entry["task_kind"], "composed")
        self.assertEqual(entry["tasks"], "data/benchmarks/intphys2-upstream/tasks.jsonl")
        self.assertNotIn("t0-probe", entry["tags"])
        self.assertNotIn("roles", entry)
        self.assertFalse((ROOT / "benchmarks" / "intphys2-upstream" / "tasks.jsonl").exists())

        source = json.loads((ROOT / "benchmarks" / "intphys2-upstream" / "source.json").read_text(encoding="utf-8"))
        self.assertEqual(entry["data_recipe"]["sha256"], source["tasks_sha256"])
        self.assertEqual(source["license"], "CC-BY-NC-4.0")
        self.assertEqual(source["tasks_count"], 1012)
        self.assertEqual(source["scenes_count"], 253)

        # Prompt must not leak condition or ground-truth type into model instructions
        inputs = entry["composition"]["inputs"]
        self.assertNotIn("{condition}", inputs["template"])
        self.assertNotIn("{condition}", inputs["system"])
        video_spec = inputs["video"][0]
        self.assertNotIn("fps", video_spec)
        self.assertEqual(video_spec["num_frames"], 32)
        self.assertEqual(video_spec["max_dim"], 512)

    def test_build_rows_maps_labels_lazily_and_leaks_nothing(self):
        mod = _load_fetch()
        orig_rows, orig_scenes = mod.EXPECTED_ROWS, mod.EXPECTED_SCENES
        mod.EXPECTED_ROWS, mod.EXPECTED_SCENES = 4, 1
        try:
            with tempfile.TemporaryDirectory() as td:
                csv_path = Path(td) / "metadata.csv"
                names = [
                    "0" * 64,
                    "1" * 64,
                    "2" * 64,
                    "3" * 64,
                ]
                oids = {n: chr(ord("a") + i) * 64 for i, n in enumerate(names)}
                fieldnames = [
                    "SceneIndex", "name", "file_name", "game_name", "condition",
                    "env", "type", "occluder", "Difficulty", "Camera",
                ]
                sample = [
                    {"SceneIndex": "0", "name": names[0], "file_name": f"Videos/{names[0]}.mp4",
                     "game_name": "FixedJumpSolidity", "condition": "solidity", "env": "BasicLevel_0",
                     "type": "1_Possible", "occluder": "None", "Difficulty": "Easy", "Camera": "Fixed"},
                    {"SceneIndex": "0", "name": names[1], "file_name": f"Videos/{names[1]}.mp4",
                     "game_name": "FixedJumpSolidity", "condition": "solidity", "env": "BasicLevel_0",
                     "type": "1_Impossible", "occluder": "None", "Difficulty": "Easy", "Camera": "Fixed"},
                    {"SceneIndex": "0", "name": names[2], "file_name": f"Videos/{names[2]}.mp4",
                     "game_name": "FixedJumpSolidity", "condition": "solidity", "env": "BasicLevel_0",
                     "type": "2_Possible", "occluder": "None", "Difficulty": "Easy", "Camera": "Fixed"},
                    {"SceneIndex": "0", "name": names[3], "file_name": f"Videos/{names[3]}.mp4",
                     "game_name": "FixedJumpSolidity", "condition": "solidity", "env": "BasicLevel_0",
                     "type": "2_Impossible", "occluder": "None", "Difficulty": "Easy", "Camera": "Fixed"},
                ]
                with csv_path.open("w", encoding="utf-8", newline="") as handle:
                    writer = csv.DictWriter(handle, fieldnames=fieldnames)
                    writer.writeheader()
                    writer.writerows(sample)

                rows = mod.build_rows(csv_path, oids)
        finally:
            mod.EXPECTED_ROWS, mod.EXPECTED_SCENES = orig_rows, orig_scenes

        self.assertEqual(len(rows), 4)
        self.assertEqual([r["reference"]["answer"] for r in rows], ["yes", "no", "yes", "no"])
        self.assertEqual([r["reference"]["label"] for r in rows], [1, 0, 1, 0])

        for row, name in zip(rows, names):
            # Never leak Possible/Impossible into task_id or payload
            self.assertNotIn("possible", row["task_id"].lower())
            self.assertNotIn("type", row["payload"])
            self.assertNotIn("reference", row["payload"])
            asset = row["payload"]["_assets"]["video"]
            self.assertTrue(asset["source"].endswith(f"/Main/Videos/{name}.mp4"))
            self.assertEqual(asset["sha256"], oids[name])

    def test_deterministic_yes_no_extraction_and_grading(self):
        ext = G.extractor({"extract": "last-line"})
        grader = G.GRADERS["exact"]
        opts = {"type": "exact", "case_sensitive": False, "strip_punctuation": True}

        self.assertTrue(grader.grade(ext.extract("Yes.", {}), {"answer": "yes"}, opts, {})["passed"])
        self.assertTrue(grader.grade(ext.extract("The cube falls naturally.\nyes", {}), {"answer": "yes"}, opts, {})["passed"])
        self.assertFalse(grader.grade(ext.extract("No", {}), {"answer": "yes"}, opts, {})["passed"])
        self.assertFalse(grader.grade(ext.extract("yes or no", {}), {"answer": "yes"}, opts, {})["passed"])

        self.assertTrue(grader.grade(ext.extract("NO!", {}), {"answer": "no"}, opts, {})["passed"])
        self.assertFalse(grader.grade(ext.extract("yes", {}), {"answer": "no"}, opts, {})["passed"])

    def test_video_spec_uniformly_samples_32_frames_above_3fps(self):
        catalog = load_catalog(ROOT)
        entry = select(catalog, ["intphys2-upstream"])[0]
        video_spec = entry["composition"]["inputs"]["video"][0]

        captured_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            captured_cmds.append(list(cmd))
            out_pattern = Path(cmd[-1])
            for idx in range(1, int(video_spec["num_frames"]) + 1):
                (out_pattern.parent / f"frame_{idx:04d}.jpg").write_bytes(b"\xff\xd8\xff\xd9")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            video_path = root / "clip.mp4"
            video_path.write_bytes(b"fake-mp4-bytes")
            with (
                mock.patch.object(M.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
                mock.patch.object(M, "_probe_duration", return_value=10.65),
                mock.patch.object(M.subprocess, "run", side_effect=fake_run),
            ):
                frames = M.extract_video_frames(
                    video_path,
                    root / "state",
                    num_frames=int(video_spec["num_frames"]),
                    fps=video_spec.get("fps"),
                    max_dim=int(video_spec["max_dim"]),
                )

        self.assertEqual(len(frames), 32)
        self.assertEqual(len(captured_cmds), 1)
        cmd = captured_cmds[0]
        vf = cmd[cmd.index("-vf") + 1]
        self.assertIn("fps=3.004695,", vf)
        self.assertIn("scale='min(512,iw)':'min(512,ih)'", vf)
        self.assertEqual(cmd[cmd.index("-frames:v") + 1], "32")


if __name__ == "__main__":
    unittest.main()
