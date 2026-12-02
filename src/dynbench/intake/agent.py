"""The intake agent: a cheap model that drafts a row mapping from an inspection sample.

It never writes code and never touches the repository. It returns one JSON mapping; the
pipeline checks it (``check_mapping``), converts a few rows, runs the kind's own controls, and
on a rejection sends the error back for one more try. Everything it was shown and answered is
kept with the candidate so a maintainer can see why a mapping looks the way it does.
"""
from __future__ import annotations

import json
import re

from ..core.models import TaskSpec
from .mapping import KIND_FIELDS, STRATEGIES, TRANSFORMS

SYSTEM = """You map rows of a benchmark dataset onto DynBench task kinds. Reply with ONE JSON object and nothing else.

Task kinds you may choose (payload = what the model sees, reference = what the grader uses):
- "mcq": payload {question, options (list of option texts)}, reference {answer (one letter A-J)}
- "math": payload {question}, reference {answer (an integer, as a string)}
- "math-expr": payload {question}, reference {answer (a LaTeX expression)}
- "judge-qa": payload {question}, reference {answer (short free-text gold answer, graded by a judge model);
  if rows list incorrect answers, also map reference.incorrect_answers (used to check the judge)}
- "mcq-image": multiple choice about images. payload {question, options, images: {"image_fields": ["<image field>", ...]}},
  reference {answer (letter)}; image fields show as "<binary N bytes>" in the sample.
- "code": Python function tasks. payload {prompt, entry_point}, reference {canonical_solution, and either
  tests (list of `assert f(...) == ...` lines; use transform "list" if stored as a string) or test (a
  HumanEval-style `def check(candidate): ...`)}. entry_point may use transform "entry_point_from_tests" on the tests
  field. Use "code-numpy" instead when the tests or solutions import numpy. If the rows keep test imports in a separate
  field (e.g. test_imports), map it as reference.test_imports (transform "list"): it is prepended to the tests.
All four kinds are available; judge-qa is the right choice for questions with a short free-text gold answer
(a name, a phrase, a value with units) that string rules cannot compare.
If none fits (code with tests, agents, images, multi-turn, no gold answer, only a handful of rows), reply
{"unsupported": "<reason>"}.

Mapping format:
{"task_kind": ..., "file": <one inspected file name>, "id_field": <stable id field or null>,
 "payload": {"question": {"field": "<name>"}, ...},
 "reference": {"answer": {"field": "<name>", "transform": "<optional>"}},
 "filter": [{"field": "<name>", "equals": <value>} | {"field": "<name>", "in": [...]} | {"field": "<name>", "present": true}]
            (optional; e.g. keep only rows that have an image, or one split),
 "selection": {"strategy": "first" | "sha256", "rows": <1-2000>}}
A field spec is {"field": name} or {"path": [name, key-or-index, ...]}, with an optional "transform" from: TRANSFORMS.
For mcq, the answer may be {"options_letters": {"options": "<list field>", "gold": "<gold text, letter or index field>"}}.
When the model needs several fields to answer (a context or passage plus the question), join them:
{"concat": ["Context:", {"field": "context"}, "Question:", {"field": "question"}], "separator": "\n"}.
Never put the gold answer, a solution or an explanation in the payload.
If rows carry a worked solution (math-expr: text ending in \\boxed{...}), also map it as reference.solution: the grader
checks the gold answer against it. Prefer "sha256" selection when no row order is meaningful."""

SYSTEM = SYSTEM.replace("TRANSFORMS", ", ".join(TRANSFORMS))


def prompt(candidate: dict, inspection: dict, rows: int, feedback: str | None = None) -> list[dict]:
    files = [{k: f[k] for k in ("name", "rows", "fields", "sample") if k in f} for f in inspection["files"] if "rows" in f]
    user = {"benchmark": candidate["identifier"], "url": candidate.get("url"), "license": inspection["license"],
            "files": files, "wanted_rows": rows, "strategies": list(STRATEGIES)}
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False, default=str)[:60000]}]
    if feedback:
        messages.append({"role": "user", "content": "Your previous mapping was rejected: " + feedback[:2000]
                                                     + "\nReply with a corrected JSON object only."})
    return messages


def parse(text: str) -> dict:
    """The JSON object in the reply (models sometimes wrap it in a code fence or add trailing commas)."""
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    body = fenced.group(1) if fenced else text[text.find("{"): text.rfind("}") + 1]
    try:
        value = json.loads(body)
    except json.JSONDecodeError:
        value = json.loads(re.sub(r",(\s*[}\]])", r"\1", body))  # trailing commas only; nothing else is guessed
    if not isinstance(value, dict):
        raise ValueError("reply is not a JSON object")
    return value


class DraftError(ValueError):
    """The reply could not be used; ``call`` keeps what the model said so the next attempt (and a reviewer) sees it."""

    def __init__(self, message: str, call: dict):
        super().__init__(message)
        self.call = call


def draft(adapter, candidate: dict, inspection: dict, rows: int, feedback: str | None = None) -> tuple[dict, dict]:
    """Ask the model once. Returns (mapping or {"unsupported": ...}, call record)."""
    messages = prompt(candidate, inspection, rows, feedback)
    response = adapter.chat(messages, TaskSpec(max_output_tokens=4096, temperature=0.0))
    call = {"model": response.returned_model, "usage": response.usage, "finish_reason": response.finish_reason,
            "reply": response.text[:8000], "feedback": feedback}
    try:
        return parse(response.text), call
    except ValueError as error:
        raise DraftError(f"reply is not one JSON object ({error}); reply started: {response.text[:300]!r}", call) from None


assert set(KIND_FIELDS) == {"mcq", "math", "math-expr", "judge-qa", "code", "code-numpy", "mcq-image"}  # keep SYSTEM in step with the converter
