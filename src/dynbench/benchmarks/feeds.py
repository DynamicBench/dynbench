"""Split, scale-ready JSON feed builders shared by ``scripts/site/site_sync.py`` and ``dynbench console``.

Standard library only and loadable by file path (``site_sync.py`` runs before the package is installed).
Every feed carries an explicit ``schema`` tag so static files under ``site/public/data/`` and live endpoints
served by ``dynbench console`` stay identical in shape.

Implementation is decomposed into focused internal modules (``_feeds_*.py``); this module re-exports every
public and tested symbol for 100% backwards compatibility.
"""
from __future__ import annotations

try:
    from . import _feeds_common as _c
except ImportError:
    import importlib.util as _util
    import sys as _sys
    from pathlib import Path as _Path

    _key = "dynbench_benchmarks__feeds_common"
    if _key in _sys.modules:
        _c = _sys.modules[_key]
    else:
        _spec = _util.spec_from_file_location(_key, _Path(__file__).with_name("_feeds_common.py"))
        _c = _util.module_from_spec(_spec)
        _sys.modules[_key] = _c
        _spec.loader.exec_module(_c)

_proto = _c.load_sibling("_feeds_protocol")
_lc = _c.load_sibling("_feeds_lifecycle")
_lb = _c.load_sibling("_feeds_leaderboard")
_idx = _c.load_sibling("_feeds_index")
_ov = _c.load_sibling("_feeds_overview")
_show = _c.load_sibling("_feeds_showcase")
_det = _c.load_sibling("_feeds_detail")

board = _c.board
ledgers = _c.ledgers

# Shared constants & helpers
REPO_ROOT = _c.REPO_ROOT
MANIFEST_SCHEMA = _c.MANIFEST_SCHEMA
OVERVIEW_SCHEMA = _c.OVERVIEW_SCHEMA
INDEX_SCHEMA = _c.INDEX_SCHEMA
MATRIX_SCHEMA = _c.MATRIX_SCHEMA
LEADERBOARD_SCHEMA = _c.LEADERBOARD_SCHEMA
PLAN_SCHEMA = _c.PLAN_SCHEMA
PIPELINE_SCHEMA = _c.PIPELINE_SCHEMA
DETAIL_SCHEMA_V3 = _c.DETAIL_SCHEMA_V3
DETAIL_PROTOCOL_SCHEMA = _c.DETAIL_PROTOCOL_SCHEMA
DETAIL_ENGINEERING_SCHEMA = _c.DETAIL_ENGINEERING_SCHEMA
SOTA_SHOWCASE_SCHEMA = _c.SOTA_SHOWCASE_SCHEMA
TASK_INDEX_SCHEMA = _c.TASK_INDEX_SCHEMA
PUBLIC_SOTA_SCHEMA = _c.PUBLIC_SOTA_SCHEMA
FEEDS_VERSION = _c.FEEDS_VERSION

STAGE_ORDER = _c.STAGE_ORDER
TIER_ORDER = _c.TIER_ORDER
RUNG_ORDER = _c.RUNG_ORDER
RECIPE_SLOT_ORDER = _c.RECIPE_SLOT_ORDER
RUNG_LABELS = _c.RUNG_LABELS
BLOCKER_LABELS = _c.BLOCKER_LABELS
RECIPE_SLOT_LABELS = _c.RECIPE_SLOT_LABELS
SHOWCASE_RECIPE_IDS = _c.SHOWCASE_RECIPE_IDS
DOCKER_TASK_KINDS = _c.DOCKER_TASK_KINDS
WORKSPACE_TASK_KINDS = _c.WORKSPACE_TASK_KINDS
LIFECYCLE_STAGES = _c.LIFECYCLE_STAGES
LIFECYCLE_OPTIONAL = _c.LIFECYCLE_OPTIONAL
LIFECYCLE_LABELS = _c.LIFECYCLE_LABELS
PUBLIC_SOTA_DIR = _c.PUBLIC_SOTA_DIR
PUBLIC_SOTA_STATES = _c.PUBLIC_SOTA_STATES
PUBLIC_SOTA_TASK_KEYS = _c.PUBLIC_SOTA_TASK_KEYS
PUBLIC_SOTA_MODEL_OUTCOME_KEYS = _c.PUBLIC_SOTA_MODEL_OUTCOME_KEYS
PUBLIC_SHOWCASE_INPUT_KEYS = _c.PUBLIC_SHOWCASE_INPUT_KEYS
PUBLIC_SHOWCASE_KEYS = _c.PUBLIC_SHOWCASE_KEYS
PUBLIC_SOTA_SOURCE_KEYS = _c.PUBLIC_SOTA_SOURCE_KEYS
SOTA_TASK_SHARD_SIZE = _c.SOTA_TASK_SHARD_SIZE
ROUTE_ID_RE = _c.ROUTE_ID_RE
RESERVED_ROUTE_IDS = _c.RESERVED_ROUTE_IDS
_PUBLIC_MODEL_PREFIX = _c._PUBLIC_MODEL_PREFIX

_clean_prose = _c._clean_prose
_public_model_label = _c._public_model_label
_wilson_ci95 = _c._wilson_ci95
_load_ops_config = _c._load_ops_config
_tier_of = _c._tier_of
_clip = _c._clip
_slug = _c._slug
_rung_counts = _c._rung_counts
_primary_license_class = _c._primary_license_class
_models_summary = _c._models_summary
_entry_family_id = _c._entry_family_id
_family_entry_ids = _c._family_entry_ids
_blocker_obj = _c._blocker_obj
_derive_onboarded_rung = _c._derive_onboarded_rung
_derive_tracked_rung = _c._derive_tracked_rung
_build_run_cmd = _c._build_run_cmd
_build_recipe_slots = _c._build_recipe_slots
_parse_iso = _c._parse_iso
_days_between = _c._days_between
_earliest = _c._earliest
_latest = _c._latest
_fmt_speedup = _c._fmt_speedup
_parse_speedup = _c._parse_speedup
_repo_url = _c._repo_url
_commit_ref = _c._commit_ref
_errata_row = _c._errata_row
_accel_row = _c._accel_row
_sota_entry = _c._sota_entry
_sota_task_row = _c._sota_task_row
_normalize_upstream = _c._normalize_upstream
load_public_sota = _c.load_public_sota
validate_route_ids = _c.validate_route_ids

# Protocol & leak gate
PROTOCOL_MAX_BYTES = _proto.PROTOCOL_MAX_BYTES
PROTOCOL_OVERLAP_N = _proto.PROTOCOL_OVERLAP_N
GRADER_DOCS = _proto.GRADER_DOCS
INTERACTION_DOCS = _proto.INTERACTION_DOCS
EXTRACT_DOCS = _proto.EXTRACT_DOCS
STANDARD_PLACEHOLDERS = _proto.STANDARD_PLACEHOLDERS
build_token_ngram_index = _proto.build_token_ngram_index
has_token_overlap = _proto.has_token_overlap
protocol_text_gate = _proto.protocol_text_gate
schema_skeleton = _proto.schema_skeleton
build_protocol = _proto.build_protocol

# Lifecycle, survival, outcome taxonomy & pipeline
entry_lifecycle = _lc.entry_lifecycle
family_lifecycle = _lc.family_lifecycle
lifecycle_mask = _lc.lifecycle_mask
lifecycle_furthest = _lc.lifecycle_furthest
km_survival = _lc.km_survival
_compute_family_taxonomy = _lc._compute_family_taxonomy
_outcome_bucket_mask = _lc._outcome_bucket_mask
_synthetic_traces_for = _lc._synthetic_traces_for
_safe_diagnosis = _lc._safe_diagnosis
_build_qa_showcase = _lc._build_qa_showcase
build_pipeline = _lc.build_pipeline
pipeline_lifecycle_counts = _lc.pipeline_lifecycle_counts

# Overview, hooks, board, plan & manifest
STAGE_E_TITLES = _c.STAGE_E_TITLES
build_board_summary = _ov.build_board_summary
build_diagram_data = _ov.build_diagram_data
build_hooks_catalog = _ov.build_hooks_catalog
build_overview = _ov.build_overview
build_plan = _ov.build_plan
build_manifest = _ov.build_manifest

# Index, matrix & task index
build_benchmarks_index = _idx.build_benchmarks_index
build_matrix = _idx.build_matrix
build_benchmark_task_index = _idx.build_benchmark_task_index

# Leaderboard & radar
build_leaderboard = _lb.build_leaderboard

# SOTA-Fail showcase
_showcase_task_row = _show._showcase_task_row
build_sota_showcase = _show.build_sota_showcase

# Benchmark detail v3 bundles
_build_cli = _det._build_cli
_screening_block = _det._screening_block
_identity_block = _det._identity_block
_ledger_block = _det._ledger_block
_entry_detail = _det._entry_detail
build_benchmark_detail_bundles = _det.build_benchmark_detail_bundles
build_benchmark_details = _det.build_benchmark_details
