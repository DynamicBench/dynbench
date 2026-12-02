"""Tests for lite environment profiles, reasoning_effort, license-text certify guard, and batch validate skip."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.benchmarks import certify as C
from dynbench.benchmarks import dispatch, runner
from dynbench.benchmarks.base import RunContext
from dynbench.benchmarks.catalog import DEFAULT_CATALOG, load_catalog
from dynbench.core.config import load_config
from dynbench.environments import profiles


class TestEnvProfilesAndGuards(unittest.TestCase):
    def test_env_profiles_auto_falls_back_until_aligned(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            res = profiles.resolve_profile(tmp_path, "windows-desktop", "auto")
            self.assertEqual(res["selected"], "win-official")
            self.assertEqual(res["status"], "official-fallback")
            self.assertEqual(res["lite_candidate"], "win-lite")
            self.assertEqual(res["lite_savings"]["ram_saving_pct"], 50.0)

            # Explicit lite before alignment is marked lite-unverified
            forced = profiles.resolve_profile(tmp_path, "windows-desktop", "lite")
            self.assertEqual(forced["selected"], "win-lite")
            self.assertEqual(forced["status"], "lite-unverified")
            self.assertIs(forced["aligned"], False)

            # Partial parity does NOT count as aligned
            profiles.record_alignment(
                tmp_path, "win-lite", manifest_ok=True, oracle_parity=True, noop_parity=False, tasks_checked=3
            )
            self.assertEqual(profiles.resolve_profile(tmp_path, "windows-desktop", "auto")["selected"], "win-official")

            # Full manifest + oracle + noop parity unlocks auto -> win-lite
            rec = profiles.record_alignment(
                tmp_path, "win-lite", manifest_ok=True, oracle_parity=True, noop_parity=True,
                tasks_checked=3, measured_boot_s=18.4, measured_ram_gb=6.0, measured_disk_gb=48.0,
            )
            self.assertIs(rec["aligned"], True)
            auto = profiles.resolve_profile(tmp_path, "windows-desktop", "auto")
            self.assertEqual(auto["selected"], "win-lite")
            self.assertEqual(auto["status"], "lite-aligned")
            self.assertEqual(
                profiles.resolve_profile(tmp_path, "windows-desktop", "official")["selected"], "win-official"
            )

            rep = profiles.report(tmp_path)
            self.assertEqual(rep["schema"], profiles.SCHEMA)
            self.assertEqual(rep["auto_resolution"]["windows-desktop"]["selected"], "win-lite")

    def test_reasoning_effort_config_validation_and_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = tmp_path / "models.toml"
            cfg.write_text(
                'schema_version = 1\n\n[[models]]\nconfig_id = "m-low"\nmodel_name = "m"\n'
                'protocol = "openai_compatible"\nurl = "https://example.com/v1"\nkey_env = "K"\n'
                'reasoning_effort = "low"\n'
                '\n[[models]]\nconfig_id = "m-high"\nmodel_name = "m"\n'
                'protocol = "openai_compatible"\nurl = "https://example.com/v1"\nkey_env = "K"\n'
                'reasoning_effort = "high"\n',
                encoding="utf-8",
            )
            m_low, m_high = load_config(cfg)
            self.assertEqual(m_low.reasoning_effort, "low")
            self.assertNotEqual(m_low.local_fingerprint(), m_high.local_fingerprint())

            bad = tmp_path / "bad.toml"
            bad.write_text(
                'schema_version = 1\n\n[[models]]\nconfig_id = "m-bad"\nmodel_name = "m"\n'
                'protocol = "openai_compatible"\nurl = "https://example.com/v1"\nkey_env = "K"\n'
                'reasoning_effort = "turbo"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "Unsupported reasoning_effort"):
                load_config(bad)

    def test_certify_blocks_raw_text_for_non_commercial_and_none_declared(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "configs/benchmarks/entries").mkdir(parents=True)
            (tmp_path / "benchmarks/nc-bench").mkdir(parents=True)
            (tmp_path / "configs/benchmarks/catalog.json").write_text(
                json.dumps({"schema": "dynbench-catalog/v2", "catalog_id": "test", "entries_dir": "entries"}),
                encoding="utf-8",
            )
            (tmp_path / "configs/sources.json").write_text(
                json.dumps({"schema_version": 1, "sources": []}), encoding="utf-8"
            )
            (tmp_path / "benchmarks/nc-bench/source.json").write_text(
                json.dumps({"revision": "rev1", "license": "CC-BY-NC-SA-4.0"}), encoding="utf-8"
            )
            (tmp_path / "benchmarks/nc-bench/tasks.jsonl").write_text(
                json.dumps({
                    "task_id": "nc:1", "benchmark_id": "nc-bench", "source_revision": "rev1",
                    "payload": {"question": "What is 2 + 2?"}, "reference": {"answer": "4"},
                }) + "\n",
                encoding="utf-8",
            )
            (tmp_path / "configs/benchmarks/entries/nc-bench.json").write_text(
                json.dumps({
                    "schema": "dynbench-benchmark/v1",
                    "catalog": {
                        "benchmark_id": "nc-bench", "task_kind": "math", "provenance": "upstream",
                        "source": "benchmarks/nc-bench/source.json", "tasks": "benchmarks/nc-bench/tasks.jsonl",
                    },
                    "upstream": {"location": "hf://datasets/org/nc", "license": "CC-BY-NC-SA-4.0"},
                }),
                encoding="utf-8",
            )
            res = C.certify(tmp_path, RunContext(tmp_path, tmp_path / ".local"), "nc-bench", controls=False)
            lic = next(c for c in res["checks"] if c["check"] == "license")
            self.assertEqual(lic["status"], "fail")
            self.assertIn("cannot commit raw question text", lic["detail"]["error"])

    def test_dispatch_prechecks_reflect_composed_and_hash_only(self):
        composed_item = {"id": "cl", "kind": "composed", "license": None}
        checks = {c["check"]: c for c in dispatch.prechecks(composed_item)}
        self.assertIn("hash-only", checks["license"]["action"])
        self.assertIn("Path D", checks["data_size"]["action"])
        self.assertEqual(dispatch.brief(composed_item)["budget"]["judge_calls"], 20)

    def test_batch_validate_skips_unconfigured_desktop_instead_of_crashing(self):
        root = Path(__file__).resolve().parents[1]
        clean_env = {k: v for k, v in os.environ.items() if k not in ("DYNBENCH_NATIVE", "DYNBENCH_IMAGES")}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            catalog = load_catalog(root, DEFAULT_CATALOG)
            out = runner.validate(root, catalog, catalog["benchmarks"], limit=2)
        self.assertGreaterEqual(len(out["benchmarks"]), 30)
        self.assertTrue(any(s["benchmark_id"] == "osworld-linux" for s in out.get("skipped", [])))


if __name__ == "__main__":
    unittest.main()
