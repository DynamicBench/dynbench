from __future__ import annotations

import re
from ..core.models import ProblemRevision, ScoreRecord

EVALUATOR_ID = "rule/imported_explicit_choice/v2"


def align_row(row: dict, task: ProblemRevision | None) -> dict:
    if task is None:
        return {"status": "unknown_question_id"}
    if row.get("question") != task.question:
        return {"status": "question_changed"}
    if row.get("category") != task.category:
        return {"status": "category_changed"}
    options = row.get("options")
    if not isinstance(options, list) or not all(isinstance(value, str) for value in options) or not 2 <= len(options) <= 26:
        return {"status": "invalid_options"}
    canonical = list(task.options)
    if options == canonical:
        mapping = list(range(len(options)))
        mode = "exact"
    else:
        active = [index for index, value in enumerate(canonical) if value != "N/A"]
        if options == [canonical[index] for index in active]:
            mapping, mode = active, "na_padding_removed"
        elif len(set(options)) == len(options) and len(set(canonical)) == len(canonical) and sorted(options) == sorted(canonical):
            mapping, mode = [canonical.index(value) for value in options], "option_order_mapped"
        else:
            return {"status": "options_changed"}
    answer = row.get("answer")
    if not isinstance(answer, str) or len(answer) != 1 or answer not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[:len(options)]:
        return {"status": "invalid_reference"}
    if type(row.get("answer_index")) is not int or row["answer_index"] != ord(answer) - 65:
        return {"status": "invalid_reference"}
    mapped_answer = chr(65 + mapping[ord(answer) - 65])
    if mapped_answer != task.answer:
        return {"status": "reference_changed"}
    return {"status": "aligned", "mode": mode, "option_index_map": mapping,
            "reference_revision_hash": task.revision_hash}


def parse_explicit_answer(text: str, option_count: int) -> tuple[str | None, str]:
    if not text.strip():
        return None, "empty_output"
    # Do not reuse upstream's last-letter fallback or random guesses for parsing failures.
    clean = text.replace("**", "")
    patterns = [
        # Uppercase option letters avoid confusing the English article "a" with option A.
        r"\b(?:the\s+)?(?:correct\s+|final\s+)?answer\s+is\s*[:：]?\s*\(?(?-i:([A-Z]))\)?(?![A-Za-z])",
        r"(?:^|\n)\s*(?:FINAL|(?:Final\s+)?Answer)\s*[:：]\s*\(?(?-i:([A-Z]))\)?(?![A-Za-z])",
        r"\\boxed\{\s*(?-i:([A-Z]))\s*\}",
    ]
    choices = {match.upper() for pattern in patterns for match in re.findall(pattern, clean, flags=re.IGNORECASE)}
    if not choices and re.fullmatch(r"\s*\(?([A-Z])\)?[.!]?\s*", clean, flags=re.IGNORECASE):
        choices = {re.search(r"[A-Z]", clean, re.IGNORECASE).group().upper()}
    if len(choices) != 1:
        return None, "ambiguous_explicit_answers" if choices else "no_explicit_answer"
    choice = next(iter(choices))
    if choice not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[:option_count]:
        return None, "out_of_range_answer"
    return choice, "explicit_answer"


def score_imported(row: dict, task: ProblemRevision | None, alignment: dict, *, duplicate: bool = False) -> ScoreRecord:
    reason = alignment["status"]
    parsed, mapped, passed = None, None, None
    if duplicate:
        reason = "duplicate_question_records"
    elif reason == "aligned":
        output_fields = [row[key] for key in ("model_outputs", "generated_text") if isinstance(row.get(key), str)]
        text = output_fields[0] if output_fields else None
        if len(set(output_fields)) > 1:
            reason = "conflicting_raw_output_fields"
        elif not isinstance(text, str):
            reason = "missing_raw_output"
        else:
            parsed, reason = parse_explicit_answer(text, len(row["options"]))
            if parsed:
                prediction = row.get("pred")
                if prediction is not None and prediction != parsed:
                    reason = "upstream_prediction_disagrees"
                else:
                    mapped = chr(65 + alignment["option_index_map"][ord(parsed) - 65])
                    passed = mapped == task.answer
    return ScoreRecord(
        status="scored" if passed is not None else "unscored", passed=passed,
        native_metrics={"exact_match": int(passed)} if passed is not None else {},
        evaluator_id=EVALUATOR_ID,
        pass_rule="aligned reference; one unambiguous explicit option; no conflicting upstream prediction",
        evidence={"reason": reason, "parsed_upstream_answer": parsed, "mapped_answer": mapped},
    )
