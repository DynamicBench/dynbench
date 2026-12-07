"""Synthetic unit tests for the ``webarena`` task kind and webarena-pro-upstream.

All fixtures are synthetic (zero verbatim benchmark rows or live containers required).
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from dynbench.benchmarks.kinds.webarena import (
    WebArenaTask,
    parse_grader_stdout,
    site_container_env,
    site_env_key,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def fetch_mod():
    return _load_module("wap_fetch", ROOT / "benchmarks/webarena-pro-upstream/fetch.py")


def test_entry_and_source_pointer_only_contracts():
    entry = json.loads((ROOT / "configs/benchmarks/entries/webarena-pro-upstream.json").read_text())
    cat = entry["catalog"]
    assert cat["benchmark_id"] == "webarena-pro-upstream"
    assert cat["task_kind"] == "webarena"
    assert cat["tasks"].startswith("data/benchmarks/")
    assert not (ROOT / "benchmarks/webarena-pro-upstream/tasks.jsonl").exists()
    assert "t0-probe" not in cat["tags"]
    assert len(cat["webarena"]["sites"]) == 20

    kind = WebArenaTask()
    kind.check_entry(ROOT, cat)

    source = json.loads((ROOT / "benchmarks/webarena-pro-upstream/source.json").read_text())
    assert source["tasks_count"] == 146
    assert source["license"] == "MIT"
    assert source["tasks_sha256"] == cat["data_recipe"]["sha256"]


def test_check_entry_rejects_unpinned_site_image(tmp_path: Path):
    (tmp_path / "env").mkdir()
    (tmp_path / "grader").mkdir()
    kind = WebArenaTask()
    bad_entry = {
        "benchmark_id": "synthetic-wap",
        "tasks": "data/benchmarks/synthetic/tasks.jsonl",
        "webarena": {
            "agent_image": {"build": "env"},
            "grader_image": {"build": "grader"},
            "sites": {"flight-search": {"image": "webarenapro/flight-search:latest", "port": 7860}},
        },
    }
    with pytest.raises(ValueError, match="digest-pinned"):
        kind.check_entry(tmp_path, bad_entry)


def test_site_container_env_propagates_eval_token_and_site_flags():
    assert site_env_key("flight-search") == "FLIGHT_SEARCH"
    env_fs = site_container_env("flight-search", 7860, "secret-tok")
    assert env_fs["WP_EVAL_TOKEN"] == "secret-tok"
    assert env_fs["BENCHMARK_PASSCODE"] == "1"
    assert env_fs["REQUIRE_PASSKEY"] == "false"

    env_pp = site_container_env("penpot", 9001, "secret-tok")
    assert env_pp["PENPOT_PUBLIC_URI"] == "http://penpot:9001/"
    assert "disable-secure-session-cookies" in env_pp["PENPOT_FLAGS"]


def test_parse_grader_stdout_strict_contracts():
    # Normal pass
    ok = parse_grader_stdout('{"passed": true, "score": 1.0, "inconclusive": false, "nodes": {"r1": {"passed": true}}}\n', 0)
    assert ok["passed"] is True
    assert ok["score"] == 1.0
    assert ok["grader_status"] == "completed"

    # Normal deterministic fail
    fail = parse_grader_stdout('{"passed": false, "score": 0.0, "inconclusive": false, "nodes": {"r1": {"passed": false}}}\n', 0)
    assert fail["passed"] is False
    assert fail["score"] == 0.0
    assert fail["grader_status"] == "completed"

    # Inconclusive backend probe -> unscored (passed=None)
    inc = parse_grader_stdout('{"passed": false, "score": 0.0, "inconclusive": true, "nodes": {}}\n', 0)
    assert inc["passed"] is None
    assert inc["grader_status"] == "grader_inconclusive"

    # Non-zero exit code -> grader_error (passed=None)
    err = parse_grader_stdout('{"passed": true, "score": 1.0}\n', 1)
    assert err["passed"] is None
    assert err["grader_status"] == "grader_error"

    # Timeout -> grader_timeout (passed=None)
    to = parse_grader_stdout("", None)
    assert to["passed"] is None
    assert to["grader_status"] == "grader_timeout"

    # Malformed stdout -> grader_error (passed=None)
    bad = parse_grader_stdout("not json at all", 0)
    assert bad["passed"] is None
    assert bad["grader_status"] == "grader_error"


def test_leaks_detects_oracle_and_hidden_answer_strings():
    kind = WebArenaTask()
    rec = SimpleNamespace(
        task=SimpleNamespace(payload={"question": "Find the synthetic flight code."}),
        reference={
            "oracle_commands": ["python3 -c \"import requests; requests.post('http://example:8000/secret')\""],
            "eval": {
                "operator": "AND",
                "nodes": [
                    {
                        "id": "r1",
                        "type": "tiered",
                        "eval_config": {
                            "strategies": [
                                {"tier": 0, "type": "answer_match", "config": {"must_include": ["SYNTHETIC-CODE-999"]}}
                            ]
                        },
                    }
                ],
            },
        },
    )
    assert kind.leaks(rec, "Find the synthetic flight code.") is False
    assert kind.leaks(rec, "Hint: SYNTHETIC-CODE-999") is True
    assert kind.leaks(rec, rec.reference["oracle_commands"][0]) is True


def test_is_pure_tier0_task_filtering(fetch_mod):
    pure = {
        "eval": {
            "nodes": [
                {
                    "id": "r1",
                    "type": "tiered",
                    "eval_config": {
                        "strategies": [
                            {"tier": 0, "type": "backend_state", "config": {}},
                            {"tier": 2, "type": "llm_judge", "config": {}},
                        ]
                    },
                },
                {
                    "id": "r2",
                    "type": "tiered",
                    "eval_config": {
                        "strategies": [
                            {"tier": 0, "type": "answer_match", "config": {}},
                        ]
                    },
                },
            ]
        }
    }
    assert fetch_mod.is_pure_tier0_task(pure) is True

    needs_llm = {
        "eval": {
            "nodes": [
                {
                    "id": "r1",
                    "type": "tiered",
                    "eval_config": {
                        "strategies": [{"tier": 2, "type": "llm_judge", "config": {}}]
                    },
                }
            ]
        }
    }
    assert fetch_mod.is_pure_tier0_task(needs_llm) is False

    needs_nc_ui = {
        "eval": {
            "nodes": [
                {
                    "id": "r1",
                    "type": "tiered",
                    "eval_config": {
                        "strategies": [{"tier": 0, "type": "nextcloud_saved_state", "config": {}}]
                    },
                }
            ]
        }
    }
    assert fetch_mod.is_pure_tier0_task(needs_nc_ui) is False
