"""Unit tests for spreadsheetbench-2-upstream (247 Verified tasks, deterministic LibreOffice+openpyxl grader)."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "spreadsheetbench-2-upstream.json"
SOURCE_PATH = ROOT / "benchmarks" / "spreadsheetbench-2-upstream" / "source.json"
FETCH_PATH = ROOT / "benchmarks" / "spreadsheetbench-2-upstream" / "fetch.py"
GRADER_PATH = ROOT / "benchmarks" / "spreadsheetbench-2-upstream" / "grader.py"
ENV_DF = ROOT / "benchmarks" / "spreadsheetbench-2-upstream" / "env" / "Dockerfile"
GRADER_DF = ROOT / "benchmarks" / "spreadsheetbench-2-upstream" / "grader" / "Dockerfile"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _minimal_xlsx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook/>")
    return buf.getvalue()


def test_spreadsheetbench2_entry_and_source_pins():
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    cat = entry["catalog"]

    assert cat["benchmark_id"] == "spreadsheetbench-2-upstream"
    assert cat["task_kind"] == "composed"
    assert "t0-probe" not in cat["tags"]
    assert "roles" not in cat  # 100% deterministic, zero LLM judge
    assert cat["tasks"] == "data/benchmarks/spreadsheetbench-2-upstream/tasks.jsonl"
    assert not (ROOT / "benchmarks" / "spreadsheetbench-2-upstream" / "tasks.jsonl").exists()

    assert cat["data_recipe"]["script"] == "benchmarks/spreadsheetbench-2-upstream/fetch.py"
    assert cat["data_recipe"]["sha256"] == source["data_recipe"]["sha256"] == source["tasks_sha256"]
    assert cat["composition"]["grader"]["type"] == "script"
    assert cat["composition"]["grader"]["script"]["sha256"] == _sha256(GRADER_PATH)
    assert source["tasks_count"] == 247
    assert source["by_category"] == {"Template": 81, "Debugging": 99, "Financial_Model": 67}

    # Verify agent Dockerfile has zero evaluation scripts while grader Dockerfile carries /opt/ssb2_eval
    env_df_txt = ENV_DF.read_text(encoding="utf-8")
    grader_df_txt = GRADER_DF.read_text(encoding="utf-8")
    assert "/opt/ssb2_eval" not in env_df_txt
    assert "/opt/ssb2_eval" in grader_df_txt
    assert "openpyxl==3.1.5" in env_df_txt
    assert "openpyxl==3.1.5" in grader_df_txt


def test_spreadsheetbench2_grader_rejects_invalid_payloads():
    grader = _load_module("ssb2_grader", GRADER_PATH)
    assert grader._decode_xlsx_b64("") is None
    assert grader._decode_xlsx_b64("not-valid-base64!!!") is None
    assert grader._decode_xlsx_b64(base64.b64encode(b"plain text").decode("ascii")) is None

    valid_b64 = base64.b64encode(_minimal_xlsx_bytes()).decode("ascii")
    assert grader._decode_xlsx_b64(valid_b64) is not None

    # Invalid answer returns passed=False cleanly without touching LibreOffice
    res = grader.grade("plain prose answer", {}, {})
    assert res["passed"] is False
    assert res["score"] == 0.0
    assert res["detail"]["error"] == "invalid_or_missing_xlsx"
