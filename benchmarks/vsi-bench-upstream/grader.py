"""Official VSI-Bench deterministic grader (MCA accuracy + NA MRA:.5:.95:.05).

Aligned with ``vision-x-nyu/thinking-in-space`` (``lmms_eval/tasks/vsibench/utils.py``):
- Multiple-Choice (MCA: ``object_rel_direction_*``, ``object_rel_distance``,
  ``route_planning``, ``obj_appearance_order``): exact option letter match (A–D),
  rejecting hedged multi-choice answers.
- Numerical Answer (NA: ``object_counting``, ``object_abs_distance``,
  ``object_size_estimation``, ``room_size_estimation``): Mean Relative Accuracy
  across the 10 official confidence thresholds ``C in {0.50, 0.55, ..., 0.95}``:
  ``MRA = mean(|pred - target| / |target| <= 1 - C)``.
  Returns continuous ``score = MRA`` in ``[0.0, 1.0]`` and ``passed = (MRA >= 0.5)``
  (relative error <= 25%, passing at least 5 of 10 official thresholds).
"""
from __future__ import annotations

import math
import re

_HEDGE_RE = re.compile(r"(?<![a-z])(?:or|either|between)(?![a-z])|或|还是|\\lor", re.I)
_NUMBER_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?")
_MRA_THRESHOLDS = tuple(round(0.50 + 0.05 * i, 2) for i in range(10))  # 0.50 .. 0.95


def _extract_choice_letter(text: str, valid_letters: set[str]) -> str | None:
    s = text.strip()
    if not s or _HEDGE_RE.search(s):
        return None
    # Strip common wrappers like "Answer: B", "FINAL: B", "**B**", "(B)", "B."
    s = re.sub(r"^(?:final|answer|option|choice)\s*[:：]\s*", "", s, flags=re.I).strip()
    s = s.strip("*`\"'()[]")
    # Match leading standalone letter (e.g. "B", "B.", "B) back-left", "B: back-left")
    m = re.match(r"^([A-Za-z])(?:\s*[.):：-]\s*.*|\s*$)", s)
    if not m:
        return None
    letter = m.group(1).upper()
    return letter if letter in valid_letters else None


def _extract_single_number(text: str) -> float | None:
    s = text.strip()
    if not s or _HEDGE_RE.search(s):
        return None
    s = re.sub(r"^(?:final|answer)\s*[:：]\s*", "", s, flags=re.I).strip()
    nums = _NUMBER_RE.findall(s)
    if len(nums) != 1:
        return None
    try:
        val = float(nums[0].replace(",", ""))
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def mean_relative_accuracy(pred: float, target: float) -> float:
    """Official VSI-Bench ``MRA:.5:.95:.05`` (10 thresholds from 0.50 to 0.95)."""
    if target == 0:
        return 1.0 if pred == 0 else 0.0
    rel_err = abs(pred - target) / abs(target)
    hits = sum(1 for c in _MRA_THRESHOLDS if rel_err <= round(1.0 - c, 6) + 1e-12)
    return hits / len(_MRA_THRESHOLDS)


def grade(answer: str, reference: dict, task: dict) -> dict:
    raw = "" if answer is None else str(answer).strip()
    answer_type = str(reference.get("answer_type") or "").strip().lower()
    gold = str(reference.get("answer") or "").strip()

    if answer_type == "mcq":
        valid = {str(x).strip().upper() for x in (reference.get("valid_letters") or ["A", "B", "C", "D"])}
        letter = _extract_choice_letter(raw, valid)
        passed = letter is not None and letter == gold.upper()
        return {
            "passed": passed,
            "score": 1.0 if passed else 0.0,
            "detail": {
                "answer_type": "mcq",
                "extracted": letter,
                "expected": gold.upper(),
            },
        }

    if answer_type == "na":
        target = float(gold)
        pred = _extract_single_number(raw)
        if pred is None:
            return {
                "passed": False,
                "score": 0.0,
                "detail": {
                    "answer_type": "na",
                    "extracted": None,
                    "target": target,
                    "mra": 0.0,
                    "reason": "not-one-number-or-hedged",
                },
            }
        mra = mean_relative_accuracy(pred, target)
        rel_err = abs(pred - target) / abs(target) if target != 0 else (0.0 if pred == 0 else float("inf"))
        return {
            "passed": mra >= 0.5,
            "score": round(mra, 6),
            "detail": {
                "answer_type": "na",
                "extracted": pred,
                "target": target,
                "mra": round(mra, 6),
                "rel_error": round(rel_err, 6) if math.isfinite(rel_err) else None,
            },
        }

    raise ValueError(f"unsupported VSI-Bench answer_type: {answer_type!r}")
