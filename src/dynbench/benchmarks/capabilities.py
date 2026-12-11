"""Capability matching: what a task needs, what a harness passes on, what a model accepts.

Three parties meet in every run:

* the task kind needs some model inputs (``text``, ``image`` ...) and some
  actions (``shell``, ``gui`` ...); a catalog entry can ask for more with
  ``requires: {"model": [...], "actions": [...]}``;
* the harness that drives the episode can send certain inputs to the model and
  exposes certain actions (``HARNESSES``);
* the model endpoint declares what it accepts (``ModelEndpoint.capabilities``).

The catalog loader rejects an entry whose harness cannot give what it needs;
``bench run`` rejects a model that lacks a needed input before any paid request.
``export`` is the same information as JSON, committed as
``configs/capabilities.json`` so the docs site can read it without importing
dynbench (``scripts/ci/check_contracts.py`` keeps the two in step).
"""
from __future__ import annotations

from ..core.config import MODEL_CAPABILITIES

EXPORT_SCHEMA = "dynbench-capabilities/v1"
# Model roles a benchmark can need besides the model under test. ``subject`` is always present.
ROLES = frozenset({"subject", "judge", "reward_model", "user_simulator"})
ROLE_FIELDS = frozenset({"recommended", "protocol", "note", "needs"})


def roles(kind, entry: dict) -> dict:
    """Role name -> declaration (kind defaults merged with the entry's ``roles``)."""
    declared = {name: {} for name in kind.roles}
    for name, spec in (entry.get("roles") or {}).items():
        declared[name] = {**declared.get(name, {}), **(spec or {})}
    return {"subject": declared.pop("subject", {}), **dict(sorted(declared.items()))}


def missing_roles(entries: list[dict], available: set[str]) -> list[dict]:
    """(benchmark, role) pairs no configured model fills; checked before any paid request."""
    from .base import get_kind
    gaps = []
    for entry in entries:
        for name in roles(get_kind(entry["task_kind"]), entry):
            if name != "subject" and name not in available:
                gaps.append({"benchmark_id": entry["benchmark_id"], "role": name})
    return gaps


# What a harness may let the model do besides answering.
ACTIONS = frozenset({"shell", "gui", "browser", "mcp"})
# harness id -> protocol, inputs it can send the model, actions it exposes.
# ``kinds`` lists the task kinds that use a harness; container harnesses run a
# whole agent behind harness/v1 and are not tied to one kind.
HARNESSES = {
    "direct-api": {"protocol": "single-request", "model": ("text", "image"), "actions": ()},
    "composed-agent": {"protocol": "composed-loop/v1, harness/v2", "model": ("text", "image", "audio", "tools"),
                       "actions": ("shell", "mcp", "browser")},
    "terminal-loop": {"protocol": "bash-block-per-turn/v1", "model": ("text",), "actions": ("shell",)},
    "desktop-loop": {"protocol": "screenshot-action/v3", "model": ("text", "image"), "actions": ("gui",)},
    "container-agent": {"protocol": "harness/v1", "model": ("text",), "actions": ("shell",)},
    "coding-cli": {"protocol": "codex/v1, claude-code/v1, cursor/v1, antigravity/v1", "model": ("text",), "actions": ("shell",)},
}


def effective_harness(kind, entry: dict) -> str:
    if kind.name == "composed":
        comp = entry.get("composition") or {}
        interaction = (comp.get("interaction") or {}).get("type", "single")
        has_audio = bool((comp.get("inputs") or {}).get("audio"))
        if interaction in ("tools", "agent") or has_audio:
            return "composed-agent"
    return kind.harness


def _uses_judge_grader(grader: dict | None) -> bool:
    if not isinstance(grader, dict):
        return False
    gtype = grader.get("type")
    if gtype in {"judge", "rubric-judge", "pairwise-judge"}:
        return True
    if gtype == "all":
        return any(_uses_judge_grader(part) for part in grader.get("of") or [])
    return False


def needs_judge(kind, entry: dict) -> bool:
    """True when grading or calibrating this benchmark entry invokes a judge model."""
    return (
        getattr(kind, "environment", None) == "model-judge"
        or "judge" in (entry.get("roles") or {})
        or _uses_judge_grader((entry.get("composition") or {}).get("grader"))
    )


def needs(kind, entry: dict) -> dict:
    """The kind's needs plus the entry's ``requires`` (and composed interaction needs), sorted and de-duplicated."""
    extra = entry.get("requires") or {}
    model_needs = set(kind.needs_model) | set(extra.get("model", ()))
    if kind.name == "composed":
        comp = entry.get("composition") or {}
        inputs = comp.get("inputs") or {}
        itype = (comp.get("interaction") or {}).get("type", "single")
        if itype == "tools":
            model_needs.add("tools")
        if inputs.get("audio"):
            model_needs.add("audio")
        if inputs.get("images") or inputs.get("video"):
            model_needs.add("image")
    return {"harness": effective_harness(kind, entry),
            "model": sorted(model_needs),
            "actions": sorted(set(kind.needs_actions) | set(extra.get("actions", ())))}


def check_entry(kind, entry: dict) -> None:
    """Unknown words in ``requires``, or needs the kind's harness cannot meet, are catalog errors."""
    declared = entry.get("roles") or {}
    if not isinstance(declared, dict) or set(declared) - ROLES or any(
            not isinstance(v, dict) or set(v) - ROLE_FIELDS for v in declared.values()):
        raise ValueError(f"{entry.get('benchmark_id')}: roles must map {sorted(ROLES)} to objects with "
                         f"{sorted(ROLE_FIELDS)}")
    extra = entry.get("requires") or {}
    if not isinstance(extra, dict) or set(extra) - {"model", "actions"} or \
            any(not isinstance(v, list) or not all(isinstance(w, str) for w in v) for v in extra.values()):
        raise ValueError(f"{entry.get('benchmark_id')}: requires must be {{\"model\": [...], \"actions\": [...]}}")
    wanted = needs(kind, entry)
    unknown = sorted(set(wanted["model"]) - MODEL_CAPABILITIES) + sorted(set(wanted["actions"]) - ACTIONS)
    if unknown:
        raise ValueError(f"{entry.get('benchmark_id')}: unknown capabilities {unknown}")
    harness_name = wanted["harness"]
    harness = HARNESSES[harness_name]
    short = sorted(set(wanted["model"]) - set(harness["model"])) + sorted(set(wanted["actions"]) - set(harness["actions"]))
    if short:
        raise ValueError(f"{entry.get('benchmark_id')}: harness {harness_name} cannot provide {short}")


def model_gaps(entries: list[dict], endpoints) -> list[dict]:
    """One row per (benchmark, model) pair where the model lacks a needed input."""
    from .base import get_kind
    gaps = []
    for entry in entries:
        wanted = needs(get_kind(entry["task_kind"]), entry)["model"]
        for endpoint in endpoints:
            missing = sorted(set(wanted) - set(endpoint.capabilities))
            if missing:
                gaps.append({"benchmark_id": entry["benchmark_id"], "config_id": endpoint.config_id, "missing": missing})
    return gaps


def export() -> dict:
    from .base import all_kinds
    kinds = all_kinds()
    return {"schema": EXPORT_SCHEMA,
            "model": sorted(MODEL_CAPABILITIES), "actions": sorted(ACTIONS),
            "harnesses": {hid: {"protocol": h["protocol"], "model": list(h["model"]), "actions": list(h["actions"]),
                                "kinds": sorted(n for n, k in kinds.items() if k.harness == hid)}
                          for hid, h in HARNESSES.items()},
            "kinds": {name: {"grader": k.grader_id, "environment": k.environment, "interactive": k.interactive,
                             "harness": k.harness, "model": list(k.needs_model), "actions": list(k.needs_actions)}
                      for name, k in sorted(kinds.items())}}
