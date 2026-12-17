"""Regression tests for JSON LaTeX backslash repair, judge self-contradiction audit,
non-root newuidmap/newgidmap support, and stdlib tool-server nondocker recipes."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from dynbench.benchmarks.base import RunContext
from dynbench.core.contracts import DependencyUnavailable
from dynbench.compose.judges import parse, repair_json_backslashes
from dynbench.environments import agent, profiles
from dynbench.execution import NonDockerSandboxBackend
from dynbench.execution import nondocker
from dynbench.selection.cascade import _judge_reason_contradicts_fail, verify_candidates

ROOT = Path(__file__).resolve().parents[1]


def test_repair_json_backslashes_preserves_valid_pairs_and_fixes_lone_latex():
    # Exact pattern observed on cmphysbench:060: valid escaped \\sigma mixed with one unescaped \langle
    raw = (
        '{"verdict": "INCORRECT", "reason": "In step 2, '
        r'$m_{\\sigma}^{2} \\simeq \\frac{3e^{4}(\langle\\phi\\rangle)}{8\\pi^{2}}$ '
        r'and \\sqrt{3/8} = \\sqrt{6}/4."}'
    )
    repaired = repair_json_backslashes(raw)
    obj = json.loads(repaired)
    assert obj["verdict"] == "INCORRECT"
    assert r"\sigma" in obj["reason"]
    assert r"\langle" in obj["reason"]
    assert parse(raw, {"format": "json", "field": "verdict", "pass": ["CORRECT"], "fail": ["INCORRECT"]}) is False


def test_repair_json_backslashes_does_not_salvage_non_json_garbage():
    assert parse("Not JSON at all, maybe INCORRECT?", {"format": "json", "field": "verdict"}) is None
    assert parse('{"verdict": "MAYBE"}', {"format": "json", "field": "verdict"}) is None


def test_verify_candidates_flags_judge_reason_self_contradiction():
    rows = [
        {
            "benchmark_id": "cmphysbench-upstream",
            "task_id": "cmphysbench:060",
            "model_config_id": "claude-opus-4.8",
            "attempt": 0,
            "passed": False,
            "status": "model_response",
            "extraction_status": "ok",
            "judge_response": json.dumps({
                "verdict": "INCORRECT",
                "reason": "Rechecking: sqrt(3/8) = sqrt(6)/4; yes, identity holds; thus the final answer is equivalent.",
            }),
        },
        {
            "benchmark_id": "cmphysbench-upstream",
            "task_id": "cmphysbench:062",
            "model_config_id": "claude-opus-4.8",
            "attempt": 0,
            "passed": False,
            "status": "model_response",
            "extraction_status": "ok",
            "judge_response": json.dumps({
                "verdict": "INCORRECT",
                "reason": "Missing a factor of 4 and a factor of 1/4, making it off by a factor of 1.",
            }),
        },
        {
            "benchmark_id": "cmphysbench-upstream",
            "task_id": "cmphysbench:050",
            "model_config_id": "claude-opus-4.8",
            "attempt": 0,
            "passed": False,
            "status": "model_response",
            "extraction_status": "ok",
            "judge_response": json.dumps({
                "verdict": "INCORRECT",
                "reason": "The attempted answer omits the crucial 1/(2E_k) factor.",
            }),
        },
    ]
    screened = {
        "panel": ["claude-opus-4.8"],
        "min_attempts": 1,
        "candidates": [
            {"benchmark_id": "cmphysbench-upstream", "task_id": "cmphysbench:060"},
            {"benchmark_id": "cmphysbench-upstream", "task_id": "cmphysbench:062"},
            {"benchmark_id": "cmphysbench-upstream", "task_id": "cmphysbench:050"},
        ],
    }
    report = verify_candidates(rows, screened)
    flagged_map = {item["task_id"]: item["flag_reasons"] for item in report["flagged_for_audit"]}
    verified_ids = [item["task_id"] for item in report["verified_candidates"]]
    assert "judge_reason_contradicts_fail" in flagged_map["cmphysbench:060"]
    assert "judge_reason_contradicts_fail" in flagged_map["cmphysbench:062"]
    assert verified_ids == ["cmphysbench:050"]
    # Passed rows are never flagged by the fail-contradiction detector
    assert not _judge_reason_contradicts_fail({**rows[0], "passed": True})


def test_parse_subid_start_and_nonroot_write_id_maps(tmp_path, monkeypatch):
    subuid = tmp_path / "subuid"
    subuid.write_text("# comment\nalice:100000:65536\n1011:820896:65536\n", encoding="utf-8")
    assert nondocker._parse_subid_start(subuid, 999, ("alice",)) == 100000
    assert nondocker._parse_subid_start(subuid, 1011, ("other",)) == 820896
    assert nondocker._parse_subid_start(subuid, 2000, ("nobody",)) is None

    # Non-root without newuidmap fails closed with actionable DependencyUnavailable
    monkeypatch.setattr(nondocker.os, "geteuid", lambda: 1011)
    monkeypatch.setattr(nondocker.os, "getegid", lambda: 1011)
    monkeypatch.setattr(nondocker.shutil, "which", lambda name, path=None: None)
    with pytest.raises(DependencyUnavailable, match="uidmap"):
        nondocker._write_id_maps(12345)

    # Non-root with newuidmap/newgidmap invokes both helpers with exact 2-UID mapping (0 + 52005)
    calls = []
    monkeypatch.setattr(nondocker.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    monkeypatch.setattr(nondocker, "_parse_subid_start", lambda path, num, names=(): 820896)
    monkeypatch.setattr(
        nondocker.subprocess,
        "run",
        lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    nondocker._write_id_maps(4242)
    assert calls == [
        ["/usr/bin/newuidmap", "4242", "0", "1011", "1", "52005", "820896", "1"],
        ["/usr/bin/newgidmap", "4242", "0", "1011", "1", "52005", "820896", "1"],
    ]


@pytest.mark.parametrize("bid", sorted(agent.STDLIB_RECIPES))
def test_stdlib_tool_recipes_resolve_without_prepare_agent_and_respect_alignment_gate(bid, tmp_path, monkeypatch):
    monkeypatch.setattr(NonDockerSandboxBackend, "check", lambda self: {"ready": True})
    entry = json.loads((ROOT / f"configs/benchmarks/entries/{bid}.json").read_text())["catalog"]
    # Auto stays on official Docker until concrete env_fingerprint is aligned
    assert agent.agent_profile(RunContext(ROOT, tmp_path), entry) is None
    # Explicit lite resolves without requiring prepare_agent.py wheelhouse
    lite = agent.agent_profile(RunContext(ROOT, tmp_path, options={"env_profile": "lite"}), entry)
    assert lite is not None
    assert lite["env_profile"] == "lite-unverified"
    assert lite["mounts"] == {"/opt/tool_server.py": ROOT / "benchmarks/script-grader/tool_server.py"}
    # Recording alignment unlocks auto -> lite-aligned for that exact fingerprint
    profiles.record_alignment(
        tmp_path, "agent-nondocker", fingerprint=lite["env_fingerprint"],
        manifest_ok=True, oracle_parity=True, noop_parity=True, tasks_checked=2,
    )
    aligned = agent.agent_profile(RunContext(ROOT, tmp_path), entry)
    assert aligned is not None and aligned["env_profile"] == "lite-aligned"
