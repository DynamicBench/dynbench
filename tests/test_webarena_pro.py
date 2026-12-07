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
    _EXTRACT_ANSWER_PY,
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


@pytest.fixture(scope="module")
def grader_mod():
    return _load_module("wap_grader", ROOT / "benchmarks/webarena-pro-upstream/grader/grade_webarena.py")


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


def test_strip_to_tier0_preserves_trust_and_multi_strategy_fallback(grader_mod):
    """P0 regression test: _strip_to_tier0 keeps original trust='pass_only' so strategy 1+ can pass."""
    eval_spec = {
        "operator": "AND",
        "scoring": "partial",
        "nodes": [
            {
                "id": "r1",
                "type": "tiered",
                "eval_config": {
                    "rubric": "Synthetic multi-strategy Tier-0 rubric.",
                    "strategies": [
                        {
                            "tier": 0,
                            "type": "answer_match",
                            "config": {"must_include": ["ALPHA"]},
                            "trust": "pass_only",
                        },
                        {
                            "tier": 0,
                            "type": "answer_match",
                            "config": {"must_include": ["BETA"]},
                            "trust": "pass_only",
                        },
                        {
                            "tier": 2,
                            "type": "llm_judge",
                            "config": {"rubric": "Should be stripped."},
                        },
                    ],
                },
            }
        ],
    }
    stripped = grader_mod._strip_to_tier0(eval_spec)
    strats = stripped["nodes"][0]["eval_config"]["strategies"]
    assert len(strats) == 2
    assert all(s["tier"] == 0 for s in strats)
    assert strats[0]["trust"] == "pass_only"
    assert strats[1]["trust"] == "pass_only"

    # Mirror upstream TieredRubricEvaluator fallthrough on the stripped Tier-0 list:
    def _eval_tiered(strategies, answer_text: str) -> bool:
        last_concrete = None
        for strat in strategies:
            trust = strat.get("trust") or "pass_only"
            tokens = strat["config"]["must_include"]
            passed = all(tok in answer_text for tok in tokens)
            verdict = "PASS" if passed else "FAIL"
            last_concrete = verdict
            if verdict == "PASS":
                return True
            if verdict == "FAIL" and trust == "both":
                return False
        return last_concrete == "PASS"

    # Strategy 0 fails ("ALPHA" absent), strategy 1 passes ("BETA" present) -> MUST pass!
    assert _eval_tiered(strats, "Result is BETA") is True
    # Both Tier-0 strategies fail -> MUST deterministically fail!
    assert _eval_tiered(strats, "Result is GAMMA") is False


def test_extract_answer_py_hardening_rejects_symlinks_and_non_regular_files(tmp_path: Path):
    """P1 regression test: _EXTRACT_ANSWER_PY enforces realpath, O_NOFOLLOW, and S_ISREG."""
    import subprocess

    assert "os.path.realpath('/workspace') != '/workspace'" in _EXTRACT_ANSWER_PY
    assert "O_NOFOLLOW" in _EXTRACT_ANSWER_PY
    assert "stat.S_ISREG(os.fstat(fd).st_mode)" in _EXTRACT_ANSWER_PY

    # Run the extraction logic against a temporary workspace directory.
    ws = tmp_path / "ws"
    ws.mkdir()
    script = _EXTRACT_ANSWER_PY.replace("'/workspace'", repr(str(ws.resolve()))).replace(
        "'/workspace/answer.txt'", repr(str(ws.resolve() / "answer.txt"))
    )

    # Regular file succeeds.
    ans = ws / "answer.txt"
    ans.write_text("42\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert proc.stdout == "42\n"

    # Symlink to outside file is rejected cleanly (empty stdout, exit 0).
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    ans.unlink()
    ans.symlink_to(secret)
    proc_sym = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert proc_sym.stdout == ""

    # Directory named answer.txt is rejected cleanly.
    ans.unlink()
    ans.mkdir()
    proc_dir = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert proc_dir.stdout == ""

