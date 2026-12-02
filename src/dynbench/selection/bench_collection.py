"""SOTA-Fail collections from ``bench run`` journals (any benchmark in the catalog).

The original collection builder reads the MMLU-Pro run store. This one starts from the
screen over plugin-pipeline rows and reuses the same governance pieces, so both paths share
one review log and one snapshot format:

* a task revision is the hash of (benchmark, task, tasks-file hash, source revision); a
  maintainer approves that revision with ``dynbench review --entity-id <revision>``;
* only screened candidates (every panel model scored, none passed, no truncation, grader
  controls not failed) with an approved review enter;
* near-duplicate question pairs are both held back for review (no automatic merge);
* one source family may hold at most ``max_family_share`` of the target size;
* the result is frozen with ``freeze("sota-fail", ...)`` as a ``candidate`` release.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from types import SimpleNamespace

from ..core.io import digest
from ..core.store import AuditStore
from .governance import TokenSimilarityIndex, approved, freeze
from .screen import screen

POLICY = "bench-screen-reviewed-diverse/v1"


def task_revision(row: dict) -> str:
    return digest({"benchmark_id": row["benchmark_id"], "task_id": row["task_id"],
                   "tasks_file_sha256": row.get("tasks_file_sha256"), "source_revision": row.get("source_revision")})


def revisions(rows: list[dict]) -> dict[tuple, str]:
    """(benchmark, task) -> revision; a task seen under two revisions is an error (mixed task files)."""
    found: dict[tuple, str] = {}
    for row in rows:
        key, value = (row["benchmark_id"], row["task_id"]), task_revision(row)
        if found.setdefault(key, value) != value:
            raise ValueError(f"{key}: rows come from different task revisions; screen one revision at a time")
    return found


def questions(root, benchmark_ids: set[str]) -> dict[tuple, str]:
    """Question text per (benchmark, task) for the similarity check; benchmarks without text are skipped."""
    from ..benchmarks.base import get_kind
    from ..benchmarks.catalog import load_catalog
    out = {}
    for entry in load_catalog(root)["benchmarks"]:
        if entry["benchmark_id"] not in benchmark_ids:
            continue
        kind = get_kind(entry["task_kind"])
        try:
            records = kind.load(root, entry, 100000)
        except (OSError, ValueError):
            continue
        for record in records:
            text = kind.question(record.task.payload)
            if isinstance(text, str) and text.strip():
                out[(entry["benchmark_id"], record.task.task_id)] = text
    return out


def _flagged_keys(verify_report: dict | None) -> set[tuple[str, str]]:
    if not verify_report:
        return set()
    return {(item["benchmark_id"], item["task_id"]) for item in (verify_report.get("flagged_for_audit") or [])}


def candidates_for_review(rows: list[dict], report: dict, *, verify_report: dict | None = None) -> list[dict]:
    panel_set = set(report.get("panel") or ())
    scoped = [r for r in rows if r.get("model_config_id") in panel_set] if panel_set else rows
    rev = revisions(scoped)
    flagged = _flagged_keys(verify_report)
    return [{"benchmark_id": c["benchmark_id"], "task_id": c["task_id"], "revision": rev[(c["benchmark_id"], c["task_id"])]}
            for c in report["candidates"] if (c["benchmark_id"], c["task_id"]) not in flagged]


def build(state_dir, rows: list[dict], *, root=None, panel=None, min_attempts: int = 1, controls=None,
          target_size: int = 1000, max_family_share: float = .05, families: dict | None = None,
          frozen_panel: dict | None = None, verify_report: dict | None = None) -> dict:
    if not 1 <= target_size <= 100000 or not 0 < max_family_share <= 1:
        raise ValueError("Invalid collection policy")
    report = screen(rows, panel=panel, min_attempts=min_attempts, controls=controls)
    panel_set = set(report["panel"])
    panel_rows = [r for r in rows if r.get("model_config_id") in panel_set]
    rev = revisions(panel_rows)
    flagged = _flagged_keys(verify_report)
    text = questions(root, {c["benchmark_id"] for c in report["candidates"]}) if root is not None else {}
    quota = max(1, int(target_size * max_family_share))
    store = AuditStore(state_dir)
    try:
        # Run near-duplicate similarity only over approved candidates so rejecting a duplicate unblocks the approved one.
        approved_candidates = []
        decisions: dict[tuple[str, str], dict] = {}
        excluded = Counter()
        for c in report["candidates"]:
            key = (c["benchmark_id"], c["task_id"])
            if key in flagged:
                excluded["verify_flagged"] += 1
                continue
            decision = approved(store, rev[key])
            if not decision:
                excluded["review_required"] += 1
            else:
                decisions[key] = decision
                approved_candidates.append(c)
        items = [SimpleNamespace(problem_id=f"{c['benchmark_id']}/{c['task_id']}", question=text.get((c["benchmark_id"], c["task_id"]), ""),
                                 options=[]) for c in approved_candidates]
        near = set()
        with_text = [i for i in items if i.question]
        if with_text:
            analysis = TokenSimilarityIndex().analyze(with_text)
            near = {row[k] for row in analysis["near_pairs"] for k in ("left", "right")}
            near |= {pid for group in analysis["exact_groups"] for pid in group}
        chosen, counts = [], Counter()
        by_bench = defaultdict(list)
        for c in approved_candidates:
            by_bench[c["benchmark_id"]].append(c)
        # Round-robin over benchmarks in a fixed order so no single source fills the target first.
        ordered = []
        for offset in range(max(map(len, by_bench.values()), default=0)):
            ordered.extend(by_bench[b][offset] for b in sorted(by_bench) if offset < len(by_bench[b]))
        for c in ordered:
            key = (c["benchmark_id"], c["task_id"])
            revision = rev[key]
            family = (families or {}).get(c["benchmark_id"], c["benchmark_id"])
            decision = decisions[key]
            if f"{key[0]}/{key[1]}" in near:
                excluded["near_duplicate_review_required"] += 1
            elif counts[family] >= quota:
                excluded["family_quota"] += 1
            elif len(chosen) < target_size:
                counts[family] += 1
                chosen.append({"benchmark_id": key[0], "task_id": key[1], "revision_hash": revision, "family": family,
                               "review_ref": decision["record_id"], "models": c["models"]})
    finally:
        store.close()
    body = {"source": "bench-journals", "panel": report["panel"], "min_attempts": min_attempts,
            "rows_sha256": digest(sorted(digest(r) for r in rows)), "target_size": target_size,
            "actual_size": len(chosen), "gap": max(0, target_size - len(chosen)), "members": chosen,
            "policy": {"id": POLICY, "max_family_share": max_family_share, "max_per_family": quota},
            "excluded_counts": dict(excluded), "screen_suspect": len(report["suspect"]),
            "family_counts": dict(counts), "release_status": "candidate",
            # Without a frozen panel the collection says so: its panel is whatever models the journals held.
            "frozen_panel": frozen_panel}
    return freeze(state_dir, "sota-fail", body)
