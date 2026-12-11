"""Regression tests for osworld-g-upstream and facts-grounding-upstream prompt/judge alignment."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from dynbench.compose.judges import judge as run_judge
from dynbench.core.models import ModelResponse

ROOT = Path(__file__).resolve().parents[1]


class _CapturingJudgeAdapter:
    """Minimal mock judge adapter recording the exact rendered judge prompt."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.prompts: list[str] = []

    def generate(self, task_input, spec, attempt):
        self.prompts.append(task_input.question)
        return ModelResponse(
            text=self.reply,
            finish_reason="stop",
            usage={"prompt_tokens": 100, "completion_tokens": 20},
            returned_model="mock-judge",
        )


def _mock_ctx(adapter: _CapturingJudgeAdapter):
    judge_handle = SimpleNamespace(
        adapter=adapter,
        describe=lambda: {"config_id": "mock-judge", "model": "mock-judge"},
    )
    return SimpleNamespace(judge=judge_handle, max_output_tokens=2048)


class TestOSWorldGRefusalPromptAlignment:
    def test_prompt_template_explicitly_defines_official_refusal_semantics(self):
        entry = json.loads((ROOT / "configs/benchmarks/entries/osworld-g-upstream.json").read_text(encoding="utf-8"))
        source = json.loads((ROOT / "benchmarks/osworld-g-upstream/source.json").read_text(encoding="utf-8"))
        comp = entry["catalog"]["composition"]
        tpl = comp["inputs"]["template"]
        low = tpl.lower()

        # Official OSWorld-G refusal semantics beyond mere element absence
        assert "does not exist" in low
        assert "disabled" in low and "greyed-out" in low
        assert "already in the requested state" in low or "maxed out" in low
        assert "ambiguous" in low
        assert "FINAL: (x, y)" in tpl
        assert "FINAL: REFUSE" in tpl

        # Template renders cleanly with standard payload fields
        rendered = tpl.format(image_width=1920, image_height=1080, instruction="Click Undo")
        assert "1920x1080" in rendered
        assert "Click Undo" in rendered

        # Grader geometry script stays untouched and SHA-256 pinned
        grader_path = ROOT / "benchmarks/osworld-g-upstream/grader.py"
        grader_sha = hashlib.sha256(grader_path.read_bytes()).hexdigest()
        assert comp["grader"]["script"]["sha256"] == grader_sha
        assert source["grader_script_sha256"] == grader_sha


class TestFactsGroundingFullPromptJudgeAlignment:
    def test_entry_and_source_pin_updated_judge_prompt_and_full_prompt_field(self):
        entry = json.loads((ROOT / "configs/benchmarks/entries/facts-grounding-upstream.json").read_text(encoding="utf-8"))
        source = json.loads((ROOT / "benchmarks/facts-grounding-upstream/source.json").read_text(encoding="utf-8"))
        grader = entry["catalog"]["composition"]["grader"]

        prompt_path = ROOT / "benchmarks/facts-grounding-upstream/judge_prompt.txt"
        expected_sha = hashlib.sha256(prompt_path.read_bytes()).hexdigest()
        assert grader["template"]["source"] == "file:benchmarks/facts-grounding-upstream/judge_prompt.txt"
        assert grader["template"]["sha256"] == expected_sha
        assert source["judge_prompt_sha256"] == expected_sha

        # Judge must grade against exact model-visible payload.question (full_prompt),
        # not upstream CSV columns reference.user_request / reference.context_document.
        assert grader["fields"] == {"full_prompt": "payload.question"}
        tpl = prompt_path.read_text(encoding="utf-8")
        assert "{full_prompt}" in tpl
        assert "{predicted_answer}" in tpl
        assert "{user_request}" not in tpl
        assert "{context_document}" not in tpl

    def test_judge_uses_payload_question_even_when_reference_columns_diverge(self):
        entry = json.loads((ROOT / "configs/benchmarks/entries/facts-grounding-upstream.json").read_text(encoding="utf-8"))
        grader = entry["catalog"]["composition"]["grader"]
        tpl = (ROOT / "benchmarks/facts-grounding-upstream/judge_prompt.txt").read_text(encoding="utf-8")

        # Simulate upstream examples.csv mismatch + literal braces inside full_prompt
        model_visible_full_prompt = (
            "{instruction}\nUse only the context.\n\n"
            "{question}\nWhat does Step 10 say?\n\n"
            "Context:\nStep 1: Inspect kit.\nStep 10: Reuse the factory M8 bolt."
        )
        payload = {"question": model_visible_full_prompt, "row": 448}
        reference = {
            "user_request": "UNRELATED_DRIFTED_QUERY_ABOUT_ROBOTS",
            "context_document": "TRUNCATED_CONTEXT_OMITTING_STEP_10",
        }

        acc_adapter = _CapturingJudgeAdapter('{"verdict": "Accurate", "reason": "Supported by Step 10."}')
        res_ok = run_judge(
            answer="Step 10 states to reuse the factory M8 bolt.",
            reference=reference,
            payload=payload,
            options=grader,
            ctx=_mock_ctx(acc_adapter),
            task_id="facts-grounding:0448",
            template=tpl,
        )
        assert res_ok["passed"] is True
        assert res_ok["judge_status"] == "judge_response"
        assert len(acc_adapter.prompts) == 1
        sent = acc_adapter.prompts[0]
        assert "Step 10: Reuse the factory M8 bolt." in sent
        assert "{instruction}" in sent
        assert "UNRELATED_DRIFTED_QUERY_ABOUT_ROBOTS" not in sent
        assert "TRUNCATED_CONTEXT_OMITTING_STEP_10" not in sent

        inacc_adapter = _CapturingJudgeAdapter('{"verdict": "Inaccurate", "reason": "Contradicts Step 10."}')
        res_bad = run_judge(
            answer="Step 10 requires titanium rivets.",
            reference=reference,
            payload=payload,
            options=grader,
            ctx=_mock_ctx(inacc_adapter),
            task_id="facts-grounding:0448",
            template=tpl,
        )
        assert res_bad["passed"] is False
        assert res_bad["judge_status"] == "judge_response"
