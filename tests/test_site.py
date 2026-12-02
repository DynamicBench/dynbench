"""Site i18n and benchmark status/lifecycle tests (scripts/site/site_sync.py)."""
import importlib.util
import json
import unittest
from pathlib import Path

from dynbench.benchmarks.certify import fingerprint
from dynbench.benchmarks.gate import record_problems
from dynbench.selection.screen import license_class

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location("site_sync", ROOT / "scripts/site/site_sync.py")
site = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(site)


class TranslationTable(unittest.TestCase):
    def test_every_language_table_keeps_tokens_and_code(self):
        for lang in site.LANGS:
            if lang != "zh":
                table = site.translations(lang)  # raises on a {token} or `code` mismatch
                self.assertTrue(table)

    def test_table_entries_are_chinese_sources(self):
        table = json.loads((ROOT / "configs/i18n/en.json").read_text(encoding="utf-8"))["strings"]
        self.assertFalse([k for k in table if not site.CJK.search(k)])
        self.assertFalse([k for k, v in table.items() if site.CJK.search(v)])


class Translate(unittest.TestCase):
    def setUp(self):
        site.I18N_SEEN["used"].clear()
        site.I18N_SEEN["missing"].clear()

    def test_translates_nested_strings_and_keeps_the_rest(self):
        value = {"title": "数学", "items": ["数学", "未翻译的句子", "plain"], "n": 3, "_comment": "注释"}
        out = site.translate(value, {"数学": "Math"})
        self.assertEqual(out, {"title": "Math", "items": ["Math", "未翻译的句子", "plain"], "n": 3, "_comment": "注释"})
        self.assertEqual(site.I18N_SEEN["missing"], {"未翻译的句子"})
        self.assertEqual(site.I18N_SEEN["used"], {"数学"})

    def test_load_translates_only_in_another_language(self):
        try:
            site.LANG = "en"
            stages = site.load("configs/benchmarks/tracker.json")["stages"]
            self.assertEqual(stages["onboarded"], "Onboarded")
        finally:
            site.LANG = "zh"
        self.assertEqual(site.load("configs/benchmarks/tracker.json")["stages"]["onboarded"], "已接入")

    def test_mismatched_token_is_an_error(self):
        path = ROOT / "configs/i18n/xx.json"
        path.write_text(json.dumps({"strings": {"{n} 个": "{count} items"}}), encoding="utf-8")
        try:
            with self.assertRaises(SystemExit):
                site.translations("xx")
        finally:
            path.unlink()


def entry(bid: str) -> dict:
    return json.loads((ROOT / f"configs/benchmarks/entries/{bid}.json").read_text())["catalog"]


def record_for(bid: str, **changes) -> dict:
    checks = [{"check": c, "status": "pass"} for c in ("entry", "catalog", "files", "validate", "controls", "smoke")]
    return {"schema": "dynbench-certify/v1", "benchmark_id": bid, "status": "pass", "failed": [], "skipped": [],
            "checks": checks, "fingerprint": fingerprint(ROOT, bid), **changes}


class SiteStatusTests(unittest.TestCase):
    def test_fingerprint_matches_certify(self):
        for bid in ("omni-math-upstream", "simpleqa-upstream", "osworld-linux"):
            self.assertEqual(site.current_fingerprint(entry(bid)), fingerprint(ROOT, bid), bid)

    def test_state_agrees_with_the_gate(self):
        bid = "omni-math-upstream"
        current = fingerprint(ROOT, bid)
        smoke_skipped = record_for(bid)
        smoke_skipped["checks"][-1]["status"] = "skipped"
        cases = {
            "certified": record_for(bid),
            "none": None,
            "stale": record_for(bid, fingerprint={**current, "tasks": "0" * 64}),
            "incomplete": smoke_skipped,
            "failed": record_for(bid, status="fail", failed=["controls"]),
        }
        for want, record in cases.items():
            state, _ = site.record_state(record, bid, current, "none")
            self.assertEqual(state, want)
            self.assertEqual(state == "certified", record_problems(record, bid, current, "none") == [], want)

    def test_desktop_may_skip_controls_judge_may_not(self):
        bid = "omni-math-upstream"
        record = record_for(bid)
        record["checks"][4]["status"] = "skipped"
        current = fingerprint(ROOT, bid)
        self.assertEqual(site.record_state(record, bid, current, "desktop-vm")[0], "certified")
        self.assertEqual(site.record_state(record, bid, current, "model-judge")[0], "incomplete")

    def test_license_bucket_matches_screen(self):
        for text in (None, "MIT", "Apache-2.0", "cc-by-nc-sa-4.0", "CC-BY-SA-4.0", "none declared (ids only)",
                     "dynbench-port", "proprietary"):
            self.assertEqual(site.license_bucket(text), license_class(text), text)


class LifecycleTests(unittest.TestCase):
    def test_tracker_is_valid_and_links_real_entries(self):
        entries = site.catalog_entries()
        status = site.benchmark_status(entries, site.catalog_rows(entries, site.load("configs/platforms/desktop.json")))
        lc = site.lifecycle(status)
        self.assertEqual(lc["counts"]["onboarded"], len(entries))
        self.assertTrue(all(i["stage"] in lc["stages"] and i["stage"] != "onboarded" for i in lc["items"]))

    def test_level_needs_certify_then_coverage_then_review(self):
        entries = {e["benchmark_id"]: e for e in site.catalog_entries()}
        rows = {r["benchmark_id"]: r for r in site.benchmark_status(list(entries.values()),
                site.catalog_rows(list(entries.values()), site.load("configs/platforms/desktop.json")))}
        for r in rows.values():
            if r["state"] != "certified":
                self.assertEqual(r["level"], 0, r["benchmark_id"])
            if r["level"] >= 2:
                self.assertGreater(r["tasks_tested"], 2, r["benchmark_id"])


if __name__ == "__main__":
    unittest.main()
