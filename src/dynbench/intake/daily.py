"""One daily intake pass: discover new candidates, register the fresh ones, run them, write a report.

Safe to repeat: a candidate already in the registry is never registered twice, and only candidates
in ``registered`` / ``inspected`` are run, so a second pass the same day costs nothing. The agent
budget caps model calls per pass; candidates beyond it wait for the next pass.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from ..core.io import write_json
from . import pipeline
from .registry import Registry, candidate_id


def daily(root: Path, state_dir: Path, *, adapter=None, scout_report: dict | None = None, top: int = 10,
          max_candidates: int = 10, rows: int = 100, scout_kwargs: dict | None = None, judge=None,
          log=print) -> dict:
    registry = Registry(state_dir)
    started = time.time()
    if scout_report is None:
        from ..discovery.scout import scout
        scout_report = scout(sources_path=root / "configs" / "sources.json", **(scout_kwargs or {}))
    fresh = []
    for c in scout_report.get("candidates", []):
        if c.get("source") not in ("huggingface", "github"):
            continue
        cid = candidate_id(c["source"], c["id"])
        if registry.exists(cid):
            continue
        registry.register(source=c["source"], identifier=c["id"], location=c["location"], url=c.get("url"),
                          license=c.get("license"), kind_guess=c.get("kind_guess"),
                          note=f"daily discover, relevance {c.get('relevance')}")
        fresh.append(cid)
        if len(fresh) >= top:
            break
    pending = [r["candidate_id"] for r in registry.all() if r["status"] in ("registered", "inspected")][:max_candidates]
    results = []
    for cid in pending:
        try:
            record = pipeline.run(root, state_dir, cid, adapter=adapter, rows=rows, judge=judge)
        except Exception as error:  # one candidate's crash must not stop the pass
            record = registry.update(registry.get(cid), "needs_review",
                                     note=f"pipeline error: {type(error).__name__}: {error}"[:500])
        results.append({"candidate_id": cid, "status": record["status"], "note": record["history"][-1]["note"]})
        log(json.dumps(results[-1], ensure_ascii=False))
    calls, tokens = 0, 0
    for cid in pending:
        path = registry.root / "work" / cid / "agent_calls.json"
        if path.exists():
            for call in json.loads(path.read_text(encoding="utf-8")):
                usage = call.get("usage")
                if isinstance(usage, dict):
                    calls += 1
                    tokens += sum(v for v in usage.values() if isinstance(v, int))
    report = {"schema": "dynbench-intake-daily/v1", "date": time.strftime("%Y-%m-%d", time.gmtime()),
              "seconds": round(time.time() - started, 1), "discovered": len(scout_report.get("candidates", [])),
              "discover_errors": scout_report.get("errors", []), "registered_today": fresh,
              "ran": results, "agent_calls": calls, "agent_tokens": tokens,
              "waiting": [r["candidate_id"] for r in registry.all() if r["status"] in ("registered", "inspected")],
              "registry": registry.summary(),
              "staged_awaiting_maintainer": [r["candidate_id"] for r in registry.all("staged")]}
    folder = registry.root / "reports"
    write_json(folder / f"{report['date']}.json", report)
    (folder / f"{report['date']}.md").write_text(markdown(report, registry), encoding="utf-8")
    return report


def markdown(report: dict, registry: Registry) -> str:
    lines = [f"# Intake {report['date']}", "",
             f"- discovered {report['discovered']} candidates, registered {len(report['registered_today'])} new",
             f"- ran {len(report['ran'])}: agent calls {report['agent_calls']}, tokens {report['agent_tokens']}",
             f"- registry: {report['registry']['by_status']}", ""]
    if report["discover_errors"]:
        lines += ["## Discover errors", *[f"- {e}" for e in report["discover_errors"]], ""]
    staged = [r for r in report["ran"] if r["status"] == "staged"]
    if staged:
        lines += ["## Staged today (maintainer: `dynbench intake integrate <id>` or `intake reject`)", ""]
        for row in staged:
            record = registry.get(row["candidate_id"])
            checked = next((h["note"] for h in reversed(record["history"]) if h["status"] == "checked"), "")
            lines.append(f"- `{row['candidate_id']}` ({record.get('license') or 'license unknown'}): {checked}")
        lines.append("")
    review = [r for r in report["ran"] if r["status"] != "staged"]
    if review:
        lines += ["## Needs review", "", *[f"- `{r['candidate_id']}`: {r['note'][:200]}" for r in review], ""]
    return "\n".join(lines)
