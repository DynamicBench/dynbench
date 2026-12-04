"""Unit tests for tau2-bench-upstream (Sierra tau2-bench Telecom solo base split, 114 tasks)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "tau2-bench-upstream.json"
FETCH_PATH = ROOT / "benchmarks" / "tau2-bench-upstream" / "fetch.py"
ENV_PATH = ROOT / "benchmarks" / "tau2-bench-upstream" / "env.py"
DOCKERFILE_PATH = ROOT / "benchmarks" / "tau2-bench-upstream" / "env" / "Dockerfile"
SOURCE_PATH = ROOT / "benchmarks" / "tau2-bench-upstream" / "source.json"


def _load_fetch():
    spec = importlib.util.spec_from_file_location("tau2_fetch", FETCH_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_entry_pins_and_pointer_only():
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    cat = entry["catalog"]
    assert cat["benchmark_id"] == "tau2-bench-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["tasks"] == "data/benchmarks/tau2-bench-upstream/tasks.jsonl"
    assert not (ROOT / "benchmarks" / "tau2-bench-upstream" / "tasks.jsonl").exists()
    assert len(cat["data_recipe"]["sha256"]) == 64
    assert cat["data_recipe"]["sha256"] == json.loads(SOURCE_PATH.read_text(encoding="utf-8"))["data_recipe"]["sha256"]
    assert cat["composition"]["interaction"]["environment"]["sha256"] == hashlib.sha256(ENV_PATH.read_bytes()).hexdigest()
    assert "t0-probe" not in cat["tags"]
    assert "docker" in cat["host_needs"]
    assert len(cat["certify_tasks"]) == 2
    assert DOCKERFILE_PATH.is_file()
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    assert source["tasks_count"] == 114
    assert source["license"] == "MIT"


def test_fetch_build_rows_mapping_and_zero_leak(tmp_path: Path):
    mod = _load_fetch()
    sample_tasks = [
        {
            "id": "[mobile_data_issue]airplane_mode_on[PERSONA:None]",
            "ticket": "Customer John Smith (555-123-2002) has no mobile data.",
            "initial_state": {
                "initialization_data": None,
                "initialization_actions": [
                    {"env_type": "user", "func_name": "turn_airplane_mode_on", "arguments": {}},
                ],
            },
            "evaluation_criteria": {
                "reward_basis": ["ENV_ASSERTION"],
                "actions": [
                    {"requestor": "user", "name": "toggle_airplane_mode", "arguments": {}},
                ],
                "env_assertions": [
                    {"env_type": "user", "func_name": "assert_mobile_data_status", "arguments": {"expected_status": True}, "assert_value": True},
                    {"env_type": "user", "func_name": "assert_internet_speed", "arguments": {"expected_speed": 200, "expected_desc": "excellent"}, "assert_value": True},
                ],
            },
        },
        {
            "id": "[service_issue]lock_sim_card_pin[PERSONA:Easy]",
            "ticket": "Customer cannot get service due to locked SIM PIN.",
            "initial_state": {
                "initialization_data": None,
                "initialization_actions": [
                    {"env_type": "user", "func_name": "lock_sim_card", "arguments": {"mode": "pin"}},
                ],
            },
            "evaluation_criteria": {
                "reward_basis": ["ENV_ASSERTION", "ACTION"],
                "actions": [
                    {"requestor": "assistant", "name": "transfer_to_human_agents", "arguments": {"summary": "SIM locked"}},
                ],
                "env_assertions": [
                    {"env_type": "user", "func_name": "assert_service_status", "arguments": {"expected_status": "no_service"}, "assert_value": True},
                ],
            },
        },
    ]
    tasks_file = tmp_path / "tasks.json"
    split_file = tmp_path / "split_tasks.json"
    tasks_file.write_text(json.dumps(sample_tasks), encoding="utf-8")
    split_file.write_text(json.dumps({"base": [t["id"] for t in sample_tasks]}), encoding="utf-8")

    orig_expected = mod.EXPECTED_BASE_TASKS
    try:
        mod.EXPECTED_BASE_TASKS = 2
        rows = mod.build_rows(tasks_file, split_file)
    finally:
        mod.EXPECTED_BASE_TASKS = orig_expected

    assert len(rows) == 2
    # Leak-free task_id and payload: never leak root-cause names or expected_state into payload
    for r in rows:
        assert "airplane_mode_on" not in r["task_id"]
        assert "lock_sim_card_pin" not in r["task_id"]
        assert "expected_state" not in r["payload"]
        assert "evaluation_criteria" not in r["payload"]
        assert r["reference"]["solution_calls"]
        assert r["reference"]["call_controls"]

    assert rows[0]["reference"]["expected_state"] == {
        "mobile_data_working": True,
        "internet_speed_excellent_200": True,
    }
    assert rows[0]["reference"]["composition"]["grader"]["keys"] == [
        "internet_speed_excellent_200",
        "mobile_data_working",
    ]
    assert rows[1]["reference"]["expected_state"] == {
        "service_status": "no_service",
        "transferred_to_human": True,
    }
    assert rows[1]["reference"]["composition"]["grader"]["keys"] == [
        "service_status",
        "transferred_to_human",
    ]
