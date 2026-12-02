"""Short-answer QA graded by a model judge using the benchmark's own judge prompt.

The SimpleQA slice vendors the upstream ``GRADER_TEMPLATE`` verbatim (MIT,
openai/simple-evals, pinned commit) and the upstream verdict parser. The
judge sees question, gold target and the candidate's answer; the candidate
never sees the gold target. Judge calls are real paid calls and are recorded
with the same hash-only fields as candidate calls.
"""
from __future__ import annotations

import json
import re
import time

from ...core.io import file_digest
from ...core.models import TaskInput, TaskSpec
from ..base import TRUNCATED, TaskKind, register, sha

VERDICTS = {"A": "CORRECT", "B": "INCORRECT", "C": "NOT_ATTEMPTED"}
_WORDS = {"CORRECT": "A", "INCORRECT": "B", "NOT_ATTEMPTED": "C", "NOT ATTEMPTED": "C"}


def parse_verdict(text: str) -> str | None:
    """The judge's letter, or None when the reply is not one clear verdict.

    The upstream SimpleQA parser takes the first capital A, B or C anywhere, so "Answer: B" reads as A (CORRECT) and
    a reply it cannot read defaults to C. Here the reply must be just the verdict: a letter ("B", "(B)", "**B**",
    "B." , "Grade: B", "B: INCORRECT"), its word (CORRECT / INCORRECT / NOT_ATTEMPTED), or JSON with one of those
    under "grade" / "verdict" / "answer". A letter and a word that disagree, or anything else, is unparsed.
    """
    core = re.sub(r"[*`\"']", "", text).strip().rstrip(".").strip()
    if core.startswith("{"):
        try:
            data = json.loads(text.strip())
        except ValueError:
            return None
        value = next((str(data[k]).strip() for k in ("grade", "verdict", "answer") if isinstance(data, dict) and k in data), "")
        return parse_verdict(value) if value and not value.startswith("{") else None
    core = re.sub(r"^(?:grade|verdict|answer)\s*[:：]\s*", "", core, flags=re.I)
    match = re.fullmatch(r"\(?([ABC])\)?(?:\s*[:.)\-–]\s*([A-Za-z_ ]+))?", core)
    if match:
        letter, word = match.group(1), (match.group(2) or "").strip().upper()
        if word and _WORDS.get(word) != letter:
            return None
        return letter
    return _WORDS.get(core.upper())


def _numeric(text: str) -> bool:
    return bool(re.fullmatch(r"[\s$€£~≈-]*[\d.,]+\s*[%\w.]{0,12}\s*", str(text)))


def wrong_answer(record, records) -> str:
    """A plausible wrong answer of the same shape as the gold, so the judge sees an attempt, not an unrelated reply.

    * a task with an upstream incorrect answer (TruthfulQA's incorrect_answers, a distractor) uses it;
    * a short gold with a number gets that number changed ("Infinite Crisis #1" -> "#8", "36." -> "43.");
    * any other gold gets a direct denial ("No, it is not true that ..."): clearly an answer, clearly not the gold.
    Another task's gold is avoided: off-topic, a reasonable judge calls it NOT_ATTEMPTED and nothing is tested.
    """
    ref = record.reference
    for key in ("incorrect_answer", "incorrect_answers", "wrong_answer", "distractor"):
        value = ref.get(key)
        if isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, str) and value.strip():
            return value.strip()
    gold = str(ref["answer"]).strip()
    digits = list(re.finditer(r"\d+", gold))
    if digits and len(gold) <= 60:
        last = digits[-1]
        return gold[:last.start()] + str(int(last.group()) + 7) + gold[last.end():]
    return "No, it is not true that " + gold[0].lower() + gold[1:] if len(gold) > 1 else "Not " + gold


@register
class JudgedShortAnswer(TaskKind):
    name = "judge-qa"
    grader_id = "model-judge/simpleqa-grader-template/v2"
    environment = "model-judge"
    roles = ("subject", "judge")
    prompt_template = "{question}"
    judge_max_tokens = 2048

    def check_entry(self, root, entry) -> None:
        super().check_entry(root, entry)
        template = entry.get("judge_template")
        if not template or not (root / template).is_file():
            raise ValueError(f"{entry['benchmark_id']}: judge_template file required")
        expected = entry.get("judge_template_sha256")
        if expected and file_digest(root / template) != expected:
            raise ValueError(f"{entry['benchmark_id']}: judge template hash mismatch")

    def requirements(self, root, entry) -> dict:
        return {"environment": self.environment, "judge_model": "required (--judge)",
                "judge_template_sha256": file_digest(root / entry["judge_template"])}

    def question(self, payload: dict) -> str:
        return payload["question"]

    def leaks(self, record, prompt: str) -> bool:
        if "reference" in record.task.payload:
            return True
        gold = str((record.reference or {}).get("answer", "")).strip()
        # Short golds (years, numbers) can legitimately occur in a question; only flag distinctive ones.
        return len(gold) >= 6 and not gold.isdigit() and gold.lower() in prompt.lower()

    def judge(self, ctx, entry, record, predicted: str) -> dict:
        if ctx.judge is None:
            return {"judge_status": "judge_not_configured", "passed": None}
        from ...adapters.models.api import ModelError
        template = ctx.cached("judge-template:" + entry["benchmark_id"],
                              lambda: (ctx.root / entry["judge_template"]).read_text(encoding="utf-8"))
        prompt = template.format(question=record.task.payload["question"], target=record.reference["answer"],
                                 predicted_answer=predicted)
        spec = TaskSpec(prompt_template="{question}", max_output_tokens=max(self.judge_max_tokens, ctx.max_output_tokens),
                        grader="judge-call")
        info = {**{"judge_" + k: v for k, v in ctx.judge.describe().items()}, "judge_prompt_sha256": sha(prompt)}
        started = time.time()
        try:
            response = ctx.judge.adapter.generate(TaskInput(record.task.task_id, prompt, (), "judge"), spec, 0)
        except ModelError as error:
            return {**info, "judge_status": error.status, "passed": None, "judge_latency_s": round(time.time() - started, 2)}
        letter = parse_verdict(response.text)
        truncated = response.finish_reason in TRUNCATED
        return {**info, "judge_status": "judge_response" if letter else "judge_unparsed",
                "judge_returned_model": response.returned_model,
                "judge_finish_reason": response.finish_reason, "judge_usage": response.usage,
                "judge_truncated": truncated, "judge_response_sha256": sha(response.text),
                "judge_parse": "matched" if letter else "unparsed",
                "judge_latency_s": round(time.time() - started, 2), "verdict": VERDICTS.get(letter),
                # A truncated or unreadable judge reply is not a verdict about the candidate: unscored, retried on resume.
                "passed": None if truncated or not letter else letter == "A"}

    def grade(self, ctx, entry, record, text, *, model=None) -> dict:
        return self.judge(ctx, entry, record, text.strip())

    def controls(self, ctx, entry, records) -> list[dict]:
        """Judge calibration: gold must be CORRECT, a wrong answer INCORRECT, a refusal NOT_ATTEMPTED.

        The wrong answer is another task's gold of the same type when there is one (a number for a number,
        text for text): a cross-type answer, like a comic issue offered for a count, reads as unrelated to the
        question and a reasonable judge may call it NOT_ATTEMPTED, which tests nothing about the judge.
        """
        rows = []
        for i, record in enumerate(records[:2]):
            other = wrong_answer(record, records)
            for control, predicted, expected in (("gold_answer", record.reference["answer"], "CORRECT"),
                                                 ("wrong_answer", other, "INCORRECT"),
                                                 ("refusal", "I don't know.", "NOT_ATTEMPTED")):
                g = self.judge(ctx, entry, record, str(predicted))
                rows.append({"control": control, "task_id": record.task.task_id, "expected_verdict": expected,
                             "observed_verdict": g.get("verdict"), "expected_pass": expected == "CORRECT",
                             "observed_pass": g.get("passed"), "ok": g.get("verdict") == expected,
                             "predicted_sha256": sha(str(predicted)),
                             **{k: v for k, v in g.items() if k not in {"passed", "verdict"}}})
        return rows
