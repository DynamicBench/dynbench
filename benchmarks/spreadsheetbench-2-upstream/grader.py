"""Official SpreadsheetBench-2 offline LibreOffice + openpyxl deterministic grader.

Runs inside ``benchmarks/spreadsheetbench-2-upstream/grader/Dockerfile`` (``--network none``,
``--read-only``, ``--tmpfs /tmp``) using the pinned upstream ``RUCKBReasoning/SpreadsheetBench-2``
evaluator (``/opt/ssb2_eval/{recalc.py,evaluation.py,datatables.py,open_spreadsheet.py}``) and
pinned LibreOffice 26.8.1.1 + openpyxl 3.1.5.
"""
from __future__ import annotations

import base64
import binascii
import io
import json
import os
import posixpath
import shutil
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import Any

MAX_XLSX_BYTES = 32 * 1024 * 1024          # 32 MiB max decoded .xlsx zip
MAX_UNCOMPRESSED_BYTES = 128 * 1024 * 1024  # 128 MiB max total uncompressed zip members
MAX_ZIP_MEMBERS = 4096                      # max zip archive entries
MAX_B64_CHARS = (MAX_XLSX_BYTES * 4 // 3) + 16


def _safe_join(root: Path, rel: str) -> Path:
    """Resolve ``rel`` strictly underneath ``root``, rejecting traversal or absolute paths."""
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        raise ValueError(f"unsafe relative path: {rel!r}")
    parts = PurePosixPath(rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"unsafe relative path segments: {rel!r}")
    root_resolved = root.resolve()
    target = (root_resolved / Path(*parts)).resolve()
    if not target.is_relative_to(root_resolved) or target == root_resolved:
        raise ValueError(f"path escapes root: {rel!r}")
    return target


def _validate_zip_member_name(name: str) -> bool:
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        return False
    parts = PurePosixPath(name).parts
    if any(p == ".." for p in parts):
        return False
    norm = posixpath.normpath(name)
    if norm.startswith("..") or norm.startswith("/"):
        return False
    return True


def _validate_xlsx_bytes(data: bytes) -> str | None:
    """Validate untrusted .xlsx archive bytes; returns error reason string or None if valid."""
    if len(data) < 64:
        return "xlsx_too_small"
    if len(data) > MAX_XLSX_BYTES:
        return "xlsx_exceeds_32mib_limit"
    if not data.startswith(b"PK"):
        return "not_a_zip_archive"
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_MEMBERS:
                return "zip_exceeds_member_limit"
            total_uncompressed = 0
            names: set[str] = set()
            for info in infos:
                if not _validate_zip_member_name(info.filename):
                    return f"unsafe_zip_member:{info.filename[:80]}"
                if info.file_size < 0:
                    return "negative_zip_member_size"
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                    return "zip_exceeds_uncompressed_limit"
                names.add(info.filename)
            if "[Content_Types].xml" not in names or not any(n.startswith("xl/") for n in names):
                return "missing_openxml_structure"
            bad_member = zf.testzip()
            if bad_member is not None:
                return f"corrupt_zip_crc:{bad_member[:80]}"
            # Verify worksheet XML members are valid UTF-8 so recalc._strip_cached_values never crashes
            for name in sorted(names):
                low = name.lower()
                if low.startswith("xl/worksheets/sheet") and low.endswith(".xml"):
                    raw_xml = zf.read(name)
                    try:
                        raw_xml.decode("utf-8")
                    except UnicodeDecodeError:
                        return f"non_utf8_worksheet_xml:{name[:80]}"
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, RuntimeError, ValueError, EOFError) as exc:
        return f"invalid_zip:{type(exc).__name__}"
    return None


def _decode_xlsx_b64(raw: str) -> bytes | None:
    data, err = _decode_xlsx_b64_checked(raw)
    return data if err is None else None


def _decode_xlsx_b64_checked(raw: str) -> tuple[bytes | None, str | None]:
    if not isinstance(raw, str):
        return None, "invalid_or_missing_xlsx"
    cleaned = "".join(raw.split())
    if not cleaned:
        return None, "invalid_or_missing_xlsx"
    if len(cleaned) > MAX_B64_CHARS:
        return None, "xlsx_exceeds_32mib_limit"
    try:
        data = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError):
        return None, "invalid_base64"
    err = _validate_xlsx_bytes(data)
    if err is not None:
        return None, err
    return data, None


def grade(answer: str, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    out_bytes, decode_err = _decode_xlsx_b64_checked(answer)
    if out_bytes is None:
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"error": decode_err or "invalid_or_missing_xlsx"},
        }

    category = str(reference["category"])
    item_id = str(reference["id"])
    sp_rel = str(reference["spreadsheet_path"])
    gp_rel = str(reference["golden_response_path"])
    answer_position = reference["answer_position"]

    in_bytes = base64.b64decode(reference["input_xlsx_b64"])
    gold_bytes = base64.b64decode(reference["answer"])

    work = Path(tempfile.mkdtemp(prefix="ssb2_grade_", dir="/tmp"))
    try:
        orig_data_root = work / "orig_data"
        orig_cat = _safe_join(orig_data_root, category)
        recalc_data_root = work / "recalc_data"
        recalc_cat = _safe_join(recalc_data_root, category)
        orig_out = work / "orig_outputs"
        recalc_out = work / "recalc_outputs"
        lo_profile = work / "lo_profile"
        lo_home = work / "lo_home"

        for d in (orig_cat, recalc_cat, orig_out, recalc_out, lo_profile, lo_home):
            d.mkdir(parents=True, exist_ok=True)

        row = {
            "id": item_id,
            "instruction": str(task.get("instruction") or ""),
            "spreadsheet_path": sp_rel,
            "golden_response_path": gp_rel,
            "answer_position": answer_position,
        }

        # Stage native pre-recalc workbooks (needed for =TABLE() data-table definition checks)
        orig_in_path = _safe_join(orig_cat, sp_rel)
        orig_gold_path = _safe_join(orig_cat, gp_rel)
        orig_in_path.parent.mkdir(parents=True, exist_ok=True)
        orig_gold_path.parent.mkdir(parents=True, exist_ok=True)
        orig_in_path.write_bytes(in_bytes)
        orig_gold_path.write_bytes(gold_bytes)
        (orig_cat / "dataset.json").write_text(json.dumps([row]), encoding="utf-8")

        orig_out_path = _safe_join(orig_out, f"{item_id}_output.xlsx")
        orig_out_path.write_bytes(out_bytes)

        # Stage recalc copies (recalculated symmetrically with the exact same LibreOffice 26.8.1.1 engine)
        recalc_in_path = _safe_join(recalc_cat, sp_rel)
        recalc_gold_path = _safe_join(recalc_cat, gp_rel)
        recalc_in_path.parent.mkdir(parents=True, exist_ok=True)
        recalc_gold_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(orig_in_path, recalc_in_path)
        shutil.copy2(orig_gold_path, recalc_gold_path)
        (recalc_cat / "dataset.json").write_text(json.dumps([row]), encoding="utf-8")

        recalc_out_path = _safe_join(recalc_out, f"{item_id}_output.xlsx")
        shutil.copy2(orig_out_path, recalc_out_path)

        os.environ["SSB_RECALC_IN_IMAGE"] = "1"
        os.environ.setdefault("SSB_RECALC_TIMEOUT", "90")
        os.environ["SSB_UNO_PROFILE"] = str(lo_profile)
        os.environ["HOME"] = str(lo_home)
        os.environ["SSB_DATA_ROOT"] = str(orig_data_root)

        eval_dir = "/opt/ssb2_eval"
        if eval_dir not in sys.path:
            sys.path.insert(0, eval_dir)
        import evaluation  # type: ignore
        import recalc  # type: ignore

        # 1. Recalculate trusted dataset input & golden first; any failure here is a dataset/grader error (unscored).
        ds_paths = [str(recalc_in_path), str(recalc_gold_path)]
        ds_failed = set(os.path.normpath(p) for p in recalc.recalc_files_inplace(ds_paths, "libreoffice"))
        if os.path.normpath(str(recalc_in_path)) in ds_failed or os.path.normpath(str(recalc_gold_path)) in ds_failed:
            raise RuntimeError(f"LibreOffice recalc failed on dataset workbook for {category}/{item_id}")

        # 2. Recalculate untrusted candidate output separately; any failure/crash is a deterministic fail (passed=False).
        try:
            out_failed = set(
                os.path.normpath(p)
                for p in recalc.recalc_files_inplace([str(recalc_out_path)], "libreoffice")
            )
        except Exception as exc:
            return {
                "passed": False,
                "score": 0.0,
                "detail": {
                    "category": category,
                    "task_id": item_id,
                    "error": "output_recalc_failed",
                    "reason": f"{type(exc).__name__}: {str(exc)[:200]}",
                },
            }

        if os.path.normpath(str(recalc_out_path)) in out_failed:
            return {
                "passed": False,
                "score": 0.0,
                "detail": {
                    "category": category,
                    "task_id": item_id,
                    "error": "output_recalc_failed",
                },
            }

        # 3. Grade symmetrically with official evaluation.process_single_item; corrupt candidate load -> passed=False.
        evaluation.DATA_ROOT = str(orig_data_root)
        try:
            score_obj, _ = evaluation.process_single_item(
                row,
                str(recalc_cat),
                str(recalc_out),
                {},
                category,
                emit_cells=False,
                exclude_datatables=False,
                orig_outputs_dir=str(orig_out),
            )
        except Exception as exc:
            return {
                "passed": False,
                "score": 0.0,
                "detail": {
                    "category": category,
                    "task_id": item_id,
                    "error": "output_eval_failed",
                    "reason": f"{type(exc).__name__}: {str(exc)[:200]}",
                },
            }

        if score_obj.get("graded") is False:
            raise RuntimeError(str(score_obj.get("error_message") or "item not graded"))

        acc = float(score_obj.get("accuracy") or 0.0)
        reg = float(score_obj.get("regression_accuracy") or 0.0)
        mod = float(score_obj.get("modification_accuracy") or 0.0)
        return {
            "passed": bool(acc >= 1.0),
            "score": round(acc, 6),
            "detail": {
                "category": category,
                "task_id": item_id,
                "accuracy": round(acc, 6),
                "regression_accuracy": round(reg, 6),
                "modification_accuracy": round(mod, 6),
                "error_message": str(score_obj.get("error_message") or "")[:300],
            },
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)
