"""BioML-bench ProteinGym DMS grader (science-machine/biomlbench).

Evaluates a candidate Python fitness prediction script on the official
`proteingym-dms/TNKS2_HUMAN_Tsuboyama_2023_5JRT` deep mutational scanning assay
(ProteinGym v1.3, Zenodo record 15293562), using the official `fold_random_5`
cross-validation split (fold 0 held out as validation, folds 1-4 as training).

Metric: exact Spearman rank correlation (tie-averaged ranks, matching
`scipy.stats.spearmanr` used in `biomlbench/tasks/proteingym-dms/.../grade.py`).

Security model:
  Candidate code NEVER executes inside the grader process. The parent writes ONLY
  `train.csv` (`id,mutant,mutated_sequence,DMS_score`) and `val_sequences.csv`
  (`id,mutant,mutated_sequence` — NO fitness labels) into a fresh temporary
  working directory and runs `solution.py` in an isolated child subprocess
  (`sys.executable -I`, `close_fds=True`, minimal env, hard timeout). Held-out
  validation fitness scores remain strictly in parent memory and are never
  written to disk.
"""
from __future__ import annotations

import csv
import io
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np


def _average_ranks(values: np.ndarray) -> np.ndarray:
    n = len(values)
    order = np.argsort(values, kind="mergesort")
    sorted_vals = values[order]
    ranks = np.empty(n, dtype=np.float64)
    i = 0
    while i < n:
        j = i
        while j + 1 < n and sorted_vals[j + 1] == sorted_vals[i]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        ranks[order[i : j + 1]] = avg_rank
        i = j + 1
    return ranks


def _spearman(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    rt = _average_ranks(y_true)
    rp = _average_ranks(y_pred)
    rt -= rt.mean()
    rp -= rp.mean()
    denom = float(np.linalg.norm(rt) * np.linalg.norm(rp))
    if denom <= 0.0:
        return 0.0
    return float(np.dot(rt, rp) / denom)


def grade(answer: str, reference: dict, task: dict) -> dict:
    if not isinstance(answer, str) or not answer.strip():
        return {"passed": False, "score": 0.0, "detail": {"error": "empty candidate code"}}

    raw_csv = reference.get("dataset_csv")
    if not isinstance(raw_csv, str) or not raw_csv.strip():
        raise ValueError("reference.dataset_csv is missing")

    rows = list(csv.DictReader(io.StringIO(raw_csv)))
    if len(rows) < 50:
        raise ValueError(f"unexpectedly small dataset_csv ({len(rows)} rows)")

    fold_col = str(reference.get("fold_column", "fold_random_5"))
    val_fold = int(reference.get("val_fold", 0))
    min_spearman = float(reference.get("min_spearman", 0.60))
    sub_timeout = int(reference.get("sub_timeout", 30))

    train_rows = []
    val_rows = []
    for idx, r in enumerate(rows):
        rec = {
            "id": str(idx),
            "mutant": r["mutant"],
            "mutated_sequence": r["mutated_sequence"],
            "DMS_score": r["DMS_score"],
        }
        if int(r[fold_col]) == val_fold:
            val_rows.append(rec)
        else:
            train_rows.append(rec)

    if not train_rows or not val_rows:
        raise ValueError(f"empty split for {fold_col}=={val_fold}")

    # Held-out validation fitness scores stay strictly in parent memory.
    val_fitness: dict[str, float] = {r["id"]: float(r["DMS_score"]) for r in val_rows}

    with tempfile.TemporaryDirectory(prefix="bioml-dms-") as td:
        work_dir = Path(td)
        with (work_dir / "train.csv").open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["id", "mutant", "mutated_sequence", "DMS_score"])
            w.writeheader()
            for r in train_rows:
                w.writerow(r)

        with (work_dir / "val_sequences.csv").open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["id", "mutant", "mutated_sequence"])
            w.writeheader()
            for r in val_rows:
                w.writerow({k: r[k] for k in ("id", "mutant", "mutated_sequence")})

        sol_path = work_dir / "solution.py"
        sol_path.write_text(answer, encoding="utf-8")

        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(sol_path)],
                cwd=str(work_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=sub_timeout,
                close_fds=True,
            )
        except subprocess.TimeoutExpired:
            return {"passed": False, "score": 0.0, "detail": {"error": f"candidate timed out after {sub_timeout}s"}}

        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "")[-400:].strip()
            return {
                "passed": False,
                "score": 0.0,
                "detail": {"error": f"candidate exited {proc.returncode}: {err_tail}"},
            }

        pred_path = work_dir / "predictions.csv"
        if not pred_path.is_file() or pred_path.is_symlink():
            return {"passed": False, "score": 0.0, "detail": {"error": "predictions.csv not written"}}

        try:
            pred_rows = list(csv.DictReader(io.StringIO(pred_path.read_text(encoding="utf-8"))))
        except Exception as exc:
            return {"passed": False, "score": 0.0, "detail": {"error": f"failed to parse predictions.csv: {exc}"}}

    if not pred_rows or not {"id", "predicted_fitness"}.issubset(set(pred_rows[0].keys())):
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"error": "predictions.csv must have columns ['id', 'predicted_fitness']"},
        }

    if len(pred_rows) != len(val_fitness):
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"error": f"expected {len(val_fitness)} prediction rows, got {len(pred_rows)}"},
        }

    preds: dict[str, float] = {}
    for r in pred_rows:
        rid = str(r["id"]).strip()
        if rid in preds or rid not in val_fitness:
            return {"passed": False, "score": 0.0, "detail": {"error": f"invalid or duplicate id {rid!r}"}}
        try:
            val = float(r["predicted_fitness"])
        except (TypeError, ValueError):
            return {"passed": False, "score": 0.0, "detail": {"error": f"non-numeric prediction for id {rid!r}"}}
        if not math.isfinite(val):
            return {"passed": False, "score": 0.0, "detail": {"error": f"non-finite prediction for id {rid!r}"}}
        preds[rid] = val

    ids = sorted(val_fitness.keys(), key=int)
    yt = np.array([val_fitness[i] for i in ids], dtype=np.float64)
    yp = np.array([preds[i] for i in ids], dtype=np.float64)
    rho = _spearman(yt, yp)
    passed = rho >= min_spearman
    score = round(max(0.0, min(1.0, rho)), 6)
    return {
        "passed": passed,
        "score": score,
        "detail": {
            "spearman": round(rho, 6),
            "min_spearman": min_spearman,
            "fold_column": fold_col,
            "val_fold": val_fold,
            "n_train": len(train_rows),
            "n_val": len(val_rows),
        },
    }
