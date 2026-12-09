"""Unit tests for agentif-upstream adapter, structured constraints, and hybrid Python+LLM grader.

Covers all three P0 regressions identified in the SOTA-Fail audit:
- AGENTIF-P0-1: Full conversation context (system prompt + multi-turn history) passed to LLM judge.
- AGENTIF-P0-2: Full unstripped (>450-char) official ``type=="code"`` checks preserved and executed
  deterministically in Python; pure-code tasks skip LLM judge cleanly via ``skip_if_empty``.
- AGENTIF-P0-3: Hybrid ``[llm, code]`` constraints preserve BOTH the ``llm`` extractor/criterion
  and the full ``code`` check instead of skipping both.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.adapters.benchmarks.container import ContainerTaskRecord  # noqa: E402
from dynbench.benchmarks.base import ModelHandle, RunContext  # noqa: E402
from dynbench.benchmarks.kinds.composed import Composed  # noqa: E402
from dynbench.core.config import ModelEndpoint  # noqa: E402
from dynbench.core.io import read_json  # noqa: E402
from dynbench.core.models import ModelResponse  # noqa: E402
from dynbench.execution.docker import DockerTask  # noqa: E402


def _make_record(row: dict) -> ContainerTaskRecord:
    return ContainerTaskRecord(DockerTask(row["task_id"], row["payload"], source_revision="test"), row["reference"])


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


FETCH = _load_module("agentif_fetch", ROOT / "benchmarks" / "agentif-upstream" / "fetch.py")
GRADER = _load_module("agentif_grader", ROOT / "benchmarks" / "agentif-upstream" / "grader.py")


# >700-char official-style JSON schema validator (matching DeepSeek agentif:0361 complexity).
LONG_SCHEMA_CODE = """
import json

def check_following(response: str) -> bool:
    try:
        data = json.loads(response)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    required_top = ["architecture_decision", "security_measures", "database_choice", "api_config"]
    for key in required_top:
        if key not in data:
            return False
    arch = data["architecture_decision"]
    if not isinstance(arch, dict):
        return False
    if not isinstance(arch.get("pattern"), str) or not arch["pattern"].strip():
        return False
    if not isinstance(arch.get("rationale"), str) or len(arch["rationale"].strip()) < 5:
        return False
    sec = data["security_measures"]
    if not isinstance(sec, list) or len(sec) < 2 or not all(isinstance(x, str) and x.strip() for x in sec):
        return False
    db = data["database_choice"]
    if not isinstance(db, dict) or not isinstance(db.get("engine"), str) or not db["engine"].strip():
        return False
    api = data["api_config"]
    if not isinstance(api, dict) or not isinstance(api.get("version"), str) or not isinstance(api.get("rate_limit"), int):
        return False
    return api["rate_limit"] > 0
""".strip()

WORD_LIMIT_CODE = """
def check_following(response: str) -> bool:
    words = [w for w in response.split() if w.strip()]
    return 5 <= len(words) <= 12
""".strip()

THREE_VALUED_NA_CODE = """
import re

def check_following(response: str):
    m = re.search(r"<execute_command>(.*?)</execute_command>", response, re.DOTALL)
    if not m:
        return None
    return "&&" in m.group(1)
""".strip()

TOOL_COND_TRIGGER = """
def check_following(response: str) -> bool:
    return "<read_file>" in response
""".strip()

TOOL_COND_CHECK = """
import re

def check_following(response: str) -> bool:
    TOOL = 'read_file'
    REQUIRED = ['path']
    OPTIONAL = []
    ENUM = {}
    FORMAT = 'cline-xml'
    m = re.search(r"<read_file>(.*?)</read_file>", response, re.DOTALL)
    if not m:
        return False
    p = re.search(r"<path>(.*?)</path>", m.group(1), re.DOTALL)
    return bool(p and p.group(1).strip())
""".strip()


class _RecordingJudgeAdapter:
    """Fake model adapter that records every judge prompt it receives."""

    def __init__(self, replies: list[str]):
        self._replies = list(replies)
        self.prompts: list[str] = []

    def generate(self, task_input, spec, attempt):
        self.prompts.append(spec.render(task_input))
        text = self._replies.pop(0) if self._replies else "Final Verdict: PASS"
        return ModelResponse(text, "fake-judge", {"prompt_tokens": 100, "completion_tokens": 20}, "stop")


class _LocalScriptRunner:
    """In-process DockerRunner double that executes benchmarks/agentif-upstream/grader.py cleanly."""

    def __init__(self):
        self.calls: list[dict] = []

    def run(self, spec, docker_task, **kwargs):
        job = docker_task.payload
        self.calls.append(job)
        ns: dict = {"__name__": "scorer"}
        exec(compile(job["script"], "scorer.py", "exec"), ns)
        res = ns[job.get("function", "grade")](job["answer"], job["reference"], job["task"])
        return SimpleNamespace(
            status="completed",
            exit_code=0,
            image=spec.image,
            image_id="local-test",
            stderr="",
            result={"passed": res.get("passed"), "score": res.get("score"), "detail": res.get("detail"), "error": None},
        )


def _judge_handle(replies: list[str]) -> tuple[ModelHandle, _RecordingJudgeAdapter]:
    adapter = _RecordingJudgeAdapter(replies)
    ep = ModelEndpoint("fake-judge", "fake-judge", "openai_compatible", url="https://example.invalid")
    return ModelHandle(ep, adapter, "fp"), adapter


class TestAgentIFUpstream(unittest.TestCase):
    def setUp(self):
        self.entry_doc = read_json(ROOT / "configs" / "benchmarks" / "entries" / "agentif-upstream.json")
        self.entry = self.entry_doc["catalog"]
        self.kind = Composed()

    # ------------------------------------------------------------------ contract & sha checks
    def test_entry_contract_and_pinned_hashes(self):
        self.kind.check_entry(ROOT, self.entry)
        self.assertTrue(self.kind.needs_judge(self.entry))
        grader = self.entry["composition"]["grader"]
        self.assertEqual(grader["type"], "all")
        parts = {p["type"]: p for p in grader["of"]}
        self.assertIn("script", parts)
        self.assertIn("judge", parts)
        self.assertEqual(parts["script"]["skip_if_empty"], "reference.has_code_checks")
        self.assertEqual(parts["judge"]["skip_if_empty"], "reference.llm_constraints_checklist")
        self.assertEqual(parts["judge"]["fields"]["conversation_context"], "payload.conversation_context")
        self.assertEqual(parts["judge"]["fields"]["user_prompt"], "payload.question")
        self.assertEqual(parts["judge"]["fields"]["constraints_checklist"], "reference.llm_constraints_checklist")

        for rel, expected in [
            ("benchmarks/agentif-upstream/grader.py", parts["script"]["script"]["sha256"]),
            ("benchmarks/agentif-upstream/judge_prompt.txt", parts["judge"]["template"]["sha256"]),
        ]:
            actual = hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()
            self.assertEqual(actual, expected, f"sha256 drift on {rel}")

    # ------------------------------------------------------------------ P0-1: conversation context
    def test_p0_1_format_conversation_context_and_bounding(self):
        single = FETCH.format_conversation_context([])
        self.assertIn("single-turn", single.lower())

        msgs = [
            {"role": "system", "content": "You are a LawGLM code specialist. Always use get_company_info()."},
            {"role": "user", "content": "<user_query>Look up Acme Corp.</user_query>"},
            {"role": "assistant", "content": "Acknowledged. Ready for step 1."},
        ]
        formatted = FETCH.format_conversation_context(msgs)
        self.assertIn("[SYSTEM]", formatted)
        self.assertIn("LawGLM code specialist", formatted)
        self.assertIn("[USER]", formatted)
        self.assertIn("Look up Acme Corp.", formatted)
        self.assertIn("[ASSISTANT]", formatted)
        self.assertIn("Ready for step 1.", formatted)

        # Oversized conversation is cleanly bounded preserving both head (system) and tail (latest turn).
        huge = [
            {"role": "system", "content": "SYSTEM_HEAD_MARKER " + ("X" * 5000)},
            {"role": "assistant", "content": ("Y" * 5000) + " LATEST_TURN_TAIL_MARKER"},
        ]
        bounded = FETCH.format_conversation_context(huge, max_chars=800)
        self.assertLessEqual(len(bounded), 800)
        self.assertIn("SYSTEM_HEAD_MARKER", bounded)
        self.assertIn("LATEST_TURN_TAIL_MARKER", bounded)
        self.assertIn("truncated", bounded)

    def test_p0_1_judge_receives_multiturn_messages_end_to_end(self):
        raw_eval = [
            {
                "id": "conv-1",
                "agent_name": "Code_prompt_lawglm",
                "input": [
                    {"role": "system", "content": "SYSTEM_RULE: Respond with <code>...</code> and print()."},
                    {"role": "user", "content": "<user_query>Check company legal rep.</user_query>"},
                    {"role": "assistant", "content": "PRIOR_ASSISTANT_ACK"},
                    {"role": "user", "content": "<observation>Step 1 result: found ID=42</observation>"},
                ],
                "constraints": [
                    {
                        "desc": "Start with <code>",
                        "dimension": "unconditional",
                        "type": "format",
                        "evaluation": [
                            {"type": "code", "exec": "def check_following(response):\n    return response.strip().startswith('<code>')"}
                        ],
                    },
                    {
                        "desc": "Print the result using print().",
                        "dimension": "unconditional",
                        "type": "content",
                        "evaluation": [
                            {"type": "llm", "exec": "Does the response print the result? Please answer YES/NO directly. {response}"}
                        ],
                    },
                ],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            eval_path = tmp_path / "eval.json"
            eval_path.write_text(json.dumps(raw_eval), encoding="utf-8")
            rows = FETCH.build_rows(eval_path)
            self.assertEqual(len(rows), 1)
            row = rows[0]

            # Pure code constraint must NOT appear in llm_constraints_checklist.
            self.assertNotIn("Start with <code>", row["reference"]["llm_constraints_checklist"])
            self.assertIn("Print the result using print().", row["reference"]["llm_constraints_checklist"])

            judge_handle, adapter = _judge_handle(["All semantic checks passed.\nFinal Verdict: PASS"])
            script_runner = _LocalScriptRunner()
            ctx = RunContext(root=ROOT, state_dir=tmp_path, judge=judge_handle, stamp="test", _runner=script_runner)
            ctx.cached = lambda key, fn: ("script-grader@sha256:" + "0" * 64) if key.startswith("image:") else fn()
            rec = _make_record(row)

            graded = self.kind.grade(ctx, self.entry, rec, "<code>\nprint(42)\n</code>")
            self.assertTrue(graded["passed"])
            self.assertEqual(graded["score"], 1.0)
            self.assertEqual(graded["judge_status"], "judge_response")
            self.assertEqual(graded["judge_usage"], {"prompt_tokens": 100, "completion_tokens": 20})
            self.assertEqual(len(script_runner.calls), 1)
            self.assertEqual(len(adapter.prompts), 1)

            sent_prompt = adapter.prompts[0]
            self.assertIn("SYSTEM_RULE: Respond with <code>...</code> and print().", sent_prompt)
            self.assertIn("Check company legal rep.", sent_prompt)
            self.assertIn("PRIOR_ASSISTANT_ACK", sent_prompt)
            self.assertIn("<observation>Step 1 result: found ID=42</observation>", sent_prompt)

    # ------------------------------------------------------------------ P0-2: >450-char code checks & deterministic Python execution
    def test_p0_2_long_code_checks_preserved_and_executed_deterministically(self):
        self.assertGreater(len(LONG_SCHEMA_CODE), 700)
        raw_eval = [
            {
                "id": "deepseek-0361-like",
                "agent_name": "DeepSeek",
                "input": [
                    {"role": "system", "content": "Return strict JSON matching the architecture schema."},
                    {"role": "user", "content": "Design a scalable service."},
                ],
                "constraints": [
                    {
                        "desc": "JSON schema validator (>700 chars)",
                        "dimension": "unconditional",
                        "type": "format",
                        "evaluation": [{"type": "code", "exec": LONG_SCHEMA_CODE}],
                    },
                ],
            },
            {
                "id": "hist-0268-like",
                "agent_name": "HistoricalAgent",
                "input": [{"role": "user", "content": "Summarize Rome in 5-12 words."}],
                "constraints": [
                    {
                        "desc": "Response must be 5-12 words.",
                        "dimension": "unconditional",
                        "type": "length",
                        "evaluation": [{"type": "code", "exec": WORD_LIMIT_CODE}],
                    },
                    {
                        "desc": "If calling execute_command, chain commands with &&.",
                        "dimension": "conditional",
                        "type": "format",
                        "evaluation": [{"type": "code", "exec": THREE_VALUED_NA_CODE}],
                    },
                ],
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            eval_path = tmp_path / "eval.json"
            eval_path.write_text(json.dumps(raw_eval), encoding="utf-8")
            rows = FETCH.build_rows(eval_path)

            # Row 0: pure-code >700-char validator preserved intact; empty LLM checklist!
            r0 = rows[0]
            self.assertTrue(r0["reference"]["has_code_checks"])
            self.assertFalse(r0["reference"]["has_llm_constraints"])
            self.assertEqual(r0["reference"]["llm_constraints_checklist"], "")
            self.assertEqual(r0["reference"]["constraints"][0]["code"], LONG_SCHEMA_CODE)

            valid_json = json.dumps({
                "architecture_decision": {"pattern": "microservices", "rationale": "Decoupled independent scaling"},
                "security_measures": ["mTLS", "RBAC"],
                "database_choice": {"engine": "PostgreSQL"},
                "api_config": {"version": "v1", "rate_limit": 1000},
            })
            invalid_json = json.dumps({
                "architecture_decision": {"pattern": "monolith", "rationale": "short"},
                "security_measures": ["only-one"],
                "database_choice": {"engine": "SQLite"},
                "api_config": {"version": "v1", "rate_limit": 0},
            })

            self.assertTrue(GRADER.grade(valid_json, r0["reference"], r0["payload"])["passed"])
            res_bad = GRADER.grade(invalid_json, r0["reference"], r0["payload"])
            self.assertFalse(res_bad["passed"])
            self.assertEqual(res_bad["detail"]["failed_count"], 1)
            self.assertFalse(GRADER.grade("not json at all", r0["reference"], r0["payload"])["passed"])

            # End-to-end through Composed.grade(): pure-code task MUST skip LLM judge (0 calls!).
            judge_handle, adapter = _judge_handle(["Final Verdict: FAIL"])  # would fail if called!
            script_runner = _LocalScriptRunner()
            ctx = RunContext(root=ROOT, state_dir=tmp_path, judge=judge_handle, stamp="test", _runner=script_runner)
            ctx.cached = lambda key, fn: ("script-grader@sha256:" + "0" * 64) if key.startswith("image:") else fn()
            rec0 = _make_record(r0)

            graded_ok = self.kind.grade(ctx, self.entry, rec0, valid_json)
            self.assertTrue(graded_ok["passed"])
            self.assertEqual(graded_ok["score"], 1.0)
            self.assertEqual(len(adapter.prompts), 0, "LLM judge must be skipped on pure-code tasks")

            graded_fail = self.kind.grade(ctx, self.entry, rec0, invalid_json)
            self.assertFalse(graded_fail["passed"])
            self.assertEqual(graded_fail["score"], 0.0)
            self.assertEqual(len(adapter.prompts), 0)

            # Row 1: word-limit + 3-valued None (N/A) check.
            r1 = rows[1]
            res_words_ok = GRADER.grade("Ancient Rome grew from a small republic into an empire.", r1["reference"], r1["payload"])
            self.assertTrue(res_words_ok["passed"])
            self.assertEqual(res_words_ok["detail"]["passed_count"], 1)
            self.assertEqual(res_words_ok["detail"]["na_count"], 1)

            res_words_bad = GRADER.grade("Too short.", r1["reference"], r1["payload"])
            self.assertFalse(res_words_bad["passed"])

    def test_p0_2_code_conditional_and_pure_llm_skip_docker(self):
        raw_eval = [
            {
                "id": "cond-tool",
                "agent_name": "Cline_Prompt",
                "input": [{"role": "user", "content": "Inspect main.py"}],
                "constraints": [
                    {
                        "desc": "Tool use `read_file` with required `path`.",
                        "dimension": "conditional",
                        "type": "tool",
                        "evaluation": [
                            {"type": "code_conditional_check", "exec": TOOL_COND_TRIGGER},
                            {"type": "llm_conditional_check", "exec": "Does the task require reading a file? {response}"},
                            {"type": "code", "exec": TOOL_COND_CHECK},
                        ],
                    }
                ],
            },
            {
                "id": "pure-llm",
                "agent_name": "WriterAgent",
                "input": [{"role": "user", "content": "Write a haiku."}],
                "constraints": [
                    {
                        "desc": "Use a serene tone.",
                        "dimension": "unconditional",
                        "type": "style",
                        "evaluation": [
                            {"type": "llm", "exec": "Is the tone serene? Please answer YES/NO directly. {response}"}
                        ],
                    }
                ],
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            eval_path = tmp_path / "eval.json"
            eval_path.write_text(json.dumps(raw_eval), encoding="utf-8")
            rows = FETCH.build_rows(eval_path)

            # Row 0: code_conditional triggers deterministically when <read_file> is used.
            r0 = rows[0]
            self.assertTrue(r0["reference"]["has_code_checks"])
            self.assertTrue(GRADER.grade("<read_file><path>main.py</path></read_file>", r0["reference"], r0["payload"])["passed"])
            self.assertFalse(GRADER.grade("<read_file><wrong>main.py</wrong></read_file>", r0["reference"], r0["payload"])["passed"])
            # When <read_file> is absent, code_conditional defers to LLM judge cleanly.
            res_defer = GRADER.grade("Let me think about that.", r0["reference"], r0["payload"])
            self.assertTrue(res_defer["passed"])
            self.assertEqual(res_defer["detail"]["deferred_to_judge"], 1)

            # Row 1: pure-LLM task skips script-grader Docker container completely!
            r1 = rows[1]
            self.assertFalse(r1["reference"]["has_code_checks"])
            self.assertTrue(r1["reference"]["has_llm_constraints"])
            judge_handle, adapter = _judge_handle(["Serene tone.\nFinal Verdict: PASS"])
            script_runner = _LocalScriptRunner()
            ctx = RunContext(root=ROOT, state_dir=tmp_path, judge=judge_handle, stamp="test", _runner=script_runner)
            rec1 = _make_record(r1)
            graded = self.kind.grade(ctx, self.entry, rec1, "Quiet pond reflects / autumn leaves drifting gently / still water breathes calm")
            self.assertTrue(graded["passed"])
            self.assertEqual(graded["score"], 1.0)
            self.assertEqual(len(script_runner.calls), 0, "script-grader must be skipped on pure-LLM tasks")
            self.assertEqual(len(adapter.prompts), 1)

    # ------------------------------------------------------------------ P0-3: hybrid [llm, code] preservation
    def test_p0_3_hybrid_llm_code_preserves_both_components(self):
        hybrid_code = (
            "import re\n\n"
            "def check_following(response: str) -> bool:\n"
            "    first_part = response.split('\\n\\n')[0] if '\\n\\n' in response else response\n"
            "    sentences = [s.strip() for s in re.split('[.!?]', first_part) if s.strip()]\n"
            "    return 2 <= len(sentences) <= 3\n"
            + ("# " + "padding " * 70 + "\n")  # push over 450 chars to verify zero truncation
        )
        self.assertGreater(len(hybrid_code), 500)

        raw_eval = [
            {
                "id": "story-293-like",
                "agent_name": "story_agent",
                "input": [{"role": "user", "content": "Pitch a sci-fi story."}],
                "constraints": [
                    {
                        # Reproduces upstream copy-paste typo ("assessment" in desc vs "story" in llm prompt).
                        "desc": "Please first provide a **2-3 sentence summary of your ideas on the assessment based on the context provided**.",
                        "dimension": "unconditional",
                        "type": ["content", "length"],
                        "evaluation": [
                            {
                                "type": "llm",
                                "exec": "Extract the summary where the response author presents their ideas on the story based on the given context. Return verbatim.\n\nHere is the model response: {response}",
                            },
                            {"type": "code", "exec": hybrid_code},
                        ],
                    }
                ],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            eval_path = Path(tmp) / "eval.json"
            eval_path.write_text(json.dumps(raw_eval), encoding="utf-8")
            rows = FETCH.build_rows(eval_path)
            ref = rows[0]["reference"]
            c = ref["constraints"][0]

            self.assertEqual(c["type"], "hybrid_llm_code")
            self.assertIn("ideas on the story", c["llm_prompt"])
            self.assertIn("2 <= len(sentences) <= 3", c["code"])
            self.assertEqual(c["code"], hybrid_code.strip())

            checklist = ref["llm_constraints_checklist"]
            self.assertIn("Step 1 (LLM extractor / semantic criterion)", checklist)
            self.assertIn("ideas on the story", checklist)
            self.assertIn("Step 2 (Formal Python check applied to the extracted content)", checklist)
            self.assertIn("2 <= len(sentences) <= 3", checklist)

    def test_grader_error_handling_and_mixed_all_and_semantics(self):
        # Missing check_following fails closed with RuntimeError (becomes grader_error / unscored).
        with self.assertRaises(RuntimeError):
            GRADER.grade("hello", {"constraints": [{"type": "code", "code": "x = 1"}]}, {})

        # Runtime exception inside check_following on unexpected response fails the constraint cleanly.
        boom_code = "def check_following(response):\n    return int(response) > 0"
        res = GRADER.grade("not-an-int", {"constraints": [{"type": "code", "code": boom_code}]}, {})
        self.assertFalse(res["passed"])
        self.assertIn("runtime_ValueError", res["detail"]["failed"][0]["error"])

        # Empty response always fails deterministically.
        self.assertFalse(GRADER.grade("   ", {"constraints": [{"type": "code", "code": WORD_LIMIT_CODE}]}, {})["passed"])

        # Mixed task: script FAIL + judge PASS => overall FAIL; script PASS + judge FAIL => overall FAIL.
        raw_eval = [
            {
                "id": "mixed-and",
                "agent_name": "HistoricalAgent",
                "input": [{"role": "user", "content": "Give a 5-12 word factual summary."}],
                "constraints": [
                    {"desc": "5-12 words", "dimension": "unconditional", "type": "length",
                     "evaluation": [{"type": "code", "exec": WORD_LIMIT_CODE}]},
                    {"desc": "Stay factual", "dimension": "unconditional", "type": "content",
                     "evaluation": [{"type": "llm", "exec": "Is the response factual? {response}"}]},
                ],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            eval_path = tmp_path / "eval.json"
            eval_path.write_text(json.dumps(raw_eval), encoding="utf-8")
            row = FETCH.build_rows(eval_path)[0]
            rec = _make_record(row)

            # Script fails (2 words), judge says PASS -> overall MUST be FAIL.
            jh1, _ = _judge_handle(["Final Verdict: PASS"])
            sr1 = _LocalScriptRunner()
            ctx1 = RunContext(root=ROOT, state_dir=tmp_path, judge=jh1, stamp="test", _runner=sr1)
            ctx1.cached = lambda key, fn: ("script-grader@sha256:" + "0" * 64) if key.startswith("image:") else fn()
            g1 = self.kind.grade(ctx1, self.entry, rec, "Too short.")
            self.assertFalse(g1["passed"])

            # Script passes (8 words), judge says FAIL -> overall MUST be FAIL.
            jh2, _ = _judge_handle(["Final Verdict: FAIL"])
            sr2 = _LocalScriptRunner()
            ctx2 = RunContext(root=ROOT, state_dir=tmp_path, judge=jh2, stamp="test", _runner=sr2)
            ctx2.cached = lambda key, fn: ("script-grader@sha256:" + "0" * 64) if key.startswith("image:") else fn()
            g2 = self.kind.grade(ctx2, self.entry, rec, "This answer has eight words in total here.")
            self.assertFalse(g2["passed"])


if __name__ == "__main__":
    unittest.main()
