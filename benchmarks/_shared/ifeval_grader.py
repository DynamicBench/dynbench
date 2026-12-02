"""Shared verifiable instruction-following constraint grader (IFBench / AdvancedIF / IHEval).

Checks declarative constraint lists in ``reference.constraints`` (word/sentence/paragraph
counts, JSON validity, required/forbidden keywords, regex matches, bullet lists, casing)
inside an isolated deterministic container without paying for an LLM judge.
"""
from __future__ import annotations

import json
import re
from typing import Any


def _check_one(text: str, spec: dict[str, Any]) -> tuple[bool, str]:
    ctype = str(spec.get("type") or "").lower()
    words = text.split()
    if ctype == "min_words":
        n = int(spec["value"])
        return len(words) >= n, f"words={len(words)} >= {n}"
    if ctype == "max_words":
        n = int(spec["value"])
        return len(words) <= n, f"words={len(words)} <= {n}"
    if ctype == "exact_words":
        n = int(spec["value"])
        return len(words) == n, f"words={len(words)} == {n}"
    if ctype == "json":
        try:
            json.loads(text.strip())
            return True, "valid_json"
        except Exception as exc:
            return False, f"invalid_json: {exc}"
    if ctype == "contains":
        needle = str(spec["value"])
        ok = (needle in text) if spec.get("case_sensitive") else (needle.lower() in text.lower())
        return ok, f"contains({needle!r})={ok}"
    if ctype == "forbidden":
        needle = str(spec["value"])
        ok = (needle not in text) if spec.get("case_sensitive") else (needle.lower() not in text.lower())
        return ok, f"forbidden({needle!r})={ok}"
    if ctype == "regex":
        ok = bool(re.search(str(spec["pattern"]), text, re.S | re.M))
        return ok, f"regex={ok}"
    if ctype == "min_bullets":
        n = int(spec["value"])
        cnt = len(re.findall(r"^\s*[-*•]\s+\S+", text, re.M))
        return cnt >= n, f"bullets={cnt} >= {n}"
    if ctype == "paragraphs":
        n = int(spec["value"])
        paras = [p for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
        return len(paras) == n, f"paragraphs={len(paras)} == {n}"
    if ctype == "lowercase":
        return text == text.lower(), "lowercase"
    if ctype == "uppercase":
        return text == text.upper(), "uppercase"
    if ctype == "no_commas":
        return ("," not in text and "，" not in text), "no_commas"
    raise RuntimeError(f"unknown constraint {ctype!r}")


def grade(answer: str, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    text = (answer or "").strip()
    if not text:
        return {"passed": False, "score": 0.0, "detail": {"reason": "empty answer"}}
    constraints = reference.get("constraints") or []
    if not constraints:
        raise RuntimeError("no constraints provided")
    results = []
    passed_cnt = 0
    for c in constraints:
        ok, detail = _check_one(text, c)
        results.append({"type": c.get("type"), "ok": ok, "detail": detail})
        if ok:
            passed_cnt += 1
    score = round(passed_cnt / len(constraints), 4)
    return {
        "passed": passed_cnt == len(constraints),
        "score": score,
        "detail": {"checks": results, "passed_constraints": passed_cnt, "total_constraints": len(constraints)},
    }
