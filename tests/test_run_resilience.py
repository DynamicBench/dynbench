"""A run keeps going when one task's environment fails, and the selection syntax is the same in every command."""
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from dynbench.benchmarks import runner
from dynbench.benchmarks.base import ModelHandle, RunContext, get_kind
from dynbench.benchmarks.catalog import load_catalog, select, select_rows
from dynbench.core.config import ModelEndpoint
from test_benchmarks import handle

ROOT = Path(__file__).parents[1]


class EnvironmentErrors(unittest.TestCase):
    def test_unreachable_data_is_an_unscored_row_and_the_run_goes_on(self):
        import json
        catalog = load_catalog(ROOT)
        healthy = select(catalog, ["mmlu_pro-upstream"])[0]
        endpoint = ModelEndpoint("fake", "fake-model", "openai_compatible", url="https://example.invalid")
        kind = get_kind("livebench-reasoning")
        timeout = urllib.error.URLError(TimeoutError(60, "Operation timed out"))
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lb_dir = tmp_path / "lb-failing"
            lb_dir.mkdir()
            (lb_dir / "tasks.jsonl").write_text(json.dumps({
                "task_id": "lb-fail/q0", "benchmark_id": "lb-failing-synthetic", "source_revision": "a" * 40,
                "payload": {"question_id": "q0", "task": "spatial"},
                "reference": {"evaluator": "spatial", "sha256": {"question": "0" * 64, "ground_truth": "0" * 64}},
            }) + "\n")
            (lb_dir / "source.json").write_text(json.dumps({
                "dataset": "https://example.invalid/d", "revision": "a" * 40,
                "file": "data/test.parquet", "sha256": "b" * 64,
            }))
            failing = {"benchmark_id": "lb-failing-synthetic", "task_kind": "livebench-reasoning",
                       "provenance": "upstream", "tasks": str(lb_dir / "tasks.jsonl"),
                       "source": str(lb_dir / "source.json")}
            journal = tmp_path / "j.jsonl"
            ctx = RunContext(ROOT, tmp_path)
            with mock.patch.object(ModelHandle, "from_endpoint", return_value=handle(["FINAL: F"])), \
                    mock.patch.object(type(kind), "_parquet", side_effect=timeout):
                report = runner.run(ctx, catalog, [healthy, failing], [endpoint], limit=1, journal=journal,
                                    log=lambda _: None)
            rows = {r["benchmark_id"]: r for r in report["models"][0]["results"]}
            self.assertEqual(rows["mmlu_pro-upstream"]["status"], "model_response")
            bad = rows["lb-failing-synthetic"]
            self.assertEqual((bad["status"], bad["passed"]), ("environment_error", None))
            self.assertEqual(bad["environment_error"], "TimeoutError errno=60")
            self.assertTrue(runner.retry_on_resume(bad))
            self.assertEqual(report["models"][0]["unscored"], 1)

    def test_a_reference_leak_still_stops_the_run(self):
        catalog = load_catalog(ROOT)
        entries = select(catalog, ["omni-math-upstream"])
        endpoint = ModelEndpoint("fake", "fake-model", "openai_compatible", url="https://example.invalid")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(ModelHandle, "from_endpoint", return_value=handle(["FINAL: 18"])), \
                mock.patch.object(type(get_kind("math-expr")), "leaks", return_value=True):
            with self.assertRaises(ValueError):
                runner.run(RunContext(ROOT, Path(tmp)), catalog, entries, [endpoint], limit=1, log=lambda _: None)


class Selection(unittest.TestCase):
    rows = [{"benchmark_id": "a", "tags": ["default", "text"]}, {"benchmark_id": "b", "tags": ["text"]},
            {"benchmark_id": "c", "tags": []}]

    def test_ids_tags_all_and_commas(self):
        pick = lambda *s: [r["benchmark_id"] for r in select_rows(self.rows, list(s))]  # noqa: E731
        self.assertEqual(pick("a,c"), ["a", "c"])
        self.assertEqual(pick("text"), ["a", "b"])
        self.assertEqual(pick("all"), ["a", "b", "c"])
        self.assertEqual(pick(), ["a"])
        with self.assertRaises(ValueError):
            pick("nope")


class FactorialPowers(unittest.TestCase):
    def test_power_of_a_factorial_matches_its_parenthesised_form(self):
        from dynbench.benchmarks.kinds.latex import factorial_powers, latex_equal
        # omni-math:1039, gpt-6.1-terra 2026-11-19: (2014!)^{2014} was graded wrong against 2014!^{2014}.
        self.assertTrue(latex_equal(r"\frac{1}{(2014!)^{2014}}", r"\frac{1}{2014!^{2014}}"))
        self.assertEqual(factorial_powers(r"a!^{2}+3!"), r"(a!)^{2}+3!")
        self.assertFalse(latex_equal(r"\frac{1}{2014!}", r"\frac{1}{2014!^{2014}}"))

    def test_tiny_values_are_compared_relatively(self):
        from dynbench.benchmarks.kinds.latex import symbolic_equal
        # math-verify alone says these are equal (absolute tolerance); they differ by a factor of 9.
        self.assertFalse(symbolic_equal(r"\frac{1}{(20!)^{3}}", r"\frac{9}{(20!)^{3}}"))
        self.assertFalse(symbolic_equal(r"\frac{1}{2014!^{2014}}", r"\frac{1}{2014!^{2014}}9"))
        self.assertTrue(symbolic_equal(r"\frac{\sqrt{2}}{2}", r"\frac{1}{\sqrt{2}}"))
        self.assertTrue(symbolic_equal("x+1", "1+x"))


class CertifyTasks(unittest.TestCase):
    def test_named_tasks_are_used_in_order_and_unknown_ones_fail(self):
        catalog = load_catalog(ROOT)
        entry = select(catalog, ["omni-math-upstream"])[0]
        kind = get_kind("math-expr")
        ids = [r.task.task_id for r in kind.load(ROOT, entry, 5)]
        picked = runner.load_records(kind, ROOT, {**entry, "only_tasks": [ids[3], ids[1]]}, 2)
        self.assertEqual([r.task.task_id for r in picked], [ids[3], ids[1]])
        self.assertEqual(len(runner.load_records(kind, ROOT, {**entry, "only_tasks": [ids[3], ids[1]]}, 1)), 1)
        with self.assertRaises(ValueError):
            runner.load_records(kind, ROOT, {**entry, "only_tasks": ["nope"]}, 1)


@unittest.skipUnless(__import__("importlib.util").util.find_spec("swebench"), "optional dependency dynbench[swe]")
class OfficialSweParsers(unittest.TestCase):
    START, END = ">>>>> Start Test Output", ">>>>> End Test Output"

    def test_cargo_and_go_logs_parse_with_the_pinned_upstream_parsers(self):
        from dynbench.benchmarks.kinds.swe import END, START, status_map
        cargo = f"{START}\ntest flags::parse ... ok\ntest search::regex ... FAILED\n{END}"
        self.assertEqual(status_map(cargo, "swebench:burntsushi/ripgrep", "burntsushi__ripgrep-1"),
                         {"flags::parse": "PASSED", "search::regex": "FAILED"})
        go = f"{START}\n--- PASS: TestA (0.00s)\n--- FAIL: TestB (0.01s)\n{END}"
        parsed = status_map(go, "swebench:caddyserver/caddy", "caddyserver__caddy-1")
        self.assertEqual((parsed.get("TestA"), parsed.get("TestB")), ("PASSED", "FAILED"))
        with self.assertRaises(KeyError):  # a repository the pinned package has no parser for
            status_map(cargo, "swebench:nobody/nothing", "x")


class HuggingFaceToken(unittest.TestCase):
    def test_token_goes_to_huggingface_only_and_not_through_redirects(self):
        import urllib.request
        from dynbench.core.env import hf_auth
        with mock.patch.dict("os.environ", {"HF_TOKEN": "hf_secret"}):
            hf = hf_auth(urllib.request.Request("https://huggingface.co/datasets/x/y/resolve/r/f.json"))
            other = hf_auth(urllib.request.Request("https://example.com/huggingface.co"))
        self.assertEqual(hf.unredirected_hdrs.get("Authorization"), "Bearer hf_secret")
        self.assertNotIn("Authorization", hf.headers)              # not copied onto a redirect
        self.assertNotIn("Authorization", {**other.headers, **other.unredirected_hdrs})
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertNotIn("Authorization", hf_auth(urllib.request.Request("https://huggingface.co/x")).unredirected_hdrs)


class DesktopHostNeeds(unittest.TestCase):
    def test_needs_follow_the_environment_backends(self):
        from dynbench.setup import catalog_view
        needs = {r["benchmark_id"]: r["host_needs"] for r in catalog_view.search(ROOT)}
        self.assertEqual(needs["osworld-linux"], ["docker"])          # container backend: any host with Docker
        self.assertEqual(needs["waa-windows"], ["kvm", "x86_64"])      # VM only
        self.assertEqual(needs["macos-ported"], ["kvm-or-tart"])       # VM, or tart on Apple silicon
        report = catalog_view.requirements([r for r in catalog_view.search(ROOT) if r["benchmark_id"] == "macos-ported"],
                                           host={"arch": "arm64", "kvm": False, "docker": True, "tart": False})
        self.assertTrue(report["benchmarks"][0]["problems"])


if __name__ == "__main__":
    unittest.main()
