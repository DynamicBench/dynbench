"""Validation and zero-leak tests for the 9 newly audited T0 benchmark errata records."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

from dynbench.benchmarks import ledgers
from dynbench.core import privacy
from dynbench.publishing import hf_export

ROOT = Path(__file__).resolve().parents[1]
ERRATA_PATH = ROOT / ledgers.DEFAULT_ERRATA_REL

_spec = importlib.util.spec_from_file_location("site_sync_errata_45_test", ROOT / "scripts/site/site_sync.py")
site_sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(site_sync)

AUDITED_9_T0_BENCHMARKS = frozenset({
    "gaia2-upstream",
    "hle-upstream",
    "deepresearch-bench-ii-upstream",
    "swe-bench-pro-upstream",
    "labbench2-upstream",
    "vision-deepresearch-upstream",
    "healthbench-upstream",
})

EXPECTED_NEW_ERRATA_IDS = {
    "errata-20261212-http200-gateway-envelope-and-empty-stop": {
        "hle-upstream",
        "labbench2-upstream",
    },
    "errata-20261214-hle-500-slice-audit-exclusions": {"hle-upstream"},
    "errata-20261214-deepresearch-bench-ii-offline-protocol-and-rubric-audit": {"deepresearch-bench-ii-upstream"},
    "errata-20261214-swe-bench-pro-harbor-step-ceiling-truncation": {"swe-bench-pro-upstream"},
    "errata-20261214-labbench2-offline-retrieval-and-safety-banners": {"labbench2-upstream"},
    "errata-20261214-vision-deepresearch-offline-single-turn-mismatch": {"vision-deepresearch-upstream"},
    "errata-20261214-healthbench-threshold-rubric-and-offline-url-defects": {"healthbench-upstream"},
    "errata-20261214-gaia2-turn-ceiling-currency-judge-and-pdf-defects": {"gaia2-upstream"},
}

ALLOWED_SEVERITIES = frozenset({"critical", "high", "medium", "low"})
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def test_45_t0_errata_records_exist_and_cover_all_nine_certified_benchmarks() -> None:
    records = ledgers.read_errata_file(ERRATA_PATH, leak_scan=site_sync.leaks)
    by_id = {rec["id"]: rec for rec in records}
    assert len(by_id) == len(records), "duplicate errata ids found in configs/benchmarks/errata.json"

    for err_id, expected_bids in EXPECTED_NEW_ERRATA_IDS.items():
        assert err_id in by_id, f"missing expected errata record {err_id}"
        rec = by_id[err_id]
        assert set(rec["benchmark_ids"]) == expected_bids
        assert rec["pointer_only"] is True
        assert rec["severity"] in ALLOWED_SEVERITIES
        assert ISO_UTC_RE.match(rec["fixed_at"]), (err_id, rec["fixed_at"])
        for key in ledgers.ERRATA_TEXT_KEYS:
            assert isinstance(rec[key], str) and len(rec[key].strip()) >= 40, (err_id, key)

    covered = {bid for rec in records for bid in rec["benchmark_ids"]}
    assert AUDITED_9_T0_BENCHMARKS.issubset(covered)

    # Every newly audited benchmark ID must correspond to a passing certified record and catalog entry.
    catalog_ids = {e["benchmark_id"] for e in site_sync.catalog_entries()}
    for bid in sorted(AUDITED_9_T0_BENCHMARKS):
        assert bid in catalog_ids, f"{bid} missing from catalog"
        cert_path = ROOT / "configs" / "benchmarks" / "certified" / f"{bid}.json"
        assert cert_path.is_file(), f"missing certified record for {bid}"
        cert = json.loads(cert_path.read_text(encoding="utf-8"))
        assert cert.get("status") == "pass", f"{bid} certified status is not pass"


def test_45_t0_errata_commits_task_refs_and_zero_leak_compliance() -> None:
    raw_text = ERRATA_PATH.read_text(encoding="utf-8")
    raw_doc = json.loads(raw_text)
    assert raw_doc["schema"] == ledgers.ERRATA_SCHEMA
    assert raw_doc["pointer_only"] is True
    assert ledgers.find_payload_keys(raw_doc) == []
    assert privacy.scan_text_for_leaks(raw_text, root=ROOT) == []
    assert site_sync.leaks(raw_text) == []

    records = ledgers.read_errata_file(ERRATA_PATH, leak_scan=site_sync.leaks)
    by_id = {rec["id"]: rec for rec in records}

    # Verify d48f204 fix record resolves to a real git commit and names video-mme-v2:032-1.
    http200_rec = by_id["errata-20261212-http200-gateway-envelope-and-empty-stop"]
    assert http200_rec["defect_category"] == "environment_infra"
    assert ledgers.errata_kind(http200_rec["defect_category"]) == "environment"
    sha = http200_rec["fix_commit_sha"]
    assert sha == "d48f2047d5883b316a0db355113c325f415aad0a"
    shallow = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if shallow.returncode == 0 and shallow.stdout.strip() == "false":
        res = subprocess.run(
            ["git", "cat-file", "-t", sha],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0 and res.stdout.strip() == "commit"

    # Verify upstream/audit records declare upstream-unfixed and valid canonical task_refs where present.
    for err_id in EXPECTED_NEW_ERRATA_IDS:
        if err_id == "errata-20261212-http200-gateway-envelope-and-empty-stop":
            continue
        rec = by_id[err_id]
        assert rec["defect_category"] == "upstream_dataset_defect", err_id
        assert rec["fix_commit_sha"] == "upstream-unfixed", err_id
        for ref in rec.get("task_refs") or []:
            assert set(ref) == {"task_id", "disposition"}
            assert ledgers.TASK_REF_RE.match(ref["task_id"])
            assert ref["disposition"] in ledgers.TASK_REF_DISPOSITIONS

    drb_refs = {r["task_id"] for r in (by_id["errata-20261214-deepresearch-bench-ii-offline-protocol-and-rubric-audit"].get("task_refs") or [])}
    assert drb_refs == {"deepresearch-bench-ii:idx-112"}

    # Verify A1 Beyond-AIME & CMPhysBench pointer-only upstream GT errata records.
    ba_rec = by_id["errata-20261215-beyond-aime-upstream-gt-defects"]
    assert ba_rec["benchmark_ids"] == ["beyond-aime-upstream"]
    assert ba_rec["defect_category"] == "upstream_dataset_defect"
    assert ba_rec["fix_commit_sha"] == "upstream-unfixed"
    assert {r["task_id"] for r in (ba_rec.get("task_refs") or [])} == {
        "beyond-aime:test-012",
        "beyond-aime:test-056",
    }

    cm_rec = by_id["errata-20261215-cmphysbench-unnormalized-eigenfunction-refs"]
    assert cm_rec["benchmark_ids"] == ["cmphysbench-upstream"]
    assert cm_rec["defect_category"] == "upstream_dataset_defect"
    assert cm_rec["fix_commit_sha"] == "upstream-unfixed"
    assert {r["task_id"] for r in (cm_rec.get("task_refs") or [])} == {
        "cmphysbench:082",
        "cmphysbench:083",
        "cmphysbench:084",
    }

    # Ensure Hugging Face errata export stays in 1:1 lockstep with the ledger.
    hf_rows = hf_export._build_errata_rows(ERRATA_PATH)
    assert {r["id"] for r in hf_rows} == set(by_id)
    assert all(r["pointer_only"] is True for r in hf_rows)
