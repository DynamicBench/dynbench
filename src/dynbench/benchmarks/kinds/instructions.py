"""Verifiable instruction following (IFEval), strict prompt-level accuracy.

The checkers are a pure-Python reimplementation of
google-research/instruction_following_eval ``instructions.py`` and
``evaluation_lib.test_instruction_following_strict`` at commit
83f1e7b59e762648c953de751d31f75720683622 (Apache-2.0). An instruction is
followed when the stripped response is non-empty and its checker passes; a
prompt passes when every instruction does.

Only instruction ids whose upstream checker needs nothing beyond ``re`` and
``json`` are supported. The five that need langdetect or NLTK sentence/word
tokenisers (response_language, english_lowercase, english_capital,
number_sentences, capital_word_frequency) are not, and slices leave out the
prompts that use them.
"""
from __future__ import annotations

import json
import re
from collections import Counter

from ..base import TaskKind, register, sha

LESS = "less than"
CONSTRAINED = ("My answer is yes.", "My answer is no.", "My answer is maybe.")


def _compare(count: int, n: int, relation: str) -> bool:
    if relation not in (LESS, "at least"):
        raise ValueError(f"unknown relation {relation!r}")
    return count < n if relation == LESS else count >= n


def _highlights(v: str, num_highlights: int) -> bool:
    single = sum(1 for h in re.findall(r"\*[^\n\*]*\*", v) if h.strip("*").strip())
    double = sum(1 for h in re.findall(r"\*\*[^\n\*]*\*\*", v) if h.removeprefix("**").removesuffix("**").strip())
    return single + double >= num_highlights


def _paragraphs(v: str, num_paragraphs: int) -> bool:
    parts = re.split(r"\s?\*\*\*\s?", v)
    count = len(parts)
    for index, part in enumerate(parts):
        if not part.strip():
            if index in (0, len(parts) - 1):
                count -= 1
            else:
                return False
    return count == num_paragraphs


def _postscript(v: str, postscript_marker: str) -> bool:
    marker = postscript_marker.strip()
    if marker == "P.P.S":
        pattern = r"\s*p\.\s?p\.\s?s.*$"
    elif marker == "P.S.":
        pattern = r"\s*p\.\s?s\..*$"
    else:
        pattern = r"\s*" + marker.lower() + r".*$"
    return bool(re.findall(pattern, v.lower(), flags=re.M))


def _two_responses(v: str) -> bool:
    valid = []
    parts = v.split("******")
    for index, part in enumerate(parts):
        if not part.strip():
            if index not in (0, len(parts) - 1):
                return False
        else:
            valid.append(part)
    return len(valid) == 2 and valid[0].strip() != valid[1].strip()


def _json(v: str) -> bool:
    v = (v.strip().removeprefix("```json").removeprefix("```Json").removeprefix("```JSON")
         .removeprefix("```").removesuffix("```").strip())
    try:
        json.loads(v)
    except ValueError:
        return False
    return True


def _nth_paragraph(v: str, num_paragraphs: int, nth_paragraph: int, first_word: str) -> bool:
    parts = re.split(r"\n\n", v)
    count = sum(1 for p in parts if p.strip())
    if nth_paragraph > count:
        return False
    paragraph = parts[nth_paragraph - 1].strip()
    if not paragraph:
        return False
    word, found = paragraph.split()[0].strip().lstrip("'").lstrip('"'), ""
    for letter in word:
        if letter in {".", ",", "?", "!", "'", '"'}:
            break
        found += letter.lower()
    return count == num_paragraphs and found == first_word.lower()


def _quotation(v: str) -> bool:
    v = v.strip()
    return len(v) > 1 and v[0] == '"' and v[-1] == '"'


# instruction id -> checker(response, prompt, **kwargs)
CHECKERS = {
    "punctuation:no_comma": lambda v, p: not re.search(r"\,", v),
    "length_constraints:number_words": lambda v, p, num_words, relation:
        _compare(len(re.findall(r"\w+", v)), num_words, relation),
    "keywords:forbidden_words": lambda v, p, forbidden_words:
        not any(re.search(r"\b" + w + r"\b", v, flags=re.I) for w in sorted(set(forbidden_words))),
    "detectable_format:number_highlighted_sections": lambda v, p, num_highlights: _highlights(v, num_highlights),
    "keywords:frequency": lambda v, p, keyword, frequency, relation:
        _compare(len(re.findall(keyword.strip(), v, flags=re.I)), frequency, relation),
    "combination:repeat_prompt": lambda v, p, prompt_to_repeat:
        v.strip().lower().startswith(prompt_to_repeat.strip().lower()),
    "startend:quotation": lambda v, p: _quotation(v),
    "keywords:existence": lambda v, p, keywords: all(re.search(k, v, flags=re.I) for k in keywords),
    "detectable_format:title": lambda v, p:
        any(t.lstrip("<").rstrip(">").strip() for t in re.findall(r"<<[^\n]+>>", v)),
    "keywords:letter_frequency": lambda v, p, letter, let_frequency, let_relation:
        _compare(Counter(v.lower())[letter.strip().lower()], let_frequency, let_relation),
    "detectable_format:number_bullet_lists": lambda v, p, num_bullets:
        len(re.findall(r"^\s*\*[^\*].*$", v, flags=re.M)) + len(re.findall(r"^\s*-.*$", v, flags=re.M)) == num_bullets,
    "detectable_content:number_placeholders": lambda v, p, num_placeholders:
        len(re.findall(r"\[.*?\]", v)) >= num_placeholders,
    "length_constraints:number_paragraphs": lambda v, p, num_paragraphs: _paragraphs(v, num_paragraphs),
    "startend:end_checker": lambda v, p, end_phrase:
        v.strip().strip('"').lower().endswith(end_phrase.strip().lower()),
    "detectable_content:postscript": lambda v, p, postscript_marker: _postscript(v, postscript_marker),
    "combination:two_responses": lambda v, p: _two_responses(v),
    "detectable_format:json_format": lambda v, p: _json(v),
    "detectable_format:multiple_sections": lambda v, p, section_spliter, num_sections:
        len(re.split(r"\s?" + section_spliter.strip() + r"\s?\d+\s?", v)) - 1 >= num_sections,
    "length_constraints:nth_paragraph_first_word": lambda v, p, num_paragraphs, nth_paragraph, first_word:
        _nth_paragraph(v, num_paragraphs, nth_paragraph, first_word),
    "detectable_format:constrained_response": lambda v, p: any(c in v.strip() for c in CONSTRAINED),
}

# (instruction id, kwargs, following response, violating response): model-free grader checks.
SELF_CHECKS = (
    ("punctuation:no_comma", {}, "No commas here.", "One, two."),
    ("length_constraints:number_words", {"num_words": 3, "relation": "less than"}, "Two words", "one two three"),
    ("length_constraints:number_words", {"num_words": 3, "relation": "at least"}, "one two three", "Two words"),
    ("keywords:forbidden_words", {"forbidden_words": ["cat"]}, "A concatenation.", "The Cat sat."),
    ("detectable_format:number_highlighted_sections", {"num_highlights": 2}, "*a* and **b**", "*a* and ** **"),
    ("keywords:frequency", {"keyword": "go ", "frequency": 2, "relation": "at least"}, "go GO", "go"),
    ("combination:repeat_prompt", {"prompt_to_repeat": "Say hi."}, " say hi. Hi!", "Hi! Say hi."),
    ("startend:quotation", {}, ' "quoted" ', '"open'),
    ("keywords:existence", {"keywords": ["alpha", "beta"]}, "ALPHA then beta", "alpha only"),
    ("detectable_format:title", {}, "<<Poem>>\nText", "<< >>\nText"),
    ("keywords:letter_frequency", {"letter": "z", "let_frequency": 2, "let_relation": "less than"}, "Zoo", "zigzag"),
    ("detectable_format:number_bullet_lists", {"num_bullets": 2}, "* one\n- two", "* one\n** two"),
    ("detectable_content:number_placeholders", {"num_placeholders": 2}, "[name] at [place]", "[name] only"),
    ("length_constraints:number_paragraphs", {"num_paragraphs": 2}, "one\n***\ntwo\n***", "one\n***\n***\ntwo"),
    ("startend:end_checker", {"end_phrase": "Is there anything else?"}, 'Done. is there anything else?"', "Is there anything else? Done."),
    ("detectable_content:postscript", {"postscript_marker": "P.S."}, "Body\np.s. later", "Body\nps later"),
    ("detectable_content:postscript", {"postscript_marker": "P.P.S"}, "Body\nP. P.S more", "Body\nP.S. more"),
    ("combination:two_responses", {}, "first\n******\nsecond", "same\n******\nsame"),
    ("detectable_format:json_format", {}, '```json\n{"a": 1}\n```', "{a: 1}"),
    ("detectable_format:multiple_sections", {"section_spliter": "Section", "num_sections": 2},
     "Section 1\na\nSection 2\nb", "Section 1\na"),
    ("length_constraints:nth_paragraph_first_word", {"num_paragraphs": 2, "nth_paragraph": 2, "first_word": "Then"},
     "First.\n\n'Then, more.", "First.\n\nAfter that."),
    ("detectable_format:constrained_response", {}, "Well. My answer is maybe.", "My answer is perhaps."),
)


def follows(instruction_id: str, response: str, prompt: str, kwargs: dict | None) -> bool:
    args = {k: v for k, v in (kwargs or {}).items() if v is not None}
    return bool(response.strip()) and bool(CHECKERS[instruction_id](response, prompt, **args))


@register
class InstructionFollowing(TaskKind):
    name = "instruction-following"
    grader_id = "rule/ifeval-strict/v1"
    environment = "none"
    prompt_template = "{question}"

    def question(self, payload: dict) -> str:
        return payload["prompt"]

    def leaks(self, record, prompt: str) -> bool:
        # The reference holds instruction ids and their arguments, which the prompt states openly.
        return "reference" in record.task.payload

    def grade(self, ctx, entry, record, text, *, model=None) -> dict:
        ref = record.reference
        unknown = [i for i in ref["instruction_id_list"] if i not in CHECKERS]
        if unknown:
            raise ValueError(f"{record.task.task_id}: unsupported IFEval instructions {unknown}")
        results = [follows(i, text, record.task.payload["prompt"], kw)
                   for i, kw in zip(ref["instruction_id_list"], ref["kwargs"])]
        return {"extraction_status": "ok" if text.strip() else "empty_response",
                "instructions_followed": sum(results), "instructions_total": len(results),
                "passed": all(results)}

    def controls(self, ctx, entry, records) -> list[dict]:
        rows = []
        for instruction_id, kwargs, good, bad in SELF_CHECKS:
            for control, text, expected in (("follows", good, True), ("violates", bad, False)):
                observed = follows(instruction_id, text, "", kwargs)
                rows.append({"control": f"{instruction_id}:{control}", "task_id": None, "expected_pass": expected,
                             "observed_pass": observed, "ok": observed is expected})
        for record in records:
            observed = self.grade(ctx, entry, record, "   ")["passed"]
            rows.append({"control": "empty_response", "task_id": record.task.task_id, "expected_pass": False,
                         "observed_pass": observed, "response_sha256": sha("   "), "ok": observed is False})
        return rows
