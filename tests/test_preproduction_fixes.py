"""Regression tests for T0 pre-production code review fixes (P0-1 through P1-10)."""
from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from dynbench.benchmarks.gate import _composed_needs_external_controls
from dynbench.benchmarks.kinds.composed import Composed
from dynbench.benchmarks.kinds.harbor import HarborTask
from dynbench.benchmarks.kinds.swe import SWEPatchTask
from dynbench.compose.assets import AssetError, _member
from dynbench.compose.web import _redact_url_secrets
from dynbench.selection.frozen_panel import freeze_panel, rows_for_panel
from dynbench.selection.screen import license_class


class PreProductionFixesTests(unittest.TestCase):
    def test_composed_combine_handles_none_score(self):
        out = Composed._combine([
            ("script", {"passed": True, "score": None}),
            ("exact", {"passed": False}),
        ])
        self.assertFalse(out["passed"])
        self.assertAlmostEqual(out["score"], 0.5)

    def test_composed_controls_caps_judge_records_to_two(self):
        kind = Composed()
        entry = {
            "benchmark_id": "big-judge-bench",
            "composition": {
                "inputs": {"template": "{question}"},
                "interaction": {"type": "single"},
                "answer": {"extract": "whole"},
                "grader": {
                    "type": "judge",
                    "template": {"source": "inline", "sha256": "0" * 64},
                    "fields": {"question": "payload.question", "target": "reference.answer"},
                    "verdict": {"format": "letter", "pass": ["A"], "fail": ["B"]},
                },
            },
        }
        records = []
        for i in range(10):
            task = type("T", (), {"task_id": f"t-{i}", "payload": {"question": f"Q{i}"}})()
            records.append(type("R", (), {"task": task, "reference": {"answer": f"A{i}"}})())
        ctx = type("C", (), {"judge": object()})()
        calls = []

        def fake_grade(_ctx, _entry, rec, reply, **_kw):
            calls.append((rec.task.task_id, reply))
            return {"passed": reply == rec.reference["answer"]}

        with mock.patch.object(Composed, "grade", side_effect=fake_grade):
            rows = kind.controls(ctx, entry, records)
        sampled_ids = {r["task_id"] for r in rows}
        self.assertEqual(sampled_ids, {"t-0", "t-1"})

    def test_swe_run_task_routes_injected_harness(self):
        kind = SWEPatchTask()
        ctx = type("C", (), {"options": {"harness": object()}})()
        with mock.patch.object(SWEPatchTask, "run_injected", return_value={"injected": True}) as spy:
            res = kind.run_task(ctx, {}, object(), object())
        self.assertEqual(res, {"injected": True})
        spy.assert_called_once()

    def test_harbor_environment_preserves_profile_and_network(self):
        kind = HarborTask()
        info = {
            "image": "img:1",
            "image_id": "sha256:abc",
            "context_sha256": "def",
            "base_images": [],
            "agent_network": "allowlist",
            "env_profile_selected": "official",
            "env_profile_status": "verified",
        }
        env = kind._environment(info, ctx=None)
        self.assertEqual(env["network"], "allowlist")
        self.assertEqual(env["env_profile_selected"], "official")
        self.assertEqual(env["env_profile_status"], "verified")

    def test_assets_member_blocks_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            zpath = store / "sample.zip"
            with zipfile.ZipFile(zpath, "w") as z:
                z.writestr("safe.txt", "ok")
            with self.assertRaises(AssetError):
                _member(zpath, "../escape.txt", store)
            ok = _member(zpath, "safe.txt", store)
            self.assertEqual(ok.read_text(encoding="utf-8"), "ok")

    def test_web_redact_url_secrets(self):
        url = "https://api.example.com/search?api_key=SECRET123&q=hello+world&token=XYZ"
        redacted = _redact_url_secrets(url)
        self.assertNotIn("SECRET123", redacted)
        self.assertNotIn("XYZ", redacted)
        self.assertIn("q=hello+world", redacted)

    def test_frozen_panel_detects_protocol_and_composition_mismatch(self):
        base_row = {
            "model_config_id": "m1",
            "model_config_fingerprint": "fp-1",
            "max_output_tokens": 4096,
            "protocol_fingerprint_sha256": "proto-A",
            "composition_sha256": "comp-1",
            "judge_model_config_fingerprint": "judge-1",
            "user_simulator_fingerprint": None,
        }
        panel = freeze_panel([base_row], ["m1"], min_attempts=1)
        mismatched = {**base_row, "protocol_fingerprint_sha256": "proto-B"}
        kept, dropped = rows_for_panel([base_row, mismatched], panel)
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped["protocol_mismatch"], 1)

    def test_gate_skips_ci_controls_for_docker_or_remote_composed(self):
        self.assertFalse(_composed_needs_external_controls({
            "composition": {"interaction": {"type": "single"}, "grader": {"type": "exact"}}
        }))
        self.assertTrue(_composed_needs_external_controls({
            "composition": {"interaction": {"type": "single"}, "grader": {"type": "script"}}
        }))
        self.assertTrue(_composed_needs_external_controls({
            "composition": {"interaction": {"type": "tools"}, "grader": {"type": "exact"}}
        }))
        self.assertTrue(_composed_needs_external_controls({
            "composition": {"assets": {"d": {"source": "hf://datasets/foo/bar"}}, "grader": {"type": "exact"}}
        }))

    def test_license_class_handles_no_derivatives_safely(self):
        self.assertEqual(license_class("CC-BY-ND-4.0"), "non-commercial")
        self.assertEqual(license_class("none-declared"), "none-declared")


if __name__ == "__main__":
    unittest.main()
