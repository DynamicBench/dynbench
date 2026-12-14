"""WebUI benchmarks redesign, phase P1 (data layer): lifecycle stages, Kaplan–Meier survival, public SOTA
snapshot loading, pointer-only ledgers and the leak guarantees G2 / G4 / G6 / G7 of
``docs/arch/site_data_contract.md``.
"""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dynbench.benchmarks import feeds, ledgers
from dynbench.publishing import hf_export

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("site_sync_pipeline_test", ROOT / "scripts/site/site_sync.py")
site_sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(site_sync)

NOW = "2026-12-20T00:00:00Z"
_NOW_DT = datetime(2026, 12, 20, tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _status(bid: str = "fam-upstream", **kw) -> dict:
    row = {
        "benchmark_id": bid,
        "task_kind": "composed",
        "tasks": 100,
        "state": "certified",
        "certified_at": "2026-12-01T00:00:00Z",
        "tasks_tested": 40,
        "tested_models": [],
        "area": "code",
        "level": 1,
        "coverage": "partial",
        "license": "MIT",
        "license_class": "permissive",
    }
    row.update(kw)
    return row


def _accel(rid: str = "accel-1", ids=("fam-upstream",), **kw) -> dict:
    rec = {
        "id": rid,
        "title": "Warm pool",
        "component": "src/x.py",
        "benchmark_ids": list(ids),
        "optimization_category": "execution_pipeline",
        "commit_shas": ["a56170777856ca0318d817a35b9fecdfe8e6ed1f"],
        "verified_at": "2026-12-08T15:02:33Z",
        "baseline_summary": "cold",
        "optimization_summary": "warm",
        "measured_speedup": "6.13x",
        "metrics": {"e2e_speedup_x": 6.13, "compile_speedup_x": 3.96},
        "equivalence_proof": "bit-for-bit identical outputs",
        "zero_leak_verified": True,
        "pointer_only": True,
    }
    rec.update(kw)
    return rec


def _errata(rid: str = "errata-1", ids=("fam-upstream",), **kw) -> dict:
    rec = {
        "id": rid,
        "benchmark_ids": list(ids),
        "defect_category": "grader_fidelity",
        "severity": "high",
        "fix_commit_sha": "24fcce6457bab9f5412b28e0d99c6627246f8fd1",
        "fixed_at": "2026-12-09T12:06:11Z",
        "root_cause": "grader bug",
        "resolution": "fixed grader",
        "verification_evidence": "unit tests",
        "pointer_only": True,
    }
    rec.update(kw)
    return rec


def _sota_row(task_id: str, status: str, activated: datetime, graduated: datetime | None = None, **kw) -> dict:
    row = {
        "canonical_key": f"fam-upstream/{task_id}",
        "benchmark_id": "fam-upstream",
        "task_id": task_id,
        "revision_hash": "af2a3e476db0aaaaaaaaaaaa",
        "status": status,
        "activated_at": _iso(activated),
        "graduated_at": _iso(graduated) if graduated else None,
        "first_solver": None,
        "confirm_passes": 2 if graduated else None,
        "failure_category": "capability",
    }
    row.update(kw)
    return row


def _write_sota(root: Path, rows: list[dict], *, benchmarks: dict | None = None, schema: str = feeds.PUBLIC_SOTA_SCHEMA) -> Path:
    base = root / "results" / "sota"
    (base / "tasks").mkdir(parents=True, exist_ok=True)
    (base / "summary.json").write_text(json.dumps({
        "schema": schema,
        "generated_at": "2026-12-15T00:00:00Z",
        "source": {"state_schema": "dynbench-sota-state/v1", "panel_fingerprint": "abcd", "panel_size": 4,
                   "min_attempts": 2, "hf_bundle": None, "gateway": "must-not-pass-through"},
        "benchmarks": benchmarks or {},
    }), encoding="utf-8")
    by_file: dict[str, list[dict]] = {}
    for row in rows:
        by_file.setdefault(row.get("benchmark_id") or "fam-upstream", []).append(row)
    for bid, part in by_file.items():
        (base / "tasks" / f"{bid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in part), encoding="utf-8")
    return base


# --- Lifecycle stage classification -------------------------------------------------------------------------

STAGE_CASES = [
    # (case id, status overrides, accel records, sota slice, expected reached per stage, expected tasks per stage)
    ("certified-only", {"tasks_tested": 0}, [], None,
     dict(onboarded=True, optimized=False, evaluated=False, audited=False, archived=False, sota_fail=False),
     dict(onboarded=100)),
    ("stale-record-not-onboarded", {"state": "stale", "tasks_tested": 0}, [], None,
     dict(onboarded=False, evaluated=False), dict(onboarded=0)),
    ("evaluated-without-certify", {"state": "failed", "tasks_tested": 7}, [], None,
     dict(onboarded=False, evaluated=False), dict(evaluated=0)),
    ("tested-capped-at-tasks", {"tasks": 10, "tasks_tested": 25}, [], None,
     dict(evaluated=True), dict(evaluated=10)),
    ("global-accel-does-not-count", {}, [_accel(ids=("*",))], None, dict(optimized=False), dict(optimized=0)),
    ("accel-needs-zero-leak", {}, [_accel(zero_leak_verified=False)], None, dict(optimized=False), {}),
    ("accel-needs-equivalence-proof", {}, [_accel(equivalence_proof="  ")], None, dict(optimized=False), {}),
    ("accel-other-benchmark", {}, [_accel(ids=("other-upstream",))], None, dict(optimized=False), {}),
    ("accel-verified", {}, [_accel()], None, dict(optimized=True), dict(optimized=100)),
    ("public-screening-and-audit", {"tasks_tested": 0},
     [], {"screening": {"scored": 60, "panel_screened": 30, "screened_at": "2026-12-12T00:00:00Z"},
          "audit": {"verified": 9, "audited_at": "2026-12-13T00:00:00Z"}, "archive": {}, "tasks": []},
     dict(evaluated=True, audited=True, archived=False, sota_fail=False), dict(evaluated=60, audited=9)),
    ("archived-and-sota-fail", {},
     [], {"screening": {}, "audit": {}, "archive": {"archived_at": "2026-12-14T00:00:00Z"},
          "tasks": [{"status": "active", "activated_at": "2026-12-03T00:00:00Z"},
                    {"status": "graduated", "activated_at": "2026-12-02T00:00:00Z"},
                    {"status": "disputed", "activated_at": "2026-12-01T00:00:00Z"}]},
     dict(archived=True, sota_fail=True), dict(archived=3, sota_fail=2)),
    ("disputed-only-is-not-sota-fail", {},
     [], {"screening": {}, "audit": {}, "archive": {}, "tasks": [{"status": "disputed", "activated_at": "2026-12-01T00:00:00Z"}]},
     dict(sota_fail=False), dict(sota_fail=0)),
]


@pytest.mark.parametrize("case,overrides,accel,snap,reached,tasks", STAGE_CASES, ids=[c[0] for c in STAGE_CASES])
def test_entry_lifecycle_table(case, overrides, accel, snap, reached, tasks) -> None:
    cells = feeds.entry_lifecycle(_status(**overrides), accel, snap)
    assert list(cells) == list(feeds.LIFECYCLE_STAGES)
    for stage, want in reached.items():
        assert cells[stage]["reached"] is want, (case, stage)
    for stage, want in tasks.items():
        assert cells[stage]["tasks"] == want, (case, stage)
    for stage, cell in cells.items():
        if not cell["reached"]:
            assert cell["at"] is None and cell["tasks"] == 0 and "sub" not in cell
    assert cells["optimized"].get("optional") is True
    assert all("optional" not in cells[s] for s in feeds.LIFECYCLE_STAGES if s != "optimized")


def test_entry_lifecycle_times_and_sub_badges() -> None:
    accel = [_accel("a", verified_at="2026-12-09T00:00:00Z", metrics={"e2e_speedup_x": 2.0}),
             _accel("b", verified_at="2026-12-08T00:00:00Z", metrics={"wall_delta_pct": -30, "kernel_speedup_x": 6.13})]
    snap = {"screening": {"scored": 50, "panel_screened": 20, "screened_at": "2026-12-12T00:00:00Z"},
            "audit": {}, "archive": {},
            "tasks": [{"status": "active", "activated_at": "2026-12-05T00:00:00Z"},
                      {"status": "graduated", "activated_at": "2026-12-04T00:00:00Z"}]}
    cells = feeds.entry_lifecycle(_status(), accel, snap)
    assert cells["onboarded"]["at"] == "2026-12-01T00:00:00Z"
    assert cells["optimized"]["at"] == "2026-12-08T00:00:00Z"  # earliest verified_at
    assert cells["optimized"]["sub"] == "6.13×"  # best first-*_speedup_x across records
    assert cells["evaluated"] == {"reached": True, "at": "2026-12-12T00:00:00Z", "tasks": 50, "sub": "screened"}
    assert cells["sota_fail"]["at"] == "2026-12-04T00:00:00Z"


def test_family_lifecycle_aggregates_any_sum_earliest() -> None:
    a = feeds.entry_lifecycle(_status("a", tasks=100, certified_at="2026-12-05T00:00:00Z"),
                              [_accel(ids=("a",), metrics={"x_speedup_x": 2.5})])
    b = feeds.entry_lifecycle(_status("b", tasks=30, certified_at="2026-12-02T00:00:00Z", tasks_tested=0),
                              [_accel(ids=("b",), metrics={"x_speedup_x": 4.0})])
    c = feeds.entry_lifecycle(_status("c", tasks=7, state="stale", tasks_tested=3))
    fam = feeds.family_lifecycle([a, b, c])
    assert fam["onboarded"] == {"reached": True, "at": "2026-12-02T00:00:00Z", "tasks": 130}
    assert fam["optimized"]["tasks"] == 130 and fam["optimized"]["sub"] == "4×"
    assert fam["evaluated"]["tasks"] == 40  # a (40) certified; b untested; c stale (gated on onboarded)
    assert fam["audited"]["reached"] is False
    assert feeds.lifecycle_mask(fam) == 0b000111
    assert feeds.lifecycle_furthest(fam) == "evaluated"
    empty = feeds.family_lifecycle([])
    assert feeds.lifecycle_mask(empty) == 0 and feeds.lifecycle_furthest(empty) is None


def test_lifecycle_mask_bits_follow_stage_order() -> None:
    for i, stage in enumerate(feeds.LIFECYCLE_STAGES):
        cells = {s: {"reached": s == stage} for s in feeds.LIFECYCLE_STAGES}
        assert feeds.lifecycle_mask(cells) == 1 << i
    assert feeds.lifecycle_mask({s: {"reached": True} for s in feeds.LIFECYCLE_STAGES}) == 63


def test_lifecycle_labels_are_bilingual_and_complete() -> None:
    assert set(feeds.LIFECYCLE_LABELS) == {"zh", "en"}
    for lang in ("zh", "en"):
        assert list(feeds.LIFECYCLE_LABELS[lang]) == list(feeds.LIFECYCLE_STAGES)
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in "".join(feeds.LIFECYCLE_LABELS["en"].values()))


# --- Kaplan–Meier ---------------------------------------------------------------------------------------------

def _km_rows(durations: list[tuple[float, bool]]) -> list[dict]:
    rows = []
    for idx, (days, event) in enumerate(durations):
        if event:
            start = datetime(2026, 11, 1, tzinfo=timezone.utc)
            rows.append(_sota_row(f"t{idx}", "graduated", start, start + timedelta(days=days)))
        else:
            rows.append(_sota_row(f"t{idx}", "active", _NOW_DT - timedelta(days=days)))
    return rows


def test_km_survival_matches_hand_calculation() -> None:
    # Durations: 2 (solved), 3 (open), 4 (solved), 4 (solved), 6 (open), 8 (solved).
    # t=2: n=6 d=1 -> S=5/6=0.8333 ; t=4: n=4 d=2 -> S=0.8333*0.5=0.4167 ; t=8: n=1 d=1 -> S=0.
    km = feeds.km_survival(_km_rows([(2, True), (3, False), (4, True), (4, True), (6, False), (8, True)]), now=NOW)
    assert km["points"] == [[0.0, 1.0], [2.0, 0.8333], [4.0, 0.4167], [8.0, 0.0]]
    assert km["median_days"] == 4.0
    assert km["events"] == 4 and km["censored"] == 2
    assert km["max_days"] == 8.0


def test_km_median_not_reached_extends_to_longest_follow_up() -> None:
    # 1 solved at day 5 out of 4 tasks: S(5)=0.75, never <= 0.5; open tasks followed for up to 63 days.
    km = feeds.km_survival(_km_rows([(5, True), (10, False), (40, False), (63, False)]), now=NOW)
    assert km["median_days"] is None
    assert km["points"] == [[0.0, 1.0], [5.0, 0.75], [63.0, 0.75]]
    assert km["events"] == 1 and km["censored"] == 3 and km["max_days"] == 63.0


def test_km_censored_at_event_time_counts_as_at_risk() -> None:
    # t=3: at risk = {3 solved, 3 open, 5 solved} -> S=2/3 ; t=5: n=1 -> S=0
    km = feeds.km_survival(_km_rows([(3, True), (3, False), (5, True)]), now=NOW)
    assert km["points"] == [[0.0, 1.0], [3.0, 0.6667], [5.0, 0.0]]
    assert km["median_days"] == 5.0


def test_km_skips_retired_disputed_and_candidate_and_downsamples() -> None:
    rows = _km_rows([(float(d), True) for d in range(1, 201)])
    rows.append(_sota_row("ret", "retired", _NOW_DT - timedelta(days=500)))
    rows.append(_sota_row("disp", "disputed", _NOW_DT - timedelta(days=500)))
    rows.append(_sota_row("cand", "candidate", _NOW_DT - timedelta(days=500)))
    km = feeds.km_survival(rows, now=NOW, max_points=64)
    assert km["events"] == 200 and km["censored"] == 0
    assert len(km["points"]) <= 64
    assert km["points"][0] == [0.0, 1.0] and km["points"][-1] == [200.0, 0.0]
    assert km["median_days"] == 100.0  # computed before downsampling
    assert feeds.km_survival([], now=NOW) == {"points": [], "median_days": None, "censored": 0, "events": 0,
                                               "max_days": None}


# --- Public SOTA snapshot (G4, G6) ------------------------------------------------------------------------------

def test_load_public_sota_absent_is_unpublished(tmp_path: Path) -> None:
    snap = feeds.load_public_sota(tmp_path)
    assert snap["published"] is False and snap["tasks"] == {} and snap["benchmarks"] == {}
    assert snap["schema"] == feeds.PUBLIC_SOTA_SCHEMA


def test_repo_has_no_public_sota_snapshot_yet() -> None:
    # results/sota/ is committed only by a maintainer; until then every public feed says "not published".
    if (ROOT / "results" / "sota" / "summary.json").is_file():
        pytest.skip("maintainer has published results/sota/")
    assert feeds.load_public_sota(ROOT)["published"] is False


def test_load_public_sota_filters_candidates_and_anonymises(tmp_path: Path) -> None:
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rows = [
        _sota_row("open-1", "active", start),
        _sota_row("done-1", "graduated", start, start + timedelta(days=10), first_solver="vps-edge-gpt-6-luna"),
        _sota_row("CANDIDATE_SECRET_TASK", "candidate", start),
    ]
    _write_sota(tmp_path, rows)
    snap = feeds.load_public_sota(tmp_path)
    assert snap["published"] is True
    assert snap["excluded_candidates"] == 1
    ids = [r["task_id"] for r in snap["tasks"]["fam-upstream"]]
    assert ids == ["open-1", "done-1"] or sorted(ids) == ["done-1", "open-1"]
    assert "CANDIDATE_SECRET_TASK" not in json.dumps(snap)
    solved = next(r for r in snap["tasks"]["fam-upstream"] if r["task_id"] == "done-1")
    assert solved["first_solver"] == "gpt-6-luna"
    assert "gateway" not in snap["source"]  # only whitelisted provenance passes through


@pytest.mark.parametrize("bad_row,match", [
    ({"question": "What is 2+2?"}, "whitelist"),
    ({"reference_answer": "4"}, "whitelist"),
    ({"status": "promoted"}, "status"),
])
def test_load_public_sota_rejects_non_pointer_rows(tmp_path: Path, bad_row: dict, match: str) -> None:
    row = {**_sota_row("t", "active", datetime(2026, 11, 1, tzinfo=timezone.utc)), **bad_row}
    _write_sota(tmp_path, [row])
    with pytest.raises(ValueError, match=match):
        feeds.load_public_sota(tmp_path)


def test_load_public_sota_rejects_wrong_schema_and_payload_keys(tmp_path: Path) -> None:
    _write_sota(tmp_path, [], schema="dynbench-public-sota/v0")
    with pytest.raises(ValueError, match="schema"):
        feeds.load_public_sota(tmp_path)
    _write_sota(tmp_path, [], benchmarks={"fam-upstream": {"screening": {"prompt": "leak"}}})
    with pytest.raises(ValueError, match="raw-payload"):
        feeds.load_public_sota(tmp_path)


# --- Synthetic end-to-end: index, pipeline and detail v2 -------------------------------------------------------

def _synthetic(tmp_path: Path):
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rows = [
        _sota_row("open-1", "active", _NOW_DT - timedelta(days=30)),
        _sota_row("done-1", "graduated", start, start + timedelta(days=10), first_solver="vps-edge-cli-gpt-6.2-sol"),
        _sota_row("CANDIDATE_SECRET_TASK", "candidate", start),
    ]
    _write_sota(tmp_path, rows, benchmarks={"fam-upstream": {
        "screening": {"tasks_total": 100, "scored": 80, "panel_screened": 50, "passed": 100, "failed": 60,
                      "unscored": 4, "common_fail": 12, "screened_at": "2026-12-12T00:00:00Z"},
        "audit": {"verified": 9, "suspect": 2, "excluded": 1, "audited_at": "2026-12-13T00:00:00Z"},
        "archive": {"archived_at": "2026-12-14T00:00:00Z", "errata_ids": ["errata-1"]},
    }})
    sota = feeds.load_public_sota(tmp_path)
    status = [_status(tested_models=[{"model": "vps-abc-web-gpt-6.2-sol", "tasks": 40, "passed": 10},
                                     {"model": "auto-claude-9", "tasks": 20, "passed": 15}])]
    catalog = [{"benchmark_id": "fam-upstream", "task_kind": "composed", "tasks": 100, "license": "MIT",
                "upstream": "org/fam", "revision": "0123456789abcdef0123", "selection": "first 100 rows",
                "upstream_rows": 120}]
    raw = [{"benchmark_id": "fam-upstream", "task_kind": "composed", "roles": ["judge"],
            "_upstream": {"location": "hf://datasets/org/fam", "observer": "hf-dataset", "adapter": "pinned-slice"}}]
    groups = [{"id": "code", "title": "Code", "summary": "", "items": [
        {"id": "fam", "name": "Fam", "status": "integrated", "catalog": ["fam-upstream"], "tier": "T0"},
    ]}]
    lifecycle = {"items": [{"id": "idea", "name": "Idea", "stage": "released", "area": "code", "tier": "T2",
                            "license": "CC-BY-NC-4.0", "catalog": ["fam-upstream"]}],
                 "stages": {}, "tiers": {}, "access": {}, "new_kinds": {}}
    accel = [_accel(), _accel("accel-global", ids=("*",), metrics={"audit_speedup_x": 2.61})]
    errata = [_errata(), _errata("errata-up", defect_category="upstream_dataset_defect", fix_commit_sha="upstream-unfixed"),
              _errata("errata-other", ids=("other-upstream",))]
    return sota, status, catalog, raw, groups, lifecycle, accel, errata


def test_synthetic_index_pipeline_detail(tmp_path: Path) -> None:
    sota, status, catalog, raw, groups, lifecycle, accel, errata = _synthetic(tmp_path)
    index = feeds.build_benchmarks_index(status, lifecycle, groups, [], "en", generated_at=NOW,
                                         entries=raw, accel=accel, sota=sota)
    assert "hooks" not in index
    assert index["lifecycle_labels"]["audited"] == "0%-FN Audited"
    items = {it["id"]: it for it in index["items"]}
    assert items["fam"]["lc"] == 0b111111
    assert items["fam"]["sf"] == [1, 1]
    assert items["idea"]["lc"] == 0 and "sf" not in items["idea"]  # tracker items never borrow a family lifecycle

    pipeline = feeds.build_pipeline(status, index["items"], accel, errata, sota, generated_at=NOW)
    text = json.dumps(pipeline, ensure_ascii=False)
    assert len(text.encode("utf-8")) <= 20 * 1024
    assert pipeline["sota_published"] is True
    stages = {s["id"]: s for s in pipeline["stages"]}
    assert [s["id"] for s in pipeline["stages"]] == list(feeds.LIFECYCLE_STAGES)
    assert stages["onboarded"]["benchmarks"] == 1 and stages["onboarded"]["tasks"] == 100
    assert stages["optimized"]["optional"] is True and stages["optimized"]["sub"] == {"global_accel": 1}
    assert stages["evaluated"]["sub"] == {"screened": 1}
    assert stages["sota_fail"]["tasks"] == 2 and stages["sota_fail"]["sub"] == {"open": 1, "graduated": 1}
    assert pipeline["by_tier"]["T0"] == [1, 1, 1, 1, 1, 1]
    evo = pipeline["evolution"]
    assert (evo["open"], evo["graduated"], evo["disputed"], evo["retired"]) == (1, 1, 0, 0)
    assert evo["longest_open"] == {"family": "fam", "task_id": "open-1", "days": 30.0}
    assert evo["recent_graduations"][0]["solver"] == "gpt-6.2-sol"
    assert evo["first_solvers"] == [{"model": "gpt-6.2-sol", "count": 1}]
    assert evo["km"]["events"] == 1 and evo["km"]["censored"] == 1
    assert pipeline["ledger"]["errata"] == {"total": 3, "dynbench_fix": 2, "upstream_defect": 1, "environment": 0,
                                            "latest_at": "2026-12-09T12:06:11Z"}
    assert pipeline["ledger"]["acceleration"]["global"] == 1
    assert pipeline["ledger"]["acceleration"]["max_speedup_x"] == 6.13
    assert "CANDIDATE_SECRET_TASK" not in text  # G4
    assert "vps-" not in text and "auto-claude" not in text  # G6
    assert ledgers.find_payload_keys(pipeline) == []  # G2
    counts = feeds.pipeline_lifecycle_counts(pipeline)
    assert counts == {"benchmarks": [1, 1, 1, 1, 1, 1], "tasks": [100, 100, 80, 9, 2, 2]}

    cores, protos, engs = feeds.build_benchmark_detail_bundles(
        status, catalog, lifecycle, lifecycle, groups, groups, entries=raw,
        accel=accel, errata=errata, sota=sota, generated_at=NOW,
        repo_head="abc1234567", repo_url="https://github.com/o/r",
    )
    d = cores["fam"]
    p = protos["fam"]
    e = engs["fam"]
    assert d["schema"] == feeds.DETAIL_SCHEMA_V3
    for v3_key in ("id", "name", "name_i18n", "tier", "area", "year", "stage", "rung", "entry_ids",
                   "status_pill", "identity", "kpis", "featured_tasks", "featured_total", "empty_reason",
                   "cli_run", "console_cmd", "has_protocol", "has_engineering", "provenance", "outcome_taxonomy"):
        assert v3_key in d, v3_key
    assert "recipe" not in d and "qa_showcase" not in d and "global_acceleration" not in e
    assert d["entry_ids"] == ["fam-upstream"]
    assert d["has_protocol"] is True and d["has_engineering"] is True
    ident = d["identity"]
    assert ident["license"]["class"] == "permissive" and ident["license"]["pointer_only"] is False
    assert ident["upstream"]["url"] == "https://github.com/org/fam"
    assert ident["upstream"]["revision_short"] == "0123456789ab"
    assert p["selection"] == {"upstream_tasks": 120, "tasks": 100, "dropped": 20, "rule": "first 100 rows"}
    assert e["lifecycle"]["mask"] == 63 and e["lifecycle"]["furthest"] == "sota_fail"
    assert p["cli"]["pull"] == "dynbench data pull --select fam-upstream"
    assert p["cli"]["run"].endswith("--role judge=<config_id>")
    assert p["cli"]["certify"] == "dynbench bench certify fam-upstream"
    assert d["cli_run"] == p["cli"]["run"]
    scr = e["screening"]
    assert scr["source"] == "public-sota" and scr["outcomes"]["unit"] == "task×model×attempt"
    assert (scr["panel_screened"], scr["common_fail"], scr["verified"]) == (50, 12, 9)
    assert {m["model"] for m in scr["coverage"]["per_model"]} == {"gpt-6.2-sol", "claude-9"}  # G6
    assert scr["coverage"]["best_rate"] == 0.75 and scr["coverage"]["median_rate"] == 0.5
    assert d["kpis"]["best"]["model"] == "claude-9" and d["kpis"]["best"]["rate"] == 0.75
    assert d["kpis"]["sota"] == {"active": 1, "candidate": 0, "disputed": 0, "graduated": 1}
    assert [r["task_id"] for r in d["featured_tasks"]] == ["open-1", "done-1"]
    assert e["evolution"]["tasks_file"] == "fam.tasks.json"
    assert [er["id"] for er in e["errata"]] == ["errata-1", "errata-up"]
    assert e["errata"][0]["fix_commit"]["url"] == "https://github.com/o/r/commit/24fcce6457bab9f5412b28e0d99c6627246f8fd1"
    assert e["errata"][1]["fix_commit"] is None and e["errata"][1]["kind"] == "upstream_defect"
    assert [a["id"] for a in e["acceleration"]] == ["accel-1"]
    assert e["acceleration"][0]["speedup_x"] == 6.13
    assert e["global_accel_count"] == 1
    assert d["provenance"] == {"generated_at": NOW, "repo_head": "abc1234567", "feeds_version": feeds.FEEDS_VERSION}
    dtext = json.dumps({"cores": cores, "protos": protos, "engs": engs}, ensure_ascii=False)
    assert "CANDIDATE_SECRET_TASK" not in dtext and "vps-" not in dtext
    assert ledgers.find_payload_keys(cores) == []
    assert ledgers.find_payload_keys(protos) == []
    assert ledgers.find_payload_keys(engs) == []

    tracked = cores["idea"]
    assert tracked["schema"] == feeds.DETAIL_SCHEMA_V3 and tracked["cli_run"] is None
    assert tracked["has_protocol"] is False and tracked["has_engineering"] is False
    assert "idea" not in protos and "idea" not in engs
    assert tracked["identity"]["license"]["class"] == "non-commercial" and tracked["identity"]["license"]["pointer_only"] is True
    assert tracked["kpis"]["errata"] == 0 and tracked["kpis"]["best"] is None


def test_unpublished_snapshot_detail_falls_back_to_coverage(tmp_path: Path) -> None:
    _, status, catalog, raw, groups, lifecycle, accel, errata = _synthetic(tmp_path)
    empty = feeds.load_public_sota(tmp_path / "nowhere")
    cores, _, engs = feeds.build_benchmark_detail_bundles(
        status, catalog, lifecycle, lifecycle, groups, groups, entries=raw,
        accel=accel, errata=errata, sota=empty, generated_at=NOW,
    )
    d = cores["fam"]
    e = engs["fam"]
    assert e["screening"]["source"] == "coverage" and e["screening"]["outcomes"]["unit"] == "task×model"
    assert e["screening"]["outcomes"]["passed"] == 25 and e["screening"]["outcomes"]["failed"] == 35
    assert e["evolution"] == {
        "published": False, "km": None, "tasks_file": None,
        "summary": {"open": 0, "graduated": 0, "disputed": 0, "retired": 0},
    }
    assert e["lifecycle"]["mask"] == 0b000111
    assert d["featured_tasks"] == [] and d["empty_reason"] is not None


# --- G2: forbidden raw-payload keys ------------------------------------------------------------------------------

@pytest.mark.parametrize("key", sorted(ledgers.FORBIDDEN_PAYLOAD_KEYS))
def test_forbidden_payload_keys_are_refused(key: str) -> None:
    payload = {"schema": "x", "items": [{"ok": 1, "nested": {key: "upstream text"}}]}
    assert ledgers.find_payload_keys(payload) == [f"$.items[0].nested.{key}"]
    with pytest.raises(ValueError, match="forbidden raw-payload key"):
        ledgers.check_payload_keys(payload, table="t")
    with pytest.raises(SystemExit, match="forbidden raw-payload keys"):
        site_sync._assert_pointer_only(payload, label="benchmarks/x.json")


def test_skeleton_paths_as_values_do_not_trip_the_key_guard() -> None:
    site_sync._assert_pointer_only({"fields": [{"path": "payload.question", "type": "string"}]}, label="x")


def test_hf_export_shares_the_ledger_guard() -> None:
    assert hf_export._FORBIDDEN_PAYLOAD_KEYS is ledgers.FORBIDDEN_PAYLOAD_KEYS
    assert hf_export.ERRATA_SCHEMA == ledgers.ERRATA_SCHEMA
    assert hf_export.ACCELERATION_SCHEMA == ledgers.ACCELERATION_SCHEMA
    with pytest.raises(ValueError, match="forbidden raw-payload key 'prompt'"):
        hf_export._check_payload_keys([{"prompt": "x"}], table="sota_fail")


# --- G7: ledger compliance ---------------------------------------------------------------------------------------

def _write_ledger(path: Path, schema: str, records: list[dict]) -> Path:
    path.write_text(json.dumps({"schema": schema, "pointer_only": True, "records": records}), encoding="utf-8")
    return path


def test_ledgers_sort_and_validate(tmp_path: Path) -> None:
    epath = _write_ledger(tmp_path / "e.json", ledgers.ERRATA_SCHEMA,
                          [_errata("b", fixed_at="2026-12-10T00:00:00Z"), _errata("a", fixed_at="2026-12-10T00:00:00Z"),
                           _errata("c", fixed_at="2026-12-01T00:00:00Z")])
    assert [r["id"] for r in ledgers.read_errata_file(epath)] == ["c", "a", "b"]
    apath = _write_ledger(tmp_path / "a.json", ledgers.ACCELERATION_SCHEMA,
                          [_accel("y", verified_at="2026-12-09T00:00:00Z"), _accel("x", verified_at="2026-12-08T00:00:00Z")])
    assert [r["id"] for r in ledgers.read_acceleration_file(apath)] == ["x", "y"]
    grouped = ledgers.by_catalog_id([_accel("g", ids=("*",)), _accel("k", ids=("k1", "k2"))])
    assert set(grouped) == {ledgers.GLOBAL_TARGET, "k1", "k2"}


@pytest.mark.parametrize("record,match", [
    (_errata(pointer_only=False), "pointer_only"),
    ({k: v for k, v in _errata().items() if k != "root_cause"}, "lacks required keys"),
    (_errata(benchmark_ids=[]), "benchmark_ids"),
    (_errata(question="leaked upstream question"), "raw-payload"),
    (_errata(task_refs=[{"task_id": "has spaces: a description", "disposition": "excluded"}]), "not a task id"),
    (_errata(task_refs=[{"task_id": "L3-017", "disposition": "deleted"}]), "disposition"),
    (_errata(task_refs=[{"task_id": "L3-017", "disposition": "fixed", "note": "free text"}]), "task_id, disposition"),
    (_errata(task_refs="L3-017"), "must be a list"),
])
def test_errata_ledger_rejects_non_compliant_records(tmp_path: Path, record: dict, match: str) -> None:
    path = _write_ledger(tmp_path / "e.json", ledgers.ERRATA_SCHEMA, [record])
    with pytest.raises(ledgers.LedgerError, match=match):
        ledgers.read_errata_file(path)


def test_errata_task_refs_accept_pointer_ids(tmp_path: Path) -> None:
    refs = [{"task_id": "kernelbench-upstream:L3-017", "disposition": "excluded"},
            {"task_id": "sol/quant_017", "disposition": "regraded"}]
    path = _write_ledger(tmp_path / "e.json", ledgers.ERRATA_SCHEMA, [_errata(task_refs=refs)])
    rec = ledgers.read_errata_file(path)[0]
    assert feeds._errata_row(rec, "https://github.com/o/r")["task_refs"] == refs


def test_ledger_schema_and_leak_scan(tmp_path: Path) -> None:
    path = _write_ledger(tmp_path / "a.json", "dynbench-acceleration/v0", [_accel()])
    with pytest.raises(ledgers.LedgerError, match="schema"):
        ledgers.read_acceleration_file(path)
    path = _write_ledger(tmp_path / "a.json", ledgers.ACCELERATION_SCHEMA,
                         [_accel(baseline_summary="ran on /Users/someone/box")])
    with pytest.raises(ledgers.LedgerError, match="leak scan"):
        ledgers.read_acceleration_file(path, leak_scan=site_sync.leaks)
    with pytest.raises(ledgers.LedgerError, match="not found"):
        ledgers.load_errata(tmp_path)
    assert ledgers.load_errata(tmp_path, missing_ok=True) == []
    assert isinstance(ledgers.LedgerError("x"), ValueError)  # hf_export callers keep catching ValueError


@pytest.mark.parametrize("category,kind", [
    ("upstream_dataset_defect", "upstream_defect"),
    ("grader_fidelity", "dynbench_fix"),
    ("grader_ipc_and_timing", "dynbench_fix"),
    ("grader_and_prompt_alignment", "dynbench_fix"),
    ("grader_alignment", "dynbench_fix"),
    ("environment_infra", "environment"),
    ("environment_determinism", "environment"),
    ("host_dispatch_metadata", "environment"),
    ("modality_sampling", "environment"),
])
def test_errata_kind_mapping(category: str, kind: str) -> None:
    assert ledgers.errata_kind(category) == kind


def test_real_ledgers_are_compliant_and_reference_catalog_ids() -> None:
    errata = ledgers.load_errata(ROOT, leak_scan=site_sync.leaks)
    accel = ledgers.load_acceleration(ROOT, leak_scan=site_sync.leaks)
    assert errata and accel
    catalog_ids = {e["benchmark_id"] for e in site_sync.catalog_entries()}
    for rec in errata + accel:
        for bid in rec["benchmark_ids"]:
            assert bid == ledgers.GLOBAL_TARGET or bid in catalog_ids, (rec["id"], bid)
    accelerated = {b for r in accel for b in r["benchmark_ids"] if b != ledgers.GLOBAL_TARGET}
    assert len(accelerated) >= 38 and "phi-bench-upstream" in accelerated and "healthbench-upstream" in accelerated


def test_hf_export_rows_derive_from_shared_ledgers() -> None:
    errata = ledgers.load_errata(ROOT)
    rows = hf_export._build_errata_rows(ROOT / ledgers.DEFAULT_ERRATA_REL)
    assert [r["id"] for r in rows] == [r["id"] for r in errata]
    assert all(r["pointer_only"] is True for r in rows)
    accel_rows = hf_export._build_acceleration_rows(ROOT / ledgers.DEFAULT_ACCELERATION_REL)
    assert [r["id"] for r in accel_rows] == [r["id"] for r in ledgers.load_acceleration(ROOT)]
    assert set(rows[0]) == {"id", "benchmark_ids_json", "defect_category", "severity", "fix_commit_sha", "fixed_at",
                            "root_cause", "resolution", "verification_evidence", "pointer_only"}


# --- Route reserved words ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("rid", ["index", "_", "pipeline", "Bad", "has space", "-lead", ".hidden", ""])
def test_route_guard_rejects_reserved_and_invalid_ids(rid: str) -> None:
    assert feeds.validate_route_ids([{"id": "ok"}, {"id": rid}])
    with pytest.raises(SystemExit, match="benchmark route ids"):
        site_sync._validate_route_ids([{"id": rid}])


def test_route_guard_accepts_family_ids_and_rejects_duplicates() -> None:
    assert feeds.validate_route_ids([{"id": "kernelbench"}, {"id": "mmlu-pro"}, {"id": "osworld.v2_x"}]) == []
    assert feeds.validate_route_ids([{"id": "a"}, {"id": "a"}]) == ["'a' is listed twice"]


# --- Real repository data ----------------------------------------------------------------------------------------

class TestRealPipeline:
    @classmethod
    def setup_class(cls) -> None:
        site_sync.LANG = "zh"
        cls.data = site_sync.public_data()
        cls.entries = site_sync.catalog_entries()
        cls.accel = ledgers.load_acceleration(ROOT)
        cls.errata = ledgers.load_errata(ROOT)
        cls.sota = feeds.load_public_sota(ROOT)
        cls.index = feeds.build_benchmarks_index(
            cls.data["status"], cls.data["lifecycle"], cls.data["inventory"]["benchmarks"],
            cls.data["console"]["funnel"], "zh", generated_at=NOW, entries=cls.entries,
            accel=cls.accel, errata=cls.errata, sota=cls.sota,
        )
        cls.pipeline = feeds.build_pipeline(cls.data["status"], cls.index["items"], cls.accel, cls.errata,
                                            cls.sota, generated_at=NOW, entries=cls.entries)

    def test_pipeline_budget_and_counts(self) -> None:
        raw = json.dumps(self.pipeline, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        assert len(raw) <= site_sync.PIPELINE_MAX_BYTES
        stages = {s["id"]: s for s in self.pipeline["stages"]}
        certified = sum(1 for r in self.data["status"] if r["state"] == "certified")
        assert stages["onboarded"]["entries"] == certified
        assert stages["onboarded"]["sub"]["onboarded_total"] == len(self.data["status"])
        expected_opt = {
            b for r in self.accel if ledgers.accel_counts_for_entry(r)
            for b in r["benchmark_ids"] if b != ledgers.GLOBAL_TARGET
        }
        assert stages["optimized"]["entries"] == len(expected_opt) and len(expected_opt) >= 38
        assert stages["optimized"]["sub"]["global_accel"] == 1
        sota_benches = self.sota.get("benchmarks") or {}
        evaluated_expected = sum(
            1
            for r in self.data["status"]
            if r["state"] == "certified"
            and max(
                int(r.get("tasks_tested") or 0),
                int(((sota_benches.get(r["benchmark_id"]) or {}).get("screening") or {}).get("scored") or 0),
            ) > 0
        )
        uncertified_eval_expected = sum(
            1
            for r in self.data["status"]
            if r["state"] != "certified"
            and max(
                int(r.get("tasks_tested") or 0),
                int(((sota_benches.get(r["benchmark_id"]) or {}).get("screening") or {}).get("scored") or 0),
            ) > 0
        )
        assert stages["evaluated"]["entries"] == evaluated_expected
        assert stages["evaluated"]["entries"] <= stages["onboarded"]["entries"]
        if uncertified_eval_expected > 0:
            assert stages["evaluated"]["sub"]["uncertified_evaluated"] == uncertified_eval_expected
        if not self.sota["published"]:
            assert self.pipeline["sota_published"] is False
            assert all(stages[s]["entries"] == 0 for s in ("audited", "archived", "sota_fail"))
        else:
            assert self.pipeline["sota_published"] is True
            sota_benches = self.sota.get("benchmarks") or {}
            audited_expected = sum(1 for v in sota_benches.values() if isinstance(v, dict) and v.get("audit"))
            audited_tasks_expected = sum(
                int(((v.get("audit") or {}).get("audited_tasks") or 0))
                for v in sota_benches.values()
                if isinstance(v, dict) and v.get("audit")
            )
            verified_tasks = sum(
                int(((v.get("audit") or {}).get("verified") or 0))
                for v in sota_benches.values()
                if isinstance(v, dict) and v.get("audit")
            )
            verified_benches = sum(
                1
                for v in sota_benches.values()
                if isinstance(v, dict) and int(((v.get("audit") or {}).get("verified") or 0)) > 0
            )
            all_pub_rows = [r for rows in (self.sota.get("tasks") or {}).values() for r in rows]
            active_tasks = sum(1 for r in all_pub_rows if r.get("status") == "active")
            grad_tasks = sum(1 for r in all_pub_rows if r.get("status") == "graduated")
            pending_tasks = int(self.sota.get("pending_candidates") or 0)
            assert stages["audited"]["benchmarks"] == audited_expected and audited_expected >= 45
            assert stages["audited"]["tasks"] == audited_tasks_expected and audited_tasks_expected >= 11000
            assert stages["archived"]["benchmarks"] == audited_expected
            assert stages["archived"]["tasks"] == len(all_pub_rows) and len(all_pub_rows) >= 108
            active_benches = len({r.get("benchmark_id") for r in all_pub_rows if r.get("status") in {"active", "graduated"}})
            assert active_tasks >= 58 and pending_tasks >= 0
            assert stages["sota_fail"]["benchmarks"] == active_benches and active_benches >= 12
            assert stages["sota_fail"]["tasks"] == active_tasks + grad_tasks
            assert stages["sota_fail"]["sub"]["open"] == active_tasks
            assert stages["sota_fail"]["sub"]["graduated"] == grad_tasks
            tax = self.pipeline["outcome_taxonomy"]
            assert tax["unsolved_capability"] == {
                "benchmarks": verified_benches,
                "tasks": verified_tasks,
                "active": active_tasks,
                "pending_review": pending_tasks,
            }
            assert tax["solved"]["benchmarks"] > 0 and tax["solved"]["tasks"] > 0
            assert tax["unsolved_blocked"]["benchmarks"] > 0 and tax["unsolved_blocked"]["tasks"] > 0
            assert (
                tax["unsolved_blocked"]["onboarded_blocked_tasks"]
                + tax["unsolved_blocked"]["tracked_blocked_tasks"]
                == tax["unsolved_blocked"]["tasks"]
            )
            assert tax["unsolved_blocked"]["unscored_or_infra_tasks"] >= 150
            assert tax["unsolved_task_defect"]["benchmarks"] > 0 and tax["unsolved_task_defect"]["tasks"] >= 800
            # Exact 1:1 parity between index item 4-bit `ob` bitmask and pipeline outcome_taxonomy counts
            items = self.index["items"]
            assert sum(1 for it in items if it["ob"] & 1) == tax["solved"]["benchmarks"]
            assert sum(1 for it in items if it["ob"] & 2) == tax["unsolved_blocked"]["benchmarks"]
            assert sum(1 for it in items if it["ob"] & 4) == tax["unsolved_capability"]["benchmarks"]
            assert sum(1 for it in items if it["ob"] & 8) == tax["unsolved_task_defect"]["benchmarks"]
        assert self.pipeline["ledger"]["errata"]["total"] == len(self.errata)

    def test_index_lc_matches_routes_and_has_no_hooks(self) -> None:
        assert "hooks" not in self.index
        assert feeds.validate_route_ids(self.index["items"]) == []
        assert all(isinstance(it["lc"], int) and 0 <= it["lc"] < 64 for it in self.index["items"])
        lc_onboarded = sum(1 for it in self.index["items"] if it["lc"] & 1)
        assert lc_onboarded == self.pipeline["stages"][0]["benchmarks"]

    def test_real_details_are_pointer_only_and_within_budget(self) -> None:
        details, protos, engs = feeds.build_benchmark_detail_bundles(
            self.data["status"], self.data["catalog"], self.data["lifecycle"], self.data["lifecycle"],
            self.data["inventory"]["benchmarks"], self.data["inventory"]["benchmarks"], entries=self.entries,
            capabilities=self.data["inventory"].get("capabilities"), accel=self.accel, errata=self.errata,
            sota=self.sota, generated_at=NOW, repo_head=None, repo_url="https://github.com/DynamicBench/dynbench",
        )
        assert set(details) == {it["id"] for it in self.index["items"]}
        for bid, detail in details.items():
            assert detail["schema"] == feeds.DETAIL_SCHEMA_V3, bid
            assert ledgers.find_payload_keys(detail) == [], bid
            text = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
            assert len(text.encode("utf-8")) <= 12 * 1024, (bid, len(text.encode("utf-8")))
            assert not site_sync.leaks(text), bid
            assert "synthetic_traces" not in text and "Complete, directly grounded answer" not in text, bid
            assert "recipe" not in detail and "qa_showcase" not in detail, bid
            assert set(detail["outcome_taxonomy"]) >= {
                "solved", "unsolved_blocked", "unsolved_capability", "unsolved_task_defect", "dataset_tasks"
            }, bid
            ot = detail["outcome_taxonomy"]
            if ot["dataset_tasks"] > 0:
                total_buckets = (
                    ot["solved"]["tasks"]
                    + ot["unsolved_blocked"]["tasks"]
                    + ot["unsolved_capability"]["tasks"]
                    + ot["unsolved_task_defect"]["tasks"]
                )
                assert total_buckets <= ot["dataset_tasks"], (bid, total_buckets, ot)
            if bid in engs:
                for m in (engs[bid]["screening"]["coverage"].get("per_model") or []):
                    assert feeds._PUBLIC_MODEL_PREFIX.match(m["model"]) is None, (bid, m["model"])
        kb_eng = engs["kernelbench"]
        assert kb_eng["lifecycle"]["stages"]["optimized"]["reached"] is True
        assert [a["id"] for a in kb_eng["acceleration"]][:1] == ["accel-20261208-gpu-allocator-container-pool"]
        assert kb_eng["global_accel_count"] == 1
        assert engs["phi-bench"]["lifecycle"]["stages"]["optimized"]["reached"] is True
        aa_proto = protos["aa-lcr"]
        assert aa_proto["protocol"] and aa_proto["protocol"][0]["catalog_id"] == "aa-lcr-upstream"
        assert aa_proto["protocol"][0]["skeleton"]["task_id_pattern"] == "aa-lcr-upstream:<n>"
        assert any(f["path"] == "reference" and f.get("redacted") is True for f in aa_proto["protocol"][0]["skeleton"]["fields"])


# --- P4: G1 schema_skeleton, G3 protocol_text_gate, G8 build-output canary scan -------------------------------

def test_protocol_docs_bilingual_parity() -> None:
    for table in (feeds.GRADER_DOCS, feeds.INTERACTION_DOCS, feeds.EXTRACT_DOCS):
        assert set(table) == {"zh", "en"}
        assert set(table["zh"]) == set(table["en"])
        assert all(table["zh"][k].strip() and table["en"][k].strip() for k in table["zh"])
        assert not any("\u4e00" <= ch <= "\u9fff" for v in table["en"].values() for ch in v)


def test_g1_schema_skeleton_canary_injection_zero_leak(tmp_path: Path) -> None:
    canary = "DYNBENCH_CANARY_9f8e7d6c5b4a3210"
    tasks_path = tmp_path / "benchmarks" / "fam-upstream" / "tasks.jsonl"
    tasks_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "task_id": f"fam-upstream:{i}",
            "payload": {
                "question": f"{canary} What is the secret value for item {i}?",
                "nested": {"note": f"{canary} nested detail"},
                "_assets": {
                    "doc0": {"source": f"hf://datasets/org/repo@abc/{canary}.txt", "sha256": "a" * 64},
                    "doc1": {"source": f"https://example.org/{canary}", "sha256": "b" * 64},
                },
            },
            "reference": f"{canary} gold answer {i}",
        }
        for i in range(5)
    ]
    tasks_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    skel = feeds.schema_skeleton(tasks_path)
    assert skel is not None
    assert skel["task_id_pattern"] == "fam-upstream:<n>"
    assert skel["rows_sampled"] == 5
    skel_text = json.dumps(skel, ensure_ascii=False)
    assert canary not in skel_text
    assert "DYNBENCH_CANARY_" not in skel_text
    assert ledgers.find_payload_keys(skel) == []
    by_path = {f["path"]: f for f in skel["fields"]}
    assert by_path["payload.question"]["type"] == "string"
    assert by_path["payload.question"]["len_bucket"] in ("1–64", "64–256")
    assert by_path["payload._assets.doc<n>.source"]["pointer"] == "hf"
    assert by_path["payload._assets.doc<n>.sha256"]["type"] == "string"
    assert by_path["reference"] == {"path": "reference", "type": "string", "redacted": True}

    # End-to-end detail v3 + lazy siblings with the canary tasks.jsonl on disk: zero canary strings anywhere.
    sota, status, catalog, raw, groups, lifecycle, accel, errata = _synthetic(tmp_path)
    raw[0]["tasks"] = "benchmarks/fam-upstream/tasks.jsonl"
    raw[0]["composition"] = {
        "inputs": {"template": "Answer carefully:\n{question}\nEnd with FINAL: <answer>."},
        "interaction": {"type": "single"},
        "answer": {"extract": "final-line"},
        "grader": {"type": "exact"},
    }
    cores, protos, engs = feeds.build_benchmark_detail_bundles(
        status, catalog, lifecycle, lifecycle, groups, groups,
        entries=raw, accel=accel, errata=errata, sota=sota,
        generated_at=NOW, root=tmp_path, leak_scan=site_sync.leaks,
    )
    dtext = json.dumps({"cores": cores, "protos": protos, "engs": engs}, ensure_ascii=False)
    assert canary not in dtext
    assert "DYNBENCH_CANARY_" not in dtext
    assert ledgers.find_payload_keys(cores) == []
    assert ledgers.find_payload_keys(protos) == []
    assert ledgers.find_payload_keys(engs) == []
    assert protos["fam"]["protocol"][0]["template"]["shown"] is True
    assert protos["fam"]["protocol"][0]["template"]["placeholders"] == ["question"]


def test_g3_protocol_text_gate_rules() -> None:
    payload_str = "the quick brown fox jumps over the lazy dog near the quiet river bank every morning"
    idx = feeds.build_token_ngram_index([payload_str])

    ok = feeds.protocol_text_gate("Solve:\n{question}\nReturn FINAL: <ans>.", idx, allowed_placeholders=["question"])
    assert ok["shown"] is True and ok["reason"] == "ok" and ok["text"] is not None

    overlap = feeds.protocol_text_gate(
        "Example: the quick brown fox jumps over the lazy dog near the quiet river\nNow solve: {question}",
        idx,
        allowed_placeholders=["question"],
    )
    assert overlap["shown"] is False and overlap["text"] is None and overlap["reason"] == "payload_overlap"

    too_long = feeds.protocol_text_gate("x" * 4097, idx, allowed_placeholders=["question"])
    assert too_long["shown"] is False and too_long["text"] is None and too_long["reason"] == "too_long"

    leak = feeds.protocol_text_gate("Load from /Users/alice/secret/{question}", idx, allowed_placeholders=["question"])
    assert leak["shown"] is False and leak["text"] is None and leak["reason"] == "leak_scan"

    not_local = feeds.protocol_text_gate("Solve: {question}", idx, allowed_placeholders=["question"], local_available=False)
    assert not_local["shown"] is False and not_local["text"] is None and not_local["reason"] == "not_local"

    bad_ph = feeds.protocol_text_gate("Solve: {undeclared_secret_var}", idx, allowed_placeholders=["question"])
    assert bad_ph["shown"] is False and bad_ph["text"] is None and bad_ph["reason"] == "unknown_placeholder"


def test_g3_overlap_redacts_selection_rule_and_errata_root_cause(tmp_path: Path) -> None:
    snippet = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi"
    tasks_path = tmp_path / "benchmarks" / "fam-upstream" / "tasks.jsonl"
    tasks_path.parent.mkdir(parents=True, exist_ok=True)
    tasks_path.write_text(json.dumps({"task_id": "fam:1", "payload": {"question": snippet}, "reference": "42"}) + "\n",
                          encoding="utf-8")
    sota, status, catalog, raw, groups, lifecycle, accel, errata = _synthetic(tmp_path)
    raw[0]["tasks"] = "benchmarks/fam-upstream/tasks.jsonl"
    catalog[0]["selection"] = f"Retain rows like {snippet} from upstream"
    errata[0]["root_cause"] = f"Upstream defect observed on {snippet} causing parser error"

    cores, protos, engs = feeds.build_benchmark_detail_bundles(
        status, catalog, lifecycle, lifecycle, groups, groups,
        entries=raw, accel=accel, errata=errata, sota=sota,
        generated_at=NOW, root=tmp_path,
    )
    p = protos["fam"]
    e = engs["fam"]
    assert p["selection"]["rule"] is None
    assert p["selection"]["rule_redacted"] is True
    assert e["entries"][0]["selection"] is None
    e0 = next(rec for rec in e["errata"] if rec["id"] == "errata-1")
    assert e0["root_cause"] == "" and e0["root_cause_redacted"] is True
    assert snippet not in json.dumps({"core": cores["fam"], "proto": p, "eng": e})


def test_g8_leak_check_catches_canary_and_forbidden_payload_keys(tmp_path: Path) -> None:
    clean_dir = tmp_path / "clean"
    (clean_dir / "data" / "benchmarks").mkdir(parents=True)
    (clean_dir / "data" / "benchmarks" / "ok.json").write_text(json.dumps({"id": "ok", "fields": [{"path": "payload.question"}]}),
                                                               encoding="utf-8")
    (clean_dir / "index.html").write_text("<html><body>clean</body></html>", encoding="utf-8")
    assert site_sync.leak_check(clean_dir) == 0

    canary_dir = tmp_path / "canary"
    canary_dir.mkdir()
    (canary_dir / "bundle.js").write_text('console.log("DYNBENCH_CANARY_deadbeef");', encoding="utf-8")
    assert site_sync.leak_check(canary_dir) == 1

    key_dir = tmp_path / "badkey"
    (key_dir / "data" / "benchmarks").mkdir(parents=True)
    (key_dir / "data" / "benchmarks" / "bad.json").write_text(json.dumps({"id": "bad", "question": "leaked"}), encoding="utf-8")
    assert site_sync.leak_check(key_dir) == 1


# --- P5: dynbench sota publish-site, task index sharding, Console /api/benchmarks/<id>/tasks -------------------

def test_publish_site_snapshot_cli_and_api(tmp_path: Path, capsys) -> None:
    from dynbench.cli.main import main as cli_main
    from dynbench.selection import frozen_panel as fp_mod
    from dynbench.selection.dynamic_state import SotaDynamicState

    state_dir = tmp_path / "sota-state"
    mgr = SotaDynamicState(state_dir)
    # Seed state with candidate, active, graduated (with gateway prefix), disputed, retired
    tasks_dir = state_dir / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    seed_rows = [
        {
            "canonical_key": "fam-upstream/t-cand", "benchmark_id": "fam-upstream", "task_id": "t-cand",
            "revision_hash": "1" * 64, "lineage": ["1" * 64], "status": "candidate",
            "entered_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-01T00:00:00Z",
            "review_ref": None, "graduation_event_id": None, "model_outcomes": {},
        },
        {
            "canonical_key": "fam-upstream/t-open", "benchmark_id": "fam-upstream", "task_id": "t-open",
            "revision_hash": "2" * 64, "lineage": ["2" * 64], "status": "active",
            "entered_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-02T00:00:00Z",
            "review_ref": "ev-rev-1", "graduation_event_id": None, "model_outcomes": {},
        },
        {
            "canonical_key": "fam-upstream/t-grad", "benchmark_id": "fam-upstream", "task_id": "t-grad",
            "revision_hash": "3" * 64, "lineage": ["3" * 64], "status": "graduated",
            "entered_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-15T00:00:00Z",
            "review_ref": "ev-rev-2", "graduation_event_id": "ev-grad-1", "model_outcomes": {},
        },
    ]
    (tasks_dir / "fam-upstream.jsonl").write_text("\n".join(json.dumps(r) for r in seed_rows) + "\n", encoding="utf-8")
    seed_events = [
        {"event_id": "ev-rev-1", "event": "review", "canonical_key": "fam-upstream/t-open",
         "to_status": "active", "timestamp": "2026-11-02T00:00:00Z"},
        {"event_id": "ev-rev-2", "event": "review", "canonical_key": "fam-upstream/t-grad",
         "to_status": "active", "timestamp": "2026-11-03T00:00:00Z"},
        {"event_id": "ev-grad-1", "event": "graduate", "canonical_key": "fam-upstream/t-grad",
         "to_status": "graduated", "timestamp": "2026-11-15T00:00:00Z", "confirm_passes": 2,
         "solvers": [{"model_config_id": "vps-edge-cli-gpt-6.2-sol", "passing_attempts": 2}]},
    ]
    (state_dir / "events.jsonl").write_text("\n".join(json.dumps(e) for e in seed_events) + "\n", encoding="utf-8")
    before_state = (tasks_dir / "fam-upstream.jsonl").read_text(encoding="utf-8")

    # Frozen panel, screen, verify, and HF bundle manifest fixtures
    panel_doc = fp_mod.freeze_panel(
        [
            {"model_config_id": "m1", "model_config_fingerprint": "fp1", "max_output_tokens": 4096,
             "benchmark_id": "fam-upstream", "protocol_fingerprint_sha256": "p1", "composition_sha256": "c1",
             "judge_model_config_fingerprint": None},
            {"model_config_id": "m2", "model_config_fingerprint": "fp2", "max_output_tokens": 4096,
             "benchmark_id": "fam-upstream", "protocol_fingerprint_sha256": "p1", "composition_sha256": "c1",
             "judge_model_config_fingerprint": None},
        ],
        ["m1", "m2"],
        min_attempts=2,
    )
    panel_path = tmp_path / "panel.json"
    panel_path.write_text(json.dumps(panel_doc), encoding="utf-8")

    screen_path = tmp_path / "screen.json"
    screen_path.write_text(json.dumps({
        "schema": "dynbench-sota-screen/v1",
        "panel": ["m1", "m2"],
        "min_attempts": 2,
        "scorecards": [
            {"benchmark_id": "fam-upstream", "tasks": 100, "rows": 200, "scored": 190,
             "passed": 80, "unscored": 10, "candidates": 12, "incomplete_panel": 5},
        ],
    }), encoding="utf-8")

    verify_path = tmp_path / "verify.json"
    verify_path.write_text(json.dumps({
        "schema": "dynbench-sota-verify/v1",
        "verified_candidates": [{"benchmark_id": "fam-upstream", "task_id": "t-open"}],
        "flagged_for_audit": [
            {"benchmark_id": "fam-upstream", "task_id": "t-flag", "reason": "regex extraction mismatch"},
        ],
    }), encoding="utf-8")

    hf_manifest = tmp_path / "hf-manifest.json"
    hf_manifest.write_text(json.dumps({"schema": "dynbench-hf-bundle/v1", "generated_at": "2026-12-16T00:00:00Z"}),
                           encoding="utf-8")

    out_dir = tmp_path / "repo" / "results" / "sota"
    rc = cli_main([
        "sota", "publish-site",
        "--sota-state-dir", str(state_dir),
        "--frozen-panel", str(panel_path),
        "--screen", str(screen_path),
        "--verify", str(verify_path),
        "--hf-bundle-manifest", str(hf_manifest),
        "--output", str(out_dir),
        "--root", str(ROOT),
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["paid_model_calls"] == 0
    assert cli_out["committed"] is False
    assert cli_out["human_review_required"] is True
    assert cli_out["published_tasks"] == 2
    assert cli_out["excluded_candidates"] == 1
    # State dir untouched (read-only)
    assert (tasks_dir / "fam-upstream.jsonl").read_text(encoding="utf-8") == before_state

    # Round-trip through feeds.load_public_sota (G4, G6)
    snap = feeds.load_public_sota(tmp_path / "repo")
    assert snap["published"] is True
    assert snap["excluded_candidates"] == 0  # already filtered by publish-site
    snap_text = json.dumps(snap)
    assert "t-cand" not in snap_text
    assert "vps-" not in snap_text
    rows = {r["task_id"]: r for r in snap["tasks"]["fam-upstream"]}
    assert set(rows) == {"t-open", "t-grad"}
    assert rows["t-open"]["activated_at"] == "2026-11-02T00:00:00Z"
    assert rows["t-grad"]["first_solver"] == "gpt-6.2-sol"
    assert rows["t-grad"]["confirm_passes"] == 2
    bm = snap["benchmarks"]["fam-upstream"]
    assert bm["screening"]["panel_screened"] == 95 and bm["screening"]["common_fail"] == 12
    assert bm["audit"]["verified"] == 1 and bm["audit"]["excluded_by_class"]["extraction"] == 1
    assert bm["archive"]["archived_at"] == "2026-12-16T00:00:00Z"
    assert snap["source"]["panel_size"] == 2 and snap["source"]["hf_bundle"]["exported_at"] == "2026-12-16T00:00:00Z"


def test_build_benchmark_task_index_single_and_multishard(tmp_path: Path) -> None:
    empty = feeds.load_public_sota(tmp_path / "missing")
    assert feeds.build_benchmark_task_index("fam", ["fam-upstream"], empty, generated_at=NOW) is None

    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rows = [
        _sota_row(f"t-{i}", "active" if i % 2 == 0 else "graduated", start + timedelta(days=i),
                  start + timedelta(days=i + 5) if i % 2 == 1 else None, first_solver="vps-abc-gpt-6")
        for i in range(5)
    ]
    rows.append(_sota_row("CANDIDATE_NEVER_PUBLIC", "candidate", start))
    _write_sota(tmp_path, rows)
    sota = feeds.load_public_sota(tmp_path)

    shards = feeds.build_benchmark_task_index("fam", ["fam-upstream"], sota, generated_at=NOW, shard_size=2)
    assert shards is not None and len(shards) == 3
    assert [len(s["rows"]) for s in shards] == [2, 2, 1]
    assert all(s["schema"] == feeds.TASK_INDEX_SCHEMA and s["total"] == 5 for s in shards)
    assert [s["shard"] for s in shards] == [
        {"index": 0, "count": 3}, {"index": 1, "count": 3}, {"index": 2, "count": 3}
    ]
    all_text = json.dumps(shards)
    assert "CANDIDATE_NEVER_PUBLIC" not in all_text and "vps-" not in all_text
    assert ledgers.find_payload_keys(shards) == []


def test_console_benchmark_tasks_endpoint(tmp_path: Path) -> None:
    from dynbench.service.console import Console

    # Copy minimal configs or run Console against ROOT with monkeypatched public_sota
    console = Console(ROOT, tmp_path / "state")
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    _write_sota(tmp_path, [_sota_row("k-1", "active", start, benchmark_id="kernelbench-upstream",
                                     canonical_key="kernelbench-upstream/k-1")])
    snap = feeds.load_public_sota(tmp_path)
    console.public_sota = lambda: snap  # type: ignore[method-assign]

    code, payload = console.route("/api/benchmarks/kernelbench/tasks", {})
    assert code == 200
    assert payload["schema"] == feeds.TASK_INDEX_SCHEMA
    assert payload["id"] == "kernelbench" and payload["total"] == 1
    assert payload["rows"][0]["task_id"] == "k-1"

    code404, _ = console.route("/api/benchmarks/kernelbench/tasks", {"shard": ["5"]})
    assert code404 == 404

    code_m, manifest = console.route("/api/manifest", {})
    assert code_m == 200
    assert "kernelbench" in manifest["tasks_index"]

    # Non-integrated tracker items that reuse an integrated catalog id must not expose duplicate task shards.
    orig_details = console._benchmark_details()
    tracker_detail = {
        **orig_details["kernelbench"],
        "id": "tracker-reusing-kb",
        "stage": "released",
        "evolution": {"published": True, "km": None, "tasks_inline": None, "tasks_file": None},
    }
    console._benchmark_details = lambda: {**orig_details, "tracker-reusing-kb": tracker_detail}  # type: ignore[method-assign]
    code_trk, _ = console.route("/api/benchmarks/tracker-reusing-kb/tasks", {})
    assert code_trk == 404
    assert "tracker-reusing-kb" not in console.manifest()["tasks_index"]


# --- W3: 4-bucket outcome_taxonomy, publish-site --audit-summary, leak-free qa_showcase ------------------------

def test_outcome_taxonomy_four_buckets_math(tmp_path: Path) -> None:
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rows = [
        _sota_row("g-1", "graduated", start, start + timedelta(days=12), first_solver="vps-edge-gpt-6.2-sol"),
        _sota_row("d-1", "disputed", start),
    ]
    _write_sota(
        tmp_path,
        rows,
        benchmarks={
            "fam-upstream": {
                "screening": {"tasks_total": 100, "scored": 100, "panel_screened": 97, "passed": None, "failed": None,
                              "unscored": 3, "common_fail": 15, "screened_at": "2026-12-11T00:00:00Z"},
                "audit": {"audited_tasks": 100, "strict_dual_gate_fails": 15, "verified": 5, "pending_candidates": 5,
                          "suspect": 10, "excluded": 10, "disputed": 1, "unscored_retry": 3,
                          "audited_at": "2026-12-11T00:00:00Z"},
                "archive": {"archived_at": "2026-12-11T00:00:00Z", "errata_ids": ["errata-1"]},
            }
        },
    )
    sota = feeds.load_public_sota(tmp_path)
    status = [
        _status("fam-upstream", tasks=100, tasks_tested=100,
                tested_models=[{"model": "gpt-6.2-sol", "tasks": 100, "passed": 70}]),
        _status("audio-upstream", tasks=200, tasks_tested=0, tested_models=[]),
    ]
    catalog = [
        {"benchmark_id": "fam-upstream", "task_kind": "composed", "tasks": 100, "license": "MIT"},
        {"benchmark_id": "audio-upstream", "task_kind": "composed", "tasks": 200, "license": "MIT"},
    ]
    raw = [
        {"benchmark_id": "fam-upstream", "task_kind": "composed"},
        {"benchmark_id": "audio-upstream", "task_kind": "composed", "requires": {"model": ["text", "audio"]}},
    ]
    groups = [{"id": "code", "title": "Code", "summary": "", "items": [
        {"id": "fam", "name": "Fam", "status": "integrated", "catalog": ["fam-upstream"], "tier": "T0"},
        {"id": "audiobench-toy", "name": "AudioToy", "status": "integrated", "catalog": ["audio-upstream"], "tier": "T0"},
    ]}]
    lifecycle = {
        "items": [
            {"id": "private-bench", "name": "Private", "stage": "paper", "access": "private",
             "area": "code", "tier": "T0", "tasks": 500},
        ],
        "stages": {}, "tiers": {}, "access": {}, "new_kinds": {},
    }
    errata = [_errata("errata-1", ids=("fam-upstream",))]

    index = feeds.build_benchmarks_index(status, lifecycle, groups, [], "en", generated_at=NOW,
                                         entries=raw, accel=[], errata=errata, sota=sota)
    pipeline = feeds.build_pipeline(status, index["items"], [], errata, sota, generated_at=NOW, entries=raw)
    ptax = pipeline["outcome_taxonomy"]
    # fam: solved = max(70, 100 - 15 - 3) = 82, graduated=1; blocked = 3 (unscored_retry); capability = 5 (pending); defect = max(1, 10) = 10
    # audiobench-toy: blocked = 200 (missing_audio_api)
    # private-bench: blocked = 500 (tracked private)
    assert ptax["solved"] == {"benchmarks": 1, "tasks": 82, "graduated": 1, "median_resolution_days": 12.0}
    assert ptax["unsolved_blocked"] == {
        "benchmarks": 3,
        "tasks": 703,
        "onboarded_blocked_tasks": 203,
        "tracked_blocked_tasks": 500,
        "blocked_benchmarks_tracked": 1,
        "blocked_benchmarks_onboarded": 1,
        "unscored_or_infra_tasks": 3,
    }
    assert ptax["unsolved_capability"] == {"benchmarks": 1, "tasks": 5, "active": 0, "pending_review": 5}
    assert ptax["unsolved_task_defect"] == {
        "benchmarks": 1, "tasks": 10, "disputed": 1, "audited_excluded": 10, "errata_records": 1
    }
    # 4-bit ob parity on index items
    by_id = {it["id"]: it for it in index["items"]}
    assert by_id["fam"]["ob"] == 0b1111
    assert by_id["audiobench-toy"]["ob"] == 0b0010
    assert by_id["private-bench"]["ob"] == 0b0010

    details = feeds.build_benchmark_details(
        status, catalog, lifecycle, lifecycle, groups, groups,
        entries=raw, accel=[], errata=errata, sota=sota, generated_at=NOW,
    )
    assert details["fam"]["outcome_taxonomy"]["solved"]["tasks"] == 82
    assert details["fam"]["outcome_taxonomy"]["solved"]["first_solvers"] == ["gpt-6.2-sol"]
    assert details["fam"]["outcome_taxonomy"]["solved"]["median_resolution_days"] == 12.0
    assert details["fam"]["outcome_taxonomy"]["unsolved_capability"] == {"tasks": 5, "active": 0, "pending_review": 5}
    assert details["fam"]["outcome_taxonomy"]["unsolved_task_defect"]["tasks"] == 10
    assert details["audiobench-toy"]["outcome_taxonomy"]["unsolved_blocked"]["is_blocked"] is True
    assert "missing_audio_api" in details["audiobench-toy"]["outcome_taxonomy"]["unsolved_blocked"]["reasons"]
    assert details["private-bench"]["outcome_taxonomy"]["unsolved_blocked"]["tasks"] == 500

    # Overlapping truncation/unscored_retry (evmbench pattern): 40 tasks, 14 fails (3 verified + 11 truncation/unscored)
    # must partition cleanly into solved=26, blocked=11, capability=3, defect=0 (sum == 40, zero double-counting).
    evm_tax = feeds._compute_family_taxonomy(
        stage="onboarded",
        rung="certified",
        blocker_reason=None,
        tasks=40,
        tested=40,
        entry_ids=["evmbench-upstream"],
        own_status=[_status("evmbench-upstream", tasks=40, tasks_tested=40,
                            tested_models=[{"model": "gpt-6.2-sol", "tasks": 40, "passed": 16}])],
        raw_own=[{"benchmark_id": "evmbench-upstream", "task_kind": "composed"}],
        errata=[],
        sota={
            "published": True,
            "tasks": {},
            "benchmarks": {
                "evmbench-upstream": {
                    "audit": {
                        "audited_tasks": 40,
                        "strict_dual_gate_fails": 14,
                        "verified": 3,
                        "pending_candidates": 3,
                        "excluded": 11,
                        "unscored_retry": 11,
                        "excluded_by_class": {
                            "extraction": 0, "grader": 0, "environment": 0, "upstream_defect": 0, "truncation": 11
                        },
                        "audited_at": "2026-12-11T00:00:00Z",
                    }
                }
            },
        },
    )
    assert evm_tax["solved"]["tasks"] == 26
    assert evm_tax["unsolved_blocked"]["tasks"] == 11
    assert evm_tax["unsolved_capability"]["tasks"] == 3
    assert evm_tax["unsolved_task_defect"]["tasks"] == 0
    assert (
        evm_tax["solved"]["tasks"]
        + evm_tax["unsolved_blocked"]["tasks"]
        + evm_tax["unsolved_capability"]["tasks"]
        + evm_tax["unsolved_task_defect"]["tasks"]
    ) == 40

    # Truncation/environment exclusions with unscored_retry=0 must route strictly to unsolved_blocked,
    # and errata task_refs must deduplicate across records and against unscored_retry.
    infra_tax = feeds._compute_family_taxonomy(
        stage="onboarded",
        rung="certified",
        blocker_reason=None,
        tasks=100,
        tested=100,
        entry_ids=["ca-upstream"],
        own_status=[_status("ca-upstream", tasks=100, tasks_tested=100)],
        raw_own=[{"benchmark_id": "ca-upstream", "task_kind": "composed"}],
        errata=[
            _errata("e-def-1", ids=("ca-upstream",), defect_category="upstream_dataset_defect",
                    task_refs=[{"task_id": "t1", "disposition": "excluded"}, {"task_id": "t2", "disposition": "excluded"}]),
            _errata("e-def-2", ids=("ca-upstream",), defect_category="grader_fidelity",
                    task_refs=[{"task_id": "t1", "disposition": "regraded"}]),
            _errata("e-env-1", ids=("ca-upstream",), defect_category="environment_infra",
                    task_refs=[{"task_id": "e1", "disposition": "excluded"}, {"task_id": "e2", "disposition": "excluded"}]),
            _errata("e-env-2", ids=("ca-upstream",), defect_category="environment_determinism",
                    task_refs=[{"task_id": "e1", "disposition": "excluded"}]),
        ],
        sota={
            "published": True,
            "tasks": {},
            "benchmarks": {
                "ca-upstream": {
                    "audit": {
                        "audited_tasks": 100,
                        "strict_dual_gate_fails": 15,
                        "verified": 0,
                        "pending_candidates": 0,
                        "excluded": 15,
                        "unscored_retry": 2,
                        "excluded_by_class": {
                            "extraction": 1, "grader": 0, "environment": 8, "upstream_defect": 0, "truncation": 6
                        },
                    }
                }
            },
        },
    )
    # infra blocked = max(max(unscored_retry=2, trunc+env=14), unique env_errata_refs=2) = 14
    assert infra_tax["unsolved_blocked"]["tasks"] == 14
    assert infra_tax["unsolved_blocked"]["unscored_or_infra_tasks"] == 14
    # defect = max(disputed=0, extraction+grader+upstream_defect=1, unique errata_defect_refs=2) = 2
    assert infra_tax["unsolved_task_defect"]["tasks"] == 2
    assert infra_tax["unsolved_task_defect"]["audited_excluded"] == 1
    assert infra_tax["unsolved_task_defect"]["errata_count"] == 2  # excludes 2 env errata records


def test_publish_site_with_audit_summary_respects_maintainer_boundary(tmp_path: Path, capsys) -> None:
    from dynbench.cli.main import main as cli_main

    state_dir = tmp_path / "sota-state"
    tasks_dir = state_dir / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    seed_rows = [
        {
            "canonical_key": "fam-upstream/SECRET_CAND_01", "benchmark_id": "fam-upstream", "task_id": "SECRET_CAND_01",
            "revision_hash": "1" * 64, "lineage": ["1" * 64], "status": "candidate",
            "entered_at": "2026-12-08T00:00:00Z", "updated_at": "2026-12-08T00:00:00Z",
            "review_ref": None, "graduation_event_id": None, "model_outcomes": {},
        },
        {
            "canonical_key": "fam-upstream/disp-01", "benchmark_id": "fam-upstream", "task_id": "disp-01",
            "revision_hash": "2" * 64, "lineage": ["2" * 64], "status": "disputed",
            "entered_at": "2026-12-08T00:00:00Z", "updated_at": "2026-12-10T00:00:00Z",
            "review_ref": "ev-disp-1", "graduation_event_id": None, "model_outcomes": {},
        },
    ]
    (tasks_dir / "fam-upstream.jsonl").write_text("\n".join(json.dumps(r) for r in seed_rows) + "\n", encoding="utf-8")
    (state_dir / "events.jsonl").write_text("", encoding="utf-8")
    before_state = (tasks_dir / "fam-upstream.jsonl").read_text(encoding="utf-8")

    audit_summary = tmp_path / "confirmed-all.json"
    audit_summary.write_text(json.dumps({
        "schema": "dynbench-sota-fail-confirmed-pool/v1",
        "generated_at_utc": "2026-12-11T10:57:40Z",
        "per_benchmark": {
            "fam-upstream": {
                "dataset_tasks": 300,
                "strict_dual_gate_fails": 10,
                "confirmed_0fn_count": 1,
                "excluded_count": 9,
                "unscored_retry_count": 2,
                "disputed_after_deep_reverify": 1,
            }
        },
        "flagged_for_audit": [
            {"benchmark_id": "fam-upstream", "task_id": "SECRET_FLAG_01", "root_cause_code": "upstream_wrong_gold_key",
             "reason": "raw note must never leak into summary.json"},
        ],
    }), encoding="utf-8")
    hf_manifest = tmp_path / "hf-manifest.json"
    hf_manifest.write_text(json.dumps({
        "schema": "dynbench-hf-bundle/v1",
        "exported_at": "2026-12-11T07:00:35Z",
        "tables": {"errata_and_fixes": {"row_count": 23}, "sota_fail": {"row_count": 2}},
    }), encoding="utf-8")

    out_dir = tmp_path / "repo" / "results" / "sota"
    rc = cli_main([
        "sota", "publish-site",
        "--sota-state-dir", str(state_dir),
        "--confirmed-all", str(audit_summary),
        "--hf-bundle-manifest", str(hf_manifest),
        "--output", str(out_dir),
    ])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["published_tasks"] == 1
    assert report["excluded_candidates"] == 1
    assert report["pending_candidates"] == 1
    assert report["pending_benchmarks"] == 1
    assert (tasks_dir / "fam-upstream.jsonl").read_text(encoding="utf-8") == before_state

    snap = feeds.load_public_sota(tmp_path / "repo")
    snap_text = json.dumps(snap)
    assert "SECRET_CAND_01" not in snap_text
    assert "SECRET_FLAG_01" not in snap_text
    assert "raw note must never leak" not in snap_text
    assert ledgers.find_payload_keys(snap) == []
    assert snap["pending_candidates"] == 1 and snap["pending_benchmarks"] == 1
    assert [r["status"] for r in snap["tasks"]["fam-upstream"]] == ["disputed"]
    bm_audit = snap["benchmarks"]["fam-upstream"]["audit"]
    assert bm_audit["audited_tasks"] == 300
    assert bm_audit["strict_dual_gate_fails"] == 10
    assert bm_audit["pending_candidates"] == 1
    assert bm_audit["excluded_by_class"]["upstream_defect"] == 1


def test_qa_showcase_g1_canary_and_g3_overlap_safety(tmp_path: Path) -> None:
    canary = "DYNBENCH_CANARY_qa_showcase_987654321"
    overlap_text = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi"
    tasks_path = tmp_path / "benchmarks" / "fam-upstream" / "tasks.jsonl"
    tasks_path.parent.mkdir(parents=True, exist_ok=True)
    tasks_path.write_text(
        json.dumps({"task_id": "fam:1", "payload": {"question": f"{canary} {overlap_text}"}, "reference": f"{canary} ans"}) + "\n",
        encoding="utf-8",
    )
    sota, status, catalog, raw, groups, lifecycle, accel, errata = _synthetic(tmp_path)
    raw[0]["tasks"] = "benchmarks/fam-upstream/tasks.jsonl"
    raw[0]["composition"] = {
        "inputs": {"template": "Solve this item:\n{question}\nEnd with FINAL: <answer>."},
        "interaction": {"type": "single"},
        "answer": {"extract": "final-line"},
        "grader": {"type": "exact"},
    }
    errata[0]["resolution"] = f"Fixed parser issue triggered by {overlap_text}"
    errata[0]["task_refs"] = [{"task_id": "fam:err-1", "disposition": "excluded"}]

    cores, protos, engs = feeds.build_benchmark_detail_bundles(
        status, catalog, lifecycle, lifecycle, groups, groups,
        entries=raw, accel=accel, errata=errata, sota=sota,
        generated_at=NOW, root=tmp_path, leak_scan=site_sync.leaks,
    )
    # v3 eliminates synthetic_traces & qa_showcase and surfaces real ShowcaseTasks in featured_tasks
    assert "qa_showcase" not in cores["fam"]
    bundle_text = json.dumps({"core": cores["fam"], "proto": protos["fam"], "eng": engs["fam"]}, ensure_ascii=False)
    assert "synthetic_traces" not in bundle_text
    assert canary not in bundle_text
    assert "CANDIDATE_SECRET_TASK" not in bundle_text
    assert ledgers.find_payload_keys(cores["fam"]) == []
    assert [t["task_id"] for t in cores["fam"]["featured_tasks"]] == ["open-1", "done-1"]
    assert cores["idea"]["featured_tasks"] == []


def test_feeds_round1_regressions(tmp_path: Path, monkeypatch) -> None:
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    # 1. first_solver sanitization in build_pipeline even when raw sota dict wasn't pre-cleaned
    raw_sota = {
        "published": True,
        "benchmarks": {
            "fam-a": {"screening": {"tasks_total": 50, "scored": 90, "panel_screened": 85}},
            "fam-b": {"screening": {"tasks_total": 10, "scored": 10, "panel_screened": 10}},
        },
        "tasks": {
            "fam-a": [
                _sota_row("dup-1", "graduated", start, start + timedelta(days=5),
                          benchmark_id="fam-a", first_solver="vps-edge-gpt-6.2-sol"),
                _sota_row("disp-1", "disputed", start, benchmark_id="fam-a"),
            ],
            "fam-b": [
                _sota_row("dup-1", "active", start, benchmark_id="fam-b"),
            ],
        },
    }
    status = [
        _status("fam-a", tasks=50, tasks_tested=50),
        _status("fam-b", tasks=10, tasks_tested=10),
        _status("uncert-probe", state="none", tasks=1, tasks_tested=1),
    ]
    groups = [{"id": "code", "title": "Code", "summary": "", "items": [
        {"id": "fam", "name": "Fam", "status": "integrated", "catalog": ["fam-a", "fam-b"], "tier": "T0"},
        {"id": "probe", "name": "Probe", "status": "integrated", "catalog": ["uncert-probe"], "tier": "T1"},
    ]}]
    lc = {"items": [], "stages": {}, "tiers": {}, "access": {}, "new_kinds": {}}
    idx = feeds.build_benchmarks_index(status, lc, groups, [], "en", generated_at=NOW, accel=[], errata=[], sota=raw_sota)
    pipe = feeds.build_pipeline(status, idx["items"], [], [], raw_sota, generated_at=NOW)
    assert pipe["evolution"]["first_solvers"] == [{"model": "gpt-6.2-sol", "count": 1}]
    assert pipe["evolution"]["recent_graduations"][0]["solver"] == "gpt-6.2-sol"
    # disputed task excluded from KM survival
    assert pipe["evolution"]["km"]["events"] == 1
    assert pipe["evolution"]["km"]["censored"] == 1
    # uncertified probe is NOT counted as evaluated, reported in sub.uncertified_evaluated
    eval_stage = next(s for s in pipe["stages"] if s["id"] == "evaluated")
    assert eval_stage["entries"] == 2
    assert eval_stage["sub"]["uncertified_evaluated"] == 1
    by_id = {it["id"]: it for it in idx["items"]}
    assert by_id["probe"]["lc"] == 0

    # 2. _screening_block clamps scored & panel_screened to tasks_total
    scr = feeds._screening_block([status[0]], ["fam-a"], raw_sota)
    assert scr["tasks_total"] == 50
    assert scr["scored"] == 50
    assert scr["panel_screened"] == 50

    # 3. _build_qa_showcase keys seen_ids by (cid, tid) so multi-entry families with same task_id keep both
    qa = feeds._build_qa_showcase(
        integrated=True, protocols=[], own_ids=["fam-a", "fam-b"], errata=[], sota=raw_sota, now=NOW,
    )
    assert qa is not None
    keys = [(t["catalog_id"], t["task_id"]) for t in qa["notable_tasks"]]
    assert ("fam-a", "dup-1") in keys and ("fam-b", "dup-1") in keys

    # 4. site_sync upgraded leak scanner: gateway prefixes, /mnt/Data/, dynamic DYNBENCH_PRIVATE_NAMES, and .env secrets
    assert "internal gateway prefix" in site_sync.leaks("model vps-edge-gpt-6.2-sol failed")
    assert "internal gateway prefix" in site_sync.leaks("route openlux-alpha active")
    assert "local home path" in site_sync.leaks("path /mnt/Data/cache/tasks.jsonl")
    monkeypatch.setenv("DYNBENCH_PRIVATE_NAMES", "dynbox99")
    assert "private name" in site_sync.leaks("ran on dynbox99 host")
    monkeypatch.delenv("DYNBENCH_PRIVATE_NAMES", raising=False)
    fake_root = tmp_path / "envroot"
    fake_root.mkdir()
    (fake_root / ".env").write_text("CUSTOM_GATEWAY_TOKEN=super_secret_env_val_12345\n", encoding="utf-8")
    monkeypatch.setattr(site_sync, "ROOT", fake_root)
    assert "env secret" in site_sync.leaks("oops super_secret_env_val_12345 leaked")
    leak_dir = tmp_path / "siteout"
    leak_dir.mkdir()
    (leak_dir / "app.js").write_text('const x = "super_secret_env_val_12345";', encoding="utf-8")
    assert site_sync.leak_check(leak_dir) == 1

