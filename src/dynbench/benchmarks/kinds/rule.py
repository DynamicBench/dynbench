"""Rule-graded kinds: the answer is one ``FINAL:`` line compared to the reference."""
from __future__ import annotations

import re

from ..base import TaskKind, register, sha


_FINAL_LINE = re.compile(r"FINAL\s*:\s*(.*)$", re.I | re.M)
_NUMBER = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def _final_rest(text: str) -> str | None:
    """What follows the last ``FINAL:`` on its line, without markdown emphasis, code ticks or a closing period."""
    found = _FINAL_LINE.findall(text)
    if not found:
        return None
    return re.sub(r"[*_`$]", "", found[-1]).strip().rstrip(".").strip()


def extract_final(kind: str, text: str) -> str | None:
    """The one answer on the last ``FINAL:`` line, or None when it is missing or hedged.

    mcq: exactly one option letter. "FINAL: B. Paris" is B; "FINAL: B or A" and "FINAL: A, C" name two options and
    are not an answer (the article in "FINAL: (B) A large dog" is not counted as an option).
    math: exactly one number. "FINAL: 18 cents" is 18; "FINAL: 18.0" is 18; "FINAL: 18.5" stays 18.5 and never
    equals an integer gold; "FINAL: 18 or 19" has two numbers and is not an answer.
    """
    rest = _final_rest(text)
    if not rest:
        return None
    if kind == "mcq":
        if re.fullmatch(r"\(?([a-jA-J])\)?", rest):
            return rest.strip("()").upper()
        # "A" and "I" are also English words: one followed by a lowercase word other than a conjunction is prose.
        letters = {m.group(1) for m in re.finditer(r"(?<![\w])\(?([A-J])\)?(?![\w])", rest)
                   if not (m.group(1) in "AI" and m.group(0) == m.group(1)
                           and re.match(r"\s+(?!(?:or|and|nor)\b)[a-z]", rest[m.end():]))}
        return letters.pop() if len(letters) == 1 else None
    numbers = _NUMBER.findall(rest)
    if len(numbers) != 1:
        return None
    number = numbers[0].replace(",", "")
    if "." in number:
        whole, fraction = number.split(".")
        number = whole if not fraction.strip("0") else number
    return number


class FinalAnswerKind(TaskKind):
    environment = "none"
    answer_kind = "math"  # the extract_final pattern: "mcq" letters or "math" integers

    def gold(self, record) -> str:
        return str(record.reference["answer"]).replace(",", "")

    def grade(self, ctx, entry, record, text, *, model=None) -> dict:
        answer = extract_final(self.answer_kind, text)
        return {"extraction_status": "ok" if answer else "no_final_answer",
                "answer_extracted_sha256": sha(answer) if answer else None,
                "passed": answer == self.gold(record),
                # Opt-in, local journals only (exports are whitelisted): lets a reviewer check a candidate's grading.
                **({"answer_extracted": answer} if ctx is not None and ctx.options.get("keep_answers") else {})}

    def controls(self, ctx, entry, records) -> list[dict]:
        record = records[0]
        gold = self.gold(record)
        wrong = ("B" if gold != "B" else "C") if self.answer_kind == "mcq" else str(int(gold) + 1)
        rows = []
        # Hedged and over-precise answers must fail too: two options, two numbers, or a non-integer next to the gold.
        hedges = ([("two_options", f"FINAL: {gold} or {wrong}", False), ("two_options_listed", f"FINAL: {wrong}, {gold}", False)]
                  if self.answer_kind == "mcq" else
                  [("two_numbers", f"FINAL: {gold} or {wrong}", False), ("decimal_near_gold", f"FINAL: {gold}.5", False),
                   ("gold_with_unit", f"FINAL: {gold} units", True)])
        for control, text, expected in (("gold_answer", f"FINAL: {gold}", True), ("wrong_answer", f"FINAL: {wrong}", False),
                                        ("no_final_line", "I am not sure.", False), *hedges):
            observed = self.grade(ctx, entry, record, text)["passed"]
            rows.append({"control": control, "task_id": record.task.task_id, "expected_pass": expected,
                         "observed_pass": observed, "ok": observed is expected})
        return rows


@register
class MultipleChoice(FinalAnswerKind):
    name = "mcq"
    answer_kind = "mcq"
    grader_id = "rule/final-letter/v2"
    prompt_template = "Answer the multiple-choice question. End with exactly one line: FINAL: <letter>.\n{question}"

    def question(self, payload: dict) -> str:
        return payload["question"] + "\n" + "\n".join(f"{chr(65 + i)}. {v}" for i, v in enumerate(payload["options"]))


@register
class IntegerMath(FinalAnswerKind):
    name = "math"
    grader_id = "rule/final-integer/v2"
    prompt_template = "Solve this problem. End with exactly one line: FINAL: <integer>.\n{question}"

    def question(self, payload: dict) -> str:
        return payload["question"]
