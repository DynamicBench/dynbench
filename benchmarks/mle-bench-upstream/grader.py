"""Official MLE-Bench deterministic submission grader (openai/mle-bench@507f92e1).

Runs inside a fresh ``--network none --read-only`` ``script-grader/v1`` container
(unprivileged uid 52003, NumPy image) and NEVER executes untrusted candidate code.

Grades a candidate CSV submission against the private held-out answers prepared
identically to ``openai/mle-bench`` ``prepare.py`` and ranks the resulting metric
against the pinned official Kaggle ``leaderboard.csv`` thresholds (matching
``mlebench/grade.py`` and ``mlebench/grade_helpers.py``).

Supported official competition metrics:
- ``mean-column-wise-rmsle`` (``nomad2018-predict-transparent-conductors``)
- ``multi-class-log-loss`` (``spooky-author-identification``, etc.)

Security & anti-cheat guarantees:
- Candidate CSV is parsed strictly as untrusted data with size, row-count, UTF-8,
  NUL-byte, header, duplicate-ID, missing-ID, finite-float, non-negativity, and
  probability-simplex validation.
- Any malformed candidate submission deterministically returns
  ``{"passed": False, "score": 0.0, "detail": {"valid_submission": False, ...}}``
  — never ``passed: None`` / ``grader_error``.
"""
from __future__ import annotations

import csv
import io
import math
from typing import Any

import numpy as np

MAX_SUBMISSION_BYTES = 16 * 1024 * 1024  # 16 MiB hard cap
MAX_SUBMISSION_ROWS = 200_000
PROB_SUM_ATOL = 1e-6  # Matches mlebench/competitions/*/grade.py


def _fail(reason: str, *, competition: str = "", extra: dict[str, Any] | None = None) -> dict[str, Any]:
    detail: dict[str, Any] = {
        "competition_id": competition,
        "valid_submission": False,
        "any_medal": False,
        "gold_medal": False,
        "silver_medal": False,
        "bronze_medal": False,
        "above_median": False,
        "error": reason,
    }
    if extra:
        detail.update(extra)
    return {"passed": False, "score": 0.0, "detail": detail}


def _parse_csv_rows(raw: str, *, max_rows: int) -> tuple[list[str], list[dict[str, str]]] | tuple[None, str]:
    if not isinstance(raw, str):
        return None, "submission is not a string"
    encoded_len = len(raw.encode("utf-8", errors="replace"))
    if encoded_len == 0 or not raw.strip():
        return None, "empty submission"
    if encoded_len > MAX_SUBMISSION_BYTES:
        return None, f"submission exceeds {MAX_SUBMISSION_BYTES} bytes"
    if "\x00" in raw:
        return None, "submission contains NUL byte"

    try:
        reader = csv.DictReader(io.StringIO(raw))
        fieldnames = list(reader.fieldnames or [])
        if not fieldnames or any(not isinstance(f, str) or not f.strip() for f in fieldnames):
            return None, "missing or invalid CSV header"
        if len(set(fieldnames)) != len(fieldnames):
            return None, "duplicate column names in CSV header"
        rows: list[dict[str, str]] = []
        for idx, row in enumerate(reader, start=1):
            if idx > max_rows:
                return None, f"submission exceeds row limit ({max_rows})"
            if None in row:
                return None, f"row {idx} has extra columns beyond header"
            if any(row.get(col) is None for col in fieldnames):
                return None, f"row {idx} has fewer columns than header"
            rows.append({k: str(v) for k, v in row.items()})
    except (csv.Error, ValueError, TypeError) as exc:
        return None, f"CSV parse error: {type(exc).__name__}"
    return fieldnames, rows


def _rank_score(
    metric_value: float,
    *,
    gold_threshold: float,
    silver_threshold: float,
    bronze_threshold: float,
    median_threshold: float,
    is_lower_better: bool,
) -> dict[str, Any]:
    """Exact port of ``mlebench/grade_helpers.py:Grader.rank_score``."""
    if is_lower_better:
        gold = metric_value <= gold_threshold
        silver = (metric_value <= silver_threshold) and not gold
        bronze = (metric_value <= bronze_threshold) and not gold and not silver
        above_median = metric_value <= median_threshold
    else:
        gold = metric_value >= gold_threshold
        silver = (metric_value >= silver_threshold) and not gold
        bronze = (metric_value >= bronze_threshold) and not gold and not silver
        above_median = metric_value >= median_threshold
    return {
        "gold_medal": bool(gold),
        "silver_medal": bool(silver),
        "bronze_medal": bool(bronze),
        "any_medal": bool(gold or silver or bronze),
        "above_median": bool(above_median),
        "gold_threshold": float(gold_threshold),
        "silver_threshold": float(silver_threshold),
        "bronze_threshold": float(bronze_threshold),
        "median_threshold": float(median_threshold),
        "is_lower_better": bool(is_lower_better),
    }


def _compute_mean_column_wise_rmsle(
    sub_rows: list[dict[str, str]],
    ans_rows: list[dict[str, str]],
    id_col: str,
    target_cols: list[str],
) -> tuple[float | None, str | None, dict[str, float]]:
    answers: dict[str, list[float]] = {}
    for row in ans_rows:
        rid = str(row[id_col]).strip()
        answers[rid] = [float(row[c]) for c in target_cols]

    if len(sub_rows) != len(answers):
        return None, f"expected {len(answers)} rows, got {len(sub_rows)}", {}

    preds: dict[str, list[float]] = {}
    for idx, row in enumerate(sub_rows, start=1):
        rid = str(row[id_col]).strip()
        if rid in preds or rid not in answers:
            return None, f"invalid or duplicate id {rid!r} at row {idx}", {}
        vals: list[float] = []
        for col in target_cols:
            try:
                v = float(row[col])
            except (TypeError, ValueError):
                return None, f"non-numeric value in column {col!r} for id {rid!r}", {}
            if not math.isfinite(v):
                return None, f"non-finite value in column {col!r} for id {rid!r}", {}
            if v < 0.0:
                return None, f"negative value {v} in column {col!r} for id {rid!r} (RMSLE requires >= 0)", {}
            vals.append(v)
        preds[rid] = vals

    ordered_ids = sorted(answers.keys(), key=lambda x: (0, int(x)) if x.isdigit() else (1, x))
    yt = np.array([answers[i] for i in ordered_ids], dtype=np.float64)
    yp = np.array([preds[i] for i in ordered_ids], dtype=np.float64)
    per_col: dict[str, float] = {}
    rmsles: list[float] = []
    for j, col in enumerate(target_cols):
        err = float(np.sqrt(np.mean((np.log1p(yp[:, j]) - np.log1p(yt[:, j])) ** 2)))
        per_col[col] = round(err, 6)
        rmsles.append(err)
    return float(np.mean(rmsles)), None, per_col


def _compute_multi_class_log_loss(
    sub_rows: list[dict[str, str]],
    ans_rows: list[dict[str, str]],
    id_col: str,
    class_cols: list[str],
) -> tuple[float | None, str | None, dict[str, float]]:
    answers: dict[str, list[float]] = {}
    for row in ans_rows:
        rid = str(row[id_col]).strip()
        answers[rid] = [float(row[c]) for c in class_cols]

    if len(sub_rows) != len(answers):
        return None, f"expected {len(answers)} rows, got {len(sub_rows)}", {}

    preds: dict[str, list[float]] = {}
    for idx, row in enumerate(sub_rows, start=1):
        rid = str(row[id_col]).strip()
        if rid in preds or rid not in answers:
            return None, f"invalid or duplicate id {rid!r} at row {idx}", {}
        probs: list[float] = []
        for col in class_cols:
            try:
                v = float(row[col])
            except (TypeError, ValueError):
                return None, f"non-numeric probability in column {col!r} for id {rid!r}", {}
            if not math.isfinite(v):
                return None, f"non-finite probability in column {col!r} for id {rid!r}", {}
            if v < 0.0 or v > 1.0:
                return None, f"probability {v} outside [0, 1] in column {col!r} for id {rid!r}", {}
            probs.append(v)
        row_sum = sum(probs)
        if not math.isclose(row_sum, 1.0, rel_tol=0.0, abs_tol=PROB_SUM_ATOL):
            return None, f"probabilities for id {rid!r} sum to {row_sum:.8f} (must sum to 1 within {PROB_SUM_ATOL})", {}
        preds[rid] = probs

    ordered_ids = sorted(answers.keys())
    yt = np.array([answers[i] for i in ordered_ids], dtype=np.float64)
    yp = np.array([preds[i] for i in ordered_ids], dtype=np.float64)
    # Match sklearn.metrics.log_loss(y_true, y_pred) exact clipping & row normalization
    eps = float(np.finfo(np.float64).eps)
    yp = np.clip(yp, eps, 1.0 - eps)
    yp = yp / yp.sum(axis=1, keepdims=True)
    ll = float(-np.mean(np.sum(yt * np.log(yp), axis=1)))
    if not math.isfinite(ll):
        return None, "computed log_loss is non-finite", {}
    return ll, None, {"n_classes": float(len(class_cols))}


def grade(answer: str, reference: dict, task: dict) -> dict:
    competition = str(reference.get("competition_id") or task.get("competition") or "")
    metric_name = str(reference.get("metric_name") or "")
    id_col = str(reference.get("id_column") or "id")
    target_cols = list(reference.get("target_columns") or [])
    answers_csv = reference.get("private_test_csv")
    pass_criterion = str(reference.get("pass_criterion") or "above_median")

    if not isinstance(answers_csv, str) or not answers_csv.strip():
        raise ValueError(f"{competition}: missing reference.private_test_csv")
    if not target_cols:
        raise ValueError(f"{competition}: missing reference.target_columns")

    ans_cols, ans_rows = _parse_csv_rows(answers_csv, max_rows=MAX_SUBMISSION_ROWS)
    if ans_cols is None or not isinstance(ans_rows, list) or not ans_rows:
        raise ValueError(f"{competition}: corrupt reference.private_test_csv: {ans_rows}")

    try:
        sub_cols, sub_rows_or_err = _parse_csv_rows(answer, max_rows=max(len(ans_rows) + 16, 1000))
        if sub_cols is None or not isinstance(sub_rows_or_err, list):
            return _fail(str(sub_rows_or_err), competition=competition)
        sub_rows = sub_rows_or_err

        expected_cols = [id_col, *target_cols]
        if set(expected_cols) != set(sub_cols):
            return _fail(
                f"submission columns {sub_cols!r} do not match expected {expected_cols!r}",
                competition=competition,
            )

        if metric_name == "mean-column-wise-rmsle":
            raw_metric, err, metric_extra = _compute_mean_column_wise_rmsle(sub_rows, ans_rows, id_col, target_cols)
        elif metric_name == "multi-class-log-loss":
            raw_metric, err, metric_extra = _compute_multi_class_log_loss(sub_rows, ans_rows, id_col, target_cols)
        else:
            raise ValueError(f"unsupported mle-bench metric_name: {metric_name!r}")

        if err is not None or raw_metric is None:
            return _fail(err or "metric evaluation failed", competition=competition)

        # Official mlebench/grade_helpers.py rounds competition scores to 5 decimal places.
        rounded_metric = round(float(raw_metric), 5)
        rank = _rank_score(
            rounded_metric,
            gold_threshold=float(reference["gold_threshold"]),
            silver_threshold=float(reference["silver_threshold"]),
            bronze_threshold=float(reference["bronze_threshold"]),
            median_threshold=float(reference["median_threshold"]),
            is_lower_better=bool(reference.get("is_lower_better", True)),
        )

        if pass_criterion == "any_medal":
            passed = bool(rank["any_medal"])
        elif pass_criterion == "above_median":
            passed = bool(rank["above_median"])
        else:
            raise ValueError(f"unsupported pass_criterion: {pass_criterion!r}")

        # Smooth higher-is-better normalized score in [0, 1] anchored at official median/gold.
        if rank["is_lower_better"]:
            norm_score = round(max(0.0, min(1.0, 1.0 / (1.0 + max(0.0, rounded_metric)))), 6)
        else:
            norm_score = round(max(0.0, min(1.0, rounded_metric)), 6)

        return {
            "passed": passed,
            "score": norm_score,
            "detail": {
                "competition_id": competition,
                "metric_name": metric_name,
                "metric_value": rounded_metric,
                "valid_submission": True,
                "pass_criterion": pass_criterion,
                "n_test_rows": len(ans_rows),
                **rank,
                **metric_extra,
            },
        }
    except ValueError:
        raise
    except Exception as exc:
        return _fail(f"malformed submission: {type(exc).__name__}: {str(exc)[:200]}", competition=competition)
