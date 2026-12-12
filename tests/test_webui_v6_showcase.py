"""WebUI v6 Backend Data Plane tests: curated 58-task SOTA-Fail showcase, D1-A active promotion,
Reference-Substring Leak Guard, PUBLIC_SHOWCASE_KEYS whitelist, slim detail v3 + lazy siblings,
and `dynbench console --task` / `/api/sota-fail/index`.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from dynbench.benchmarks import feeds, ledgers
from dynbench.selection import publish_site
from dynbench.service.console import Console, make_handler

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("site_sync_v6_test", ROOT / "scripts/site/site_sync.py")
site_sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(site_sync)


# --- 1. PUBLIC_SHOWCASE_KEYS whitelist & curated showcase validation -----------------------------------------

def test_public_showcase_keys_whitelist_enforced() -> None:
    expected = {
        "key", "family_id", "catalog_id", "task_id", "revision_short", "status", "review_state",
        "area", "failure_mode", "diagnosis", "models", "audit", "license", "upstream", "excerpt", "console",
    }
    assert feeds.PUBLIC_SHOWCASE_KEYS == expected

    # Curated showcase JSONL files on disk must strictly obey PUBLIC_SHOWCASE_INPUT_KEYS and have 58 rows across 12 files
    showcase_dir = ROOT / "results" / "sota" / "showcase"
    files = sorted(showcase_dir.glob("*.jsonl"))
    assert len(files) == 12
    total = 0
    for path in files:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            assert set(row) <= feeds.PUBLIC_SHOWCASE_INPUT_KEYS, (path.name, lineno, set(row))
            assert ledgers.find_payload_keys(row) == [], (path.name, lineno)
            diag = row["diagnosis"]
            assert set(diag) == {"zh", "en"}
            assert 1 <= len(diag["zh"]) <= 300 and 1 <= len(diag["en"]) <= 300
            assert not any("\u4e00" <= ch <= "\u9fff" for ch in diag["en"]), (path.name, lineno)
            assert not site_sync.leaks(json.dumps(row, ensure_ascii=False)), (path.name, lineno)
            total += 1
    assert total == 58


def test_curated_showcase_rejects_non_whitelisted_and_payload_keys(tmp_path: Path) -> None:
    sdir = tmp_path / "showcase"
    sdir.mkdir()
    (sdir / "fam-upstream.jsonl").write_text(
        json.dumps({"task_id": "t1", "failure_mode": "capability", "diagnosis": {"zh": "诊断", "en": "diag"},
                    "upstream_row_url": None, "prompt": "LEAK"}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="non-whitelisted keys"):
        publish_site._load_curated_showcase(sdir)


# --- 2. Reference-Substring Leak Guard -----------------------------------------------------------------------

def test_reference_substring_guard_catches_12char_gold_answer_leaks() -> None:
    refs = ["FHP, 6 bit/s/Hz, beta=0.05", "Mineral deficiency in leaf tissue"]
    # Clean forensic diagnosis describing failure category without quoting reference passes
    clean_en = "Both frontier vision models misread the multi-curve line-chart legend parameters."
    assert publish_site.check_reference_substrings(clean_en, refs) == []

    # Leaking a >= 12-char normalized substring of gold answer is caught
    leaked_1 = "Both models failed to output FHP, 6 bit/s/Hz, beta=0.05 for the second curve."
    hits_1 = publish_site.check_reference_substrings(leaked_1, refs)
    assert hits_1, "Expected >=12-char reference substring leak to be caught"

    # Case-insensitive and whitespace-collapsed matching
    leaked_2 = "Models missed the   MINERAL   DEFICIENCY diagnosis on the leaf photo."
    hits_2 = publish_site.check_reference_substrings(leaked_2, refs)
    assert hits_2, "Expected normalized >=12-char substring leak to be caught"

    # Sub-12-char reference strings do not trigger false positives
    assert publish_site.check_reference_substrings("Cell body was mentioned", ["Cell body"]) == []


def test_publish_site_refuses_diagnosis_leaking_local_reference_substring(tmp_path: Path) -> None:
    state_dir = tmp_path / "sota-state"
    (state_dir / "tasks").mkdir(parents=True)
    (state_dir / "tasks" / "fam-upstream.jsonl").write_text(
        json.dumps({
            "canonical_key": "fam-upstream/t-1",
            "benchmark_id": "fam-upstream",
            "task_id": "t-1",
            "revision_hash": "a" * 64,
            "lineage": ["a" * 64],
            "status": "active",
            "entered_at": "2026-12-08T00:00:00Z",
            "updated_at": "2026-12-10T00:00:00Z",
            "review_ref": "ev-1",
            "graduation_event_id": None,
            "model_outcomes": {"vps-edge-gemini-4-neon": {"attempts": 1, "passed": 0, "scored": 1, "truncated_failures": 0}},
        }) + "\n",
        encoding="utf-8",
    )
    (state_dir / "events.jsonl").write_text(
        json.dumps({"event_id": "ev-1", "event": "review", "canonical_key": "fam-upstream/t-1",
                    "to_status": "active", "timestamp": "2026-12-10T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    # Local dataset file with a gold reference
    tasks_file = tmp_path / "data" / "benchmarks" / "fam-upstream" / "tasks.jsonl"
    tasks_file.parent.mkdir(parents=True)
    tasks_file.write_text(
        json.dumps({"task_id": "t-1", "payload": {"question": "What is X?"}, "reference": "SuperSecretGoldAnswerString42"}) + "\n",
        encoding="utf-8",
    )
    # Showcase leaking >=12 chars of the reference
    showcase_dir = tmp_path / "results" / "sota" / "showcase"
    showcase_dir.mkdir(parents=True)
    (showcase_dir / "fam-upstream.jsonl").write_text(
        json.dumps({
            "task_id": "t-1",
            "failure_mode": "capability",
            "diagnosis": {
                "zh": "双门模型均未能正确推导该题目。",
                "en": "Both models failed to produce SecretGoldAnswerString in output.",
            },
            "upstream_row_url": None,
        }) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="reference-substring leak guard"):
        publish_site.publish_site_snapshot(
            state_dir,
            output_dir=tmp_path / "out",
            showcase_dir=showcase_dir,
            root=tmp_path,
        )

    # Replacing with a clean non-leaking diagnosis succeeds and sanitizes model_outcomes
    (showcase_dir / "fam-upstream.jsonl").write_text(
        json.dumps({
            "task_id": "t-1",
            "failure_mode": "capability",
            "diagnosis": {
                "zh": "双门模型在多步定量推导中遗漏关键边界条件。",
                "en": "Both gate models missed a key boundary condition during multi-step derivation.",
            },
            "upstream_row_url": None,
        }) + "\n",
        encoding="utf-8",
    )
    report = publish_site.publish_site_snapshot(
        state_dir,
        output_dir=tmp_path / "out",
        showcase_dir=showcase_dir,
        root=tmp_path,
    )
    assert report["published_tasks"] == 1
    out_row = json.loads((tmp_path / "out" / "tasks" / "fam-upstream.jsonl").read_text(encoding="utf-8").strip())
    assert out_row["model_outcomes"] == [{"model": "gemini-4-neon", "attempts": 1, "passed": 0, "scored": 1, "truncated": 0}]
    assert "vps-" not in json.dumps(out_row)


# --- 3. Real generated site/public/data/ feeds verification --------------------------------------------------

def test_generated_sota_fail_showcase_index() -> None:
    path = ROOT / "site" / "public" / "data" / "sota-fail" / "index.json"
    assert path.is_file(), "Run python scripts/site/site_sync.py first"
    raw = path.read_text(encoding="utf-8")
    assert not site_sync.leaks(raw)
    assert "vps-" not in raw
    doc = json.loads(raw)
    assert doc["schema"] == feeds.SOTA_SHOWCASE_SCHEMA
    assert doc["counts"] == {"active": 58, "candidate_verified": 0, "graduated": 0, "disputed": 50}
    assert len(doc["tasks"]) == 108
    assert ledgers.find_payload_keys(doc) == []
    assert [s["id"] for s in doc["spotlight"]] == ["baxbench", "kernelbench", "frontierscience"]
    assert doc["spotlight"][0]["active"] == 13
    assert doc["spotlight"][0]["example_task_id"] and doc["spotlight"][0]["example_diagnosis"]
    for task in doc["tasks"]:
        assert set(task) == feeds.PUBLIC_SHOWCASE_KEYS
        assert task["excerpt"] is None
        assert task["license"]["preview"] is False
        assert task["diagnosis"] is not None and set(task["diagnosis"]) == {"zh", "en"}
        assert task["models"], task["key"]
        for m in task["models"]:
            assert feeds._PUBLIC_MODEL_PREFIX.match(m["model"]) is None
        if task["status"] == "active":
            assert task["review_state"] == "signed_off"
            assert task["audit"]["review_ref"]
            assert task["audit"]["activated_at"]
        if task["status"] == "disputed":
            assert task["review_state"] == "disputed"
            assert task["audit"]["errata_id"]


def test_generated_detail_v3_lean_sizes_zero_synthetic_traces() -> None:
    data_dir = ROOT / "site" / "public" / "data"
    bdir = data_dir / "benchmarks"
    assert bdir.is_dir()

    # Zero synthetic trace strings anywhere in site/public/data/
    for jpath in sorted(data_dir.rglob("*.json")):
        text = jpath.read_text(encoding="utf-8")
        assert "Complete, directly grounded answer" not in text, jpath
        assert "synthetic_traces" not in text, jpath

    # aa-lcr.json is super lean (<= 4 KB) with honest empty_reason citing 9 truncation exclusions
    aa_path = bdir / "aa-lcr.json"
    assert aa_path.stat().st_size <= 4 * 1024
    aa = json.loads(aa_path.read_text(encoding="utf-8"))
    assert aa["schema"] == feeds.DETAIL_SCHEMA_V3
    assert aa["featured_tasks"] == []
    assert aa["empty_reason"] is not None
    assert "9" in aa["empty_reason"]["zh"] and "截断" in aa["empty_reason"]["zh"]
    assert "9" in aa["empty_reason"]["en"] and "truncation" in aa["empty_reason"]["en"].lower()
    assert aa["has_protocol"] is True and aa["has_engineering"] is True
    assert (bdir / "aa-lcr.protocol.json").is_file()
    assert (bdir / "aa-lcr.engineering.json").is_file()
    aa_eng = json.loads((bdir / "aa-lcr.engineering.json").read_text(encoding="utf-8"))
    assert "global_acceleration" not in aa_eng and aa_eng["global_accel_count"] >= 1

    # baxbench.json has real active SOTA-Fail featured_tasks & sanitized models matrix and is <= 12 KB
    bax_path = bdir / "baxbench.json"
    assert bax_path.stat().st_size <= 12 * 1024
    bax = json.loads(bax_path.read_text(encoding="utf-8"))
    assert bax["schema"] == feeds.DETAIL_SCHEMA_V3
    assert bax["kpis"]["sota"]["active"] == 13
    assert bax["featured_total"]["active"] == 13
    assert len(bax["featured_tasks"]) >= 6
    assert all(t["status"] == "active" for t in bax["featured_tasks"])
    assert all(t["models"] and t["diagnosis"] for t in bax["featured_tasks"])
    assert bax["empty_reason"] is None

    # Every single core benchmark JSON is <= 12 KB and free of forbidden keys
    for p in sorted(bdir.glob("*.json")):
        if p.name.endswith((".protocol.json", ".engineering.json", ".tasks.json")) or ".tasks." in p.name:
            continue
        assert p.stat().st_size <= 12 * 1024, (p.name, p.stat().st_size)

    # benchmarks-index.{zh,en}.json includes best_rate and sf
    for lang in ("zh", "en"):
        idx = json.loads((data_dir / f"benchmarks-index.{lang}.json").read_text(encoding="utf-8"))
        by_id = {it["id"]: it for it in idx["items"]}
        assert by_id["baxbench"]["sf"] == [13, 0]
        assert by_id["aa-lcr"]["best_rate"] is not None
        assert by_id["aa-lcr"]["best_rate"]["n"] > 0


# --- 4. Live Console API & --task flag -----------------------------------------------------------------------

def test_console_live_sota_fail_index_and_lazy_siblings_and_task_redirect(tmp_path: Path) -> None:
    console = Console(ROOT, tmp_path / "state")
    code, sf = console.route("/api/sota-fail/index", {})
    assert code == 200
    assert sf["schema"] == feeds.SOTA_SHOWCASE_SCHEMA
    assert sf["counts"]["active"] == 58 and sf["counts"]["disputed"] == 50

    code_p, proto = console.route("/api/benchmarks/baxbench/protocol", {})
    assert code_p == 200 and proto["schema"] == feeds.DETAIL_PROTOCOL_SCHEMA

    code_e, eng = console.route("/api/benchmarks/baxbench/engineering", {})
    assert code_e == 200 and eng["schema"] == feeds.DETAIL_ENGINEERING_SCHEMA
    assert "global_acceleration" not in eng

    # CLI parser accepts --task and make_handler constructs cleanly with initial_task
    from dynbench.cli.main import parser as cli_parser
    args = cli_parser().parse_args(["console", "--no-build", "--task", "baxbench-upstream/baxbench:FrameExtract:Python-Django"])
    assert args.task == "baxbench-upstream/baxbench:FrameExtract:Python-Django"
    handler_cls = make_handler(console, tmp_path / "dist", initial_task=args.task)
    assert handler_cls is not None
