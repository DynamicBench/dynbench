"""Tests for scripts/sota/run_cascade.py dual-gate admission and dynamic quota circuit breaker."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "sota" / "run_cascade.py"


def _load_cascade_module():
    spec = importlib.util.spec_from_file_location("run_cascade_mod", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["run_cascade_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


rc = _load_cascade_module()


def _write_models_toml(path: Path) -> Path:
    path.write_text(
        """schema_version = 1

[[models]]
config_id = "muse-spark"
model_name = "muse-web/muse-spark"
protocol = "openai_compatible"
url = "https://vps.azilychen.site/magpie/v1"
key_env = "MAGPIE_API_KEY"

[[models]]
config_id = "gpt-6.1-terra"
model_name = "codex/gpt-6.1-terra"
protocol = "openai_compatible"
url = "https://vps.azilychen.site/magpie/v1"
key_env = "MAGPIE_API_KEY"

[[models]]
config_id = "gemini-4-hydrogen"
model_name = "agy-cli/gemini-4-hydrogen"
protocol = "openai_compatible"
url = "https://vps.azilychen.site/magpie/v1"
key_env = "MAGPIE_API_KEY"

[[models]]
config_id = "kimi-k3.1-pro"
model_name = "kimi/k3.1-pro"
protocol = "openai_compatible"
url = "https://vps.azilychen.site/magpie/v1"
key_env = "MAGPIE_API_KEY"

[[models]]
config_id = "gemini-4-neon"
model_name = "agy-cli/gemini-4-neon"
protocol = "openai_compatible"
url = "https://vps.azilychen.site/magpie/v1"
key_env = "MAGPIE_API_KEY"

[[models]]
config_id = "gpt-6.2-astra"
model_name = "codex/gpt-6.2-astra"
protocol = "openai_compatible"
url = "https://vps.azilychen.site/magpie/v1"
key_env = "MAGPIE_API_KEY"
""",
        encoding="utf-8",
    )
    return path


def _make_quotas(
    *,
    muse_rem: float = 95.0,
    codex_5x_7d: float = 99.0,
    codex_25x_used: float = 5.0,
    codex_25x_rem: float = 95.0,
    codex_25x_served: str = "2026-12-03T03:34:53Z",
    agy_5h: float = 90.0,
    agy_7d: float = 60.0,
    kimi_5h: float = 99.0,
    kimi_7d: float = 99.0,
    deepseek_bal: str = "¥36.79",
) -> list[dict]:
    return [
        {
            "provider": "muse-web",
            "user": "API key …02da",
            "windows": [
                {"name": "免费版", "used": 100.0 - muse_rem, "remaining": muse_rem},
                {"name": "额外额度", "used": 5.0, "remaining": 95.0},
            ],
        },
        {
            "provider": "codex",
            "user": "ozyuri529@gmail.com",
            "alias": "5x ls成品2",
            "windows": [
                {"name": "7 days", "used": 100.0 - codex_5x_7d, "remaining": codex_5x_7d},
                {"name": "Image generation", "used": 0, "remaining": 100, "text": True, "lane": "images"},
            ],
            "lastServedAt": "2026-12-03T08:57:01Z",
        },
        {
            "provider": "codex",
            "user": "yazwzay@gmail.com",
            "alias": "25x Self",
            "windows": [
                {"name": "7 days", "used": codex_25x_used, "remaining": codex_25x_rem},
                {"name": "Image generation", "used": 0, "remaining": 100, "text": True, "lane": "images"},
            ],
            "lastServedAt": codex_25x_served,
        },
        {
            "provider": "agy-cli",
            "user": "phippinbagron@gmail.com",
            "windows": [
                {"name": "Gemini · 5 hours", "used": 100.0 - agy_5h, "remaining": agy_5h},
                {"name": "Gemini · 7 days", "used": 100.0 - agy_7d, "remaining": agy_7d},
            ],
        },
        {
            "provider": "kimi",
            "name": "Kimi Code",
            "windows": [
                {"name": "5 hours", "used": 100.0 - kimi_5h, "remaining": kimi_5h},
                {"name": "7 days", "used": 100.0 - kimi_7d, "remaining": kimi_7d},
            ],
        },
        {
            "provider": "deepseek",
            "name": "DeepSeek",
            "kind": "balance",
            "windows": [],
            "balance": deepseek_bal,
        },
    ]


def _make_fake_runner(stage_rows_by_model: dict[str, list[dict]], executed_models: list[str]):
    """Simulate `dynbench bench run` and `dynbench sota cascade` using real `cascade_filter`."""
    from dynbench.selection.cascade import cascade_filter

    def fake_run(cmd: list[str], *, allow_exit_codes: tuple[int, ...] = (0,)) -> int:
        if "bench" in cmd and "run" in cmd:
            model_id = cmd[cmd.index("--models") + 1]
            journal = Path(cmd[cmd.index("--journal") + 1])
            task_filter = Path(cmd[cmd.index("--task-filter") + 1]) if "--task-filter" in cmd else None
            allowed: set[tuple[str, str]] | None = None
            if task_filter is not None and task_filter.is_file():
                fdoc = json.loads(task_filter.read_text(encoding="utf-8"))
                allowed = {
                    (bid, tid)
                    for bid, tids in (fdoc.get("only_tasks") or {}).items()
                    for tid in tids
                }
            executed_models.append(model_id)
            rows = stage_rows_by_model.get(model_id, [])
            if allowed is not None:
                rows = [r for r in rows if (r["benchmark_id"], r["task_id"]) in allowed]
            journal.write_text(
                "".join(json.dumps(r) + "\n" for r in rows),
                encoding="utf-8",
            )
            return 1 if any(r.get("passed") is None for r in rows) else 0
        if "sota" in cmd and "cascade" in cmd:
            journal = Path(cmd[cmd.index("--journal") + 1])
            model_id = cmd[cmd.index("--models") + 1]
            out_path = Path(cmd[cmd.index("--output") + 1])
            rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]
            plan = cascade_filter(rows, models=[model_id])
            out_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
            return 0
        if "sota" in cmd and "align-sample" in cmd:
            out_path = Path(cmd[cmd.index("--output") + 1])
            out_path.write_text(json.dumps({"schema": "dynbench-fail-alignment-sample/v1"}) + "\n", encoding="utf-8")
            return 0
        raise AssertionError(f"Unexpected command: {cmd}")

    return fake_run


def test_dual_gate_filtering_admits_only_both_scored_fail(tmp_path: Path):
    cfg = _write_models_toml(tmp_path / "models.toml")
    out_dir = tmp_path / "out"

    def row(m: str, tid: str, passed, *, trunc: bool = False) -> dict:
        return {
            "benchmark_id": "bench-a",
            "task_id": tid,
            "model_config_id": m,
            "attempt": 0,
            "passed": passed,
            "output_truncated": trunc,
        }

    tasks = ["t_both_fail", "t_pass_g1", "t_pass_g2", "t_unscored_g1", "t_unscored_g2", "t_trunc_g2"]
    stage_rows = {
        "muse-spark": [row("muse-spark", t, False) for t in tasks],
        "gemini-4-neon": [
            row("gemini-4-neon", "t_both_fail", False),
            row("gemini-4-neon", "t_pass_g1", True),
            row("gemini-4-neon", "t_pass_g2", False),
            row("gemini-4-neon", "t_unscored_g1", None),
            row("gemini-4-neon", "t_unscored_g2", False),
            row("gemini-4-neon", "t_trunc_g2", False),
        ],
        "gpt-6.2-astra": [
            row("gpt-6.2-astra", "t_both_fail", False),
            row("gpt-6.2-astra", "t_pass_g2", True),
            row("gpt-6.2-astra", "t_unscored_g1", False),
            row("gpt-6.2-astra", "t_unscored_g2", None),
            row("gpt-6.2-astra", "t_trunc_g2", False, trunc=True),
        ],
    }
    executed: list[str] = []
    with mock.patch.object(rc, "_run", side_effect=_make_fake_runner(stage_rows, executed)):
        code = rc.main([
            "--config", str(cfg),
            "--stages", "muse-spark:3,gemini-4-neon:1,gpt-6.2-astra:1",
            "--select", "bench-a",
            "--out-dir", str(out_dir),
        ])

    assert code == 0
    assert executed == ["muse-spark", "gemini-4-neon", "gpt-6.2-astra"]
    summary = json.loads((out_dir / "cascade-summary.json").read_text(encoding="utf-8"))
    assert summary["gates"] == ["gemini-4-neon", "gpt-6.2-astra"]
    gb = summary["gate_breakdown"]
    assert gb["all_gates_completed"] is True
    assert gb["admitted_count"] == 1
    assert gb["admitted_only_tasks"] == {"bench-a": ["t_both_fail"]}
    assert gb["rejected_passed"] == 2
    assert gb["rejected_unscored_or_truncated"] == 3
    assert gb["rejected_missing_or_skipped"] == 0
    assert gb["per_gate"]["gemini-4-neon"]["scored_fail"] == 4
    assert gb["per_gate"]["gemini-4-neon"]["passed"] == 1
    assert gb["per_gate"]["gemini-4-neon"]["unscored"] == 1
    assert gb["per_gate"]["gpt-6.2-astra"]["scored_fail"] == 2
    assert gb["per_gate"]["gpt-6.2-astra"]["truncated_fail"] == 1

    cand_doc = json.loads((out_dir / "dual-gate-candidates.json").read_text(encoding="utf-8"))
    assert cand_doc["only_tasks"] == {"bench-a": ["t_both_fail"]}


def test_dual_gate_never_admits_when_declared_gate_missing_or_skipped(tmp_path: Path):
    cfg = _write_models_toml(tmp_path / "models.toml")
    out_dir = tmp_path / "out"
    stage_rows = {
        "gemini-4-neon": [
            {"benchmark_id": "bench-a", "task_id": "t1", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": False},
        ],
    }
    executed: list[str] = []
    with mock.patch.object(rc, "_run", side_effect=_make_fake_runner(stage_rows, executed)):
        code = rc.main([
            "--config", str(cfg),
            "--stages", "gemini-4-neon:1",
            "--gates", "gemini-4-neon,gpt-6.2-astra",
            "--select", "bench-a",
            "--out-dir", str(out_dir),
        ])

    assert code == 0
    summary = json.loads((out_dir / "cascade-summary.json").read_text(encoding="utf-8"))
    gb = summary["gate_breakdown"]
    assert gb["all_gates_completed"] is False
    assert gb["missing_gates"] == ["gpt-6.2-astra"]
    assert gb["admitted_count"] == 0
    assert gb["rejected_missing_or_skipped"] == 1


def test_kimi_exhausted_skips_seamlessly_into_dual_gates(tmp_path: Path):
    cfg = _write_models_toml(tmp_path / "models.toml")
    out_dir = tmp_path / "out"

    def row(m: str, tid: str, passed: bool) -> dict:
        return {"benchmark_id": "bench-k", "task_id": tid, "model_config_id": m, "attempt": 0, "passed": passed}

    stage_rows = {
        "muse-spark": [row("muse-spark", "t1", False), row("muse-spark", "t2", True)],
        "gemini-4-hydrogen": [row("gemini-4-hydrogen", "t1", False)],
        "kimi-k3.1-pro": [row("kimi-k3.1-pro", "t1", True)],  # must NOT run
        "gemini-4-neon": [row("gemini-4-neon", "t1", False)],
        "gpt-6.2-astra": [row("gpt-6.2-astra", "t1", False)],
    }
    exhausted_kimi_quotas = _make_quotas(kimi_5h=0.0, kimi_7d=99.0)
    executed: list[str] = []
    with (
        mock.patch.object(rc, "_run", side_effect=_make_fake_runner(stage_rows, executed)),
        mock.patch.object(rc, "_fetch_magpie_quotas", return_value=exhausted_kimi_quotas),
    ):
        code = rc.main([
            "--config", str(cfg),
            "--stages", "muse-spark:3,gemini-4-hydrogen:1,kimi-k3.1-pro:1,gemini-4-neon:1,gpt-6.2-astra:1",
            "--gates", "gemini-4-neon,gpt-6.2-astra",
            "--select", "bench-k",
            "--out-dir", str(out_dir),
            "--check-quota",
            "--skip-exhausted", "kimi-k3.1-pro",
        ])

    assert code == 0
    assert executed == ["muse-spark", "gemini-4-hydrogen", "gemini-4-neon", "gpt-6.2-astra"]
    assert "kimi-k3.1-pro" not in executed
    summary = json.loads((out_dir / "cascade-summary.json").read_text(encoding="utf-8"))
    kimi_stage = next(s for s in summary["stages"] if s["model"] == "kimi-k3.1-pro")
    assert kimi_stage["skipped"] is True
    assert "quota_exhausted" in kimi_stage["skip_reason"]
    assert summary["gate_breakdown"]["admitted_only_tasks"] == {"bench-k": ["t1"]}


def test_forbidden_account_trip_halts_immediately_with_exit_42(tmp_path: Path):
    cfg = _write_models_toml(tmp_path / "models.toml")
    out_dir = tmp_path / "out"

    stage_rows = {
        "gpt-6.1-terra": [
            {"benchmark_id": "bench-f", "task_id": "t1", "model_config_id": "gpt-6.1-terra", "attempt": 0, "passed": False},
        ],
        "gemini-4-neon": [
            {"benchmark_id": "bench-f", "task_id": "t1", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": False},
        ],
    }
    # Calls: baseline, pre-stage1, post-stage1 (yazwzay@gmail.com used ticks from 5.0 -> 5.2, rem 95.0 -> 94.8!)
    quota_seq = [
        _make_quotas(codex_25x_used=5.0, codex_25x_rem=95.0),
        _make_quotas(codex_25x_used=5.0, codex_25x_rem=95.0),
        _make_quotas(codex_25x_used=5.2, codex_25x_rem=94.8),
    ]
    executed: list[str] = []
    with (
        mock.patch.object(rc, "_run", side_effect=_make_fake_runner(stage_rows, executed)),
        mock.patch.object(rc, "_fetch_magpie_quotas", side_effect=quota_seq),
    ):
        code = rc.main([
            "--config", str(cfg),
            "--stages", "gpt-6.1-terra:1,gemini-4-neon:1",
            "--select", "bench-f",
            "--out-dir", str(out_dir),
            "--check-quota",
            "--forbid-accounts", "codex:yazwzay@gmail.com",
        ])

    assert code == 42
    assert executed == ["gpt-6.1-terra"]  # halted before stage 2!
    summary = json.loads((out_dir / "cascade-summary.json").read_text(encoding="utf-8"))
    cb = summary["quota_circuit_breaker"]
    assert cb["tripped"] is True
    assert cb["reason"] == "forbidden_account_used"
    assert cb["exit_code"] == 42
    assert cb["violations"][0]["account"] == "yazwzay@gmail.com"
    metrics = {r["metric"] for r in cb["violations"][0]["reasons"]}
    assert "used_increased" in metrics
    assert "remaining_decreased" in metrics


def test_forbidden_account_last_served_and_provider_quota_exclusion():
    q_base = rc._snapshot_quotas(_make_quotas(codex_25x_served="2026-12-03T03:34:53Z"))
    q_after = rc._snapshot_quotas(_make_quotas(codex_25x_served="2026-12-03T09:05:00Z"))
    forbid = rc._parse_forbid_accounts(["codex:yazwzay@gmail.com"])
    violations = rc._check_forbidden_accounts(q_base, q_after, forbid)
    assert len(violations) == 1
    assert violations[0]["reasons"][0]["metric"] == "last_served_at_changed"

    # When only forbidden account has remaining quota, _provider_has_quota must report False!
    only_25x_has_quota = _make_quotas(codex_5x_7d=0.0, codex_25x_rem=95.0)
    ok_q, msg = rc._provider_has_quota(only_25x_has_quota, "codex", "codex/gpt-6.2-astra", 1.0, forbidden=forbid)
    assert ok_q is False
    assert "0/1" in msg


def test_rapid_drop_circuit_breaker_5h_7d_and_free_provider_exempt(tmp_path: Path):
    cfg = _write_models_toml(tmp_path / "models.toml")

    stage_rows = {
        "muse-spark": [
            {"benchmark_id": "bench-r", "task_id": "t1", "model_config_id": "muse-spark", "attempt": 0, "passed": False},
        ],
        "gemini-4-hydrogen": [
            {"benchmark_id": "bench-r", "task_id": "t1", "model_config_id": "gemini-4-hydrogen", "attempt": 0, "passed": False},
        ],
        "gemini-4-neon": [
            {"benchmark_id": "bench-r", "task_id": "t1", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": False},
        ],
    }

    # Case 1: muse-web (free) drops 30% -> allowed; then agy-cli 5h drops 18% (>15%) -> HALT before gemini-4-neon!
    out_5h = tmp_path / "out_5h"
    quota_seq_5h = [
        _make_quotas(muse_rem=95.0, agy_5h=90.0),  # baseline
        _make_quotas(muse_rem=95.0, agy_5h=90.0),  # pre muse-spark
        _make_quotas(muse_rem=65.0, agy_5h=90.0),  # post muse-spark (-30% on free provider -> OK!)
        _make_quotas(muse_rem=65.0, agy_5h=90.0),  # pre gemini-4-hydrogen
        _make_quotas(muse_rem=65.0, agy_5h=72.0),  # post gemini-4-hydrogen (-18% 5h > 15% -> TRIP!)
    ]
    executed_5h: list[str] = []
    with (
        mock.patch.object(rc, "_run", side_effect=_make_fake_runner(stage_rows, executed_5h)),
        mock.patch.object(rc, "_fetch_magpie_quotas", side_effect=quota_seq_5h),
    ):
        code = rc.main([
            "--config", str(cfg),
            "--stages", "muse-spark:1,gemini-4-hydrogen:1,gemini-4-neon:1",
            "--select", "bench-r",
            "--out-dir", str(out_5h),
            "--check-quota",
            "--max-quota-drop-pct", "15.0",
            "--max-quota-drop-7d-pct", "5.0",
        ])

    assert code == rc.QUOTA_DROP_EXIT_CODE
    assert executed_5h == ["muse-spark", "gemini-4-hydrogen"]  # halted before gemini-4-neon!
    summary_5h = json.loads((out_5h / "cascade-summary.json").read_text(encoding="utf-8"))
    cb = summary_5h["quota_circuit_breaker"]
    assert cb["tripped"] is True
    assert cb["reason"] == "rapid_quota_drop"
    assert cb["alerts"][0]["provider"] == "agy-cli"
    assert cb["alerts"][0]["bucket"] == "5h"
    assert cb["alerts"][0]["drop_pct"] == pytest.approx(18.0)

    # Case 2: 7d window drops 6.0% (>5.0% 7d threshold, even though <15.0% 5h threshold!) -> TRIP!
    out_7d = tmp_path / "out_7d"
    quota_seq_7d = [
        _make_quotas(agy_7d=60.0),  # baseline
        _make_quotas(agy_7d=60.0),  # pre gemini-4-hydrogen
        _make_quotas(agy_7d=54.0),  # post gemini-4-hydrogen (-6% 7d > 5% -> TRIP!)
    ]
    executed_7d: list[str] = []
    with (
        mock.patch.object(rc, "_run", side_effect=_make_fake_runner(stage_rows, executed_7d)),
        mock.patch.object(rc, "_fetch_magpie_quotas", side_effect=quota_seq_7d),
    ):
        code_7d = rc.main([
            "--config", str(cfg),
            "--stages", "gemini-4-hydrogen:1,gemini-4-neon:1",
            "--select", "bench-r",
            "--out-dir", str(out_7d),
            "--check-quota",
        ])

    assert code_7d == rc.QUOTA_DROP_EXIT_CODE
    assert executed_7d == ["gemini-4-hydrogen"]
    summary_7d = json.loads((out_7d / "cascade-summary.json").read_text(encoding="utf-8"))
    assert summary_7d["quota_circuit_breaker"]["tripped"] is True
    assert summary_7d["quota_circuit_breaker"]["alerts"][0]["bucket"] == "7d"
    assert summary_7d["quota_circuit_breaker"]["alerts"][0]["drop_pct"] == pytest.approx(6.0)


def test_skip_exhausted_all_protects_declared_gates_and_early_stop_empty(tmp_path: Path):
    cfg = _write_models_toml(tmp_path / "models.toml")

    # 1) --skip-exhausted all skips kimi (non-gate) but MUST NOT skip declared gate gemini-4-neon
    out_prot = tmp_path / "out_prot"
    stage_rows = {
        "kimi-k3.1-pro": [
            {"benchmark_id": "bench-p", "task_id": "t1", "model_config_id": "kimi-k3.1-pro", "attempt": 0, "passed": True},
        ],
        "gemini-4-neon": [
            {"benchmark_id": "bench-p", "task_id": "t1", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": False},
        ],
        "gpt-6.2-astra": [
            {"benchmark_id": "bench-p", "task_id": "t1", "model_config_id": "gpt-6.2-astra", "attempt": 0, "passed": False},
        ],
    }
    exhausted_both = _make_quotas(kimi_5h=0.0, agy_5h=0.0)
    executed: list[str] = []
    with (
        mock.patch.object(rc, "_run", side_effect=_make_fake_runner(stage_rows, executed)),
        mock.patch.object(rc, "_fetch_magpie_quotas", return_value=exhausted_both),
    ):
        code = rc.main([
            "--config", str(cfg),
            "--stages", "kimi-k3.1-pro:1,gemini-4-neon:1,gpt-6.2-astra:1",
            "--gates", "gemini-4-neon,gpt-6.2-astra",
            "--select", "bench-p",
            "--out-dir", str(out_prot),
            "--check-quota",
            "--skip-exhausted", "all",
        ])
    assert code == 0
    assert executed == ["gemini-4-neon", "gpt-6.2-astra"]  # kimi skipped, gates NOT skipped!

    # 2) Early stop when Stage 1 solves all tasks -> 0 residual before gates
    out_empty = tmp_path / "out_empty"
    empty_rows = {
        "muse-spark": [
            {"benchmark_id": "bench-e", "task_id": "t1", "model_config_id": "muse-spark", "attempt": 0, "passed": True},
        ],
    }
    executed_empty: list[str] = []
    with mock.patch.object(rc, "_run", side_effect=_make_fake_runner(empty_rows, executed_empty)):
        code_e = rc.main([
            "--config", str(cfg),
            "--stages", "muse-spark:3,gemini-4-neon:1,gpt-6.2-astra:1",
            "--select", "bench-e",
            "--out-dir", str(out_empty),
        ])
    assert code_e == 0
    assert executed_empty == ["muse-spark"]
    summary_e = json.loads((out_empty / "cascade-summary.json").read_text(encoding="utf-8"))
    gb = summary_e["gate_breakdown"]
    assert gb["early_stopped_empty"] is True
    assert gb["admitted_count"] == 0
    assert gb["per_gate"]["gemini-4-neon"]["status"] == "not_needed_zero_residual"


def test_classify_gate_journal_dedupes_resumed_attempts_and_never_served_forbidden(tmp_path: Path):
    # 1) --resume retries an earlier unscored attempt=0 with a clean passed=False attempt=0 -> scored_fail
    journal = tmp_path / "gate.jsonl"
    rows = [
        {"benchmark_id": "b", "task_id": "t_retried", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": None},
        {"benchmark_id": "b", "task_id": "t_retried", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": False},
        {"benchmark_id": "b", "task_id": "t_retried", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": True, "resumed": True},
        # Different attempt=1 still unscored -> remains unscored
        {"benchmark_id": "b", "task_id": "t_still_u", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": False},
        {"benchmark_id": "b", "task_id": "t_still_u", "model_config_id": "gemini-4-neon", "attempt": 1, "passed": None},
    ]
    journal.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    outcomes = rc._classify_gate_journal(journal, "gemini-4-neon")
    assert outcomes[("b", "t_retried")] == "scored_fail"
    assert outcomes[("b", "t_still_u")] == "unscored"

    # 2) Previously never-served forbidden account (lastServedAt=None -> timestamp) must trip!
    q_never = rc._snapshot_quotas(_make_quotas(codex_25x_served=""))
    q_now = rc._snapshot_quotas(_make_quotas(codex_25x_served="2026-12-03T09:15:00Z"))
    forbid = rc._parse_forbid_accounts(["codex:yazwzay@gmail.com"])
    violations = rc._check_forbidden_accounts(q_never, q_now, forbid)
    assert len(violations) == 1
    assert violations[0]["reasons"][0]["metric"] == "last_served_at_changed"
    assert violations[0]["reasons"][0]["baseline"] is None


def test_forbidden_account_ignores_external_delta_on_inactive_provider_but_trips_last_served(tmp_path: Path):
    cfg = _write_models_toml(tmp_path / "models.toml")
    stage_rows = {
        "muse-spark": [
            {"benchmark_id": "bench-nc", "task_id": "t1", "model_config_id": "muse-spark", "attempt": 0, "passed": False},
        ],
    }

    # Case A: Pure non-Codex run; external personal Codex usage moves 24%->26% while lastServedAt is unchanged -> NO false trip!
    out_ok = tmp_path / "out_ok"
    q_ext_only = [
        _make_quotas(codex_25x_used=24.0, codex_25x_rem=76.0, codex_25x_served="2026-12-03T03:34:53Z"),
        _make_quotas(codex_25x_used=26.0, codex_25x_rem=74.0, codex_25x_served="2026-12-03T03:34:53Z"),
        _make_quotas(codex_25x_used=28.0, codex_25x_rem=72.0, codex_25x_served="2026-12-03T03:34:53Z"),
    ]
    executed_ok: list[str] = []
    with (
        mock.patch.object(rc, "_run", side_effect=_make_fake_runner(stage_rows, executed_ok)),
        mock.patch.object(rc, "_fetch_magpie_quotas", side_effect=q_ext_only),
    ):
        code_ok = rc.main([
            "--config", str(cfg),
            "--stages", "muse-spark:1",
            "--gates", "",
            "--select", "bench-nc",
            "--out-dir", str(out_ok),
            "--check-quota",
            "--forbid-accounts", "codex:yazwzay@gmail.com",
        ])
    assert code_ok == 0
    assert executed_ok == ["muse-spark"]

    # Case B: Even on pure non-Codex run, if Magpie lastServedAt changes (None -> ts), MUST still trip exit 42!
    out_trip = tmp_path / "out_trip"
    q_served = [
        _make_quotas(codex_25x_used=24.0, codex_25x_rem=76.0, codex_25x_served=""),
        _make_quotas(codex_25x_used=24.0, codex_25x_rem=76.0, codex_25x_served="2026-12-03T11:50:00Z"),
    ]
    executed_trip: list[str] = []
    with (
        mock.patch.object(rc, "_run", side_effect=_make_fake_runner(stage_rows, executed_trip)),
        mock.patch.object(rc, "_fetch_magpie_quotas", side_effect=q_served),
    ):
        code_trip = rc.main([
            "--config", str(cfg),
            "--stages", "muse-spark:1",
            "--gates", "",
            "--select", "bench-nc",
            "--out-dir", str(out_trip),
            "--check-quota",
            "--forbid-accounts", "codex:yazwzay@gmail.com",
        ])
    assert code_trip == 42
    assert executed_trip == []


def test_rapid_quota_drop_scoped_to_active_providers():
    before = rc._snapshot_quotas(_make_quotas(agy_5h=100.0, agy_7d=100.0))
    after = rc._snapshot_quotas(_make_quotas(agy_5h=50.0, agy_7d=20.0))
    # Unrelated agy-cli drop must NOT trip when only muse-web/cursor are active.
    assert rc._check_rapid_quota_drop(before, after, active_providers={"muse-web", "cursor"}) == []
    # Same drop MUST trip when agy-cli is active.
    alerts = rc._check_rapid_quota_drop(before, after, active_providers={"agy-cli"})
    assert len(alerts) >= 1
    assert alerts[0]["provider"] == "agy-cli"


def test_acceleration_flags_command_construction_and_kvm_warm_pool_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = _write_models_toml(tmp_path / "models.toml")
    monkeypatch.delenv("DYNBENCH_KVM_WARM_POOL", raising=False)

    stage_rows = {
        "muse-spark": [
            {"benchmark_id": "osworld-linux", "task_id": "t1", "model_config_id": "muse-spark", "attempt": 0, "passed": False},
        ],
        "gemini-4-neon": [
            {"benchmark_id": "osworld-linux", "task_id": "t1", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": False},
        ],
    }

    captured_calls: list[tuple[list[str], dict[str, str] | None]] = []
    executed: list[str] = []
    base_fake = _make_fake_runner(stage_rows, executed)

    def capturing_run(cmd: list[str], *, allow_exit_codes: tuple[int, ...] = (0,), env: dict[str, str] | None = None) -> int:
        captured_calls.append((list(cmd), dict(env) if env is not None else None))
        return base_fake(cmd, allow_exit_codes=allow_exit_codes)

    out_accel = tmp_path / "out_accel"
    with mock.patch.object(rc, "_run", side_effect=capturing_run):
        code = rc.main([
            "--config", str(cfg),
            "--stages", "muse-spark:2,gemini-4-neon:1",
            "--gates", "",
            "--select", "osworld-linux",
            "--jobs", "6",
            "--grade-jobs", "2",
            "--prefetch-images",
            "--kvm-warm-pool",
            "--out-dir", str(out_accel),
        ])

    assert code == 0
    assert executed == ["muse-spark", "gemini-4-neon"]
    # Parent environment must NOT be mutated by --kvm-warm-pool
    assert "DYNBENCH_KVM_WARM_POOL" not in os.environ

    bench_calls = [(cmd, env) for cmd, env in captured_calls if "bench" in cmd and "run" in cmd]
    cascade_calls = [(cmd, env) for cmd, env in captured_calls if "sota" in cmd and "cascade" in cmd]
    assert len(bench_calls) == 2
    assert len(cascade_calls) == 2
    for cmd, env in bench_calls:
        assert cmd[cmd.index("--jobs") + 1] == "6"
        assert cmd[cmd.index("--grade-jobs") + 1] == "2"
        assert "--prefetch-images" in cmd
        assert env is not None and env.get("DYNBENCH_KVM_WARM_POOL") == "1"
    for _, env in cascade_calls:
        assert env is None

    summary = json.loads((out_accel / "cascade-summary.json").read_text(encoding="utf-8"))
    assert summary["acceleration"] == {
        "grade_jobs": 2,
        "prefetch_images": True,
        "kvm_warm_pool": True,
    }

    # Without acceleration flags: no --grade-jobs, no --prefetch-images, no custom env
    captured_plain: list[tuple[list[str], dict[str, str] | None]] = []
    executed_plain: list[str] = []
    base_fake_plain = _make_fake_runner(stage_rows, executed_plain)

    def capturing_plain(cmd: list[str], *, allow_exit_codes: tuple[int, ...] = (0,), env: dict[str, str] | None = None) -> int:
        captured_plain.append((list(cmd), dict(env) if env is not None else None))
        return base_fake_plain(cmd, allow_exit_codes=allow_exit_codes)

    out_plain = tmp_path / "out_plain"
    with mock.patch.object(rc, "_run", side_effect=capturing_plain):
        code_plain = rc.main([
            "--config", str(cfg),
            "--stages", "muse-spark:1",
            "--gates", "",
            "--select", "osworld-linux",
            "--out-dir", str(out_plain),
        ])
    assert code_plain == 0
    plain_bench_cmd, plain_bench_env = next((c, e) for c, e in captured_plain if "bench" in c and "run" in c)
    assert "--grade-jobs" not in plain_bench_cmd
    assert "--prefetch-images" not in plain_bench_cmd
    assert plain_bench_env is None

    # Invalid --grade-jobs < 1 must fail fast before launching anything
    with pytest.raises(SystemExit, match="--grade-jobs must be >= 1"):
        rc.main([
            "--config", str(cfg),
            "--stages", "muse-spark:1",
            "--select", "osworld-linux",
            "--grade-jobs", "0",
            "--out-dir", str(tmp_path / "out_bad"),
        ])


def test_acceleration_flags_preserve_forbid_accounts_and_quota_guards(tmp_path: Path):
    cfg = _write_models_toml(tmp_path / "models.toml")
    stage_rows = {
        "gpt-6.1-terra": [
            {"benchmark_id": "bench-q", "task_id": "t1", "model_config_id": "gpt-6.1-terra", "attempt": 0, "passed": False},
        ],
        "gemini-4-neon": [
            {"benchmark_id": "bench-q", "task_id": "t1", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": False},
        ],
    }

    # 1) Forbidden account violation still halts with exit 42 when acceleration flags are active
    out_forbid = tmp_path / "out_forbid"
    captured_forbid: list[tuple[list[str], dict[str, str] | None]] = []
    executed_forbid: list[str] = []
    base_fake_forbid = _make_fake_runner(stage_rows, executed_forbid)

    def cap_forbid(cmd: list[str], *, allow_exit_codes: tuple[int, ...] = (0,), env: dict[str, str] | None = None) -> int:
        captured_forbid.append((list(cmd), dict(env) if env is not None else None))
        return base_fake_forbid(cmd, allow_exit_codes=allow_exit_codes)

    quota_forbid_seq = [
        _make_quotas(codex_25x_used=5.0, codex_25x_rem=95.0),
        _make_quotas(codex_25x_used=5.0, codex_25x_rem=95.0),
        _make_quotas(codex_25x_used=5.5, codex_25x_rem=94.5),
    ]
    with (
        mock.patch.object(rc, "_run", side_effect=cap_forbid),
        mock.patch.object(rc, "_fetch_magpie_quotas", side_effect=quota_forbid_seq),
    ):
        code_forbid = rc.main([
            "--config", str(cfg),
            "--stages", "gpt-6.1-terra:1,gemini-4-neon:1",
            "--gates", "",
            "--select", "bench-q",
            "--grade-jobs", "3",
            "--prefetch-images",
            "--kvm-warm-pool",
            "--check-quota",
            "--forbid-accounts", "codex:yazwzay@gmail.com",
            "--max-quota-drop-pct", "15.0",
            "--max-quota-drop-7d-pct", "5.0",
            "--out-dir", str(out_forbid),
        ])

    assert code_forbid == rc.FORBIDDEN_ACCOUNT_EXIT_CODE
    assert executed_forbid == ["gpt-6.1-terra"]
    b_cmd, b_env = next((c, e) for c, e in captured_forbid if "bench" in c and "run" in c)
    assert b_cmd[b_cmd.index("--grade-jobs") + 1] == "3"
    assert "--prefetch-images" in b_cmd
    assert b_env is not None and b_env.get("DYNBENCH_KVM_WARM_POOL") == "1"
    forbid_summary = json.loads((out_forbid / "cascade-summary.json").read_text(encoding="utf-8"))
    assert forbid_summary["quota_circuit_breaker"]["reason"] == "forbidden_account_used"
    assert forbid_summary["acceleration"] == {
        "grade_jobs": 3,
        "prefetch_images": True,
        "kvm_warm_pool": True,
    }

    # 2) Rapid 7d quota drop still halts with exit 43 when acceleration flags are active
    out_drop = tmp_path / "out_drop"
    executed_drop: list[str] = []
    base_fake_drop = _make_fake_runner(stage_rows, executed_drop)

    def cap_drop(cmd: list[str], *, allow_exit_codes: tuple[int, ...] = (0,), env: dict[str, str] | None = None) -> int:
        return base_fake_drop(cmd, allow_exit_codes=allow_exit_codes)

    quota_drop_seq = [
        _make_quotas(codex_5x_7d=99.0),
        _make_quotas(codex_5x_7d=99.0),
        _make_quotas(codex_5x_7d=91.0),  # -8% 7d drop > 5% threshold
    ]
    with (
        mock.patch.object(rc, "_run", side_effect=cap_drop),
        mock.patch.object(rc, "_fetch_magpie_quotas", side_effect=quota_drop_seq),
    ):
        code_drop = rc.main([
            "--config", str(cfg),
            "--stages", "gpt-6.1-terra:1,gemini-4-neon:1",
            "--gates", "",
            "--select", "bench-q",
            "--grade-jobs", "2",
            "--prefetch-images",
            "--kvm-warm-pool",
            "--check-quota",
            "--forbid-accounts", "codex:yazwzay@gmail.com",
            "--max-quota-drop-pct", "15.0",
            "--max-quota-drop-7d-pct", "5.0",
            "--out-dir", str(out_drop),
        ])

    assert code_drop == rc.QUOTA_DROP_EXIT_CODE
    assert executed_drop == ["gpt-6.1-terra"]
    drop_summary = json.loads((out_drop / "cascade-summary.json").read_text(encoding="utf-8"))
    assert drop_summary["quota_circuit_breaker"]["reason"] == "rapid_quota_drop"
    assert drop_summary["acceleration"] == {
        "grade_jobs": 2,
        "prefetch_images": True,
        "kvm_warm_pool": True,
    }


def test_forbid_served_only_ignores_external_delta_but_trips_on_last_served():
    forbid = rc._parse_forbid_accounts(["codex:yazwzay@gmail.com"])
    q_base = rc._snapshot_quotas([
        {
            "provider": "codex",
            "user": "yazwzay@gmail.com",
            "lastServedAt": "2026-12-03T03:34:53Z",
            "windows": [{"name": "7d", "remaining": 98.0, "used": 2.0}],
        }
    ])
    q_ext = rc._snapshot_quotas([
        {
            "provider": "codex",
            "user": "yazwzay@gmail.com",
            "lastServedAt": "2026-12-03T03:34:53Z",
            "windows": [{"name": "7d", "remaining": 93.0, "used": 7.0}],
        }
    ])
    q_served = rc._snapshot_quotas([
        {
            "provider": "codex",
            "user": "yazwzay@gmail.com",
            "lastServedAt": "2026-12-10T16:00:00Z",
            "windows": [{"name": "7d", "remaining": 93.0, "used": 7.0}],
        }
    ])
    assert rc._check_forbidden_accounts(q_base, q_ext, forbid, active_providers={"codex"}, served_only=False)
    assert rc._check_forbidden_accounts(q_base, q_ext, forbid, active_providers={"codex"}, served_only=True) == []
    violations = rc._check_forbidden_accounts(q_base, q_served, forbid, active_providers={"codex"}, served_only=True)
    assert len(violations) == 1
    assert violations[0]["reasons"][0]["metric"] == "last_served_at_changed"


def test_default_dual_gates_auto_selects_gpt_6_3_astra(tmp_path: Path):
    cfg = tmp_path / "models.toml"
    cfg.write_text(
        'schema_version = 1\n\n'
        '[[models]]\nconfig_id = "gemini-4-neon"\nmodel_name = "agy-cli/gemini-4-neon"\nurl = "https://example.test/magpie/v1"\nkey_env = "MAGPIE_API_KEY"\n\n'
        '[[models]]\nconfig_id = "gpt-6.3-astra"\nmodel_name = "codex/gpt-6.3-astra"\nurl = "https://example.test/magpie/v1"\nkey_env = "MAGPIE_API_KEY"\n',
        encoding="utf-8",
    )
    stage_rows = {
        "gemini-4-neon": [{"benchmark_id": "bench-a63", "task_id": "t1", "model_config_id": "gemini-4-neon", "attempt": 0, "passed": False}],
        "gpt-6.3-astra": [{"benchmark_id": "bench-a63", "task_id": "t1", "model_config_id": "gpt-6.3-astra", "attempt": 0, "passed": False}],
    }
    executed: list[str] = []
    out_dir = tmp_path / "out_63"
    with mock.patch.object(rc, "_run", side_effect=_make_fake_runner(stage_rows, executed)):
        code = rc.main([
            "--config", str(cfg),
            "--stages", "gemini-4-neon:1,gpt-6.3-astra:1",
            "--select", "bench-a63",
            "--out-dir", str(out_dir),
        ])
    assert code == 0
    assert executed == ["gemini-4-neon", "gpt-6.3-astra"]
    summary = json.loads((out_dir / "cascade-summary.json").read_text(encoding="utf-8"))
    assert summary["gates"] == ["gemini-4-neon", "gpt-6.3-astra"]
    assert summary["gate_breakdown"]["admitted_count"] == 1






