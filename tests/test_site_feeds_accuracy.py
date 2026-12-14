"""Regression tests for site feed factual accuracy, 6-layer slot classification, and URL hygiene."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("site_sync_accuracy", ROOT / "scripts/site/site_sync.py")
site_sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(site_sync)


def _slot_map(recipe: dict) -> dict[str, dict]:
    return {slot["id"]: slot for slot in recipe.get("slots") or []}


class SiteFeedsAccuracyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        site_sync.LANG = "zh"
        cls.data_zh = site_sync.public_data()
        cls.entries = site_sync.catalog_entries()
        cls.overview_zh = site_sync.feeds.build_overview(
            cls.data_zh,
            "zh",
            generated_at="2026-12-09T00:00:00Z",
            entries=cls.entries,
        )
        cls.overview_en = site_sync.feeds.build_overview(
            cls.data_zh,
            "en",
            generated_at="2026-12-09T00:00:00Z",
            entries=cls.entries,
        )

    def test_showcase_recipes_light_up_exact_layers(self) -> None:
        by_id = {r["id"]: r for r in self.overview_zh["showcase_recipes"]}
        expected = {
            "beyond-aime": {"data": True, "model": True, "harness": True, "container": False, "environment": False, "judge": True},
            "kernelbench": {"data": True, "model": True, "harness": True, "container": True, "environment": False, "judge": True},
            "gaia2": {"data": True, "model": True, "harness": True, "container": True, "environment": True, "judge": True},
            "webarena-pro": {"data": True, "model": True, "harness": True, "container": True, "environment": True, "judge": True},
            "osworld": {"data": True, "model": True, "harness": True, "container": True, "environment": True, "judge": True},
        }
        for rid, want in expected.items():
            self.assertIn(rid, by_id, f"missing showcase recipe {rid}")
            actual = {sid: bool(s["active"]) for sid, s in _slot_map(by_id[rid]).items()}
            self.assertEqual(actual, want, f"showcase recipe {rid} slots mismatch")

        # WebArena-Pro specifically uses container base + isolated sidecar services + container verifier
        wa_slots = _slot_map(by_id["webarena-pro"])
        self.assertIn("layered-runtime-base", [a["id"] for a in wa_slots["container"]["adapters"]])
        self.assertIn("sidecar-services", [a["id"] for a in wa_slots["environment"]["adapters"]])
        self.assertIn("container-exec-graders", [a["id"] for a in wa_slots["judge"]["adapters"]])

        # OSWorld specifically uses desktop GUI loop + read-only OS base + ephemeral task overlay + verifier
        os_slots = _slot_map(by_id["osworld"])
        self.assertIn("desktop-loop", [a["id"] for a in os_slots["harness"]["adapters"]])
        self.assertIn("desktop-os-base", [a["id"] for a in os_slots["container"]["adapters"]])
        self.assertIn("desktop-task-overlay", [a["id"] for a in os_slots["environment"]["adapters"]])
        self.assertIn("container-exec-graders", [a["id"] for a in os_slots["judge"]["adapters"]])

    def test_every_adapter_recipe_is_onboarded_and_non_empty(self) -> None:
        hooks = self.overview_zh["hooks"]
        adapter_recipes = self.overview_zh["adapter_recipes"]
        integrated_ids = {
            b["id"]
            for g in self.data_zh["inventory"]["benchmarks"]
            for b in g["items"]
            if b.get("status") == "integrated"
        }
        for layer in hooks:
            lid = layer["id"]
            for ad in layer["adapters"]:
                aid = ad["id"]
                self.assertIn(aid, adapter_recipes, f"missing adapter_recipe for {aid}")
                rec = adapter_recipes[aid]
                self.assertIn(rec["id"], integrated_ids, f"adapter_recipe {aid} points to non-onboarded {rec['id']}")
                slots = _slot_map(rec)
                for req in ("data", "model", "harness", "judge", lid):
                    self.assertTrue(
                        slots[req]["active"],
                        f"adapter_recipe {aid} ({rec['id']}) has {req}=False",
                    )

    def test_all_onboarded_families_and_stateful_kinds_have_accurate_slots(self) -> None:
        hooks = self.overview_zh["hooks"]
        entry_by_id = {e["benchmark_id"]: e for e in self.entries}
        stateful_kinds = {
            "desktop",
            "webarena",
            "swe-patch",
            "harbor",
            "terminal",
            "featurebench",
            "livecve",
            "phibench",
            "repo-patch",
        }
        for group in self.data_zh["inventory"]["benchmarks"]:
            for item in group["items"]:
                if item.get("status") != "integrated":
                    continue
                fid = item["id"]
                slots = {s["id"]: s for s in site_sync.feeds._build_recipe_slots(fid, hooks, "zh")}
                for core_layer in ("data", "model", "harness", "judge"):
                    self.assertTrue(slots[core_layer]["active"], f"{fid} missing active {core_layer} slot")

                kinds = {entry_by_id[cid]["task_kind"] for cid in item.get("catalog") or [] if cid in entry_by_id}
                if kinds & stateful_kinds:
                    for layer_id in ("data", "model", "harness", "container", "environment", "judge"):
                        self.assertTrue(
                            slots[layer_id]["active"],
                            f"stateful benchmark {fid} (kinds={sorted(kinds)}) has {layer_id}=False",
                        )

    def test_counts_backbones_and_tasks_total_are_truthful(self) -> None:
        counts = self.overview_zh["counts"]
        self.assertEqual(counts["backbones"], 4)
        self.assertEqual(self.overview_zh["desktop"]["platforms"], 4)
        self.assertEqual(counts["catalog_entries"], len(self.entries))
        self.assertEqual(counts["benchmarks"], counts["integrated"])
        self.assertGreater(counts["certified"], 0)

        # No catalog entry should report 0 tasks (on-demand entries must fall back to source.json tasks_count).
        zero_entries = [r["benchmark_id"] for r in self.data_zh["status"] if not (r.get("tasks") or 0)]
        self.assertEqual(zero_entries, [], f"catalog entries with 0 tasks: {zero_entries}")

        # Certified tasks total must reflect all certified records (not drop on-demand benchmarks).
        self.assertGreaterEqual(counts["tasks_total"], counts["certified_tasks_total"])
        self.assertGreater(counts["certified_tasks_total"], 20000)

    def test_no_stale_vercel_or_three_platform_references(self) -> None:
        self.assertFalse((ROOT / "site/vercel.json").exists(), "dead site/vercel.json should be removed")

        astro_cfg = (ROOT / "site/astro.config.mjs").read_text(encoding="utf-8")
        self.assertIn("https://dynamicbench.github.io", astro_cfg)
        self.assertIn("'/dynbench'", astro_cfg)
        self.assertNotIn("dynamicbench.vercel.app", astro_cfg)

        vercel_targets = [
            ROOT / "README.md",
            ROOT / "QUICKSTART.md",
            ROOT / "AGENTS.md",
            ROOT / "CHANGELOG.md",
            ROOT / "site/astro.config.mjs",
            ROOT / "site/README.md",
            ROOT / "scripts/site/site_sync.py",
            ROOT / "scripts/site/publish_pages.py",
            ROOT / "configs/inventory.json",
            ROOT / "configs/i18n/en.json",
            *sorted((ROOT / "docs").rglob("*.md")),
        ]
        for path in vercel_targets:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("dynamicbench.vercel.app", text, f"stale vercel URL in {path.relative_to(ROOT)}")
            self.assertNotIn("/DynBench", text, f"stale uppercase /DynBench base in {path.relative_to(ROOT)}")

        three_os_targets = [
            ROOT / "src/dynbench/benchmarks/feeds.py",
            ROOT / "site/src/webui/SignatureRail.tsx",
            ROOT / "site/src/components/DocFlowchart.astro",
            ROOT / "docs/platform/desktop_platform.md",
            ROOT / "docs/README.md",
            ROOT / "scripts/site/site_sync.py",
        ]
        for path in three_os_targets:
            text = path.read_text(encoding="utf-8")
            for stale in ("三平台", "Three-OS", "three-OS"):
                self.assertNotIn(stale, text, f"stale {stale!r} claim in {path.relative_to(ROOT)}")


if __name__ == "__main__":
    unittest.main()
