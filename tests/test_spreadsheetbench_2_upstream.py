"""Unit tests for spreadsheetbench-2-upstream (247 Verified tasks, deterministic LibreOffice+openpyxl grader)."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "spreadsheetbench-2-upstream.json"
SOURCE_PATH = ROOT / "benchmarks" / "spreadsheetbench-2-upstream" / "source.json"
FETCH_PATH = ROOT / "benchmarks" / "spreadsheetbench-2-upstream" / "fetch.py"
GRADER_PATH = ROOT / "benchmarks" / "spreadsheetbench-2-upstream" / "grader.py"
SUBMIT_PATH = ROOT / "benchmarks" / "spreadsheetbench-2-upstream" / "env" / "submit"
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


def _make_xlsx(entries: dict[str, bytes], *, compress: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compress) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _minimal_xlsx_bytes() -> bytes:
    return _make_xlsx({
        "[Content_Types].xml": b"<Types/>",
        "xl/workbook.xml": b"<workbook/>",
        "xl/worksheets/sheet1.xml": b"<worksheet/>",
    })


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

    env_df_txt = ENV_DF.read_text(encoding="utf-8")
    grader_df_txt = GRADER_DF.read_text(encoding="utf-8")
    assert "/opt/ssb2_eval" not in env_df_txt
    assert "/opt/ssb2_eval" in grader_df_txt
    assert "openpyxl==3.1.5" in env_df_txt
    assert "openpyxl==3.1.5" in grader_df_txt


def test_spreadsheetbench2_grader_rejects_invalid_and_non_utf8_payloads():
    grader = _load_module("ssb2_grader", GRADER_PATH)
    assert grader._decode_xlsx_b64("") is None
    assert grader._decode_xlsx_b64("not-valid-base64!!!") is None
    assert grader._decode_xlsx_b64(base64.b64encode(b"plain text").decode("ascii")) is None

    valid_b64 = base64.b64encode(_minimal_xlsx_bytes()).decode("ascii")
    assert grader._decode_xlsx_b64(valid_b64) is not None

    # Non-UTF-8 bytes in xl/worksheets/sheet1.xml must fail cleanly (passed=False, never crash/None)
    bad_utf8_xlsx = _make_xlsx({
        "[Content_Types].xml": b"<Types/>",
        "xl/workbook.xml": b"<workbook/>",
        "xl/worksheets/sheet1.xml": b"\xff\xfe\xfa\xfb<worksheet/>",
    })
    res = grader.grade(base64.b64encode(bad_utf8_xlsx).decode("ascii"), {}, {})
    assert res["passed"] is False
    assert res["score"] == 0.0
    assert res["detail"]["error"].startswith("non_utf8_worksheet_xml:")


def test_spreadsheetbench2_grader_rejects_zip_bomb_and_oversized():
    grader = _load_module("ssb2_grader_bomb", GRADER_PATH)

    # Zip bomb: small compressed zip expanding past 128 MiB uncompressed limit
    bomb = _make_xlsx({
        "[Content_Types].xml": b"<Types/>",
        "xl/workbook.xml": b"<workbook/>",
        "xl/blob.bin": b"\x00" * (129 * 1024 * 1024),
    })
    assert len(bomb) < 1024 * 1024  # tiny compressed archive
    res = grader.grade(base64.b64encode(bomb).decode("ascii"), {}, {})
    assert res["passed"] is False
    assert res["score"] == 0.0
    assert res["detail"]["error"] == "zip_exceeds_uncompressed_limit"

    # Oversized raw base64 (> 32 MiB decoded bound) rejected before allocation
    huge_b64 = "A" * (grader.MAX_B64_CHARS + 4)
    res_big = grader.grade(huge_b64, {}, {})
    assert res_big["passed"] is False
    assert res_big["detail"]["error"] == "xlsx_exceeds_32mib_limit"


def test_spreadsheetbench2_grader_rejects_traversal_members_and_unsafe_join(tmp_path: Path):
    grader = _load_module("ssb2_grader_trav", GRADER_PATH)

    for bad_member in ("../escape.xml", "/etc/passwd", "xl/../../escape.xml", "xl\\worksheets\\sheet1.xml"):
        malicious = _make_xlsx({
            "[Content_Types].xml": b"<Types/>",
            "xl/workbook.xml": b"<workbook/>",
            bad_member: b"boom",
        })
        res = grader.grade(base64.b64encode(malicious).decode("ascii"), {}, {})
        assert res["passed"] is False, f"expected rejection for {bad_member!r}"
        assert res["detail"]["error"].startswith("unsafe_zip_member:")

    # _safe_join rejects path traversal & absolute paths
    assert grader._safe_join(tmp_path, "sub/a.xlsx") == (tmp_path / "sub" / "a.xlsx").resolve()
    for bad_rel in ("../outside.xlsx", "/etc/passwd", "a/../../outside.xlsx", "a\\b.xlsx", ""):
        with pytest.raises(ValueError):
            grader._safe_join(tmp_path, bad_rel)


def test_spreadsheetbench2_submit_hardening(tmp_path: Path):
    ans = tmp_path / "answer.txt"
    env = {**os.environ, "SSB_ANSWER_FILE": str(ans)}

    # 1. Valid xlsx accepted
    good = tmp_path / "good.xlsx"
    good.write_bytes(_minimal_xlsx_bytes())
    r_ok = subprocess.run([sys.executable, str(SUBMIT_PATH), str(good)], env=env, capture_output=True, text=True)
    assert r_ok.returncode == 0, r_ok.stderr
    assert ans.is_file() and base64.b64decode(ans.read_text()) == good.read_bytes()

    # 2. Symlink rejected
    link = tmp_path / "link.xlsx"
    link.symlink_to(good)
    r_sym = subprocess.run([sys.executable, str(SUBMIT_PATH), str(link)], env=env, capture_output=True, text=True)
    assert r_sym.returncode != 0
    assert "regular file" in r_sym.stderr

    # 3. Directory (non-regular) rejected
    d = tmp_path / "dir.xlsx"
    d.mkdir()
    r_dir = subprocess.run([sys.executable, str(SUBMIT_PATH), str(d)], env=env, capture_output=True, text=True)
    assert r_dir.returncode != 0

    # 4. Traversal member zip rejected
    trav = tmp_path / "trav.xlsx"
    trav.write_bytes(_make_xlsx({"[Content_Types].xml": b"<Types/>", "xl/workbook.xml": b"<w/>", "../evil": b"x"}))
    r_trav = subprocess.run([sys.executable, str(SUBMIT_PATH), str(trav)], env=env, capture_output=True, text=True)
    assert r_trav.returncode != 0
    assert "unsafe zip member" in r_trav.stderr

    # 5. Zip bomb (> 128 MiB uncompressed) rejected
    bomb = tmp_path / "bomb.xlsx"
    bomb.write_bytes(_make_xlsx({"[Content_Types].xml": b"<Types/>", "xl/workbook.xml": b"<w/>", "xl/b.bin": b"\x00" * (129 * 1024 * 1024)}))
    r_bomb = subprocess.run([sys.executable, str(SUBMIT_PATH), str(bomb)], env=env, capture_output=True, text=True)
    assert r_bomb.returncode != 0
    assert "128 MiB" in r_bomb.stderr
