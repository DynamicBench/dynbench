"""Tests for Artificial Analysis Pareto-curve SOTA-Fail planning and archival."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from dynbench.selection.pareto import (
    ARCHIVE_SCHEMA,
    PARETO_SCHEMA,
    build_archive_manifest,
    compute_pareto_frontier,
    load_prices,
    plan_pareto_sota_fail,
    profile_models,
)


def _row(model: str, tid: str, passed: bool, inp: int, outp: int, lat: float = 1.0) -> dict:
    return {
        "benchmark_id": "demo-bench",
        "task_id": tid,
        "attempt": 0,
        "model_config_id": model,
        "requested_model": model,
        "passed": passed,
        "output_truncated": False,
        "latency_s": lat,
        "usage": {"input_tokens": inp, "output_tokens": outp},
    }


class ParetoPipelineTests(unittest.TestCase):
    def test_pareto_frontier_prunes_dominated_model_and_projects_savings(self):
        # cheap-anchor: 50% pass, low tokens; mid-knee: 75% pass, medium tokens;
        # dominated-bloat: 60% pass, MORE expensive than mid-knee -> strictly dominated!
        # flagship-apex: 90% pass, high tokens
        rows = []
        for i in range(20):
            tid = f"t{i}"
            rows.append(_row("cheap-anchor", tid, i < 10, 400, 100, 0.8))
            rows.append(_row("mid-knee", tid, i < 15, 800, 300, 2.0))
            rows.append(_row("dominated-bloat", tid, i < 12, 1200, 600, 4.0))
            rows.append(_row("flagship-apex", tid, i < 18, 2000, 1000, 6.0))

        prices = {
            "cheap-anchor": {"input_per_1m": 0.2, "output_per_1m": 0.6},
            "mid-knee": {"input_per_1m": 1.0, "output_per_1m": 3.0},
            "dominated-bloat": {"input_per_1m": 2.0, "output_per_1m": 6.0},
            "flagship-apex": {"input_per_1m": 5.0, "output_per_1m": 15.0},
        }
        profiles = profile_models(rows, prices=prices)
        pareto = compute_pareto_frontier(profiles)
        frontier_ids = [m["model_config_id"] for m in pareto["frontier"]]
        dominated_ids = [m["model_config_id"] for m in pareto["dominated"]]

        self.assertEqual(frontier_ids, ["cheap-anchor", "mid-knee", "flagship-apex"])
        self.assertEqual(dominated_ids, ["dominated-bloat"])
        self.assertIn("mid-knee", pareto["dominated"][0]["dominated_by"])

        plan = plan_pareto_sota_fail(rows, prices=prices, target_tasks=1000, panel_attempts=3)
        self.assertEqual(plan["schema"], PARETO_SCHEMA)
        self.assertEqual(plan["cost_model"]["dominated_models_pruned"], ["dominated-bloat"])
        self.assertGreater(plan["cost_model"]["estimated_cost_savings_pct"], 40.0)
        self.assertGreater(plan["cost_model"]["cost_reduction_factor"], 1.5)
        self.assertEqual(len(plan["stages"]), 5)

    def test_price_loader_and_archive_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "prices.toml"
            p.write_text(
                '[models."fast-screen-model"]\ninput_per_1m = 0.25\noutput_per_1m = 1.0\n'
                '[models."frontier-judge-model"]\ninput_per_1m = 2.5\noutput_per_1m = 10.0\n',
                encoding="utf-8",
            )
            prices = load_prices(p)
            self.assertEqual(prices["fast-screen-model"]["input_per_1m"], 0.25)
            j = Path(td) / "run.jsonl"
            j.write_text(
                json.dumps(_row("fast-screen-model", "t0", False, 500, 200)) + "\n"
                + json.dumps(_row("frontier-judge-model", "t0", False, 500, 400)) + "\n",
                encoding="utf-8",
            )
            plan = plan_pareto_sota_fail([json.loads(line) for line in j.read_text().splitlines()], prices=prices)
            manifest = build_archive_manifest([j], plan, screened={"candidates": [{"benchmark_id": "demo-bench", "task_id": "t0"}], "suspect": []})
            self.assertEqual(manifest["schema"], ARCHIVE_SCHEMA)
            self.assertTrue(manifest["human_review_required"])
            self.assertEqual(len(manifest["candidates"]), 1)
            self.assertEqual(len(manifest["manifest_sha256"]), 64)

    def test_mixed_usage_falls_back_to_single_unified_cost_basis(self):
        rows = [
            _row("fast-no-usage", "t0", True, 0, 0, lat=2.0),
            _row("fast-no-usage", "t1", False, 0, 0, lat=2.0),
            _row("slow-with-usage", "t0", True, 2000, 1000, lat=10.0),
            _row("slow-with-usage", "t1", True, 2000, 1000, lat=10.0),
        ]
        profiles = profile_models(rows)
        self.assertEqual({p["cost_basis"] for p in profiles}, {"latency_s_proxy"})
        plan = plan_pareto_sota_fail(rows, target_tasks=100, panel_attempts=3)
        self.assertEqual(plan["cost_basis"], "latency_s_proxy")
        self.assertEqual([m["model_config_id"] for m in plan["pareto"]["frontier"]], ["fast-no-usage", "slow-with-usage"])
        self.assertGreater(plan["cost_model"]["estimated_cost_savings_pct"], 0.0)
        with self.assertRaises(ValueError):
            plan_pareto_sota_fail(rows, target_tasks=0)


if __name__ == "__main__":
    unittest.main()
