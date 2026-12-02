"""Site languages (scripts/site/site_sync.py): Chinese configs are the source, configs/i18n/<lang>.json
translates them string by string, and anything untranslated stays Chinese instead of failing the build."""
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location("site_sync_i18n", ROOT / "scripts/site/site_sync.py")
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


if __name__ == "__main__":
    unittest.main()
