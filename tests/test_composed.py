"""Composed tasks (docs/arch/composable_tasks.md): assets, inputs, interactions, extractors, graders and judges."""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.compose import assets as A
from dynbench.compose import graders as G
from dynbench.compose import judges as J
from dynbench.execution.docker import DockerTask
from test_benchmarks import handle

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def record(task_id, payload, reference):
    return ContainerTaskRecord(DockerTask(task_id, payload, source_revision="r"), reference)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.kind = get_kind("composed")
        self.ctx = RunContext(self.root, self.root / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def asset(self, name, data):
        path = self.root / name
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return {"source": f"file:{name}", "sha256": sha(data)}

    def entry(self, composition, roles=None):
        (self.root / "tasks.jsonl").write_text("")
        out = {"benchmark_id": "c", "task_kind": "composed", "provenance": "upstream", "tasks": "tasks.jsonl",
               "revision": "r", "composition": composition}
        if roles:
            out["roles"] = roles
        return out


class Assets(Base):
    def test_pinned_cached_and_checked(self):
        spec = self.asset("doc.txt", "hello")
        path = A.fetch(self.root, self.ctx.state_dir, "doc", spec)
        self.assertEqual(path.name, spec["sha256"])
        self.assertEqual(A.value(path, spec), "hello")
        with self.assertRaises(A.AssetError):
            A.fetch(self.root, self.ctx.state_dir, "bad", {**spec, "sha256": "0" * 64})
        for bad in ({"source": "file:doc.txt"}, {"source": "ftp://x", "sha256": "0" * 64},
                    {"source": "hf://datasets/a/b/f.json", "sha256": "0" * 64}):
            with self.assertRaises(A.AssetError):
                A.check_spec("x", bad)
        A.check_spec("ok", {"source": "hf://datasets/a/b@0123abcd/f.parquet", "sha256": "0" * 64})
        A.check_spec("ok", {"source": "git+https://github.com/o/r@0123abcd#dir/f.json", "sha256": "0" * 64})

    def test_data_proxy_is_for_downloads_only(self):
        with mock.patch.dict("os.environ", {"DYNBENCH_DATA_PROXY": "http://127.0.0.1:7890"}):
            handlers = A._opener().handlers
        proxy = next(h for h in handlers if h.__class__.__name__ == "ProxyHandler")
        self.assertEqual(proxy.proxies.get("https"), "http://127.0.0.1:7890")


class Graders(unittest.TestCase):
    def test_extract_and_grade(self):
        self.assertEqual(G.EXTRACTORS["json-field"].extract('x {"answer": "42"}', {}), "42")
        self.assertEqual(G.EXTRACTORS["boxed"].extract(r"so \boxed{7}", {}), "7")
        exact = G.GRADERS["exact"].grade
        self.assertTrue(exact("Paris.", {"answer": "paris"}, {}, {})["passed"])
        self.assertTrue(exact("Lutetia", {"answer": "Paris", "aliases": ["Lutetia"]}, {}, {})["passed"])
        self.assertFalse(exact("Paris or Lyon", {"answer": "Paris"}, {}, {})["passed"])
        f1 = G.GRADERS["set-f1"].grade("a, b, c", {"answer": ["a", "b"]}, {"threshold": 0.8}, {})
        self.assertEqual((f1["passed"], f1["score"]), (True, 0.8))
        self.assertTrue(G.GRADERS["grid"].grade("1 2\n3 4", {"answer": [[1, 2], [3, 4]]}, {}, {})["passed"])
        self.assertTrue(G.GRADERS["number"].grade("about 3.14", {"answer": "3.1416"}, {"abs_tol": 0.01}, {})["passed"])
        self.assertFalse(G.GRADERS["number"].grade("3 or 4", {"answer": "3"}, {}, {})["passed"])
        sim = G.GRADERS["similarity"].grade("PREFIX abc", {"answer": "PREFIX abd", "required_prefix": "PREFIX"},
                                            {"threshold": 0.5}, {})
        self.assertTrue(sim["passed"])
        self.assertEqual(G.GRADERS["abstain"].grade("I don't know", {"answer": "x"}, {}, {})["outcome"], "abstained")
        self.assertEqual(G.GRADERS["abstain"].grade("y", {"answer": "x"}, {}, {})["score"], -1)

    def test_verdict_formats(self):
        self.assertTrue(J.parse("## Equivalence Judgement\nTRUE\n## Justification ...",
                                {"format": "field", "field": "Equivalence Judgement"}))
        self.assertFalse(J.parse("Equivalence Judgement: FALSE", {"format": "field", "field": "Equivalence Judgement"}))
        self.assertTrue(J.parse('{"verdict": "CORRECT"}', {"format": "json", "field": "verdict"}))
        self.assertIsNone(J.parse("maybe", {"format": "word"}))
        self.assertFalse(J.parse("Answer: B", {"format": "letter"}))


class ComposedKind(Base):
    def test_hash_only_task_text_and_answer_with_controls(self):
        rows = "id,problem,answer\n7,What is 6*7?,42\n"
        data = self.asset("data.csv", rows)
        entry = self.entry({
            "assets": {"data": data},
            "inputs": {"template": "{question}\nEnd with FINAL: <number>.",
                       "fields": {"question": {"asset": "data", "match": {"id": "payload.id"}, "column": "problem",
                                               "sha256": "reference.sha256.question"}}},
            "answer": {"extract": "final-line"}, "grader": {"type": "number"}})
        self.kind.check_entry(self.root, entry)
        rec = record("t7", {"id": "7"}, {"answer": {"from": {"asset": "data", "match": {"id": "payload.id"},
                                                            "column": "answer"}},
                                         "sha256": {"question": sha("What is 6*7?")}})
        text, images, messages = self.kind.render(self.ctx, entry, rec)
        self.assertIn("What is 6*7?", text)
        self.assertTrue(self.kind.grade(self.ctx, entry, rec, "FINAL: 42")["passed"])
        controls = self.kind.controls(self.ctx, entry, [rec])
        self.assertTrue(controls and all(c["ok"] for c in controls), controls)
        tampered = record("t7", {"id": "7"}, {"answer": "42", "sha256": {"question": sha("other")}})
        with self.assertRaises(ValueError):
            self.kind.render(self.ctx, entry, tampered)

    def test_images_chat_and_full_run(self):
        image = self.asset("a.png", PNG)
        entry = self.entry({"inputs": {"template": "{question}", "images": ["payload.pics"], "system": "Be brief."},
                            "interaction": {"type": "chat"}, "answer": {"extract": "last-line"},
                            "grader": {"type": "exact"}})
        rec = record("t1", {"question": "Colour?", "pics": ["img"], "_assets": {"img": image},
                            "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]},
                     {"answer": "red"})
        model = handle(["Thinking\nRed"])
        row = self.kind.run_task(self.ctx, entry, rec, model)
        self.assertEqual((row["status"], row["passed"]), ("model_response", True))
        sent = json.loads(model.adapter.calls[0])
        self.assertEqual([m["role"] for m in sent], ["system", "user", "assistant", "user"])
        self.assertEqual(sent[-1]["content"][1]["type"], "image_url")
        self.assertEqual(row["input_image_sha256"], [image["sha256"]])
        self.assertEqual(row["grader"], "composed/exact/v1")
        self.assertIn("composition_sha256", row)

    def test_judge_sees_only_its_fields(self):
        template = self.asset("judge.txt", "Q: {question}\nGold: {target}\nAnswer: {predicted_answer}\n")
        entry = self.entry({"inputs": {"template": "{documents}\n\n{question}"},
                            "answer": {"extract": "final-line"},
                            "grader": {"type": "judge", "template": template,
                                       "fields": {"question": "payload.question", "target": "reference.answer"},
                                       "verdict": {"format": "json", "field": "verdict"}}},
                           roles={"judge": {}})
        self.kind.check_entry(self.root, entry)
        rec = record("t", {"question": "Who?", "documents": "LONG DOCUMENT TEXT"}, {"answer": "Ada"})
        self.ctx.judge = handle(['{"verdict": "CORRECT"}'], config_id="judge")
        graded = self.kind.grade(self.ctx, entry, rec, "FINAL: Ada Lovelace")
        self.assertTrue(graded["passed"])
        # Unescaped LaTeX backslashes in `"reason"` (e.g. `\(U(T,P)=CT\)`) must not break strict JSON verdict parsing.
        self.ctx.judge = handle(
            ['{"verdict":"CORRECT","reason":"Derives \\(U(T,P)=CT\\) matching \\alpha reference."}'],
            config_id="judge",
        )
        self.assertTrue(self.kind.grade(self.ctx, entry, rec, "FINAL: Ada Lovelace")["passed"])
        prompt = self.ctx.judge.adapter.calls[0]
        self.assertIn("Who?", prompt)
        self.assertNotIn("LONG DOCUMENT", prompt)
        self.ctx.judge = handle(["no idea"], config_id="judge")
        self.assertEqual(self.kind.grade(self.ctx, entry, rec, "FINAL: x")["judge_status"], "judge_unparsed")
        with self.assertRaises(ValueError):  # a judge grader without a judge role is refused at validation
            self.kind.check_entry(self.root, {**entry, "roles": {}})

    def test_rubric_judge(self):
        template = self.asset("rubric.txt", "Q: {question}\nRubric: {rubric}\nAnswer: {predicted_answer}\nYES or NO")
        entry = self.entry({"answer": {"extract": "whole"},
                            "grader": {"type": "rubric-judge", "template": template, "threshold": 0.5}},
                           roles={"judge": {}})
        rec = record("t", {"question": "Advise"}, {"rubrics": [{"text": "mentions dose", "weight": 2},
                                                               {"text": "suggests doctor", "weight": 1}]})
        self.ctx.judge = handle(["YES", "NO"], config_id="judge")
        graded = self.kind.grade(self.ctx, entry, rec, "Take 5 mg.")
        self.assertEqual((graded["passed"], graded["rubric_satisfied"]), (True, 1))
        self.assertAlmostEqual(graded["score"], 2 / 3, places=5)
        batch = {**entry, "composition": {**entry["composition"],
                                          "grader": {**entry["composition"]["grader"], "mode": "batch"}}}
        self.ctx.judge = handle(["[true, true]"], config_id="judge")
        self.assertTrue(self.kind.grade(self.ctx, batch, rec, "Take 5 mg, see a doctor.")["passed"])

    def test_pairwise_judge(self):
        template = self.asset("pair.txt", "Task: {question}\nA: {response_a}\nB: {response_b}\nReply A, B or TIE")
        entry = self.entry({"answer": {"extract": "whole"},
                            "grader": {"type": "pairwise-judge", "template": template}}, roles={"judge": {}})
        self.kind.check_entry(self.root, entry)
        rec = record("t", {"question": "Write a memo"}, {"answer": "Expert memo"})
        # Candidate shown first, then second: wins once, loses once (position bias) -> 0.5, passes the default.
        self.ctx.judge = handle(["A", "A"], config_id="judge")
        graded = self.kind.grade(self.ctx, entry, rec, "My memo")
        self.assertEqual((graded["pairwise_winners"], graded["score"], graded["passed"]),
                         (["candidate", "baseline"], 0.5, True))
        first, second = self.ctx.judge.adapter.calls
        self.assertLess(first.index("My memo"), first.index("Expert memo"))
        self.assertLess(second.index("Expert memo"), second.index("My memo"))
        self.ctx.judge = handle(["B", "A"], config_id="judge")
        self.assertFalse(self.kind.grade(self.ctx, entry, rec, "My memo")["passed"])
        self.ctx.judge = handle(["**TIE**", "tie."], config_id="judge")
        self.assertEqual(self.kind.grade(self.ctx, entry, rec, "My memo")["score"], 0.5)
        self.ctx.judge = handle(["maybe"], config_id="judge")
        self.assertEqual(self.kind.grade(self.ctx, entry, rec, "My memo")["judge_status"], "judge_unparsed")
        self.ctx.judge = handle(["TIE", "TIE"], config_id="judge")
        controls = self.kind.controls(self.ctx, entry, [rec])
        self.assertEqual([(c["control"], c["ok"]) for c in controls],
                         [("no_answer", True), ("baseline_copy", True)])

    def test_all_grader_needs_every_part(self):
        template = self.asset("judge.txt", "Q: {question}\nGold: {target}\nAnswer: {predicted_answer}\n")
        entry = self.entry({"answer": {"extract": "final-line"},
                            "grader": {"type": "all", "of": [
                                {"type": "exact"},
                                {"type": "judge", "template": template, "verdict": {"format": "word"}}]}},
                           roles={"judge": {}})
        self.kind.check_entry(self.root, entry)
        self.assertTrue(self.kind.needs_judge(entry))
        rec = record("t", {"question": "Who?"}, {"answer": "Ada", "controls": [
            {"answer": "Ada", "expected": True}, {"answer": "Bob", "expected": False}]})
        self.ctx.judge = handle(["YES"], config_id="judge")
        graded = self.kind.grade(self.ctx, entry, rec, "FINAL: Ada")
        self.assertEqual((graded["passed"], graded["score"], [p["type"] for p in graded["parts"]]),
                         (True, 1.0, ["exact", "judge"]))
        self.ctx.judge = handle(["NO"], config_id="judge")   # the judge disagrees: not passed, half the score
        graded = self.kind.grade(self.ctx, entry, rec, "FINAL: Ada")
        self.assertEqual((graded["passed"], graded["score"]), (False, 0.5))
        self.ctx.judge = handle(["maybe"], config_id="judge")   # an unparsed part leaves the row unscored
        self.assertIsNone(self.kind.grade(self.ctx, entry, rec, "FINAL: Ada")["passed"])
        self.ctx.judge = handle(["YES", "NO"], config_id="judge")
        self.assertTrue(all(c["ok"] for c in self.kind.controls(self.ctx, entry, [rec])))
        self.ctx.judge = None
        self.assertEqual(self.kind.controls(self.ctx, entry, [rec]), [])   # judge calibration is paid
        for bad in ({"type": "all", "of": []}, {"type": "all", "of": [{"type": "all", "of": [{"type": "exact"}]}]},
                    {"type": "all", "of": [{"type": "exact"}, {"type": "env-state"}]}):
            with self.assertRaises(ValueError):
                self.kind.check_entry(self.root, {**entry, "composition": {**entry["composition"], "grader": bad}})

    def test_per_task_grader_override_and_leak_check(self):
        entry = self.entry({"answer": {"extract": "final-line"}, "grader": {"type": "exact"}})
        rec = record("t", {"question": "Grid?"}, {"answer": [[1, 0]], "composition": {"grader": {"type": "grid"}}})
        self.assertTrue(self.kind.grade(self.ctx, entry, rec, "FINAL: [[1, 0]]")["passed"])
        cheat = self.entry({"inputs": {"template": "{q}", "fields": {"q": "reference.answer"}},
                            "answer": {"extract": "final-line"}, "grader": {"type": "exact"}})
        with self.assertRaises(ValueError):
            self.kind.render(self.ctx, cheat, record("t", {}, {"answer": "secret"}))
        leaky = record("t", {"question": "the answer is supercalifragilistic"}, {"answer": "supercalifragilistic"})
        self.assertTrue(self.kind.leaks(leaky, "the answer is supercalifragilistic"))


if __name__ == "__main__":
    unittest.main()


def shared_image(ctx) -> dict:
    """The shared script-grader image as a pinned image spec, built on demand (CI has no local lock yet)."""
    from dynbench.compose.runners import image
    return {"image": image(ctx, None, "tests")}


def docker_ready():
    import shutil
    import subprocess
    return bool(shutil.which("docker")) and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


@unittest.skipUnless(docker_ready(), "needs Docker")
class ScriptGrader(Base):
    SCORER = (
        "import os\n"
        "def grade(answer, reference, task):\n"
        "    if answer == 'boom':\n"
        "        raise RuntimeError('scorer failed')\n"
        "    # the answer is data: it is never executed, and the scorer cannot reach the network\n"
        "    return {'passed': answer.strip() == reference['answer'], 'detail': {'uid': os.getuid()}}\n")

    def test_pinned_scorer_runs_isolated_and_errors_are_unscored(self):
        script = self.asset("scorer.py", self.SCORER)
        entry = self.entry({"answer": {"extract": "whole"}, "grader": {"type": "script", "script": script}})
        self.kind.check_entry(self.root, entry)
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"   # reuse the built script-grader image
        rec = record("t", {"question": "Say hi"}, {"answer": "hi"})
        good = self.kind.grade(self.ctx, entry, rec, "hi")
        self.assertEqual((good["passed"], good["grader_network"]), (True, "none"))
        self.assertNotEqual(good["grader_detail"]["uid"], 0)
        self.assertFalse(self.kind.grade(self.ctx, entry, rec, "__import__('os').system('id')")["passed"])
        self.assertIsNone(self.kind.grade(self.ctx, entry, rec, "boom")["passed"])


@unittest.skipUnless(docker_ready(), "needs Docker")
class ProgramGrader(Base):
    def test_candidate_programs_are_isolated_and_judged_on_stdout(self):
        entry = self.entry({"answer": {"extract": "code"}, "grader": {"type": "program", "time_limit": 2}})
        self.kind.check_entry(self.root, entry)
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"
        tests = [{"input": "1 2\n", "output": "3\n"}, {"input": "10 -4\n", "output": "6"}]
        rec = record("t", {"question": "Add two numbers."},
                     {"tests": tests, "solution": "a, b = map(int, input().split())\nprint(a + b)"})
        reply = lambda code: f"```python\n{code}\n```"  # noqa: E731
        good = self.kind.grade(self.ctx, entry, rec, reply("print(sum(map(int, input().split())))"))
        self.assertEqual((good["passed"], good["tests_passed"]), (True, 2))
        self.assertFalse(self.kind.grade(self.ctx, entry, rec, reply("print(3)"))["passed"])
        self.assertFalse(self.kind.grade(self.ctx, entry, rec, reply("while True: pass"))["passed"])
        # the hidden tests are root-only: a candidate that tries to read them just fails
        peek = "import json; print(json.load(open('/input/task.json'))['payload']['tests'][0]['output'])"
        self.assertFalse(self.kind.grade(self.ctx, entry, rec, reply(peek))["passed"])
        controls = self.kind.controls(self.ctx, entry, [rec])
        self.assertTrue(all(c["ok"] for c in controls), controls)


@unittest.skipUnless(docker_ready(), "needs Docker")
class TestSuiteGrader(Base):
    def test_benchmark_test_suite_decides(self):
        entry = self.entry({"answer": {"extract": "code"},
                            "grader": {"type": "program", "command": ["python", "-m", "unittest", "-q", "test_main"],
                                       "time_limit": 20}})
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"
        tests = ("import unittest\nfrom main import add\n"
                 "class T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n")
        rec = record("t", {"question": "Write add(a, b)."},
                     {"test_files": {"test_main.py": tests}, "solution": "def add(a, b):\n    return a + b"})
        reply = lambda code: f"```python\n{code}\n```"  # noqa: E731
        self.assertTrue(self.kind.grade(self.ctx, entry, rec, reply("def add(a, b):\n    return a + b"))["passed"])
        self.assertFalse(self.kind.grade(self.ctx, entry, rec, reply("def add(a, b):\n    return a - b"))["passed"])
        self.assertTrue(all(c["ok"] for c in self.kind.controls(self.ctx, entry, [rec])))


BANK = '''
class Environment:
    tools = [
        {"name": "balance", "description": "Balance of an account",
         "parameters": {"type": "object", "properties": {"account": {"type": "string"}}, "required": ["account"]}},
        {"name": "transfer", "description": "Move money",
         "parameters": {"type": "object", "properties": {"source": {"type": "string"}, "target": {"type": "string"},
                                                          "amount": {"type": "integer"}},
                        "required": ["source", "target", "amount"]}},
    ]

    def __init__(self, task):
        self.accounts = dict(task["environment"]["accounts"])

    def call(self, name, arguments):
        if name == "balance":
            return str(self.accounts[arguments["account"]])
        if name == "transfer":
            if self.accounts[arguments["source"]] < arguments["amount"]:
                raise ValueError("insufficient funds")
            self.accounts[arguments["source"]] -= arguments["amount"]
            self.accounts[arguments["target"]] += arguments["amount"]
            return "ok"
        raise KeyError(name)

    def state(self):
        return self.accounts
'''


class ScriptedToolModel:
    """A fake model: a fixed sequence of replies, each text or a list of tool calls."""

    def __init__(self, replies):
        from dynbench.core.models import ModelResponse
        self.replies, self.seen, self.ModelResponse = list(replies), [], ModelResponse

    def chat(self, messages, spec, tools=None):
        self.seen.append((json.loads(json.dumps(messages, default=str)), tools))
        reply = self.replies.pop(0)
        if isinstance(reply, str):
            return self.ModelResponse(reply, "fake", {"input_tokens": 1, "output_tokens": 1}, "stop")
        calls = tuple({"id": f"c{i}", "name": n, "arguments": a if isinstance(a, dict) else None,
                       "raw_arguments": json.dumps(a) if isinstance(a, dict) else a} for i, (n, a) in enumerate(reply))
        return self.ModelResponse("", "fake", {"input_tokens": 1, "output_tokens": 1}, "tool_calls", tool_calls=calls)


@unittest.skipUnless(docker_ready(), "needs Docker")
class ToolsInteraction(Base):
    def bank_entry(self, grader):
        env = self.asset("bank.py", BANK)
        return self.entry({"inputs": {"template": "{question}"},
                           "interaction": {"type": "tools", "environment": env, "max_turns": 6},
                           "answer": {"extract": "whole"}, "grader": grader})

    def bank_record(self):
        move = {"name": "transfer", "arguments": {"source": "A", "target": "B", "amount": 10}}
        return record("t", {"question": "Move 10 from A to B.", "environment": {"accounts": {"A": 15, "B": 0}}},
                      {"expected_state": {"A": 5, "B": 10}, "solution_calls": [move],
                       "expected_calls": [{"name": "transfer", "arguments": {"source": ["A"], "target": ["B"], "amount": [10]}}],
                       "call_controls": [{"name": "too_much", "calls": [{"name": "transfer", "arguments": {
                           "source": "A", "target": "B", "amount": 99}}], "expected": False}]})

    def test_state_grading_controls_and_a_scripted_episode(self):
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"
        entry = self.bank_entry({"type": "env-state"})
        self.kind.check_entry(self.root, entry)
        rec = self.bank_record()
        controls = self.kind.controls(self.ctx, entry, [rec])
        self.assertEqual([(c["control"], c["ok"]) for c in controls],
                         [("reference_calls", True), ("no_calls", True), ("too_much", True)])
        model = ScriptedToolModel([[("balance", {"account": "A"})], [("transfer", "{not json")],
                                   [("transfer", {"source": "A", "target": "B", "amount": 10})], "Done."])
        row = self.kind.run_task(self.ctx, entry, rec, type("H", (), {"adapter": model, "endpoint": type("E", (), {
            "config_id": "fake", "model_name": "fake"})(), "fingerprint": "fp"})())
        self.assertEqual((row["passed"], row["episode_status"], row["tool_calls_made"]), (True, "answered", 3))
        self.assertEqual([t["ok"] for t in row["trace"]], [True, False, True])   # bad JSON is a failed call
        sent_tools = model.seen[0][1]
        self.assertEqual(sorted(t["name"] for t in sent_tools), ["balance", "transfer"])
        tool_turns = [m for m in model.seen[1][0] if m["role"] == "tool"]
        self.assertEqual(tool_turns[0]["content"], "15")

    def test_call_grading(self):
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"
        entry = self.bank_entry({"type": "calls"})
        rec = self.bank_record()
        self.assertTrue(all(c["ok"] for c in self.kind.controls(self.ctx, entry, [rec])))


@unittest.skipUnless(docker_ready(), "needs Docker")
class SimulatedUser(ToolsInteraction):
    def test_simulated_user_drives_the_conversation_until_it_stops(self):
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"
        env = self.asset("bank.py", BANK)
        template = self.asset("user.txt", "You are a bank customer. Your goal: {instruction}. Say ###STOP### when done.")
        entry = self.entry({"inputs": {"template": "{question}"},
                            "interaction": {"type": "tools", "environment": env, "max_turns": 8,
                                            "user_simulator": {"template": template}},
                            "answer": {"extract": "whole"}, "grader": {"type": "env-state"}},
                           roles={"user_simulator": {}})
        self.kind.check_entry(self.root, entry)
        with self.assertRaises(ValueError):   # a simulated user needs the role declared
            self.kind.check_entry(self.root, {**entry, "roles": {}})
        rec = record("t", {"question": "Hello, how can I help?", "environment": {"accounts": {"A": 15, "B": 0}}},
                     {"expected_state": {"A": 5, "B": 10}, "user_instruction": "move 10 from A to B",
                      "solution_calls": [{"name": "transfer", "arguments": {"source": "A", "target": "B", "amount": 10}}]})
        agent = ScriptedToolModel(["Which accounts and how much?",
                                   [("transfer", {"source": "A", "target": "B", "amount": 10})], "Done, anything else?"])
        user = ScriptedToolModel(["From A to B, 10 please.", "No thanks ###STOP###"])
        self.ctx.roles["user_simulator"] = type("U", (), {"adapter": user})()
        row = self.kind.run_task(self.ctx, entry, rec, type("H", (), {"adapter": agent, "endpoint": type("E", (), {
            "config_id": "fake", "model_name": "fake"})(), "fingerprint": "fp"})())
        self.assertEqual((row["passed"], row["episode_status"]), (True, "user_stopped"))
        # the simulator saw its hidden goal; the agent never did
        self.assertIn("move 10 from A to B", user.seen[0][0][0]["content"])
        self.assertNotIn("move 10 from A to B", json.dumps(agent.seen))


MCP_SERVER = r'''
import json, sys
NOTES = {}
TOOLS = [{"name": "add_note", "description": "Store a note",
          "inputSchema": {"type": "object", "properties": {"key": {"type": "string"}, "text": {"type": "string"}},
                          "required": ["key", "text"]}},
         {"name": "get_note", "description": "Read a note",
          "inputSchema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}},
         {"name": "dump_state", "description": "All notes", "inputSchema": {"type": "object", "properties": {}}}]
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method, params = msg["method"], msg.get("params", {})
    if method == "initialize":
        result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "notes", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        args = params["arguments"]
        if params["name"] == "add_note":
            NOTES[args["key"]] = args["text"]
            result = {"content": [{"type": "text", "text": "saved"}]}
        elif params["name"] == "dump_state":
            result = {"content": [{"type": "text", "text": json.dumps({"notes": NOTES})}]}
        elif args["key"] in NOTES:
            result = {"content": [{"type": "text", "text": NOTES[args["key"]]}]}
        else:
            result = {"content": [{"type": "text", "text": "no such note"}], "isError": True}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
'''


@unittest.skipUnless(docker_ready(), "needs Docker")
class McpServers(Base):
    def test_mcp_tools_are_namespaced_called_and_graded(self):
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"
        entry = self.entry({"inputs": {"template": "{question}"},
                            "interaction": {"type": "tools", "max_turns": 5, "mcp_servers": [
                                {"name": "notes", "image": None, "command": ["python", "-u", "-c", MCP_SERVER],
                                 "state_tool": "dump_state"}]},
                            "answer": {"extract": "whole"}, "grader": {"type": "calls"}})
        self.kind.check_entry(self.root, entry)
        save = {"name": "notes__add_note", "arguments": {"key": "k", "text": "hello"}}
        rec = record("t", {"question": "Save hello under k."},
                     {"solution_calls": [save],
                      "expected_calls": [{"name": "notes__add_note", "arguments": {"key": ["k"], "text": ["hello"]}}]})
        self.assertTrue(all(c["ok"] for c in self.kind.controls(self.ctx, entry, [rec])))
        model = ScriptedToolModel([[("notes__get_note", {"key": "k"})], [("notes__add_note", {"key": "k", "text": "hello"})],
                                   "Saved."])
        row = self.kind.run_task(self.ctx, entry, rec, type("H", (), {"adapter": model, "endpoint": type("E", (), {
            "config_id": "fake", "model_name": "fake"})(), "fingerprint": "fp"})())
        self.assertEqual([t["ok"] for t in row["trace"]], [False, True])   # isError is a failed call
        self.assertEqual(sorted(t["name"] for t in model.seen[0][1]), ["notes__add_note", "notes__get_note"])
        self.assertFalse(row["passed"])   # an extra (failed) call is not allowed by default

    def test_state_tool_is_hidden_and_grades_the_final_state(self):
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"
        entry = self.entry({"inputs": {"template": "{question}"},
                            "interaction": {"type": "tools", "max_turns": 5, "mcp_servers": [
                                {"name": "notes", "image": None, "command": ["python", "-u", "-c", MCP_SERVER],
                                 "state_tool": "dump_state"}]},
                            "answer": {"extract": "whole"}, "grader": {"type": "env-state"}})
        rec = record("t", {"question": "Save hello under k."},
                     {"solution_calls": [{"name": "notes__add_note", "arguments": {"key": "k", "text": "hello"}}],
                      "expected_state": {"notes": {"notes": {"k": "hello"}}}})
        self.assertTrue(all(c["ok"] for c in self.kind.controls(self.ctx, entry, [rec])))
        model = ScriptedToolModel([[("notes__dump_state", {})], [("notes__add_note", {"key": "k", "text": "hello"})],
                                   "Saved."])
        row = self.kind.run_task(self.ctx, entry, rec, type("H", (), {"adapter": model, "endpoint": type("E", (), {
            "config_id": "fake", "model_name": "fake"})(), "fingerprint": "fp"})())
        self.assertNotIn("notes__dump_state", [t["name"] for t in model.seen[0][1]])
        self.assertEqual([t["ok"] for t in row["trace"]], [False, True])   # the model cannot read the state
        self.assertTrue(row["passed"])


class IssueImages(Base):
    def test_swe_issue_images_are_fetched_by_pin_and_sent_as_parts(self):
        kind = get_kind("swe-patch")
        shot = self.asset("shot.png", PNG)
        rec = record("t", {"instance_id": "x", "images": [shot]}, {})
        self.assertEqual(kind.images(self.ctx, rec), [PNG])
        parts = A.content("Fix the layout bug.", kind.images(self.ctx, rec))
        self.assertEqual([p["type"] for p in parts], ["text", "image_url"])
        self.assertTrue(parts[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(A.content("text only", []), "text only")
        with self.assertRaises(ValueError):   # an injected harness would silently drop the screenshots
            kind.injected_instruction(self.ctx, {}, rec)
        tampered = record("t", {"instance_id": "x", "images": [{**shot, "sha256": sha("other")}]}, {})
        with self.assertRaises(A.AssetError):
            kind.images(self.ctx, tampered)


class StateScore(unittest.TestCase):
    def test_score_key_reads_the_environment_score(self):
        from dynbench.compose.tools import grade_state
        graded = grade_state({"game": {"score": 0.75}}, {}, {"score_key": "game.score", "pass_score": 0.5})
        self.assertEqual((graded["passed"], graded["score"]), (True, 0.75))
        self.assertFalse(grade_state({"game": {"score": 0.25}}, {}, {"score_key": "game.score", "pass_score": 0.5})["passed"])
        with self.assertRaises(KeyError):
            grade_state({}, {}, {"score_key": "game.score", "pass_score": 0.5})

    def test_keys_are_paths_the_expected_state_must_have(self):
        from dynbench.compose.tools import grade_state
        want = {"expected_state": {"tickets": {"closed": [7]}}}
        self.assertTrue(grade_state({"tickets": {"closed": [7], "audit": []}}, want, {"keys": ["tickets.closed"]})["passed"])
        self.assertFalse(grade_state({"tickets": {"closed": []}}, want, {"keys": ["tickets.closed"]})["passed"])
        with self.assertRaises(ValueError):   # comparing a path neither side has would pass anything
            grade_state({}, want, {"keys": ["closed"]})


class ScriptedShellModel:
    """Fake agent for the bash loop: replies are fixed strings."""

    def __init__(self, replies):
        from dynbench.core.models import ModelResponse
        self.replies, self.ModelResponse, self.seen = list(replies), ModelResponse, []

    def chat(self, messages, spec, tools=None):
        self.seen.append(json.loads(json.dumps(messages)))
        return self.ModelResponse(self.replies.pop(0), "fake", {"input_tokens": 1, "output_tokens": 1}, "stop")


@unittest.skipUnless(docker_ready(), "needs Docker")
class AgentInteraction(Base):
    def test_agent_works_in_the_image_and_its_answer_file_is_graded(self):
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"
        grader_image = shared_image(self.ctx)
        data = self.asset("numbers.txt", "4\n5\n6\n")
        entry = self.entry({"inputs": {"template": "Sum the numbers in /workspace/numbers.txt."},
                            "interaction": {"type": "agent", "image": grader_image,
                                            "files": {"/workspace/numbers.txt": "data"}, "max_steps": 4},
                            "assets": {"data": data},
                            "answer": {"extract": "whole"}, "grader": {"type": "number"}})
        self.kind.check_entry(self.root, entry)
        rec = record("t", {}, {"answer": "15"})
        model = ScriptedShellModel(["```bash\nawk '{s+=$1} END {print s}' /workspace/numbers.txt > /workspace/answer.txt\n```",
                                    "DONE"])
        handle = type("H", (), {"adapter": model, "endpoint": type("E", (), {"config_id": "fake", "model_name": "fake"})(),
                                "fingerprint": "fp"})()
        row = self.kind.run_task(self.ctx, entry, rec, handle)
        self.assertEqual((row["passed"], row["commands_run"], row["answer_file_found"]), (True, 1, True))
        self.assertIn("/workspace/answer.txt", model.seen[0][1]["content"])   # the answer convention is stated
        self.assertEqual(row["environment"]["network"], "none")


TICKETS = r'''
import json
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
STATE = {"closed": [], "audit": []}
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(STATE if self.path == "/state" else {"ok": True}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        ticket = int(self.path.rsplit("/", 1)[-1])
        STATE["closed"].append(ticket); STATE["audit"].append(["close", ticket])
        self.send_response(200); self.end_headers(); self.wfile.write(b"{}")
HTTPServer(("", 8080), H).serve_forever()
'''
GET = "import urllib.request as u; print(u.urlopen('http://localhost:8080{}').read().decode())"


@unittest.skipUnless(docker_ready(), "needs Docker")
class AgentServices(Base):
    def test_services_share_a_private_network_and_their_state_is_graded(self):
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"
        grader_image = shared_image(self.ctx)
        service = {"name": "tickets", "image": grader_image, "command": ["python", "-u", "-c", TICKETS],
                   "health_command": ["python", "-c", GET.format("/health")],
                   "state_command": ["python", "-c", GET.format("/state")]}
        entry = self.entry({"inputs": {"template": "Close ticket 7 at http://tickets:8080."},
                            "interaction": {"type": "agent", "image": grader_image, "max_steps": 3, "services": [service]},
                            "answer": {"extract": "whole"},
                            "grader": {"type": "env-state", "keys": ["tickets.closed"]}})
        self.kind.check_entry(self.root, entry)
        close = ("python -c \"import urllib.request as u; "
                 "u.urlopen(u.Request('http://tickets:8080/close/7', method='POST'))\"")
        rec = record("t", {}, {"expected_state": {"tickets": {"closed": [7]}}, "solution_commands": [close],
                               "command_controls": [{"name": "wrong_ticket", "commands": [close.replace("/7", "/8")],
                                                     "expected": False}]})
        controls = self.kind.controls(self.ctx, entry, [rec])
        self.assertEqual([(c["control"], c["ok"]) for c in controls],
                         [("reference_commands", True), ("no_commands", True), ("wrong_ticket", True)], controls)
        leftovers = subprocess.run(["docker", "network", "ls", "-q", "--filter", "label=dynbench=composed-services"],
                                   capture_output=True, text=True).stdout.strip()
        self.assertEqual(leftovers, "")   # networks and service containers are removed after each episode
        judge_template = self.asset("judge.txt", "Did the agent report the closure? {predicted_answer}")
        both = {**entry, "roles": {"judge": {}}, "composition": {**entry["composition"], "grader": {"type": "all", "of": [
            entry["composition"]["grader"], {"type": "judge", "template": judge_template, "verdict": {"format": "word"},
                                             "fields": {}}]}}}
        self.kind.check_entry(self.root, both)
        # Without a judge the state part is checked alone; the judge part waits for --judge.
        self.assertEqual([(c["control"], c["ok"]) for c in self.kind.controls(self.ctx, both, [rec])],
                         [("reference_commands", True), ("no_commands", True), ("wrong_ticket", True)])
        with self.assertRaises(ValueError):   # services are only for agent interactions
            self.kind.check_entry(self.root, {**entry, "composition": {**entry["composition"], "interaction": {
                "type": "single", "services": [service]}}})


def pdf(text: str) -> bytes:
    """A one-page PDF whose text layer is ``text`` (Helvetica, correct xref offsets)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
               b"/Resources << /Font << /F1 5 0 R >> >> >>",
               b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def ooxml(kind: str) -> bytes:
    """Minimal docx / xlsx / pptx files (just the parts the renderer reads)."""
    import io
    import zipfile
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    s = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    r = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    rel = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
    a = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
    p = 'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
    parts = {
        "docx": {"word/document.xml": f'<w:document {w}><w:body><w:p><w:r><w:t>Quarterly </w:t></w:r><w:r><w:t>memo</w:t>'
                                      '</w:r></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>Region</w:t></w:r></w:p></w:tc><w:tc>'
                                      '<w:p><w:r><w:t>Sales</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>'},
        "xlsx": {"xl/workbook.xml": f'<workbook {s} {r}><sheets><sheet name="Q1" sheetId="1" r:id="rId1"/></sheets></workbook>',
                 "xl/_rels/workbook.xml.rels": f'<Relationships {rel}><Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                                               '</Relationships>',
                 "xl/sharedStrings.xml": f'<sst {s}><si><t>total</t></si></sst>',
                 "xl/worksheets/sheet1.xml": f'<worksheet {s}><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1">'
                                             '<f>SUM(B2:B3)</f><v>42</v></c></row></sheetData></worksheet>'},
        "pptx": {"ppt/presentation.xml": f'<p:presentation {p} {r}><p:sldIdLst><p:sldId id="256" r:id="rId2"/></p:sldIdLst>'
                                         '</p:presentation>',
                 "ppt/_rels/presentation.xml.rels": f'<Relationships {rel}><Relationship Id="rId2" Target="slides/slide1.xml"/>'
                                                    '</Relationships>',
                 "ppt/slides/slide1.xml": f'<p:sld {p} {a}><a:p><a:r><a:t>Roadmap</a:t></a:r></a:p></p:sld>'},
    }[kind]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return buffer.getvalue()


class OfficeRender(unittest.TestCase):
    def setUp(self):
        import sys
        sys.path.insert(0, str(Path(__file__).parents[1] / "benchmarks" / "script-grader"))
        import office_render
        self.render = office_render.render

    def test_office_files_become_text(self):
        self.assertEqual(self.render("memo.docx", ooxml("docx"))["text"], "Quarterly memo\nRegion | Sales")
        self.assertEqual(self.render("q1.xlsx", ooxml("xlsx"))["text"], "## sheet Q1\nA1=total\tB1==SUM(B2:B3) -> 42")
        self.assertEqual(self.render("deck.pptx", ooxml("pptx"))["text"], "## slide 1\nRoadmap")
        self.assertEqual(self.render("notes.md", b"# hi")["text"], "# hi")
        self.assertIn("error", self.render("photo.png", PNG))   # never guessed at


@unittest.skipUnless(docker_ready(), "needs Docker")
class Deliverables(Base):
    def test_delivered_files_are_rendered_and_judged_against_the_experts(self):
        self.ctx.state_dir = Path(__file__).parents[1] / ".local"
        grader_image = shared_image(self.ctx)
        sheet, expert = self.asset("work.xlsx", ooxml("xlsx")), self.asset("expert.docx", ooxml("docx"))
        brief = self.asset("brief.pdf", pdf("Brief for Q1"))
        template = self.asset("pair.txt", "Task: {question}\nA:\n{response_a}\nB:\n{response_b}\nA, B or TIE?")
        entry = self.entry({"inputs": {"template": "Prepare the Q1 sheet in /workspace/out."},
                            "interaction": {"type": "agent", "image": grader_image, "max_steps": 3,
                                            "files": {"/workspace/in/work.xlsx": "sheet", "/workspace/in/brief.pdf": "brief"},
                                            "deliverables": ["/workspace/out/q1.xlsx", "/workspace/out/brief.pdf",
                                                             "/workspace/out/notes.md"]},
                            "assets": {"sheet": sheet, "brief": brief},
                            "answer": {"extract": "whole"},
                            "grader": {"type": "pairwise-judge", "template": template, "baseline_assets": ["expert"],
                                       "fields": {"question": "payload.question"}}}, roles={"judge": {}})
        self.kind.check_entry(self.root, entry)
        rec = record("t", {"question": "Q1 sheet"}, {"_assets": {"expert": expert}})
        model = ScriptedShellModel(["```bash\nmkdir -p /workspace/out && cp /workspace/in/work.xlsx /workspace/out/q1.xlsx && "
                                    "cp /workspace/in/brief.pdf /workspace/out/brief.pdf\n```",
                                    "DONE"])
        self.ctx.judge = handle(["A", "B"], config_id="judge")
        row = self.kind.run_task(self.ctx, entry, rec, type("H", (), {"adapter": model, "endpoint": type("E", (), {
            "config_id": "fake", "model_name": "fake"})(), "fingerprint": "fp"})())
        self.assertEqual([(d["path"], d.get("format"), d.get("error")) for d in row["deliverables"]],
                         [("/workspace/out/q1.xlsx", "xlsx", None), ("/workspace/out/brief.pdf", "pdf", None),
                          ("/workspace/out/notes.md", None, "missing")])
        prompt = self.ctx.judge.adapter.calls[0]
        self.assertIn("B1==SUM(B2:B3) -> 42", prompt)        # the agent's sheet, rendered
        self.assertIn("Quarterly memo", prompt)              # the expert's docx, rendered
        self.assertIn("## page 1\nBrief for Q1", prompt)     # a PDF's text layer
        self.assertIn("(not readable: missing)", prompt)
        self.assertEqual((row["pairwise_winners"], row["passed"]), (["candidate", "candidate"], True))
