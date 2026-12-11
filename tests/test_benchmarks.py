"""Task-kind plugins, the v2 catalog and the kind-agnostic runner (no network, no Docker)."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dynbench.adapters.models import api
from dynbench.adapters.models.api import APIModelAdapter, ModelError
from dynbench.benchmarks import capabilities, runner
from dynbench.benchmarks.base import ModelHandle, RunContext, TaskKind, all_kinds, get_kind, register, KINDS
from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.benchmarks.kinds.terminal import TerminalTask, oracle_commands, parse_pytest, parse_reply
from dynbench.core.config import ModelEndpoint
from dynbench.core.models import ModelResponse, TaskSpec
from dynbench.platforms.paths import expand_path

ROOT = Path(__file__).parents[1]


def entry(benchmark_id):
    return next(e for e in load_catalog(ROOT)["benchmarks"] if e["benchmark_id"] == benchmark_id)


def desktop_tasks_present(e):
    """True when the desktop adapter's task_root (and on-demand tasks file, if any) exist locally."""
    config = json.loads((ROOT / e["desktop_config"]).read_text())
    try:
        task_root = Path(expand_path(config["adapters"][e["adapter"]]["task_root"]))
    except ValueError:
        return False
    resolved = task_root if task_root.is_absolute() else (ROOT / task_root)
    if not resolved.exists():
        return False
    if e.get("tasks") and not (ROOT / e["tasks"]).is_file():
        return False
    return True


class FakeAdapter:
    def __init__(self, replies, finish="stop"):
        self.replies, self.finish, self.calls = list(replies), finish, []

    def _next(self):
        text = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(text, Exception):
            raise text
        return ModelResponse(text, "fake-model", {"input_tokens": 3, "output_tokens": 5, "reasoning_tokens": 2}, self.finish)

    def generate(self, task, spec, slot):
        self.calls.append(spec.render(task))
        return self._next()

    def chat(self, messages, spec):
        self.calls.append(json.dumps(messages))
        return self._next()


def handle(replies, finish="stop", config_id="fake"):
    endpoint = ModelEndpoint(config_id, "fake-model", "openai_compatible", url="https://example.invalid")
    return ModelHandle(endpoint, FakeAdapter(replies, finish), "fp")


class CatalogTests(unittest.TestCase):
    def test_kinds_are_registered(self):
        self.assertTrue({"mcq", "math", "code", "judge-qa", "terminal", "desktop"} <= set(all_kinds()))
        with self.assertRaises(ValueError):
            get_kind("nope")

    def test_register_rejects_duplicates(self):
        with self.assertRaises(ValueError):
            @register
            class Duplicate(TaskKind):
                name = "mcq"
        self.assertNotIn("", KINDS)

    def test_catalog_selection(self):
        catalog = load_catalog(ROOT)
        self.assertEqual(len(select(catalog, None)), 4)
        terminal = select(catalog, ["terminal"])
        self.assertIn("terminal-bench-upstream", [e["benchmark_id"] for e in terminal])
        self.assertTrue(all(e["task_kind"] in ("terminal", "harbor", "livecve") for e in terminal))
        self.assertEqual(len(select(catalog, ["all"])), len(catalog["benchmarks"]))
        self.assertEqual({e["task_kind"] for e in select(catalog, ["desktop"])}, {"desktop"})
        with self.assertRaises(ValueError):
            select(catalog, ["no-such-tag"])

    def test_catalog_rejects_bad_entries(self):
        # An inline catalog (no entries_dir) built from the real entries: the rules are the same.
        base = {k: v for k, v in load_catalog(ROOT).items() if k != "entries_dir"}
        bad = [dict(base, benchmarks=base["benchmarks"] + [base["benchmarks"][0]]),
               dict(base, benchmarks=[dict(base["benchmarks"][0], provenance="made-up")]),
               dict(base, benchmarks=[dict(base["benchmarks"][0], benchmark_id="../x")]),
               dict(base, benchmarks=[dict(base["benchmarks"][0], task_kind="nope")]),
               dict(base, schema="v1")]
        judge = entry("simpleqa-upstream")
        bad.append(dict(base, benchmarks=[dict(judge, judge_template_sha256="0" * 64)]))
        with tempfile.TemporaryDirectory() as tmp:
            for i, catalog in enumerate(bad):
                path = Path(tmp) / f"c{i}.json"
                path.write_text(json.dumps(catalog))
                with self.assertRaises(ValueError, msg=str(i)):
                    load_catalog(ROOT, path)

    def test_one_file_per_benchmark(self):
        from dynbench.benchmarks.catalog import read_entry_file
        files = sorted((ROOT / "configs/benchmarks/entries").glob("*.json"))
        self.assertEqual(len(files), len(load_catalog(ROOT)["benchmarks"]))
        self.assertNotIn("benchmarks", json.loads((ROOT / "configs/benchmarks/catalog.json").read_text()))
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "entries"
            folder.mkdir()
            index = Path(tmp) / "catalog.json"
            index.write_text(json.dumps({"schema": "dynbench-catalog/v2", "catalog_id": "t", "entries_dir": "entries"}))
            body = json.loads(files[0].read_text())
            (folder / "renamed.json").write_text(json.dumps(body))
            with self.assertRaises(ValueError):  # the file name must be the benchmark_id
                load_catalog(ROOT, index)
            (folder / "renamed.json").unlink()
            (folder / files[0].name).write_text(json.dumps({**body, "schema": "other"}))
            with self.assertRaises(ValueError):
                read_entry_file(folder / files[0].name)

    def test_validate_all_keeps_references_out_of_model_input(self):
        catalog = load_catalog(ROOT)
        # Desktop tasks live in local upstream checkouts; validate the ones present on this machine.
        entries = [e for e in select(catalog, ["all"]) if e["task_kind"] != "desktop" or desktop_tasks_present(e)]
        report = runner.validate(ROOT, catalog, entries)
        self.assertEqual(report["paid_requests"], 0)
        rows = {r["benchmark_id"]: r for r in report["benchmarks"]}
        self.assertEqual(rows["simpleqa-upstream"]["tasks"], 10)
        self.assertEqual(rows["terminal-bench-upstream"]["tasks"], 22)


class DesktopKindTests(unittest.TestCase):
    def test_desktop_entries_load_and_episode_ids_stay_short(self):
        kind = get_kind("desktop")
        ctx = RunContext(ROOT, Path("/nonexistent"))
        for benchmark_id in ("waa-windows", "osworld-linux", "macos-ported"):
            e = entry(benchmark_id)
            if desktop_tasks_present(e):
                records = kind.load(ROOT, e, 3)
                ids = {kind.episode_id(ctx, e, r, "deepseek-flash-nothink") for r in records}
                self.assertEqual(len(ids), len(records))
                # <run_root>/<id>/ctl/qmp.sock must fit in an AF_UNIX path
                self.assertTrue(all(len(i) <= 50 for i in ids))
                self.assertFalse(any(kind.leaks(r, "") for r in records))

    def test_episode_client_takes_the_endpoint_timeout(self):
        kind = get_kind("desktop")
        e = entry("macos-ported")
        record = kind.load(ROOT, e, 1)[0]
        endpoint = ModelEndpoint("slow", "slow-model", "openai_compatible", url="https://example.invalid",
                                 timeout_s=900)
        seen = {}
        with mock.patch("dynbench.platforms.agent.run_episode", lambda env, adapter, task, **kw: seen.update(kw) or {}), \
                mock.patch("dynbench.platforms.environments.environment_from_config", lambda config, name: None):
            kind._episode(RunContext(ROOT, Path("/nonexistent")), e, record, ModelHandle(endpoint, None, "fp"))
        self.assertEqual(seen["model"].timeout, 900)

    def test_episode_cut_by_a_model_error_is_unscored(self):
        kind = get_kind("desktop")
        e = entry("macos-ported")
        record = kind.load(ROOT, e, 1)[0]
        endpoint = ModelEndpoint("m", "m-model", "openai_compatible", url="https://example.invalid")
        episode = {"final_action": "model_error", "passed": False, "agent_steps": 2,
                   "steps": [{"step": 0, "action_kind": "click"},
                             {"step": 1, "action_kind": "model_error", "http_status": 503, "latency_s": 1.0}]}
        ctx = RunContext(ROOT, Path("/nonexistent"))
        with mock.patch.object(kind, "_episode", lambda *a, **k: episode):
            row = kind.run_task(ctx, e, record, ModelHandle(endpoint, None, "fp"))
        self.assertEqual((row["status"], row["passed"]), ("model_error", None))
        self.assertEqual(row["model_errors"], [{"step": 1, "http_status": 503, "error": None, "latency_s": 1.0}])
        with mock.patch.object(kind, "_episode", lambda *a, **k: {**episode, "final_action": "done"}):
            row = kind.run_task(ctx, e, record, ModelHandle(endpoint, None, "fp"))
        self.assertEqual((row["status"], row["passed"]), ("agent_episode", False))


class RuleAndJudgeTests(unittest.TestCase):
    def test_rule_controls(self):
        ctx = RunContext(ROOT, Path("/nonexistent"))
        for benchmark_id in ("mmlu_pro", "omni-math-upstream"):
            e = entry(benchmark_id)
            kind = get_kind(e["task_kind"])
            rows = kind.controls(ctx, e, kind.load(ROOT, e, 1))
            # gold, wrong, no final line, and the hedge controls
            self.assertTrue(len(rows) >= 5 and all(r["ok"] for r in rows), rows)
        # Keep IntegerMath ("math" kind) controls covered via a synthetic record as well.
        math_record = SimpleNamespace(task=SimpleNamespace(task_id="math:1", payload={"question": "What is 6 * 7?"}),
                                      reference={"answer": "42"})
        math_rows = get_kind("math").controls(ctx, {"benchmark_id": "math-synth"}, [math_record])
        self.assertTrue(len(math_rows) >= 5 and all(r["ok"] for r in math_rows), math_rows)

    def test_single_shot_row_has_common_fields_and_no_text(self):
        e = entry("omni-math-upstream")
        kind = get_kind("math-expr")
        record = kind.load(ROOT, e, 1)[0]
        model = handle(["work\nFINAL: " + record.reference["answer"]])
        row = kind.run_task(RunContext(ROOT, Path("/nonexistent")), e, record, model)
        from dynbench.benchmarks.base import ROW_FIELDS
        self.assertTrue(set(ROW_FIELDS) <= set(row))
        self.assertTrue(row["passed"])
        self.assertNotIn(record.task.payload["question"], json.dumps(row))
        failing = kind.run_task(RunContext(ROOT, Path("/nonexistent")), e, record, handle([ModelError("auth_error")]))
        self.assertEqual((failing["status"], failing["passed"]), ("auth_error", None))

    def test_judge_verdicts_and_truncation(self):
        e = entry("simpleqa-upstream")
        kind = get_kind("judge-qa")
        record = kind.load(ROOT, e, 1)[0]
        self.assertFalse(kind.leaks(record, kind.task_spec(100).render(kind.task_input(record))))
        ctx = RunContext(ROOT, Path("/nonexistent"))
        self.assertEqual(kind.grade(ctx, e, record, "x")["judge_status"], "judge_not_configured")
        # An unreadable judge reply is unscored (judge_unparsed), not NOT_ATTEMPTED as the upstream parser defaulted.
        for reply, verdict, passed in (("A", "CORRECT", True), ("B", "INCORRECT", False), ("no letter", None, None)):
            ctx.judge = handle([reply], config_id="judge")
            graded = kind.grade(ctx, e, record, "candidate")
            self.assertEqual((graded["verdict"], graded["passed"]), (verdict, passed))
            sent = ctx.judge.adapter.calls[0]
            self.assertIn(record.reference["answer"], sent)
            self.assertIn("Predicted answer: candidate", sent)
        ctx.judge = handle(["A"], finish="length", config_id="judge")
        self.assertIsNone(kind.grade(ctx, e, record, "candidate")["passed"])

    def test_judge_controls(self):
        e = entry("simpleqa-upstream")
        kind = get_kind("judge-qa")
        ctx = RunContext(ROOT, Path("/nonexistent"), judge=handle(["A", "B", "C", "A", "B", "C"], config_id="judge"))
        rows = kind.controls(ctx, e, kind.load(ROOT, e, 2))
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(r["ok"] for r in rows))


PYTEST_OK = """============ test session starts ============
collected 2 items
../tests/test_outputs.py ..
========= short test summary info =========
PASSED ../tests/test_outputs.py::test_a
PASSED ../tests/test_outputs.py::test_b
============ 2 passed in 0.01s ============
"""
PYTEST_FAIL = PYTEST_OK.replace("PASSED ../tests/test_outputs.py::test_b", "FAILED ../tests/test_outputs.py::test_b - assert 0")


class TerminalTests(unittest.TestCase):
    def test_parsers(self):
        self.assertEqual(parse_pytest(PYTEST_OK), {"tests_run": 2, "failed_tests": 0, "resolved": True})
        self.assertEqual(parse_pytest(PYTEST_FAIL)["resolved"], False)
        self.assertEqual(parse_pytest("collected 0 items / 1 error")["resolved"], False)
        self.assertEqual(parse_reply("look\n```bash\nls\n```\nthen\n```bash\ncat a\n```"), ("command", "cat a"))
        self.assertEqual(parse_reply("**DONE**"), ("done", None))
        self.assertEqual(parse_reply("thinking..."), ("invalid", None))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "solution.yaml"
            path.write_text("- command: echo hi > a\n  min_timeout_sec: 1\n- command: cat a\n")
            self.assertEqual(oracle_commands(path), ["echo hi > a", "cat a"])

    def _ctx(self, pytest_output):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            out = b""
            if "pytest" in cmd:
                out = pytest_output.encode()
            elif cmd[1] == "exec":
                out = b"hello\n"
            return subprocess.CompletedProcess(cmd, 0, out, b"")

        ctx = RunContext(ROOT, Path("/nonexistent"), options={"docker_run": fake_run, "max_steps": 4})
        return ctx, calls

    def _patched(self):
        info = {"image": "dynbench-tb/x:1", "image_id": "sha256:" + "a" * 64, "context_sha256": "c" * 64,
                "base_images": ["base@sha256:" + "b" * 64]}
        return (mock.patch.object(TerminalTask, "task_image", return_value=info),
                mock.patch.object(TerminalTask, "_task_dir", return_value=Path("/upstream/task")),
                mock.patch.object(TerminalTask, "_pytest_site", return_value=Path("/site")))

    def test_pytest_wheels_are_downloaded_into_an_existing_but_incomplete_dir(self):
        # A failed earlier download leaves the wheels dir behind; the next run must download again.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wheels").mkdir()
            e = {"pytest_wheels_dir": "wheels", "pytest_wheels": {"pytest-8.4.1-py3-none-any.whl": "0" * 64}}
            ctx = RunContext(root, root / "state")
            with mock.patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "pip")) as run:
                with self.assertRaises(subprocess.CalledProcessError):
                    TerminalTask()._pytest_site(ctx, e)
            self.assertIn("download", run.call_args[0][0])

    def test_agent_episode_is_graded_in_its_container_and_cleaned_up(self):
        e = entry("terminal-bench-upstream")
        kind = get_kind("terminal")
        record = kind.load(ROOT, e, 1)[0]
        ctx, calls = self._ctx(PYTEST_OK)
        model = handle(["```bash\necho hello > hello.txt\n```", "DONE"])
        a, b, c = self._patched()
        with a, b, c:
            row = kind.run_task(ctx, e, record, model)
        self.assertTrue(row["passed"])
        self.assertEqual((row["agent_steps"], row["commands_run"], row["finish_reason"]), (2, 1, "done"))
        self.assertFalse(row["reference_in_model_input"])
        self.assertEqual(row["usage"]["output_tokens"], 10)
        start = next(cmd for cmd in calls if cmd[1] == "run")
        self.assertIn("--network", start)
        self.assertEqual(start[start.index("--network") + 1], "none")
        name = start[start.index("--name") + 1]
        self.assertEqual(calls[-1][:4], ["docker", "rm", "-f", "-v"])
        self.assertEqual(calls[-1][-1], name)
        # tests are copied in only after the agent finished, and stale /tests is removed first
        cp = [i for i, cmd in enumerate(calls) if cmd[1] == "cp"]
        rm_tests = next(i for i, cmd in enumerate(calls) if "/tests" in cmd and "rm" in cmd)
        agent = [i for i, cmd in enumerate(calls) if cmd[1] == "exec" and "echo hello > hello.txt" in cmd]
        self.assertTrue(agent and max(agent) < rm_tests < min(cp))
        # the model saw the instruction but never the tests
        self.assertNotIn("test_outputs", "".join(model.adapter.calls))
        self.assertNotIn("echo hello", json.dumps(row))

    def test_failing_tests_and_controls(self):
        e = entry("terminal-bench-upstream")
        kind = get_kind("terminal")
        record = kind.load(ROOT, e, 1)[0]
        ctx, _ = self._ctx(PYTEST_FAIL)
        a, b, c = self._patched()
        with a, b, c:
            row = kind.run_task(ctx, e, record, handle(["DONE"]))
            self.assertIs(row["passed"], False)
            no_op = kind._control(ctx, e, record, "no_op")
        self.assertTrue(no_op["ok"])
        self.assertFalse(no_op["observed_pass"])

    def test_truncated_reply_gets_feedback_not_a_command(self):
        e = entry("terminal-bench-upstream")
        kind = get_kind("terminal")
        record = kind.load(ROOT, e, 1)[0]
        ctx, calls = self._ctx(PYTEST_FAIL)
        a, b, c = self._patched()
        with a, b, c:
            row = kind.run_task(ctx, e, record, handle(["thinking"], finish="length"))
        self.assertEqual((row["truncated_turns"], row["commands_run"], row["finish_reason"]), (4, 0, "max_steps"))
        self.assertTrue(row["output_truncated"])

    def test_episode_without_a_reply_is_unscored(self):
        e = entry("terminal-bench-upstream")
        kind = get_kind("terminal")
        record = kind.load(ROOT, e, 1)[0]
        ctx, _ = self._ctx(PYTEST_FAIL)
        a, b, c = self._patched()
        with a, b, c:
            row = kind.run_task(ctx, e, record, handle([ModelError("transport_error")]))
        self.assertEqual((row["status"], row["passed"], row["agent_steps"]), ("model_error", None, 1))


SWE_LOG = """+ pytest -rA testing/test_x.py
>>>>> Start Test Output
PASSED testing/test_x.py::test_new
PASSED testing/test_x.py::test_old[a - b]
FAILED testing/test_x.py::test_other - AssertionError
>>>>> End Test Output
"""
SWE_DATA = {"problem_statement": "The widget breaks on empty input.", "patch": "diff --git a/src/w.py b/src/w.py\n+fix\n",
            "test_patch": "diff --git a/testing/test_x.py b/testing/test_x.py\n+test\n",
            "FAIL_TO_PASS": ["testing/test_x.py::test_new"], "PASS_TO_PASS": ["testing/test_x.py::test_old[a"],
            "eval_script": "#!/bin/bash\npython -m pip install -e .\n: '>>>>> Start Test Output'\n"}


class SWETests(unittest.TestCase):
    def setUp(self):
        from dynbench.benchmarks.base import sha
        from dynbench.benchmarks.kinds.swe import FIELDS
        self._tmp = tempfile.TemporaryDirectory()
        self.swe_root = Path(self._tmp.name)
        bench = self.swe_root / "benchmarks" / "swe-synth"
        bench.mkdir(parents=True)
        hashes = {k: sha(SWE_DATA[k] if isinstance(SWE_DATA[k], str) else json.dumps(SWE_DATA[k])) for k in FIELDS}
        task = {"task_id": "swe-synth:acme__widget-1", "benchmark_id": "swe-synth-upstream", "source_revision": "a" * 40,
                "payload": {"instance_id": "acme__widget-1", "repo": "acme/widget",
                            "image": "swebench/sweb.eval.x86_64.acme_1776_widget-1@sha256:" + "c" * 64},
                "reference": {"log_parser": "parse_log_pytest", "sha256": hashes}}
        (bench / "tasks.jsonl").write_text(json.dumps(task) + "\n")
        (bench / "source.json").write_text(json.dumps({"dataset": "https://huggingface.co/datasets/acme/swe-synth",
                                                       "revision": "a" * 40, "file": "data/test.parquet",
                                                       "sha256": "b" * 64}))
        self.swe_entry = {"benchmark_id": "swe-synth-upstream", "task_kind": "swe-patch", "provenance": "upstream",
                          "tasks": "benchmarks/swe-synth/tasks.jsonl", "source": "benchmarks/swe-synth/source.json"}

    def tearDown(self):
        self._tmp.cleanup()

    def test_upstream_log_and_resolution_rules(self):
        from dynbench.benchmarks.kinds.swe import offline_eval_script, parse_log_pytest, resolution, status_map
        status = status_map(SWE_LOG, "parse_log_pytest")
        # upstream quirk kept: " - " is only rewritten on FAILED lines, so a parametrised id splits at its space
        self.assertEqual(status, {"testing/test_x.py::test_new": "PASSED", "testing/test_x.py::test_old[a": "PASSED",
                                  "testing/test_x.py::test_other": "FAILED"})
        self.assertIsNone(status_map(SWE_LOG.replace(">>>>> End Test Output", ""), "parse_log_pytest"))
        self.assertEqual(parse_log_pytest("PASSED\nXFAIL t::a"), {"t::a": "XFAIL"})
        self.assertTrue(resolution(status, ["testing/test_x.py::test_new"], [])["resolved"])
        # a test that never ran counts as failed, and so does a log without markers
        self.assertFalse(resolution(status, ["testing/test_x.py::test_missing"], [])["resolved"])
        self.assertFalse(resolution(None, [], [])["resolved"])
        script, changes = offline_eval_script(SWE_DATA["eval_script"])
        self.assertIn("--no-index", script)
        self.assertEqual(len(changes), 1)

    def _ctx(self, patch: bytes, apply_ok=True, log=SWE_LOG):
        calls, state = [], {"applied": False}

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            joined, code, out = " ".join(cmd), 0, b""
            if cmd[1] == "run":
                state["applied"] = False
            if "rev-parse" in cmd:
                out = b"c0ffee\n"
            elif "diff --cached" in joined:
                out = patch
            elif "/tmp/patch.diff" in joined and cmd[1] == "exec":
                code, state["applied"] = (0, True) if apply_ok else (1, False)
            elif "/eval.sh" in joined and cmd[1] == "exec":
                # the new test passes only once a patch went in
                out = (log if state["applied"] else log.replace("PASSED testing/test_x.py::test_new",
                                                                "FAILED testing/test_x.py::test_new")).encode()
            elif cmd[1] == "exec":
                out = b"ok\n"
            return subprocess.CompletedProcess(cmd, code, out, b"")

        return RunContext(self.swe_root, Path("/nonexistent"), options={"docker_run": fake_run, "max_steps": 3}), calls

    def _patched(self, data=SWE_DATA):
        from dynbench.benchmarks.kinds.swe import SWEPatchTask
        info = {"image": "swebench/x@sha256:" + "a" * 64, "image_id": "sha256:" + "a" * 64}
        return (mock.patch.object(SWEPatchTask, "task_image", return_value=info),
                mock.patch.object(SWEPatchTask, "materialized", return_value=data))

    def test_patch_is_collected_and_graded_in_a_fresh_container(self):
        e = self.swe_entry
        kind = get_kind("swe-patch")
        kind.check_entry(self.swe_root, e)
        record = kind.load(self.swe_root, e, 1)[0]
        self.assertNotIn("problem_statement", record.task.payload)
        ctx, calls = self._ctx(b"diff --git a/src/w.py b/src/w.py\n+agent fix\n")
        model = handle(["```bash\nsed -i s/a/b/ src/w.py\n```", "DONE"])
        a, b = self._patched()
        with a, b:
            row = kind.run_task(ctx, e, record, model)
        self.assertIs(row["passed"], True)
        self.assertFalse(row["reference_in_model_input"])
        self.assertEqual(row["grading"]["patch_applied_with"], "git apply --verbose")
        self.assertEqual(row["grading"]["fail_to_pass"], [1, 1])
        starts = [cmd for cmd in calls if cmd[1] == "run"]
        self.assertEqual(len(starts), 2)
        agent, grader = (cmd[cmd.index("--name") + 1] for cmd in starts)
        self.assertNotEqual(agent, grader)
        self.assertTrue(all(cmd[cmd.index("--network") + 1] == "none" for cmd in starts))
        removed = [cmd[-1] for cmd in calls if cmd[1] == "rm"]
        self.assertEqual(removed, [agent, grader])
        # the agent container is gone before the grader starts; the model saw the issue, never the patches
        self.assertLess(calls.index(["docker", "rm", "-f", "-v", agent]), calls.index(starts[1]))
        sent = "".join(model.adapter.calls)
        self.assertIn("empty input", sent)
        self.assertNotIn("+fix", sent)
        agent_cmds = [cmd for cmd in calls if cmd[1] == "exec" and "sed -i s/a/b/ src/w.py" in cmd[-1]]
        self.assertTrue(agent_cmds and agent_cmds[0][-1].startswith("source /opt/miniconda3/bin/activate"))
        self.assertNotIn("empty input", json.dumps(row))

    def test_empty_or_unappliable_patch_never_resolves(self):
        e = self.swe_entry
        kind = get_kind("swe-patch")
        record = kind.load(self.swe_root, e, 1)[0]
        a, b = self._patched()
        with a, b:
            ctx, _ = self._ctx(b"")
            row = kind.run_task(ctx, e, record, handle(["DONE"]))
            self.assertIs(row["passed"], False)
            # a transport error before any reply leaves the row unscored, though the empty patch was graded
            ctx, _ = self._ctx(b"")
            row = kind.run_task(ctx, e, record, handle([ModelError("transport_error")]))
            self.assertEqual((row["status"], row["passed"]), ("model_error", None))
            ctx, calls = self._ctx(b"diff --git a/x b/x\n+y\n", apply_ok=False)
            grading = kind.grade_patch(ctx, e, record, b"diff --git a/x b/x\n+y\n")
            # a model episode whose patch does not apply is scored as a failure, not left unscored
            ctx, _ = self._ctx(b"diff --git a/x b/x\n+y\n", apply_ok=False)
            row = kind.run_task(ctx, e, record, handle(["DONE"]))
            self.assertEqual((row["grading"]["grader_status"], row["passed"]), ("patch_apply_failed", False))
        self.assertEqual(grading["grader_status"], "patch_apply_failed")
        self.assertIs(grading["passed"], False)
        self.assertFalse(any("/eval.sh" in " ".join(cmd) and cmd[1] == "exec" for cmd in calls))
        self.assertEqual(sum("/tmp/patch.diff" in " ".join(cmd) and cmd[1] == "exec" for cmd in calls), 3)

    def test_controls_and_leak_check(self):
        e = self.swe_entry
        kind = get_kind("swe-patch")
        record = kind.load(self.swe_root, e, 1)[0]
        a, b = self._patched()
        with a, b:
            ctx, _ = self._ctx(b"")
            rows = kind.controls(ctx, e, [record])
        self.assertEqual([r["control"] for r in rows], ["empty_patch", "gold_patch"])
        self.assertTrue(all(r["ok"] for r in rows))
        leaky = {**SWE_DATA, "problem_statement": "Apply this: " + SWE_DATA["patch"]}
        a, b = self._patched(leaky)
        with a, b:
            ctx, _ = self._ctx(b"")
            row = kind.run_task(ctx, e, record, handle(["DONE"]))
        self.assertTrue(row["reference_in_model_input"])

    def test_prepared_fields_are_checked_against_pinned_hashes(self):
        from dynbench.benchmarks.kinds.swe import FIELDS
        kind = get_kind("swe-patch")
        record = kind.load(self.swe_root, self.swe_entry, 1)[0]
        self.assertEqual(set(record.reference["sha256"]), set(FIELDS))
        self.assertIn("@sha256:", record.task.payload["image"])
        with self.assertRaises(ValueError):
            kind._verify(record, {k: "tampered" for k in FIELDS})


class RunnerTests(unittest.TestCase):
    def test_resume_checks_protocol_and_data_in_mixed_journal(self):
        catalog = load_catalog(ROOT)
        base = select(catalog, ["mmlu_pro-upstream"])[0]
        model = handle(["FINAL: F"])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ModelHandle, "from_endpoint", return_value=model):
            root = Path(tmp)
            tasks = root / "tasks.jsonl"
            first_task = (ROOT / base["tasks"]).read_text().splitlines()[0]
            tasks.write_text(first_task + "\n")
            entry = {**base, "tasks": tasks.name, "source": str(ROOT / base["source"])}
            journal = root / "journal.jsonl"
            ctx = RunContext(root, root, max_output_tokens=128)

            def run():
                report = runner.run(ctx, catalog, [entry], [model.endpoint], limit=1, journal=journal,
                                    resume_from=journal, log=lambda _: None)
                return report["models"][0]["results"][0]

            original = run()
            legacy = dict(original)
            del legacy["resume_fingerprint"]
            journal.write_text(json.dumps(legacy) + "\n")
            self.assertFalse(run().get("resumed"))
            ctx.max_output_tokens = 512
            self.assertEqual(run()["max_output_tokens"], 512)
            ctx.max_output_tokens = 128
            self.assertTrue(run()["resumed"])
            ctx.options.update(compile_cpus=8, tmpfs_mb=1536, keep_answers=True)
            reused = run()
            self.assertTrue(reused["resumed"])
            self.assertNotIn("answer_extracted", reused)
            tasks.write_text(first_task + "\n\n")
            fresh = run()
            self.assertFalse(fresh.get("resumed"))
            self.assertIn("answer_extracted", fresh)
            saved = journal.read_bytes()
            ctx.options.update(compile_cpus=2, tmpfs_mb=512, keep_answers=False)
            reused = run()
            self.assertTrue(reused["resumed"])
            self.assertNotIn("answer_extracted", reused)
            ctx.options["keep_answers"] = True
            self.assertEqual(run()["answer_extracted"], fresh["answer_extracted"])
            self.assertEqual(journal.read_bytes(), saved)
            self.assertEqual(len(model.adapter.calls), 4)

    def test_inconsistent_grader_verdict_is_journaled_as_unscored(self):
        from dynbench.core.layer_contracts import GradeResult
        catalog = load_catalog(ROOT)
        entries = select(catalog, ["mmlu_pro-upstream"])
        model = handle(["FINAL: F"])
        kind = get_kind("mcq")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ModelHandle, "from_endpoint", return_value=model), \
                mock.patch.object(kind, "grade", side_effect=[
                    {"grading": {"grader_status": "grader_error"}, "passed": False},
                    GradeResult(passed=True, grader_id="demo"),
                ]):
            journal = Path(tmp) / "run.jsonl"
            report = runner.run(RunContext(ROOT, Path(tmp)), catalog, entries, [model.endpoint], limit=2,
                                journal=journal, log=lambda _: None)
            self.assertEqual(report["models"][0]["unscored"], 1)
            row, typed = map(json.loads, journal.read_text().splitlines())
            self.assertIsNone(row["passed"])
            self.assertEqual(row["status"], "protocol_error")
            self.assertTrue(typed["passed"])
            self.assertEqual(typed["grader_id"], "demo")

    def test_invalid_typed_grade_preserves_model_response_in_journal(self):
        from dynbench.core.layer_contracts import GradeResult
        catalog = load_catalog(ROOT)
        entries = select(catalog, ["mmlu_pro-upstream"])
        model = handle(["FINAL: F"])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ModelHandle, "from_endpoint", return_value=model), \
                mock.patch.object(get_kind("mcq"), "grade", side_effect=lambda *a, **kw: GradeResult(None)):
            journal = Path(tmp) / "run.jsonl"
            runner.run(RunContext(ROOT, Path(tmp)), catalog, entries, [model.endpoint], limit=1,
                       journal=journal, log=lambda _: None)
            row = json.loads(journal.read_text())
            self.assertEqual((row["passed"], row["status"]), (None, "protocol_error"))
            self.assertIn("response_sha256", row)

    def test_journal_and_resume(self):
        catalog = load_catalog(ROOT)
        entries = select(catalog, ["mmlu_pro-upstream"])
        endpoint = ModelEndpoint("fake", "fake-model", "openai_compatible", url="https://example.invalid")
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "j.jsonl"
            ctx = RunContext(ROOT, Path(tmp))
            with mock.patch.object(ModelHandle, "from_endpoint", return_value=handle(["FINAL: F"])):
                first = runner.run(ctx, catalog, entries, [endpoint], limit=2, journal=journal, log=lambda _: None)
            self.assertEqual(len(journal.read_text().splitlines()), 2)
            self.assertEqual(first["models"][0]["per_benchmark"]["mmlu_pro-upstream"]["passed"], 1)
            with mock.patch.object(ModelHandle, "from_endpoint", return_value=handle([ModelError("auth_error")])):
                again = runner.run(ctx, catalog, entries, [endpoint], limit=3, journal=journal, resume_from=journal,
                                   log=lambda _: None)
            rows = again["models"][0]["results"]
            self.assertEqual([r.get("resumed", False) for r in rows], [True, True, False])
            self.assertEqual(rows[2]["status"], "auth_error")
            self.assertEqual(again["models"][0]["unscored"], 1)
            self.assertEqual(again["schema"], "dynbench-run/v1")

    def test_resume_retries_transient_failures_only(self):
        catalog = load_catalog(ROOT)
        entries = select(catalog, ["mmlu_pro-upstream"])
        endpoint = ModelEndpoint("fake", "fake-model", "openai_compatible", url="https://example.invalid")
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "j.jsonl"
            ctx = RunContext(ROOT, Path(tmp))
            with mock.patch.object(ModelHandle, "from_endpoint",
                                   return_value=handle([ModelError("rate_limited"), ModelError("auth_error")])):
                runner.run(ctx, catalog, entries, [endpoint], limit=2, journal=journal, log=lambda _: None)
            with mock.patch.object(ModelHandle, "from_endpoint", return_value=handle(["FINAL: F"])):
                again = runner.run(ctx, catalog, entries, [endpoint], limit=2, journal=journal, resume_from=journal,
                                   log=lambda _: None)
            rows = again["models"][0]["results"]
            # The throttled row is asked again; the auth failure is final and kept as recorded.
            self.assertEqual([(r.get("resumed", False), r["status"]) for r in rows],
                             [(False, "model_response"), (True, "auth_error")])

    def test_resume_retries_a_throttled_judge(self):
        answered = {"passed": None, "status": "model_response"}
        self.assertTrue(runner.retry_on_resume({**answered, "judge_status": "rate_limited"}))
        self.assertFalse(runner.retry_on_resume({**answered, "judge_status": "auth_error"}))
        self.assertFalse(runner.retry_on_resume({"passed": False, "status": "rate_limited"}))

    def test_reports_in_the_same_second_do_not_overwrite(self):
        from dynbench.cli.bench import _write
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(output=None, state_dir=Path(tmp))
            with mock.patch("time.strftime", return_value="20261103T000000"):
                paths = [_write(args, {"n": n}, "run") for n in range(3)]
            self.assertEqual(len(set(paths)), 3)
            self.assertEqual([json.loads(p.read_text())["n"] for p in paths], [0, 1, 2])

    def test_judge_kind_requires_a_judge(self):
        catalog = load_catalog(ROOT)
        endpoint = ModelEndpoint("fake", "fake-model", "openai_compatible", url="https://example.invalid")
        with self.assertRaises(ValueError):
            runner.run(RunContext(ROOT, Path("/nonexistent")), catalog, select(catalog, ["judge"]), [endpoint], limit=1)


class CapabilityTests(unittest.TestCase):
    def test_kinds_use_known_harnesses_and_words(self):
        for name, kind in all_kinds().items():
            harness = capabilities.HARNESSES[kind.harness]
            self.assertLessEqual(set(kind.needs_model), set(harness["model"]), name)
            self.assertLessEqual(set(kind.needs_actions), set(harness["actions"]), name)
        self.assertEqual(capabilities.needs(get_kind("desktop"), {}),
                         {"harness": "desktop-loop", "model": ["image", "text"], "actions": ["gui"]})

    def test_catalog_rejects_needs_the_harness_cannot_meet(self):
        # An inline catalog (no entries_dir) built from the real entries: the rules are the same.
        base = {k: v for k, v in load_catalog(ROOT).items() if k != "entries_dir"}
        first = base["benchmarks"][0]
        bad = [{"model": ["audio"]}, {"actions": ["teleport"]}, {"model": "text"}, {"modality": ["text"]}]
        with tempfile.TemporaryDirectory() as tmp:
            for i, requires in enumerate(bad):
                path = Path(tmp) / f"r{i}.json"
                path.write_text(json.dumps(dict(base, benchmarks=[dict(first, requires=requires)])))
                with self.assertRaises(ValueError, msg=str(requires)):
                    load_catalog(ROOT, path)
            path = Path(tmp) / "ok.json"
            path.write_text(json.dumps(dict(base, benchmarks=[dict(first, requires={"model": ["text"]})])))
            self.assertEqual(len(load_catalog(ROOT, path)["benchmarks"]), 1)

    def test_model_gaps_name_the_missing_input(self):
        text = ModelEndpoint("t", "m", "openai_compatible", url="https://example.invalid")
        vision = ModelEndpoint("v", "m", "openai_compatible", url="https://example.invalid", capabilities=("text", "image"))
        entries = [entry("mmlu_pro"), entry("osworld-linux")]
        self.assertEqual(capabilities.model_gaps(entries, [text, vision]),
                         [{"benchmark_id": "osworld-linux", "config_id": "t", "missing": ["image"]}])

    def test_export_matches_committed_file(self):
        self.assertEqual(json.loads((ROOT / "configs/capabilities.json").read_text()), capabilities.export())


class ChatBodyTests(unittest.TestCase):
    def test_audio_encoding_is_an_endpoint_option(self):
        original = {"type": "input_audio", "input_audio": {"format": "wav", "data": "YWJj"}}
        uri = "data:audio/wav;base64,YWJj"
        prefixed = {"type": "input_audio", "input_audio": {"format": "wav", "data": uri}}
        messages = [{"role": "user", "content": [{"type": "text", "text": "Listen."}, original, prefixed]}]
        for enabled, expected in ((True, uri), (False, "YWJj")):
            with self.subTest(enabled=enabled):
                sent = self._body("openai_compatible", messages, audio_data_uri=enabled)
                content = sent["body"]["messages"][0]["content"]
                self.assertEqual(content[1]["input_audio"]["data"], expected)
                self.assertEqual(content[2], prefixed)
        self.assertEqual(original["input_audio"]["data"], "YWJj")
        with self.assertRaises(ValueError):
            ModelEndpoint("bad", "m", "anthropic_messages", audio_data_uri=True)

    def _body(self, protocol, messages, **extra):
        endpoint = ModelEndpoint("x", "m", protocol, url="https://example.invalid", key_env="DYNBENCH_TEST_KEY", **extra)
        captured = {}

        def fake_post(url, headers, body, **kwargs):
            captured.update(url=url, body=body)
            if protocol == "openai_compatible":
                return {"model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
            if protocol == "openai_responses":
                return {"model": "m", "status": "completed", "output": [], "usage": {}}
            return {"model": "m", "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": {}}

        with mock.patch.dict(os.environ, {"DYNBENCH_TEST_KEY": "k"}), mock.patch.object(api, "post_json", fake_post):
            APIModelAdapter(endpoint).chat(messages, TaskSpec(max_output_tokens=64))
        return captured

    def test_bodies(self):
        convo = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"},
                 {"role": "assistant", "content": "A"}, {"role": "user", "content": "U2"}]
        openai = self._body("openai_compatible", convo, thinking="enabled")
        self.assertTrue(openai["url"].endswith("/chat/completions"))
        self.assertEqual(openai["body"]["messages"], convo)
        self.assertEqual(openai["body"]["thinking"], {"type": "enabled"})
        self.assertEqual(openai["body"]["max_tokens"], 64)
        anthropic = self._body("anthropic_messages", convo)
        self.assertEqual(anthropic["body"]["system"], "S")
        self.assertEqual([m["role"] for m in anthropic["body"]["messages"]], ["user", "assistant", "user"])
        single = self._body("openai_responses", [{"role": "user", "content": "U"}])
        self.assertEqual(single["body"]["input"], "U")
        multi = self._body("openai_responses", convo)
        self.assertEqual(multi["body"]["input"], convo)

    def test_openai_endpoint_can_omit_system_messages(self):
        convo = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
        body = self._body("openai_compatible", convo, send_system_prompt=False)["body"]
        self.assertEqual(body["messages"], [{"role": "user", "content": "U"}])

    def test_anthropic_endpoint_can_omit_system_prompt(self):
        convo = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
        body = self._body("anthropic_messages", convo, send_system_prompt=False)["body"]
        self.assertNotIn("system", body)
        self.assertEqual(body["messages"], [{"role": "user", "content": "U"}])

    def test_anthropic_multi_turn_gets_one_cache_breakpoint_on_the_last_user_turn(self):
        convo = [{"role": "user", "content": "U"}, {"role": "assistant", "content": "A"}, {"role": "user", "content": "U2"}]
        turns = self._body("anthropic_messages", convo)["body"]["messages"]
        self.assertEqual(turns[0]["content"], "U")
        self.assertEqual(turns[2]["content"], [{"type": "text", "text": "U2", "cache_control": {"type": "ephemeral"}}])
        self.assertEqual(convo[2]["content"], "U2")  # the caller's conversation is not modified
        off = self._body("anthropic_messages", convo, prompt_cache=False)["body"]["messages"]
        self.assertEqual(off[2]["content"], "U2")
        single = self._body("anthropic_messages", [{"role": "user", "content": "U"}])["body"]["messages"]
        self.assertEqual(single[0]["content"], "U")

    def test_cached_input_tokens_are_recorded_for_each_provider(self):
        for protocol, usage, expected in (
                ("openai_compatible", {"prompt_tokens": 10, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 8}}, 8),
                ("anthropic_messages", {"input_tokens": 3, "output_tokens": 2, "cache_read_input_tokens": 7,
                                        "cache_creation_input_tokens": 5}, 7)):
            endpoint = ModelEndpoint("x", "m", protocol, url="https://example.invalid", key_env="DYNBENCH_TEST_KEY")
            reply = ({"model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": usage}
                     if protocol == "openai_compatible" else
                     {"model": "m", "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": usage})
            with mock.patch.dict(os.environ, {"DYNBENCH_TEST_KEY": "k"}), \
                    mock.patch.object(api, "post_json", lambda *a, **k: dict(reply)):
                got = APIModelAdapter(endpoint).chat([{"role": "user", "content": "U"}], TaskSpec(max_output_tokens=64)).usage
            self.assertEqual(got["cached_input_tokens"], expected)
            if protocol == "anthropic_messages":
                self.assertEqual(got["cache_write_input_tokens"], 5)


if __name__ == "__main__":
    unittest.main()


class PassRateIntervalTests(unittest.TestCase):
    def test_wilson_interval_bounds(self):
        from dynbench.benchmarks.runner import summarize, wilson_interval
        self.assertIsNone(wilson_interval(0, 0))
        low, high = wilson_interval(28, 30)
        self.assertTrue(0.77 < low < 0.79 and 0.98 < high < 0.99, (low, high))
        self.assertEqual(wilson_interval(0, 5)[0], 0.0)
        self.assertEqual(wilson_interval(5, 5)[1], 1.0)
        rows = [{"passed": True}, {"passed": False}, {"passed": None}]
        summary = summarize(rows)
        self.assertEqual((summary["scored"], summary["pass_rate"]), (2, 0.5))
        self.assertEqual(len(summary["pass_rate_ci95"]), 2)
