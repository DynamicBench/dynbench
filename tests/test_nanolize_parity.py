"""Behavior-frozen parity and regression tests for Nanolize-1 (WebUI CSS & feeds slimming)."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from dynbench.benchmarks import feeds

REPO_ROOT = Path(__file__).resolve().parents[1]
FEEDS_PATH = REPO_ROOT / "src/dynbench/benchmarks/feeds.py"
WEBUI_DIR = REPO_ROOT / "site/src/webui"

REQUIRED_FACADE_EXPORTS = (
    "FEEDS_VERSION",
    "INDEX_SCHEMA",
    "OVERVIEW_SCHEMA",
    "LEADERBOARD_SCHEMA",
    "PLAN_SCHEMA",
    "DETAIL_SCHEMA_V3",
    "DETAIL_PROTOCOL_SCHEMA",
    "DETAIL_ENGINEERING_SCHEMA",
    "SOTA_SHOWCASE_SCHEMA",
    "TASK_INDEX_SCHEMA",
    "PUBLIC_SOTA_SCHEMA",
    "PUBLIC_SOTA_STATES",
    "PUBLIC_SOTA_TASK_KEYS",
    "PUBLIC_SOTA_MODEL_OUTCOME_KEYS",
    "PUBLIC_SHOWCASE_KEYS",
    "PUBLIC_SHOWCASE_INPUT_KEYS",
    "LIFECYCLE_STAGES",
    "LIFECYCLE_LABELS",
    "GRADER_DOCS",
    "INTERACTION_DOCS",
    "EXTRACT_DOCS",
    "_PUBLIC_MODEL_PREFIX",
    "_public_model_label",
    "_errata_row",
    "_screening_block",
    "_compute_family_taxonomy",
    "_build_qa_showcase",
    "load_public_sota",
    "validate_route_ids",
    "build_token_ngram_index",
    "protocol_text_gate",
    "schema_skeleton",
    "entry_lifecycle",
    "family_lifecycle",
    "lifecycle_mask",
    "lifecycle_furthest",
    "km_survival",
    "build_board_summary",
    "build_hooks_catalog",
    "build_overview",
    "build_pipeline",
    "pipeline_lifecycle_counts",
    "build_benchmarks_index",
    "build_benchmark_task_index",
    "build_benchmark_detail_bundles",
    "build_benchmark_details",
    "build_sota_showcase",
    "build_matrix",
    "build_leaderboard",
    "build_plan",
    "build_manifest",
)


def test_feeds_facade_exports_and_standalone_file_load() -> None:
    """Both package import and site_sync.py file-path import expose every required symbol."""
    for name in REQUIRED_FACADE_EXPORTS:
        assert hasattr(feeds, name), f"Missing facade export: feeds.{name}"

    spec = importlib.util.spec_from_file_location("dynbench_feeds_standalone_test", FEEDS_PATH)
    assert spec is not None and spec.loader is not None
    standalone = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(standalone)
    for name in REQUIRED_FACADE_EXPORTS:
        assert hasattr(standalone, name), f"Missing standalone export: {name}"

    # Facade stays modular and concise
    assert len(FEEDS_PATH.read_text(encoding="utf-8").splitlines()) < 250


def test_synthetic_traces_all_grader_families() -> None:
    """Table-driven _synthetic_traces_for preserves exact 3-trace contract across all families."""
    cases = [
        ("choice", "choice", "mcq", "exact_choice_match"),
        ("boxed", "expr", "math", "symbolic_or_numeric_equivalent"),
        ("code", "kernel-opt", "composed", "allclose_and_speedup_verified"),
        ("code", "program", "code", "all_hidden_tests_passed"),
        ("patch", "swe-patch", "swe-patch", "fail_to_pass_and_pass_to_pass_green"),
        ("env-state", "desktop", "desktop", "end_state_assertion_passed"),
        ("whole", "bbox", "composed", "geometry_or_grid_match"),
        ("whole", "grid", "composed", "geometry_or_grid_match"),
        ("whole", "rubric-judge", "judge-qa", "rubric_or_constraints_satisfied"),
        ("whole", "exact", "composed", "normalized_exact_match"),
    ]
    for ext, grd, kind, expected_pass_reason in cases:
        trio = feeds._synthetic_traces_for(ext, grd, kind)
        assert set(trio) == {"pass_example", "fail_example", "hedge_example"}
        assert trio["pass_example"]["verdict"] == {"passed": True, "reason": expected_pass_reason}
        assert trio["fail_example"]["verdict"]["passed"] is False
        assert trio["hedge_example"]["verdict"]["passed"] is False
        assert all(item["synthetic"] is True for item in trio.values())


def test_demo_leaderboard_collections_shape() -> None:
    """Slimmed _demo_leaderboard_collections preserves exact issue/task/ranking counts in zh and en."""
    from dynbench.benchmarks import _feeds_leaderboard

    for lang in ("zh", "en"):
        demo = _feeds_leaderboard._demo_leaderboard_collections(lang)
        assert demo["is_demo"] is True
        assert len(demo["sota-fail"]["issues"]) == 2
        assert len(demo["sota-fail"]["issues"][0]["tasks"]) == 12
        assert len(demo["sota-fail"]["issues"][1]["tasks"]) == 4
        assert len(demo["evolving"]["issues"]) == 1
        assert len(demo["evolving"]["issues"][0]["tasks"]) == 4
        assert len(demo["scalable_ranking"]) == 10
        assert demo["scalable_ranking"][0]["rank"] == 1
        assert demo["scalable_ranking"][-1]["rank"] == 10


def test_webui_css_pruned_dead_selectors_and_preserved_dynamic_ones() -> None:
    """Dead v5 component rules stay removed while live dynamic prefixes remain intact."""
    redesign = (WEBUI_DIR / "redesign.css").read_text(encoding="utf-8")
    webui = (WEBUI_DIR / "webui.css").read_text(encoding="utf-8")
    detail = (WEBUI_DIR / "benchmark/detail.css").read_text(encoding="utf-8")

    # Dead v5 selectors must not creep back in
    for dead in (".ops-workspace", ".tax-band", ".lc-pipeline", ".evo-band", ".ldg-strip", ".podium-grid"):
        assert dead not in redesign, f"Dead selector reappeared in redesign.css: {dead}"
    for dead in (".poster-card", ".pareto-card", ".inv-accordion", ".hero-telemetry"):
        assert dead not in webui, f"Dead selector reappeared in webui.css: {dead}"
    for dead in (".bd-provenance", ".bd-nav-wrap", ".evo-lanes-wrap", ".scr-row"):
        assert dead not in detail, f"Dead selector reappeared in benchmark/detail.css: {dead}"

    # Live dynamic selectors must stay preserved
    for live in (".sig-slot-d0", ".lc-s1", ".db-dot-", ".lb2-status-verified", ".ops-tab-btn"):
        assert live in redesign, f"Live selector missing from redesign.css: {live}"
    for live in (".bd-state-stale", ".ldg-kind-", ".ldg-sev-", ".v6-seg-", ".v6-tone-"):
        assert live in detail, f"Live selector missing from benchmark/detail.css: {live}"

    # Basic balanced braces sanity across all three pruned stylesheets
    for name, txt in (("redesign.css", redesign), ("webui.css", webui), ("detail.css", detail)):
        clean = re.sub(r"/\*.*?\*/", "", txt, flags=re.S)
        assert clean.count("{") == clean.count("}"), f"Unbalanced braces in {name}"
