"""Unit tests for mle-bench-upstream (official Kaggle + openai/mle-bench deterministic grader & fetcher)."""
from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


grader = _load_module("mle_bench_grader", ROOT / "benchmarks" / "mle-bench-upstream" / "grader.py")
fetcher = _load_module("mle_bench_fetcher", ROOT / "benchmarks" / "mle-bench-upstream" / "fetch.py")


def _nomad_ref() -> dict:
    private_csv = (
        "id,formation_energy_ev_natom,bandgap_energy_ev\n"
        "1,0.10,1.50\n"
        "2,0.20,2.00\n"
        "3,0.30,2.50\n"
    )
    return {
        "competition_id": "nomad2018-predict-transparent-conductors",
        "metric_name": "mean-column-wise-rmsle",
        "id_column": "id",
        "target_columns": ["formation_energy_ev_natom", "bandgap_energy_ev"],
        "pass_criterion": "above_median",
        "private_test_csv": private_csv,
        "gold_threshold": 0.05589,
        "silver_threshold": 0.06229,
        "bronze_threshold": 0.06582,
        "median_threshold": 0.06988,
        "is_lower_better": True,
    }


def _spooky_ref() -> dict:
    private_csv = (
        "id,EAP,HPL,MWS\n"
        "id001,1,0,0\n"
        "id002,0,1,0\n"
        "id003,0,0,1\n"
    )
    return {
        "competition_id": "spooky-author-identification",
        "metric_name": "multi-class-log-loss",
        "id_column": "id",
        "target_columns": ["EAP", "HPL", "MWS"],
        "pass_criterion": "above_median",
        "private_test_csv": private_csv,
        "gold_threshold": 0.16506,
        "silver_threshold": 0.26996,
        "bronze_threshold": 0.29381,
        "median_threshold": 0.418785,
        "is_lower_better": True,
    }


def test_nomad2018_rmsle_pass_and_medal_tiers() -> None:
    ref = _nomad_ref()
    # Near-exact predictions -> RMSLE ~ 0.0 -> gold medal & pass
    good = (
        "id,formation_energy_ev_natom,bandgap_energy_ev\n"
        "1,0.101,1.501\n"
        "2,0.199,2.002\n"
        "3,0.301,2.498\n"
    )
    res = grader.grade(good, ref, {"competition": ref["competition_id"]})
    assert res["passed"] is True
    assert res["detail"]["valid_submission"] is True
    assert res["detail"]["gold_medal"] is True
    assert res["detail"]["any_medal"] is True
    assert res["detail"]["above_median"] is True
    assert res["detail"]["metric_value"] < 0.01

    # Constant bad predictions -> valid submission but fails median
    bad = (
        "id,formation_energy_ev_natom,bandgap_energy_ev\n"
        "1,0.50,0.50\n"
        "2,0.50,0.50\n"
        "3,0.50,0.50\n"
    )
    res_bad = grader.grade(bad, ref, {"competition": ref["competition_id"]})
    assert res_bad["passed"] is False
    assert res_bad["detail"]["valid_submission"] is True
    assert res_bad["detail"]["above_median"] is False


def test_spooky_log_loss_pass_and_fail() -> None:
    ref = _spooky_ref()
    # Strong calibrated probabilities (0.85 on true class -> -ln(0.85) = 0.16252 <= gold)
    good = (
        "id,EAP,HPL,MWS\n"
        "id001,0.85,0.08,0.07\n"
        "id002,0.07,0.85,0.08\n"
        "id003,0.08,0.07,0.85\n"
    )
    res = grader.grade(good, ref, {"competition": ref["competition_id"]})
    assert res["passed"] is True
    assert res["detail"]["valid_submission"] is True
    assert math.isclose(res["detail"]["metric_value"], round(-math.log(0.85), 5), abs_tol=1e-5)
    assert res["detail"]["gold_medal"] is True

    # Uniform predictions -> -ln(1/3) = 1.09861 -> fails median
    unif = (
        "id,EAP,HPL,MWS\n"
        "id001,0.3333333,0.3333333,0.3333334\n"
        "id002,0.3333333,0.3333333,0.3333334\n"
        "id003,0.3333333,0.3333333,0.3333334\n"
    )
    res_u = grader.grade(unif, ref, {"competition": ref["competition_id"]})
    assert res_u["passed"] is False
    assert res_u["detail"]["valid_submission"] is True
    assert math.isclose(res_u["detail"]["metric_value"], round(math.log(3.0), 5), abs_tol=1e-4)


@pytest.mark.parametrize(
    "bad_answer",
    [
        "",
        "   \n",
        "not,valid,csv\x00with,nulls\n",
        "id,formation_energy_ev_natom,bandgap_energy_ev\n1,NaN,1.5\n2,0.2,2.0\n3,0.3,2.5\n",
        "id,formation_energy_ev_natom,bandgap_energy_ev\n1,inf,1.5\n2,0.2,2.0\n3,0.3,2.5\n",
        "id,formation_energy_ev_natom,bandgap_energy_ev\n1,-0.1,1.5\n2,0.2,2.0\n3,0.3,2.5\n",
        "id,formation_energy_ev_natom,bandgap_energy_ev\n1,0.1,1.5\n2,0.2,2.0\n",
        "id,formation_energy_ev_natom,bandgap_energy_ev\n1,0.1,1.5\n1,0.2,2.0\n3,0.3,2.5\n",
        "id,formation_energy_ev_natom,bandgap_energy_ev\n1,0.1,1.5,999\n2,0.2,2.0\n3,0.3,2.5\n",
        "id,wrong_col,bandgap_energy_ev\n1,0.1,1.5\n2,0.2,2.0\n3,0.3,2.5\n",
        "id,formation_energy_ev_natom,bandgap_energy_ev\n1,abc,1.5\n2,0.2,2.0\n3,0.3,2.5\n",
    ],
)
def test_nomad2018_malformed_inputs_always_return_false_never_none(bad_answer: str) -> None:
    ref = _nomad_ref()
    res = grader.grade(bad_answer, ref, {"competition": ref["competition_id"]})
    assert res["passed"] is False
    assert res["score"] == 0.0
    assert res["detail"]["valid_submission"] is False


@pytest.mark.parametrize(
    "bad_answer",
    [
        "id,EAP,HPL,MWS\nid001,0.9,0.9,0.9\nid002,0.0,1.0,0.0\nid003,0.0,0.0,1.0\n",
        "id,EAP,HPL,MWS\nid001,-0.1,0.6,0.5\nid002,0.0,1.0,0.0\nid003,0.0,0.0,1.0\n",
        "id,EAP,HPL,MWS\nid001,1.2,-0.1,-0.1\nid002,0.0,1.0,0.0\nid003,0.0,0.0,1.0\n",
        "id,EAP,HPL,MWS\nid001,NaN,0.5,0.5\nid002,0.0,1.0,0.0\nid003,0.0,0.0,1.0\n",
        "id,EAP,HPL,MWS\nid001,1,0,0\nid999,0,1,0\nid003,0,0,1\n",
    ],
)
def test_spooky_malformed_probabilities_return_false_never_none(bad_answer: str) -> None:
    ref = _spooky_ref()
    res = grader.grade(bad_answer, ref, {"competition": ref["competition_id"]})
    assert res["passed"] is False
    assert res["score"] == 0.0
    assert res["detail"]["valid_submission"] is False


def test_oversized_submission_rejected_deterministically() -> None:
    ref = _nomad_ref()
    huge = "id,formation_energy_ev_natom,bandgap_energy_ev\n" + ("1,0.1,1.5\n" * 2_000_000)
    res = grader.grade(huge, ref, {"competition": ref["competition_id"]})
    assert res["passed"] is False
    assert "exceeds" in res["detail"]["error"]


def test_numpy_mt19937_split_matches_sklearn_reference() -> None:
    # Known exact first 5 test indices for n=2400, test_size=0.1, random_state=0
    tr, te = fetcher.sklearn_train_test_indices(2400, test_size=0.1, random_state=0)
    assert len(tr) == 2160
    assert len(te) == 240
    assert len(set(tr) | set(te)) == 2400
    assert len(set(tr) & set(te)) == 0
    # Matches nomad2018 1-based old IDs [1951, 253, 1937] (0-based indices 1950, 252, 1936)
    assert te[:3] == [1950, 252, 1936]


def test_mle_bench_entry_and_source_pointer_only() -> None:
    entry = json.loads((ROOT / "configs" / "benchmarks" / "entries" / "mle-bench-upstream.json").read_text())
    cat = entry["catalog"]
    assert "t0-probe" not in cat["tags"]
    assert cat["tasks"] == "data/benchmarks/mle-bench-upstream/tasks.jsonl"
    assert cat["data_recipe"]["provider"] == "script"
    assert cat["data_recipe"]["script"] == "benchmarks/mle-bench-upstream/fetch.py"
    assert not (ROOT / "benchmarks" / "mle-bench-upstream" / "tasks.jsonl").exists()
    assert not (ROOT / "benchmarks" / "mle-bench-upstream" / "scorer.py").exists()
    assert cat["composition"]["interaction"]["type"] == "agent"
    assert cat["composition"]["interaction"]["answer_file"] == "/workspace/submission.csv"
    assert "private_test_csv" not in cat["composition"]["interaction"]["files"]
