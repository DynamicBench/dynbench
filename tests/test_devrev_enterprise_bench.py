"""Synthetic unit tests for devrev-enterprise-bench-upstream integration.

All fixtures are synthetic (zero verbatim benchmark tasks or enterprise records).
"""
from __future__ import annotations

import importlib.util
import io
import json
import stat
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def fetch_mod():
    return _load_module("devrev_eb_fetch", ROOT / "benchmarks/devrev-enterprise-bench-upstream/fetch.py")


@pytest.fixture(scope="module")
def env_mod():
    return _load_module("devrev_eb_env", ROOT / "benchmarks/devrev-enterprise-bench-upstream/env.py")


def test_entry_and_source_pointer_only_contracts():
    entry = json.loads((ROOT / "configs/benchmarks/entries/devrev-enterprise-bench-upstream.json").read_text())
    cat = entry["catalog"]
    assert cat["benchmark_id"] == "devrev-enterprise-bench-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["tasks"].startswith("data/benchmarks/")
    assert not (ROOT / "benchmarks/devrev-enterprise-bench-upstream/tasks.jsonl").exists()
    assert "judge" in cat["roles"]
    assert cat["composition"]["interaction"]["type"] == "tools"
    assert cat["composition"]["grader"]["type"] == "judge"
    assert "t0-probe" not in cat["tags"]

    source = json.loads((ROOT / "benchmarks/devrev-enterprise-bench-upstream/source.json").read_text())
    assert source["tasks_count"] == 42
    assert source["license"] == "Apache-2.0"
    assert source["tasks_sha256"] == cat["data_recipe"]["sha256"]


def test_extract_user_question_strips_harbor_boilerplate(fetch_mod):
    sample = (
        "<!-- synthetic canary comment -->\n"
        "This is a conversational task via POST http://localhost:8000/submit_agent_response.\n\n"
        "---\n\n"
        "## Initial user message\n\n"
        "Summarize open P1 tickets for synthetic account ACME-001.\n"
    )
    out = fetch_mod.extract_user_question(sample)
    assert out == "Summarize open P1 tickets for synthetic account ACME-001."
    assert "localhost:8000" not in out


def test_format_criteria_section_required_and_weighted(fetch_mod):
    criteria = {
        "knowledge_base": "Synthetic policy context.",
        "required_criteria": [
            {"criterion": "Reports total count of 3 synthetic items."},
            {"criterion": "Includes account ACME-001."},
        ],
        "weighted_criteria": [
            {"criterion": "Clear tabular formatting."},
        ],
    }
    rendered = fetch_mod.format_criteria_section(criteria)
    assert "<TASK_CONTEXT>" in rendered
    assert "Synthetic policy context." in rendered
    assert "Required Criteria" in rendered
    assert "1. Reports total count of 3 synthetic items." in rendered
    assert "2. Includes account ACME-001." in rendered
    assert "Weighted Criteria" in rendered
    assert "1. Clear tabular formatting." in rendered


def test_format_criteria_rejects_empty_required(fetch_mod):
    with pytest.raises(ValueError, match="required_criteria"):
        fetch_mod.format_criteria_section({"required_criteria": []})


def test_safe_extract_zip_rejects_traversal_and_symlinks(env_mod, tmp_path: Path):
    # Path traversal archive
    bad_zip = tmp_path / "traversal.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "boom")
    with pytest.raises(ValueError, match="traversal"):
        env_mod._safe_extract_zip(bad_zip, tmp_path / "out1", max_bytes=1024)

    # Symlink member archive
    sym_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("link.txt")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    with pytest.raises(ValueError, match="symlink"):
        env_mod._safe_extract_zip(sym_zip, tmp_path / "out2", max_bytes=1024)

    # Size bomb check
    big_zip = tmp_path / "big.zip"
    with zipfile.ZipFile(big_zip, "w") as zf:
        zf.writestr("a.txt", "x" * 2048)
    with pytest.raises(ValueError, match="uncompressed size"):
        env_mod._safe_extract_zip(big_zip, tmp_path / "out3", max_bytes=512)

    # Clean valid archive succeeds
    ok_zip = tmp_path / "ok.zip"
    with zipfile.ZipFile(ok_zip, "w") as zf:
        zf.writestr("nested/hello.txt", "synthetic ok")
    env_mod._safe_extract_zip(ok_zip, tmp_path / "out_ok", max_bytes=4096)
    assert (tmp_path / "out_ok/nested/hello.txt").read_text() == "synthetic ok"
