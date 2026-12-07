"""Synthetic unit tests for osworld-g-upstream (grader + pointer-only fetcher)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


grader = _load_module("osworld_g_grader", "benchmarks/osworld-g-upstream/grader.py")
fetcher = _load_module("osworld_g_fetch", "benchmarks/osworld-g-upstream/fetch.py")


class TestOSWorldGGrader:
    BBOX_REF = {
        "box_type": "bbox",
        "box_coordinates": [100.0, 200.0, 50.0, 40.0],  # x1=100..150, y1=200..240
        "image_size": [1000, 1000],
    }
    POLY_REF = {
        "box_type": "polygon",
        # Diamond centered at (500, 500) with radius 50
        "box_coordinates": [500.0, 450.0, 550.0, 500.0, 500.0, 550.0, 450.0, 500.0],
        "image_size": [1000, 1000],
    }
    CONCAVE_POLY_REF = {
        "box_type": "polygon",
        # L-shaped concave polygon: (100,100)-(200,100)-(200,140)-(140,140)-(140,200)-(100,200)
        "box_coordinates": [100.0, 100.0, 200.0, 100.0, 200.0, 140.0, 140.0, 140.0, 140.0, 200.0, 100.0, 200.0],
        "image_size": [1000, 1000],
    }
    REFUSAL_REF = {
        "box_type": "refusal",
        "box_coordinates": [0.0, 0.0, 0.0, 0.0],
        "image_size": [1280, 720],
    }

    def test_bbox_pixel_and_normalized_and_box_center(self):
        assert grader.grade("(125, 220)", self.BBOX_REF, {})["passed"] is True
        assert grader.grade("(0.125, 0.220)", self.BBOX_REF, {})["passed"] is True
        assert grader.grade("[100, 200, 150, 240]", self.BBOX_REF, {})["passed"] is True
        assert grader.grade("[0.10, 0.20, 0.15, 0.24]", self.BBOX_REF, {})["passed"] is True
        # Inclusive boundary
        assert grader.grade("(100, 200)", self.BBOX_REF, {})["passed"] is True
        assert grader.grade("(150, 240)", self.BBOX_REF, {})["passed"] is True

    def test_bbox_negatives(self):
        assert grader.grade("(151, 220)", self.BBOX_REF, {})["passed"] is False
        assert grader.grade("(0.5, 0.5)", self.BBOX_REF, {})["passed"] is False
        assert grader.grade("REFUSE", self.BBOX_REF, {})["passed"] is False
        assert grader.grade("(-1, -1)", self.BBOX_REF, {})["passed"] is False

    def test_polygon_convex_and_concave(self):
        # Inside diamond
        assert grader.grade("(500, 500)", self.POLY_REF, {})["passed"] is True
        assert grader.grade("(0.5, 0.5)", self.POLY_REF, {})["passed"] is True
        # Corner of bounding box of diamond, but OUTSIDE diamond!
        assert grader.grade("(455, 455)", self.POLY_REF, {})["passed"] is False
        # Concave L-shape: inside arm passes, notch cutout fails
        assert grader.grade("(120, 120)", self.CONCAVE_POLY_REF, {})["passed"] is True
        assert grader.grade("(180, 180)", self.CONCAVE_POLY_REF, {})["passed"] is False

    def test_refusal_positive_and_negative(self):
        assert grader.grade("REFUSE", self.REFUSAL_REF, {})["passed"] is True
        assert grader.grade("not found", self.REFUSAL_REF, {})["passed"] is True
        assert grader.grade("(-1, -1)", self.REFUSAL_REF, {})["passed"] is True
        assert grader.grade("[-1, -1, -1, -1]", self.REFUSAL_REF, {})["passed"] is True
        assert grader.grade("(640, 360)", self.REFUSAL_REF, {})["passed"] is False
        assert grader.grade("(0.5, 0.5)", self.REFUSAL_REF, {})["passed"] is False

    @pytest.mark.parametrize(
        "bad_reply",
        [
            "",
            "   ",
            "(125, 220) or (500, 500)",
            "(125, 220) (500, 500)",
            "REFUSE or (125, 220)",
            "REFUSE (125, 220)",
            "(125, -1)",
            "(125, 220, 300)",
            "(125, 220, 300, 400, 500)",
            "(9999, 220)",
            "click the button",
            "x" * 70_000,
        ],
    )
    def test_malformed_and_hedged_deterministically_false(self, bad_reply: str):
        for ref in (self.BBOX_REF, self.POLY_REF, self.REFUSAL_REF):
            res = grader.grade(bad_reply, ref, {})
            assert res["passed"] is False
            assert res["score"] == 0.0


class TestOSWorldGFetcherSynthetic:
    def test_build_rows_zero_leak_and_controls(self, tmp_path: Path):
        bdir = tmp_path / "benchmark"
        idir = bdir / "images"
        idir.mkdir(parents=True)
        (idir / "syn_a.png").write_bytes(b"\x89PNG\r\n\x1a\nsynthetic-a")
        (idir / "syn_b.png").write_bytes(b"\x89PNG\r\n\x1a\nsynthetic-b")

        synthetic_data = [
            {
                "id": "SYN-BBOX-1",
                "image_path": "syn_a.png",
                "image_size": [1000, 800],
                "instruction": "Click the synthetic button",
                "box_type": "bbox",
                "box_coordinates": [200.0, 100.0, 80.0, 40.0],
                "GUI_types": ["Button"],
            },
            {
                "id": "SYN-POLY-1",
                "image_path": "syn_a.png",
                "image_size": [1000, 800],
                "instruction": "Click the synthetic diamond",
                "box_type": "polygon",
                "box_coordinates": [400.0, 300.0, 450.0, 350.0, 400.0, 400.0, 350.0, 350.0],
                "GUI_types": ["Icon"],
            },
            {
                "id": "SYN-REF-1",
                "image_path": "syn_b.png",
                "image_size": [1000, 800],
                "instruction": "Click the nonexistent settings icon",
                "box_type": "refusal",
                "box_coordinates": [0, 0, 0, 0],
                "GUI_types": ["Icon"],
            },
        ]
        (bdir / "OSWorld-G.json").write_text(json.dumps(synthetic_data), encoding="utf-8")

        rows = fetcher.build_rows_from_benchmark_dir(bdir, verify_json_sha256=False)
        assert len(rows) == 3

        for row in rows:
            # Strict zero-leak: payload must never expose ground-truth box_type or coordinates.
            payload = row["payload"]
            assert "box_type" not in payload
            assert "box_coordinates" not in payload
            assert "reference" not in payload
            assert "screenshot" in payload["_assets"]
            assert len(payload["_assets"]["screenshot"]["sha256"]) == 64

            # Every generated control must match the grader!
            ref = row["reference"]
            assert any(c["expected"] is True for c in ref["controls"])
            assert any(c["expected"] is False for c in ref["controls"])
            for ctrl in ref["controls"]:
                res = grader.grade(ctrl["answer"], ref, payload)
                assert res["passed"] is ctrl["expected"], f"{row['task_id']} control {ctrl['name']} mismatch: {res}"
