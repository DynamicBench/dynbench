"""Deterministic Python code-constraint grader for agentif-upstream (THU-KEG/AgentIF).

Runs inside DynBench's isolated ``script-grader/v1`` container (``--network none``,
read-only root, unprivileged uid 52003) and executes official AgentIF ``type=="code"``
(and ``code_conditional_check`` -> ``code``) ``check_following(response)`` validators
directly in Python rather than delegating word counts or JSON schema validation to an
LLM judge.

AgentIF three-valued return convention for ``check_following(response)``:
- ``True``: applicable and satisfied
- ``False``: applicable and violated
- ``None``: not applicable (N/A — excluded from denominator, never a failure)
"""
from __future__ import annotations

from typing import Any


def _run_check_following(code: str, response: str, *, label: str) -> tuple[bool | None, str | None]:
    """Compile and execute one official ``check_following(response)`` snippet in a fresh namespace.

    Returns ``(verdict, error_note)`` where ``verdict`` is ``True``, ``False``, or ``None`` (N/A).
    Raises ``RuntimeError`` if the pinned upstream snippet itself cannot compile or omits
    ``check_following`` (fail-closed grader error). Runtime exceptions raised while inspecting
    an arbitrary model response return ``(False, "<ExcType>: ...")`` matching upstream AgentIF.
    """
    if not isinstance(code, str) or not code.strip():
        raise RuntimeError(f"{label}: empty code check")
    ns: dict[str, Any] = {"__builtins__": __builtins__}
    try:
        compiled = compile(code, f"agentif_{label}.py", "exec")
        exec(compiled, ns, ns)
    except Exception as exc:
        raise RuntimeError(f"{label}: failed to compile/load check_following: {type(exc).__name__}: {exc}") from exc

    fn = ns.get("check_following")
    if not callable(fn):
        raise RuntimeError(f"{label}: check_following function missing")

    try:
        res = fn(response)
    except Exception as exc:
        return False, f"runtime_{type(exc).__name__}: {str(exc)[:160]}"

    if res is None:
        return None, None
    return bool(res), None


def grade(answer: str, reference: dict, task: dict) -> dict:
    """Evaluate all deterministic Python code constraints for one AgentIF task."""
    if not isinstance(answer, str) or not answer.strip():
        return {
            "passed": False,
            "score": 0.0,
            "detail": {
                "reason": "empty_answer",
                "checked": 0,
                "applicable": 0,
                "passed_count": 0,
                "failed_count": 0,
                "na_count": 0,
                "deferred_to_judge": 0,
                "failed": [],
            },
        }

    constraints = reference.get("constraints")
    if constraints is None:
        constraints = reference.get("code_checks") or []

    checked = 0
    passed_count = 0
    na_count = 0
    deferred_count = 0
    failed: list[dict[str, Any]] = []

    for pos, item in enumerate(constraints, 1):
        if not isinstance(item, dict):
            continue
        ctype = item.get("type") or item.get("kind")
        idx = item.get("index", pos)
        desc = str(item.get("desc") or "").strip()

        if ctype == "code":
            checked += 1
            verdict, err = _run_check_following(item.get("code") or "", answer, label=f"c{idx}")
            if verdict is True:
                passed_count += 1
            elif verdict is False:
                entry: dict[str, Any] = {"index": idx, "kind": "code", "desc": desc[:160]}
                if err:
                    entry["error"] = err
                failed.append(entry)
            else:
                na_count += 1

        elif ctype == "code_conditional":
            cond_code = item.get("condition_code") or ""
            check_code = item.get("code") or ""
            if not cond_code.strip() or not check_code.strip():
                continue
            cond_verdict, cond_err = _run_check_following(cond_code, answer, label=f"c{idx}_cond")
            if cond_verdict is True:
                checked += 1
                verdict, err = _run_check_following(check_code, answer, label=f"c{idx}_check")
                if verdict is True:
                    passed_count += 1
                elif verdict is False:
                    entry = {"index": idx, "kind": "code_conditional", "desc": desc[:160]}
                    if err:
                        entry["error"] = err
                    failed.append(entry)
                else:
                    na_count += 1
            else:
                deferred_count += 1

    applicable = passed_count + len(failed)
    has_llm = bool(reference.get("has_llm_constraints"))

    if failed:
        passed = False
        score = round(passed_count / applicable, 6) if applicable > 0 else 0.0
    elif applicable > 0:
        passed = True
        score = 1.0
    elif has_llm:
        # Zero deterministic code violations; remaining semantic/conditional constraints are judged by LLM.
        passed = True
        score = 1.0
    else:
        # Pure-code task with zero applicable/satisfied constraints fails strict ISR (>= 1 satisfied required).
        passed = False
        score = 0.0

    return {
        "passed": passed,
        "score": score,
        "detail": {
            "checked": checked,
            "applicable": applicable,
            "passed_count": passed_count,
            "failed_count": len(failed),
            "na_count": na_count,
            "deferred_to_judge": deferred_count,
            "failed": failed[:20],
        },
    }
