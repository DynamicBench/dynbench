"""MLE-bench Nomad2018 Transparent Conductors grader (openai/mle-bench).

Runs a candidate Python training/inference script in an isolated child subprocess
on the genuine Kaggle `nomad2018-predict-transparent-conductors` dataset, split
90/10 (`random_state=0`, matching `mlebench/competitions/nomad2018-predict-transparent-conductors/prepare.py`).

Metric: official mean column-wise RMSLE on `formation_energy_ev_natom` and
`bandgap_energy_ev` (matching `mlebench/competitions/nomad2018-predict-transparent-conductors/grade.py`).

Security model:
  Candidate code NEVER executes inside the grader process. The parent writes ONLY
  `train.csv` and `val_features.csv` (without target columns) into a fresh
  temporary working directory and executes `solution.py` in an isolated child
  subprocess (`sys.executable -I`, `close_fds=True`, minimal env, hard timeout).
  Held-out validation labels remain strictly in parent memory and are never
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

FEATURE_COLS = [
    "id",
    "spacegroup",
    "number_of_total_atoms",
    "percent_atom_al",
    "percent_atom_ga",
    "percent_atom_in",
    "lattice_vector_1_ang",
    "lattice_vector_2_ang",
    "lattice_vector_3_ang",
    "lattice_angle_alpha_degree",
    "lattice_angle_beta_degree",
    "lattice_angle_gamma_degree",
]
TARGET_COLS = ["formation_energy_ev_natom", "bandgap_energy_ev"]


def _rmsle(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    return float(np.sqrt(np.mean((np.log1p(y_pred) - np.log1p(y_true)) ** 2)))


def grade(answer: str, reference: dict, task: dict) -> dict:
    if not isinstance(answer, str) or not answer.strip():
        return {"passed": False, "score": 0.0, "detail": {"error": "empty candidate code"}}

    raw_csv = reference.get("dataset_csv")
    if not isinstance(raw_csv, str) or not raw_csv.strip():
        raise ValueError("reference.dataset_csv is missing")

    rows = list(csv.DictReader(io.StringIO(raw_csv)))
    if len(rows) < 100:
        raise ValueError(f"unexpectedly small dataset_csv ({len(rows)} rows)")

    seed = int(reference.get("split_seed", 0))
    val_frac = float(reference.get("val_fraction", 0.1))
    max_rmsle = float(reference.get("max_rmsle", 0.095))
    sub_timeout = int(reference.get("sub_timeout", 30))

    rng = np.random.default_rng(seed)
    perm = rng.permutation(len(rows))
    n_val = max(1, int(round(val_frac * len(rows))))
    val_indices = set(perm[:n_val].tolist())
    train_rows = [r for i, r in enumerate(rows) if i not in val_indices]
    val_rows = [r for i, r in enumerate(rows) if i in val_indices]

    # Held-out labels stay strictly in parent memory (never written to disk).
    val_labels: dict[str, tuple[float, float]] = {
        str(r["id"]): (float(r[TARGET_COLS[0]]), float(r[TARGET_COLS[1]])) for r in val_rows
    }

    with tempfile.TemporaryDirectory(prefix="mle-nomad-") as td:
        work_dir = Path(td)
        with (work_dir / "train.csv").open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FEATURE_COLS + TARGET_COLS)
            w.writeheader()
            for r in train_rows:
                w.writerow({k: r[k] for k in FEATURE_COLS + TARGET_COLS})

        with (work_dir / "val_features.csv").open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FEATURE_COLS)
            w.writeheader()
            for r in val_rows:
                w.writerow({k: r[k] for k in FEATURE_COLS})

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

        sub_path = work_dir / "submission.csv"
        if not sub_path.is_file() or sub_path.is_symlink():
            return {"passed": False, "score": 0.0, "detail": {"error": "submission.csv not written"}}

        try:
            sub_rows = list(csv.DictReader(io.StringIO(sub_path.read_text(encoding="utf-8"))))
        except Exception as exc:
            return {"passed": False, "score": 0.0, "detail": {"error": f"failed to parse submission.csv: {exc}"}}

    required = {"id", TARGET_COLS[0], TARGET_COLS[1]}
    if not sub_rows or not required.issubset(set(sub_rows[0].keys())):
        return {"passed": False, "score": 0.0, "detail": {"error": f"submission.csv must have columns {sorted(required)}"}}

    if len(sub_rows) != len(val_labels):
        return {
            "passed": False,
            "score": 0.0,
            "detail": {"error": f"expected {len(val_labels)} submission rows, got {len(sub_rows)}"},
        }

    preds: dict[str, tuple[float, float]] = {}
    for r in sub_rows:
        rid = str(r["id"]).strip()
        if rid in preds or rid not in val_labels:
            return {"passed": False, "score": 0.0, "detail": {"error": f"invalid or duplicate id {rid!r}"}}
        try:
            p0 = float(r[TARGET_COLS[0]])
            p1 = float(r[TARGET_COLS[1]])
        except (TypeError, ValueError):
            return {"passed": False, "score": 0.0, "detail": {"error": f"non-numeric prediction for id {rid!r}"}}
        if not (math.isfinite(p0) and math.isfinite(p1)) or p0 < 0.0 or p1 < 0.0:
            return {"passed": False, "score": 0.0, "detail": {"error": f"non-finite or negative prediction for id {rid!r}"}}
        preds[rid] = (p0, p1)

    ids = sorted(val_labels.keys(), key=int)
    yt = np.array([val_labels[i] for i in ids], dtype=np.float64)
    yp = np.array([preds[i] for i in ids], dtype=np.float64)
    e_form = _rmsle(yt[:, 0], yp[:, 0])
    e_gap = _rmsle(yt[:, 1], yp[:, 1])
    mean_rmsle = 0.5 * (e_form + e_gap)
    passed = mean_rmsle <= max_rmsle
    # Smooth higher-is-better score in [0, 1] anchored at max(0, 1 - mean_rmsle)
    score = round(max(0.0, min(1.0, 1.0 - mean_rmsle)), 6)
    return {
        "passed": passed,
        "score": score,
        "detail": {
            "mean_rmsle": round(mean_rmsle, 6),
            "formation_rmsle": round(e_form, 6),
            "bandgap_rmsle": round(e_gap, 6),
            "max_rmsle": max_rmsle,
            "n_train": len(train_rows),
            "n_val": len(val_rows),
        },
    }
