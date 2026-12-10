"""Official IFBench deterministic verifier script (script-grader/v1).

Runs inside ``benchmarks/ifbench-upstream/grader/Dockerfile`` (no network,
read-only rootfs, uid 52003) against the SHA-256-verified Apache-2.0 upstream
``allenai/IFBench`` verifier package (commit ``488918665d53f867fa908a293769ec6e71e74aec``).

Evaluates all 58 out-of-distribution IFBench instruction constraints (plus all 25
classic IFEval constraints registered in ``ifbench.instructions_registry.INSTRUCTION_DICT``).
Computes both loose and strict prompt-level / instruction-level verdicts following
upstream ``evaluation_lib.py``, reporting official loose prompt-level accuracy
(``passed = all(loose_results)``) so valid outputs wrapped in markdown fences or
leading/trailing framing lines are not falsely rejected, while recording
``prompt_strict`` and ``instruction_strict`` alongside ``loose`` in ``detail``.
For ``format:sub-bullets``, loose evaluation strips leading/trailing framing lines
without stripping ``*`` characters so upstream ``SubBulletPointsChecker`` cannot
vacuously pass arbitrary text.
"""
from __future__ import annotations

from typing import Any

from ifbench import instructions_registry

_PRESERVE_ASTERISK_INSTRUCTIONS = frozenset({"format:sub-bullets"})


def _loose_variants(response: str, *, strip_asterisks: bool = True) -> list[str]:
    """Exact 8 response variants from upstream ``evaluation_lib.test_instruction_following_loose``.

    When ``strip_asterisks`` is False (used for ``format:sub-bullets``), preserves ``*``
    characters while still stripping leading/trailing framing lines (e.g. markdown fences).
    """
    lines = response.split("\n")
    remove_first = "\n".join(lines[1:]).strip()
    remove_last = "\n".join(lines[:-1]).strip()
    remove_both = "\n".join(lines[1:-1]).strip()
    if not strip_asterisks:
        return [
            response,
            remove_first,
            remove_last,
            remove_both,
        ]
    revised = response.replace("*", "")
    revised_remove_first = remove_first.replace("*", "")
    revised_remove_last = remove_last.replace("*", "")
    revised_remove_both = remove_both.replace("*", "")
    return [
        response,
        revised,
        remove_first,
        remove_last,
        remove_both,
        revised_remove_first,
        revised_remove_last,
        revised_remove_both,
    ]


def _build_instruction(instruction_id: str, raw_kwargs: dict[str, Any] | None, prompt: str):
    if instruction_id not in instructions_registry.INSTRUCTION_DICT:
        raise RuntimeError(f"unknown IFBench instruction_id: {instruction_id!r}")
    cls = instructions_registry.INSTRUCTION_DICT[instruction_id]
    instruction = cls(instruction_id)
    cleaned = {k: v for k, v in (raw_kwargs or {}).items() if v is not None}
    instruction.build_description(**cleaned)
    args = instruction.get_instruction_args()
    if args and "prompt" in args:
        instruction.build_description(prompt=prompt)
    return instruction


def grade(answer: str, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    response = answer or ""
    if not response.strip():
        return {"passed": False, "score": 0.0, "detail": {"reason": "empty_response"}}

    instruction_ids = reference.get("instruction_id_list") or []
    kwargs_list = reference.get("kwargs") or []
    if not instruction_ids:
        raise RuntimeError("reference.instruction_id_list is empty")
    if len(instruction_ids) != len(kwargs_list):
        raise RuntimeError(
            f"instruction_id_list length ({len(instruction_ids)}) != kwargs length ({len(kwargs_list)})"
        )

    prompt = str(task.get("question") or task.get("prompt") or "")
    loose_all = _loose_variants(response, strip_asterisks=True)
    loose_keep_stars = _loose_variants(response, strip_asterisks=False)

    strict_results: list[bool] = []
    loose_results: list[bool] = []
    checks: list[dict[str, Any]] = []

    for iid, raw_kw in zip(instruction_ids, kwargs_list):
        inst = _build_instruction(iid, raw_kw, prompt)
        strict_ok = bool(response.strip() and inst.check_following(response))
        if strict_ok:
            loose_ok = True
        else:
            candidates = loose_keep_stars if iid in _PRESERVE_ASTERISK_INSTRUCTIONS else loose_all
            loose_ok = any(bool(v.strip() and inst.check_following(v)) for v in candidates[1:])
        strict_results.append(strict_ok)
        loose_results.append(loose_ok)
        checks.append({"instruction_id": iid, "strict": strict_ok, "loose": loose_ok})

    prompt_strict = all(strict_results)
    prompt_loose = all(loose_results)
    inst_strict = round(sum(strict_results) / len(strict_results), 4)
    inst_loose = round(sum(loose_results) / len(loose_results), 4)

    return {
        "passed": prompt_loose,
        "score": inst_loose,
        "detail": {
            "metric": "prompt_level_loose",
            "prompt_loose": prompt_loose,
            "prompt_strict": prompt_strict,
            "instruction_loose": inst_loose,
            "instruction_strict": inst_strict,
            "checks": checks,
        },
    }
