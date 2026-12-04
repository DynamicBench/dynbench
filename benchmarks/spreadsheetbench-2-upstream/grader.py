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
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any


def _decode_xlsx_b64(raw: str) -> bytes | None:
    if not isinstance(raw, str):
        return None
    cleaned = "".join(raw.split())
    if not cleaned:
        return None
    try:
        data = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(data) < 64 or not data.startswith(b"PK"):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            names = set(zf.namelist())
            if "[Content_Types].xml" not in names or not any(n.startswith("xl/") for n in names):
                return None
    except zipfile.BadZipFile:
        return None
    return data


def grade(answer: str, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    out_bytes = _decode_xlsx_b64(answer)
    if out_bytes is None:
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"error": "invalid_or_missing_xlsx"},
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
        orig_cat = orig_data_root / category
        recalc_cat = work / "recalc_data" / category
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
        orig_in_path = orig_cat / sp_rel
        orig_gold_path = orig_cat / gp_rel
        orig_in_path.parent.mkdir(parents=True, exist_ok=True)
        orig_gold_path.parent.mkdir(parents=True, exist_ok=True)
        orig_in_path.write_bytes(in_bytes)
        orig_gold_path.write_bytes(gold_bytes)
        (orig_cat / "dataset.json").write_text(json.dumps([row]), encoding="utf-8")

        orig_out_path = orig_out / f"{item_id}_output.xlsx"
        orig_out_path.write_bytes(out_bytes)

        # Stage recalc copies (recalculated symmetrically with the exact same LibreOffice 26.8.1.1 engine)
        recalc_in_path = recalc_cat / sp_rel
        recalc_gold_path = recalc_cat / gp_rel
        recalc_in_path.parent.mkdir(parents=True, exist_ok=True)
        recalc_gold_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(orig_in_path, recalc_in_path)
        shutil.copy2(orig_gold_path, recalc_gold_path)
        (recalc_cat / "dataset.json").write_text(json.dumps([row]), encoding="utf-8")

        recalc_out_path = recalc_out / f"{item_id}_output.xlsx"
        shutil.copy2(orig_out_path, recalc_out_path)

        os.environ["SSB_RECALC_IN_IMAGE"] = "1"
        os.environ["SSB_UNO_PROFILE"] = str(lo_profile)
        os.environ["HOME"] = str(lo_home)
        os.environ["SSB_DATA_ROOT"] = str(orig_data_root)

        eval_dir = "/opt/ssb2_eval"
        if eval_dir not in sys.path:
            sys.path.insert(0, eval_dir)
        import evaluation  # type: ignore
        import recalc  # type: ignore

        paths_to_recalc = [str(recalc_in_path), str(recalc_gold_path), str(recalc_out_path)]
        failed = set(os.path.normpath(p) for p in recalc.recalc_files_inplace(paths_to_recalc, "libreoffice"))

        if os.path.normpath(str(recalc_in_path)) in failed or os.path.normpath(str(recalc_gold_path)) in failed:
            raise RuntimeError(f"LibreOffice recalc failed on dataset workbook for {category}/{item_id}")

        if os.path.normpath(str(recalc_out_path)) in failed:
            return {
                "passed": False,
                "score": 0.0,
                "detail": {
                    "category": category,
                    "task_id": item_id,
                    "error": "output_recalc_failed",
                },
            }

        evaluation.DATA_ROOT = str(orig_data_root)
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
