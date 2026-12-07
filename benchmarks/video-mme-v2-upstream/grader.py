"""Official Video-MME-v2 deterministic 8-choice MCQ grader (A-H).

Aligned with ``MME-Benchmarks/Video-MME-v2`` (``evaluation/test_video_mme_v2.py`` at commit
``b2834bd4091d6234ccaf0fa1f149a7ef4eac5875``):
- Extracts a single unambiguous choice letter in ``A``-``H`` from model replies (supporting
  bare letters, parenthesized/bolded/boxed letters, option-prefixed lines like ``C. 60°.``,
  and official response prefixes such as ``Final Answer: C``, ``The best answer is C``,
  ``Answer: C``).
- Explicitly rejects hedged or multi-choice answers (e.g. ``A or B``, ``A/B``, ``A, B``,
  ``either A or B``, ``between A and B``) and bounded/malformed inputs deterministically
  with ``passed: False`` (never raising on untrusted candidate outputs).
- Exposes upstream nonlinear group-level rating helpers (``cal_relevance_rating`` and
  ``cal_logic_rating``) for downstream aggregation across each video's 4-question group.
"""
from __future__ import annotations

import ast
import re
from typing import Any

MAX_ANSWER_CHARS = 65536
DEFAULT_VALID_LETTERS = ("A", "B", "C", "D", "E", "F", "G", "H")

_HEDGE_RE = re.compile(
    r"(?<![a-z])(?:or|either|between|maybe|possibly|perhaps)(?![a-z])|或|还是|\\lor",
    re.I,
)
_PREFIX_RE = re.compile(
    r"^(?:"
    r"final\s+answer|"
    r"the\s+best\s+answer\s+is|"
    r"the\s+correct\s+answer\s+is|"
    r"the\s+answer\s+is|"
    r"the\s+answer|"
    r"the\s+best\s+option\s+is|"
    r"the\s+correct\s+option\s+is|"
    r"best\s+answer|"
    r"best\s+option|"
    r"answer|"
    r"option|"
    r"choice|"
    r"final"
    r")\s*[:：\-]?\s*",
    re.I,
)
_BOXED_RE = re.compile(r"^\\boxed\{\s*([A-Za-z])\s*\}\.?$")
_MULTI_LETTER_LIST_RE = re.compile(
    r"^\s*([A-Ha-h])\s*(?:,|/|&|\band\b|\s)\s*([A-Ha-h])(?:\s|[.,;:/&]|$)",
    re.I,
)
_LEADING_LETTER_RE = re.compile(r"^([A-Za-z])(?:\s*[.):：\-]\s*.*|\s*$)")


def extract_choice_letter(text: Any, valid_letters: set[str] | frozenset[str] | None = None) -> str | None:
    """Extract a single unambiguous choice letter (A-H), rejecting hedging and multi-choice."""
    if not isinstance(text, str):
        return None
    raw = text
    if len(raw) > MAX_ANSWER_CHARS:
        return None
    s = raw.strip()
    if not s:
        return None
    # If multi-line text was passed directly, inspect the last non-empty line first.
    if "\n" in s:
        lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
        if not lines:
            return None
        s = lines[-1]

    allowed = {c.upper() for c in (valid_letters or DEFAULT_VALID_LETTERS)}

    # Reject explicit hedging connectives anywhere in the answer line.
    if _HEDGE_RE.search(s):
        return None

    # Strip repeated official answer prefixes ("Final Answer:", "The best answer is", etc.).
    for _ in range(3):
        updated = _PREFIX_RE.sub("", s).strip()
        if updated == s:
            break
        s = updated

    # Handle \boxed{C} cleanly.
    boxed = _BOXED_RE.match(s)
    if boxed:
        letter = boxed.group(1).upper()
        return letter if letter in allowed else None

    # Strip surrounding markdown/bracket wrappers before checking multi-letter lists.
    s = s.strip("*`\"'()[] \t\r")
    if not s:
        return None

    # Reject explicit multi-letter pairs such as "A/B", "A, B", "A and B", "A B".
    multi = _MULTI_LETTER_LIST_RE.match(s)
    if multi and multi.group(1).upper() in allowed and multi.group(2).upper() in allowed:
        return None

    # Match leading standalone letter (e.g. "F", "F.", "F) Chinese.", "F: Chinese").
    match = _LEADING_LETTER_RE.match(s)
    if not match:
        return None
    letter = match.group(1).upper()
    return letter if letter in allowed else None


def cal_relevance_rating(scores: list[int]) -> float:
    """Official Video-MME-v2 nonlinear relevance group rating (4 questions per video)."""
    score_map = {0: 0.0, 1: 100.0 / 16, 2: 100.0 * 4 / 16, 3: 100.0 * 9 / 16, 4: 100.0}
    return score_map.get(sum(1 for s in scores if s == 1), 0.0)


def cal_logic_rating(scores: list[int], group_structure: str) -> float:
    """Official Video-MME-v2 nonlinear logic-chain group rating (4 questions per video)."""
    group_structure_list = ast.literal_eval(group_structure)
    last_correct_idx = -1
    for idx, val in enumerate(scores):
        if val:
            last_correct_idx = idx
        else:
            break
    if group_structure_list == [1, 2, 3, 4]:
        score_map = {0: 0.0, 1: 100.0 / 16, 2: 100.0 * 4 / 16, 3: 100.0 * 9 / 16, 4: 100.0}
    elif group_structure_list == [1, [2, 3], 4]:
        score_map = {0: 0.0, 1: 100.0 / 12, 2: 100.0 * 4 / 12, 3: 100.0 * 7 / 12, 4: 100.0}
        if last_correct_idx == 0 and len(scores) > 2 and scores[2]:
            last_correct_idx += 1
    elif group_structure_list == [[1, 2], 3, 4]:
        score_map = {0: 0.0, 1: 100.0 / 10, 2: 100.0 * 2 / 10, 3: 100.0 * 5 / 10, 4: 100.0}
        if last_correct_idx == -1 and len(scores) > 1 and scores[1]:
            last_correct_idx += 1
    else:
        raise ValueError(f"Unknown group_structure_list: {group_structure_list!r}")
    return score_map.get(last_correct_idx + 1, 0.0)


def grade(answer: Any, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    """Grade one Video-MME-v2 8-choice MCQ response deterministically."""
    try:
        ref = reference if isinstance(reference, dict) else {}
        gold = str(ref.get("answer") or "").strip().upper()
        valid_raw = ref.get("valid_letters") or DEFAULT_VALID_LETTERS
        valid = {str(x).strip().upper() for x in valid_raw if str(x).strip()}
        if not valid:
            valid = set(DEFAULT_VALID_LETTERS)
        if gold not in valid:
            return {
                "passed": False,
                "score": 0.0,
                "detail": {"extracted": None, "expected": gold, "reason": "invalid-reference"},
            }
        letter = extract_choice_letter(answer, valid)
        passed = letter is not None and letter == gold
        return {
            "passed": passed,
            "score": 1.0 if passed else 0.0,
            "detail": {
                "extracted": letter,
                "expected": gold,
                "reason": "ok" if passed else ("unparsed-or-hedged" if letter is None else "wrong-choice"),
            },
        }
    except Exception:
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"extracted": None, "expected": None, "reason": "malformed-input"},
        }
