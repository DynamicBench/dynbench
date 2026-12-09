import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.core.config import load_config
from dynbench.setup import catalog_view, scan
from dynbench.setup.cli import run_setup

ROOT = Path(__file__).parents[1]


def fake_endpoint(behaviour: dict):
    """behaviour: model -> {"text": reply|status, "image": ..., "tools": bool}. Records calls."""
    calls = []

    def transport(url, headers, body, timeout):
        calls.append((url, body))
        assert headers["Authorization"] == "Bearer sk-test"
        if body is None:
            return 200, {"data": [{"id": m} for m in behaviour]}
        model = behaviour[body["model"]]
        probe = "tools" if "tools" in body else ("image" if isinstance(body["messages"][0]["content"], list) else "text")
        value = model.get(probe)
        if isinstance(value, int) and not isinstance(value, bool):
            return value, {"error": {"message": "Invalid prompt: flagged as violating our usage policy"}}
        if probe == "tools":
            calls_ = [{"function": {"name": "get_weather", "arguments": "{}"}}] if value else []
            return 200, {"choices": [{"message": {"content": None, "tool_calls": calls_}}]}
        return 200, {"choices": [{"message": {"content": value}}]}
    return transport, calls


class ScanTests(unittest.TestCase):
    def test_scan_probes_each_capability_and_skips_uncallable_models(self):
        transport, calls = fake_endpoint({
            "good": {"text": "pong", "image": "Red.", "tools": True},
            "blind": {"text": "Pong!", "image": "I cannot see images", "tools": False},
            "refused": {"text": 502},
        })
        report = scan.scan("https://h/v1/", "sk-test", transport=transport)
        by = {m["model"]: m for m in report["models"]}
        self.assertEqual(by["good"]["capabilities"], ["text", "image", "tools"])
        self.assertEqual(by["blind"]["capabilities"], ["text"])
        self.assertEqual(by["blind"]["probes"]["image"]["reason"], "image_not_seen")
        self.assertFalse(by["refused"]["callable"])
        self.assertEqual(by["refused"]["probes"]["text"]["reason"], "upstream_policy_refusal")
        self.assertEqual(by["refused"]["probes"]["image"]["reason"], "skipped_not_callable")
        self.assertEqual(report["callable"], ["blind", "good"])
        # one GET plus three probes for each callable model and one for the refused one
        self.assertEqual(len(calls), 1 + 3 + 3 + 1)
        self.assertNotIn("sk-test", json.dumps(report))

    def test_written_config_loads_and_keeps_only_callable_models(self):
        transport, _ = fake_endpoint({"good": {"text": "pong", "image": "red", "tools": True}, "refused": {"text": 403}})
        report = scan.scan("https://h/v1", "sk-test", transport=transport)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.toml"
            path.write_text(scan.to_toml(report, "MY_KEY"), encoding="utf-8")
            models = load_config(path)
        self.assertEqual([(m.config_id, m.model_name, m.key_env) for m in models], [("good", "good", "MY_KEY")])
        self.assertEqual(set(models[0].capabilities), {"text", "image", "tools"})
        self.assertNotIn("sk-test", path.name)

    def test_solid_png_is_a_valid_png(self):
        data = scan.solid_png((1, 2, 3), 4)
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn(b"IHDR", data)
        self.assertTrue(data.endswith(b"IEND\xaeB`\x82"))


class CatalogViewTests(unittest.TestCase):
    def test_search_matches_all_words(self):
        ids = [r["benchmark_id"] for r in catalog_view.search(ROOT, "math upstream")]
        self.assertIn("omni-math-upstream", ids)
        self.assertNotIn("humaneval-mini", ids)
        self.assertEqual(catalog_view.search(ROOT, "no-such-benchmark-xyz"), [])

    def test_requirements_name_roles_and_host_gaps(self):
        rows = {r["benchmark_id"]: r for r in catalog_view.search(ROOT)}
        swe_row = catalog_view.describe(ROOT, {"benchmark_id": "swe-synth-upstream", "task_kind": "swe-patch",
                                               "provenance": "upstream"})
        picked = [rows["simpleqa-upstream"], rows["mmmu-pro-upstream"], swe_row]
        self.assertIn("judge", rows["simpleqa-upstream"]["roles"])
        self.assertIn("x86_64", swe_row["host_needs"])
        needs = catalog_view.requirements(picked, [{"model": "t", "capabilities": ["text"], "callable": True}],
                                          {"arch": "arm64", "docker": True, "kvm": False})
        by = {b["benchmark_id"]: b for b in needs["benchmarks"]}
        self.assertTrue(needs["needs_judge"])
        self.assertTrue(by["simpleqa-upstream"]["runnable_here"])
        self.assertIn("image", " ".join(by["mmmu-pro-upstream"]["problems"]))
        self.assertTrue(by["swe-synth-upstream"]["runnable_here"])
        self.assertIn("emulated", " ".join(by["swe-synth-upstream"]["notes"]))

    def test_desktop_needs_respects_entry_desktop_config(self):
        rows = {r["benchmark_id"]: r for r in catalog_view.search(ROOT, "desktop")}
        self.assertEqual(rows["macagentbench-upstream"]["host_needs"], ["docker", "kvm", "x86_64"])
        self.assertEqual(rows["macos-ported"]["host_needs"], ["kvm-or-tart"])
        self.assertEqual(rows["osworld-linux"]["host_needs"], ["docker"])
        self.assertEqual(rows["waa-windows"]["host_needs"], ["docker", "kvm", "x86_64"])
        self.assertEqual(rows["androidworld-upstream"]["host_needs"], ["docker", "kvm", "x86_64"])

    def test_search_matches_describe_equivalence(self):
        from dynbench.benchmarks.catalog import load_catalog
        by_id = {e["benchmark_id"]: e for e in load_catalog(ROOT)["benchmarks"]}
        hits = catalog_view.search(ROOT, "math")
        self.assertTrue(hits)
        for row in hits:
            self.assertEqual(row, catalog_view.describe(ROOT, by_id[row["benchmark_id"]]))

    def test_all_kinds_loads_builtins_even_after_early_custom_register(self):
        import os
        import subprocess
        import sys
        code = (
            "from dynbench.benchmarks import base\n"
            "class _EarlyCustom(base.TaskKind):\n"
            "    name = '_early_custom_test'\n"
            "base.register(_EarlyCustom)\n"
            "kinds = base.all_kinds()\n"
            "assert '_early_custom_test' in kinds and 'composed' in kinds and 'desktop' in kinds, sorted(kinds)\n"
        )
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)


class SetupTests(unittest.TestCase):
    def test_non_interactive_setup_flags_missing_judge(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = mock.Mock(non_interactive=True, select=["simpleqa-upstream", "omni-math-upstream"], url=None,
                             key_env=None, models=None, judge=None, probes=list(scan.PROBES),
                             output=Path(tmp) / "setup.json", harness=None, run=False, limit=2)
            with mock.patch.object(catalog_view, "host_facts", return_value={"arch": "x86_64", "docker": True, "kvm": True}), \
                    mock.patch("builtins.print"):
                self.assertEqual(run_setup(args), 0)
            result = json.loads(args.output.read_text())
        by = {b["benchmark_id"]: b for b in result["requirements"]["benchmarks"]}
        self.assertFalse(by["simpleqa-upstream"]["runnable_here"])
        self.assertIn("judge", " ".join(by["simpleqa-upstream"]["problems"]))
        self.assertTrue(by["omni-math-upstream"]["runnable_here"])


class CacheTests(unittest.TestCase):
    def test_cache_reuses_identical_requests_but_not_across_salts(self):
        from dynbench.adapters.models.cache import CachingAdapter
        from dynbench.core.models import ModelResponse, TaskSpec

        class Adapter:
            calls = 0

            def chat(self, messages, spec):
                Adapter.calls += 1
                return ModelResponse(f"reply {Adapter.calls}", "m", {"total_tokens": 5}, "stop")

        endpoint = mock.Mock(model_name="m", identity=lambda: {"model": "m", "url": "u"})
        spec = TaskSpec(max_output_tokens=100)
        with tempfile.TemporaryDirectory() as tmp:
            first = CachingAdapter(Adapter(), endpoint, Path(tmp), "attempt-1")
            a = first.chat([{"role": "user", "content": "hi"}], spec)
            b = first.chat([{"role": "user", "content": "hi"}], spec)
            other = CachingAdapter(Adapter(), endpoint, Path(tmp), "attempt-2").chat([{"role": "user", "content": "hi"}], spec)
            changed = first.chat([{"role": "user", "content": "hello"}], spec)
        self.assertEqual((a.text, a.cache_hit), ("reply 1", False))
        self.assertEqual((b.text, b.cache_hit, b.http_requests), ("reply 1", True, 0))
        self.assertEqual((other.text, other.cache_hit), ("reply 2", False))
        self.assertFalse(changed.cache_hit)
        self.assertEqual((first.hits, first.misses), (1, 2))

    def test_cached_rows_do_not_count_toward_usage(self):
        from dynbench.benchmarks import runner
        rows = [{"passed": True, "usage": {"total_tokens": 10}, "cache_hit": False},
                {"passed": True, "usage": {"total_tokens": 10}, "cache_hit": True}]
        summary = runner.summarize(rows) if hasattr(runner, "summarize") else None
        self.assertIsNotNone(summary)
        self.assertEqual(summary["usage_totals"], {"total_tokens": 10})
        self.assertEqual(summary["cache_hits"], 1)


class RoleTests(unittest.TestCase):
    def test_missing_judge_is_refused_before_any_request(self):
        from dynbench.benchmarks import runner
        from dynbench.benchmarks.base import RunContext
        from dynbench.benchmarks.catalog import load_catalog, select
        catalog = load_catalog(ROOT)
        entries = select(catalog, ["omni-math-upstream", "simpleqa-upstream"])
        endpoint = mock.Mock()
        with mock.patch.object(runner.ModelHandle, "from_endpoint") as handle:
            with self.assertRaisesRegex(ValueError, "judge"):
                runner.run(RunContext(ROOT, Path("/nonexistent")), catalog, entries, [endpoint], limit=1, log=lambda *a: None)
        handle.assert_not_called()

    def test_entry_roles_are_validated_and_merged(self):
        from dynbench.benchmarks import capabilities
        from dynbench.benchmarks.base import get_kind
        kind = get_kind("judge-qa")
        merged = capabilities.roles(kind, {"roles": {"judge": {"recommended": ["gpt-4.1"]}, "reward_model": {}}})
        self.assertEqual(list(merged), ["subject", "judge", "reward_model"])
        self.assertEqual(merged["judge"], {"recommended": ["gpt-4.1"]})
        with self.assertRaisesRegex(ValueError, "roles"):
            capabilities.check_entry(kind, {"benchmark_id": "x", "roles": {"oracle": {}}})
        self.assertEqual(capabilities.missing_roles([{"benchmark_id": "x", "task_kind": "judge-qa",
                                                      "roles": {"reward_model": {}}}], {"judge"}),
                         [{"benchmark_id": "x", "role": "reward_model"}])


class EnvPullTests(unittest.TestCase):
    def test_host_blocked_benchmarks_are_skipped_not_prepared(self):
        from dynbench.setup.cli import run_env
        args = mock.Mock(select=["terminal-bench-upstream", "omni-math-upstream"], limit=1, force_host=False,
                         state_dir=Path("/nonexistent"))
        with mock.patch.object(catalog_view, "host_facts", return_value={"arch": "arm64", "docker": False, "kvm": False}), \
                mock.patch("dynbench.benchmarks.runner.prepare", return_value={"benchmarks": []}) as prepare, \
                mock.patch("builtins.print") as out:
            self.assertEqual(run_env(args), 0)
        prepared = [e["benchmark_id"] for e in prepare.call_args[0][1]]
        self.assertEqual(prepared, ["omni-math-upstream"])
        report = json.loads(out.call_args[0][0])
        self.assertIn("Docker", report["skipped"]["terminal-bench-upstream"][0])


class RefusalStatusTests(unittest.TestCase):
    def test_policy_refusal_is_named_and_not_retried(self):
        import io
        import urllib.error
        from dynbench.adapters.models import api
        body = b'{"error":{"message":"Invalid prompt: your prompt was flagged as potentially violating our usage policy"}}'
        calls = []

        class Opener:
            def open(self, request, timeout):
                calls.append(1)
                raise urllib.error.HTTPError("https://x/v1/chat/completions", 502, "Bad Gateway", {}, io.BytesIO(body))
        with mock.patch.object(api.urllib.request, "build_opener", return_value=Opener()):
            with self.assertRaises(api.ModelError) as caught:
                api.post_json("https://x/v1/chat/completions", {}, {}, retries=2)
        self.assertEqual(caught.exception.status, "upstream_policy_refusal")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("usage policy", str(caught.exception))


class RunCommandTests(unittest.TestCase):
    def test_setup_result_becomes_a_bench_run_command(self):
        from dynbench.setup.cli import run_command
        result = {"model_config": "m.toml", "models": ["gpt/5.6 sol"], "benchmarks": ["simpleqa-upstream", "terminal-bench-upstream"],
                  "judge": "gpt/5.6 sol", "harness": "h.json"}
        command = run_command(result, 3)
        self.assertEqual(command[:6], ["dynbench", "bench", "run", "--config", "m.toml", "--models"])
        self.assertIn("gpt-5.6-sol", command)
        self.assertEqual(command[command.index("--role") + 1], "judge=gpt-5.6-sol")
        self.assertEqual(command[command.index("--harness") + 1], "h.json")
        self.assertIsNone(run_command({"models": []}, 2))


if __name__ == "__main__":
    unittest.main()
