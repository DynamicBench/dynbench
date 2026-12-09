"""The onboarding queue: which tracked benchmarks a worker can pick up now, and what each needs.

Reads ``configs/benchmarks/tracker.json`` (v2 fields: access, kind, priority, location, ...) and sorts every item
into one dispatch state:

- ``ready``: data reachable (public or gated) and a registered kind grades it: give it to one worker with the
  ``add-benchmark`` skill and the brief below;
- ``needs:<kind>``: a shared kind (``new_kinds``) must be built first. One worker per kind, on its own branch,
  touching shared code (kind module, ``kinds/__init__.py``, ``configs/capabilities.json``); a maintainer merges it,
  then the benchmarks it unlocks become ``ready``;
- ``research``: availability or format not studied: a cheap check (no paid requests) that updates the tracker item;
- ``unavailable``: data not public; tracked for reports only;
- ``rejected``.

Standard library only: ``scripts/site/site_sync.py`` loads ``dispatch_of`` from this file, so the status page and
``dynbench bench queue`` always agree.
"""
from __future__ import annotations

import json
from pathlib import Path

TRACKER = Path("configs/benchmarks/tracker.json")
STATES = ("ready", "needs", "research", "unavailable", "rejected")
# Kinds whose grading calls a judge model: the worker needs --judge and judge calls in the budget.
JUDGE_KINDS = {"judge-qa"}
# Kinds that run a task container per task: certify takes --controls-limit and the budget is per episode.
AGENT_KINDS = {"terminal", "swe-patch", "harbor", "desktop"}


def dispatch_of(item: dict) -> str:
    """The dispatch state of one tracker item (see the module docstring)."""
    stage, access, kind = item.get("stage"), item.get("access"), item.get("kind") or ""
    if stage == "rejected":
        return "rejected"
    if item.get("tier") == "S0" or access == "private" or stage == "paper" or item.get("blocker"):
        return "unavailable"
    if stage == "found" or access in (None, "unknown"):
        return "research"
    if kind.startswith("new:"):
        return f"needs:{kind[4:]}"
    return "ready"


def prechecks(item: dict) -> list[dict]:
    """Free checks the dispatcher runs before handing a ready item to a worker (round 1: a registered kind with the
    right name was not enough; license, file size and grader coverage stopped most workers)."""
    from ..selection.screen import license_class
    license_ = item.get("license")
    klass = license_class(license_) if license_ else "unknown"
    kind = item.get("kind")
    size_action = (
        "composed (Path D) supports hash-pinned remote assets / streaming build scripts; only Path A intake is capped at 64 MB per file"
        if kind == "composed"
        else "hand-built (Path B) clones/builds from upstream directly; no 64 MB intake cap"
        if kind in AGENT_KINDS
        else "upstream files must be under intake's 64 MB per-file cap (dynbench.discovery.observers.MAX_FILE_BYTES)"
    )
    return [
        {"check": "license", "result": klass,
         "action": "ok" if klass == "permissive" else
                   "non-commercial / undeclared: commit ids and hashes only (never raw question text)"
                   if klass in ("non-commercial", "none-declared") else
                   "read the license first; if undeclared or non-commercial, onboard hash-only (ids and hashes only)"},
        {"check": "data_size", "result": None, "action": size_action},
        {"check": "grader_coverage", "result": None,
         "action": "map 3-5 upstream rows by hand and run `bench controls` offline: golds pass, hedged / wrong answers "
                   "fail, and every upstream answer format or checker the benchmark uses exists in the kind"},
    ]


def brief(item: dict, base: str = "main") -> dict:
    """The inputs of the add-benchmark skill for one ready item, with a starting budget by kind."""
    kind = item.get("kind")
    judge = kind in JUDGE_KINDS
    agentic = kind in AGENT_KINDS
    budget = {"intake_agent_calls": 0 if agentic else 10, "smoke_requests": 4,
              "judge_calls": 40 if judge else (20 if kind == "composed" else 0)}
    if agentic:
        budget["smoke_requests"] = 60  # two episodes of up to 30 steps
    return {
        "benchmark": item["id"],
        "name": item.get("name"),
        "final_id": f"{item['id']}-upstream" if not item.get("catalog") else item["catalog"][0],
        "location": item.get("location") or item.get("upstream"),
        "kind": kind,
        "path": ("C re-pin" if item.get("catalog") else "D composed (docs/arch/composable_tasks.md)"
                 if kind == "composed" else "B hand-built" if agentic else "A intake"),
        "access": item.get("access"),
        "needs_credentials": item.get("access") == "gated",
        "license": item.get("license"),
        "tasks": item.get("tasks"),
        "base_branch": base,
        "judge_needed": judge if kind != "composed" else "if the composition grades with judge or rubric-judge",
        "budget": budget,
        "tier": item.get("tier") or {1: "T1", 2: "T2", 3: "T3"}.get(item.get("priority"), "T2"),
        "priority": item.get("priority"),
        "note": item.get("note"),
        "prechecks": prechecks(item),
    }


TIER_RANK = {"T0": 0, "T1": 1, "T2": 2, "T3": 3, "S0": 4}


def build(tracker: dict, base: str = "main") -> dict:
    """The whole queue: ready briefs ordered by tier (T0->T3) then priority, shared kinds, and the rest."""
    def _sort_key(i: dict):
        t = i.get("tier") or {1: "T1", 2: "T2", 3: "T3"}.get(i.get("priority"), "T2")
        return (TIER_RANK.get(t, 2), i.get("priority") or 4, i["id"])

    items = sorted(tracker.get("items", []), key=_sort_key)
    by_state: dict[str, list] = {}
    for item in items:
        by_state.setdefault(dispatch_of(item), []).append(item)
    new_kinds = tracker.get("new_kinds", {})
    kinds = []
    for state, waiting in by_state.items():
        if state.startswith("needs:"):
            name = state[6:]
            spec = new_kinds.get(name, {})
            kinds.append({"kind": name, "label": spec.get("label"), "detail": spec.get("detail"),
                          "unlocks": [i["id"] for i in waiting],
                          "branch": f"kind/{name}", "touches_shared_code": True})
    kinds.sort(key=lambda k: (-len(k["unlocks"]), k["kind"]))
    pick = lambda state: [{"benchmark": i["id"], "name": i.get("name"), "tier": i.get("tier"), "note": i.get("note"),  # noqa: E731
                           "upstream": i.get("upstream")} for i in by_state.get(state, [])]
    ready = [brief(i, base) for i in by_state.get("ready", [])]
    ready_by_tier = {t: sum(1 for b in ready if b.get("tier") == t) for t in ("T0", "T1", "T2", "T3", "S0")}
    return {
        "schema": "dynbench-onboarding-queue/v1",
        "counts": {"ready": len(ready), "ready_by_tier": ready_by_tier, "kinds": len(kinds),
                   "waiting_on_kinds": sum(len(k["unlocks"]) for k in kinds),
                   "research": len(by_state.get("research", [])),
                   "unavailable": len(by_state.get("unavailable", [])),
                   "rejected": len(by_state.get("rejected", []))},
        "ready": ready,
        "kinds": kinds,
        "research": pick("research"),
        "unavailable": pick("unavailable"),
    }


ENTRIES = Path("configs/benchmarks/entries")


def load(root: Path = Path(".")) -> dict:
    """The tracker; an item that extends an onboarded entry (``catalog``) and names no data location takes the
    entry's tracked upstream location and license, so its brief points at the same source."""
    tracker = json.loads((root / TRACKER).read_text(encoding="utf-8"))
    for item in tracker.get("items", []):
        for entry_id in item.get("catalog", []):
            path = root / ENTRIES / f"{entry_id}.json"
            upstream = json.loads(path.read_text(encoding="utf-8")).get("upstream") if path.is_file() else None
            if upstream:
                item.setdefault("location", upstream.get("location"))
                item.setdefault("license", upstream.get("license"))
    return tracker
