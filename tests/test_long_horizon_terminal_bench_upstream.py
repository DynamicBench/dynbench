"""Offline contract and security tests for long-horizon-terminal-bench-upstream (LHTB 2.0 Harbor)."""
from __future__ import annotations

import importlib.util
import json
import re
import unittest
from pathlib import Path

from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.core.io import file_digest

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "long-horizon-terminal-bench-upstream"
BUILD_SCRIPT = ROOT / "scripts" / "data" / "build_long_horizon_terminal_bench.py"


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LongHorizonTerminalBenchUpstreamTests(unittest.TestCase):
    def test_entry_and_source_contract(self):
        catalog = load_catalog(ROOT)
        entry = select(catalog, ["long-horizon-terminal-bench-upstream"])[0]
        self.assertEqual(entry["task_kind"], "harbor")
        self.assertEqual(entry["provenance"], "upstream")
        self.assertEqual(entry["tasks"], "benchmarks/long-horizon-terminal-bench-upstream/tasks.jsonl")
        self.assertEqual(entry["harbor"]["agent_network"], "none")
        self.assertEqual(entry["harbor"]["verifier_network"], "none")
        self.assertEqual(entry["harbor"]["dataset"], "git+https://github.com/zli12321/LHTB")
        self.assertRegex(entry["harbor"]["revision"], r"^[0-9a-f]{40}$")
        self.assertNotIn("t0-probe", entry["tags"])

        source = json.loads((BENCH_DIR / "source.json").read_text(encoding="utf-8"))
        self.assertEqual(source["license"], "Apache-2.0")
        self.assertEqual(source["tasks_count"], 77)
        self.assertEqual(source["tasks_1_0_count"], 46)
        self.assertEqual(source["tasks_2_0_count"], 31)
        self.assertEqual(source["oracle_solution_count"], 48)
        self.assertEqual(source["dropped_rows"], 0)
        self.assertEqual(source["tasks_sha256"], file_digest(BENCH_DIR / "tasks.jsonl"))

    def test_tasks_pointer_only_and_digest_pinned(self):
        catalog = load_catalog(ROOT)
        entry = select(catalog, ["long-horizon-terminal-bench-upstream"])[0]
        lines = [
            json.loads(ln)
            for ln in (BENCH_DIR / "tasks.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        self.assertEqual(len(lines), 77)

        by_id: dict[str, dict] = {}
        for row in lines:
            tid = row["task_id"]
            self.assertTrue(tid.startswith("long-horizon-terminal-bench:"))
            self.assertNotIn(tid, by_id)
            by_id[tid] = row

            # Pointer-only compliance: payload must only carry relative harbor_task path (no raw text/tests).
            self.assertEqual(set(row["payload"].keys()), {"harbor_task"})
            htask = row["payload"]["harbor_task"]
            self.assertTrue(htask.startswith(("tasks/", "tasks-2.0/")), f"unexpected path {htask!r}")
            self.assertNotIn("..", Path(htask).parts)
            self.assertFalse(Path(htask).is_absolute())

            ref = row["reference"]
            self.assertEqual(ref["harbor_task"], htask)
            self.assertRegex(ref["tree_sha256"], r"^[0-9a-f]{40}$")
            self.assertRegex(ref["instruction_sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(ref["files"], 0)
            self.assertGreater(ref["bytes"], 0)
            self.assertIn(ref["lhtb_version"], ("1.0", "2.0"))
            self.assertIsInstance(ref["has_oracle"], bool)

            if "image_pins" in ref:
                self.assertEqual(len(ref["image_pins"]), 1)
                for tag, pin in ref["image_pins"].items():
                    self.assertIn(":", tag)
                    self.assertRegex(pin["digest"], r"^sha256:[0-9a-f]{64}$")

        # Every certify_task must exist and ship an upstream oracle solution for positive controls.
        for ctid in entry["certify_tasks"]:
            self.assertIn(ctid, by_id)
            self.assertTrue(by_id[ctid]["reference"]["has_oracle"], f"certify task missing oracle: {ctid}")

        # Every offline_reviewed task must exist in the slice.
        for rtid in entry["harbor"]["offline_reviewed"]:
            self.assertIn(rtid, by_id)

    def test_build_script_normalize_pin(self):
        mod = _load_mod("build_lhtb", BUILD_SCRIPT)
        single_amd64 = mod._normalize_pin({
            "digest": "sha256:" + "a" * 64,
            "platform_digests": {"linux/amd64": "sha256:" + "b" * 64},
        })
        self.assertEqual(single_amd64["digest"], "sha256:" + "b" * 64)
        self.assertEqual(single_amd64["index_digest"], "sha256:" + "a" * 64)

        multi = mod._normalize_pin({
            "digest": "sha256:" + "c" * 64,
            "platform_digests": {
                "linux/amd64": "sha256:" + "d" * 64,
                "linux/arm64": "sha256:" + "e" * 64,
            },
        })
        self.assertEqual(multi["digest"], "sha256:" + "c" * 64)


if __name__ == "__main__":
    unittest.main()
