"""Synthetic unit tests for devrev-enterprise-bench-upstream integration.

All fixtures are synthetic (zero verbatim benchmark tasks or enterprise records).
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import signal
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest import mock

import pytest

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
    return _load_module("devrev_eb_fetch", ROOT / "benchmarks/devrev-enterprise-bench-upstream/fetch.py")


@pytest.fixture(scope="module")
def env_mod():
    return _load_module("devrev_eb_env", ROOT / "benchmarks/devrev-enterprise-bench-upstream/env.py")


def test_entry_and_source_pointer_only_contracts():
    entry = json.loads((ROOT / "configs/benchmarks/entries/devrev-enterprise-bench-upstream.json").read_text())
    cat = entry["catalog"]
    assert cat["benchmark_id"] == "devrev-enterprise-bench-upstream"
    assert cat["task_kind"] == "composed"
    assert cat["tasks"].startswith("data/benchmarks/")
    assert not (ROOT / "benchmarks/devrev-enterprise-bench-upstream/tasks.jsonl").exists()
    assert "judge" in cat["roles"]
    assert cat["composition"]["interaction"]["type"] == "tools"
    assert cat["composition"]["interaction"]["memory_mb"] >= 12288
    assert cat["composition"]["interaction"]["tmpfs_mb"] >= 2048
    assert cat["composition"]["interaction"]["max_turns"] >= 60
    env_bytes = (ROOT / "benchmarks/devrev-enterprise-bench-upstream/env.py").read_bytes()
    assert cat["composition"]["interaction"]["environment"]["sha256"] == hashlib.sha256(env_bytes).hexdigest()
    assert cat["composition"]["grader"]["type"] == "judge"
    assert "t0-probe" not in cat["tags"]

    source = json.loads((ROOT / "benchmarks/devrev-enterprise-bench-upstream/source.json").read_text())
    assert source["tasks_count"] == 42
    assert source["license"] == "Apache-2.0"
    assert source["tasks_sha256"] == cat["data_recipe"]["sha256"]


def test_extract_user_question_strips_harbor_boilerplate(fetch_mod):
    sample = (
        "<!-- synthetic canary comment -->\n"
        "This is a conversational task via POST http://localhost:8000/submit_agent_response.\n\n"
        "---\n\n"
        "## Initial user message\n\n"
        "Summarize open P1 tickets for synthetic account ACME-001.\n"
    )
    out = fetch_mod.extract_user_question(sample)
    assert out == "Summarize open P1 tickets for synthetic account ACME-001."
    assert "localhost:8000" not in out


def test_format_criteria_section_required_and_weighted(fetch_mod):
    criteria = {
        "knowledge_base": "Synthetic policy context.",
        "required_criteria": [
            {"criterion": "Reports total count of 3 synthetic items."},
            {"criterion": "Includes account ACME-001."},
        ],
        "weighted_criteria": [
            {"criterion": "Clear tabular formatting."},
        ],
    }
    rendered = fetch_mod.format_criteria_section(criteria)
    assert "<TASK_CONTEXT>" in rendered
    assert "Synthetic policy context." in rendered
    assert "Required Criteria" in rendered
    assert "1. Reports total count of 3 synthetic items." in rendered
    assert "2. Includes account ACME-001." in rendered
    assert "Weighted Criteria" in rendered
    assert "1. Clear tabular formatting." in rendered


def test_format_criteria_rejects_empty_required(fetch_mod):
    with pytest.raises(ValueError, match="required_criteria"):
        fetch_mod.format_criteria_section({"required_criteria": []})


def test_safe_extract_zip_rejects_traversal_and_symlinks(env_mod, tmp_path: Path):
    # Path traversal archive
    bad_zip = tmp_path / "traversal.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "boom")
    with pytest.raises(ValueError, match="traversal"):
        env_mod._safe_extract_zip(bad_zip, tmp_path / "out1", max_bytes=1024)

    # Symlink member archive
    sym_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("link.txt")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    with pytest.raises(ValueError, match="symlink"):
        env_mod._safe_extract_zip(sym_zip, tmp_path / "out2", max_bytes=1024)

    # Size bomb check
    big_zip = tmp_path / "big.zip"
    with zipfile.ZipFile(big_zip, "w") as zf:
        zf.writestr("a.txt", "x" * 2048)
    with pytest.raises(ValueError, match="uncompressed size"):
        env_mod._safe_extract_zip(big_zip, tmp_path / "out3", max_bytes=512)

    # Clean valid archive succeeds
    ok_zip = tmp_path / "ok.zip"
    with zipfile.ZipFile(ok_zip, "w") as zf:
        zf.writestr("nested/hello.txt", "synthetic ok")
    env_mod._safe_extract_zip(ok_zip, tmp_path / "out_ok", max_bytes=4096)
    assert (tmp_path / "out_ok/nested/hello.txt").read_text() == "synthetic ok"


def test_worker_handle_sigkill_before_and_during_request_raises_fatal(env_mod):
    # Case 1: Worker already killed with SIGKILL (-9) before request()
    dead_proc = subprocess.Popen(
        [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    dead_proc.wait(timeout=5)
    handle = env_mod._WorkerHandle("cs", dead_proc)
    try:
        with pytest.raises(env_mod.EnvironmentInfrastructureError) as exc_info:
            handle.request({"op": "call", "name": "cs_list_tickets", "arguments": {}})
        assert getattr(exc_info.value, "fatal", False) is True
        assert "-9" in str(exc_info.value)
    finally:
        handle.close()

    # Case 2: Worker receives request then gets SIGKILLed mid-request (EOF on stdout)
    dying_proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os, signal, sys; sys.stdin.readline(); os.kill(os.getpid(), signal.SIGKILL)",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    dying_handle = env_mod._WorkerHandle("cs", dying_proc)
    try:
        with pytest.raises(env_mod.EnvironmentInfrastructureError) as exc_info:
            dying_handle.request({"op": "call", "name": "cs_list_tickets", "arguments": {}}, timeout_s=5.0)
        assert getattr(exc_info.value, "fatal", False) is True
        assert "-9" in str(exc_info.value)
    finally:
        dying_handle.close()


def test_worker_handle_timeout_and_normal_tool_error(env_mod):
    # Timeout raises fatal EnvironmentInfrastructureError and terminates the worker
    hanging_proc = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; sys.stdin.readline(); time.sleep(30)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    hanging_handle = env_mod._WorkerHandle("cs", hanging_proc)
    try:
        with pytest.raises(env_mod.EnvironmentInfrastructureError) as exc_info:
            hanging_handle.request({"op": "call", "name": "cs_search", "arguments": {}}, timeout_s=0.3)
        assert getattr(exc_info.value, "fatal", False) is True
        assert "timed out" in str(exc_info.value)
        assert hanging_proc.poll() is not None
    finally:
        hanging_handle.close()

    # Normal application error from a live worker is NOT fatal
    live_proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    if req.get('op') == 'quit':\n"
            "        print(json.dumps({'ok': True}), flush=True); break\n"
            "    print(json.dumps({'ok': False, 'error': 'invalid query syntax'}), flush=True)\n",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    live_handle = env_mod._WorkerHandle("cs", live_proc)
    env = env_mod.Environment.__new__(env_mod.Environment)
    env._workers = {"cs": live_handle}
    env._tool_route = {"cs_search": ("cs", "cs_search")}
    env._call_count = 0
    env._services_called = set()
    try:
        with pytest.raises(RuntimeError) as exc_info:
            env.call("cs_search", {"q": "bad"})
        assert not getattr(exc_info.value, "fatal", False)
        assert "invalid query syntax" in str(exc_info.value)
    finally:
        live_handle.close()


def test_tool_server_propagates_fatal_flag_and_exits_cleanly():
    tool_server_mod = _load_module(
        "devrev_eb_tool_server",
        ROOT / "benchmarks/devrev-enterprise-bench-upstream/env/tool_server.py",
    )
    script = """
class FatalErr(RuntimeError):
    fatal = True

class Environment:
    def __init__(self, task):
        self.tools = [{"name": "ping", "description": "ping", "parameters": {"type": "object", "properties": {}}}]
        self.closed = False
    def call(self, name, arguments):
        mode = arguments.get("mode")
        if mode == "soft":
            raise ValueError("bad arg")
        if mode == "fatal":
            raise FatalErr("MCP worker 'cs' exited unexpectedly (-9)")
        return "pong"
    def state(self):
        return {"ok": True}
    def close(self):
        self.closed = True
"""
    requests = [
        {"script": script, "task": {}},
        {"op": "call", "name": "ping", "arguments": {"mode": "soft"}},
        {"op": "call", "name": "ping", "arguments": {"mode": "ok"}},
        {"op": "call", "name": "ping", "arguments": {"mode": "fatal"}},
        {"op": "call", "name": "ping", "arguments": {"mode": "ok"}},  # must not run after fatal
    ]
    fake_stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    fake_stdout = io.StringIO()
    with (
        mock.patch.object(sys, "stdin", fake_stdin),
        mock.patch.object(sys, "stdout", fake_stdout),
        mock.patch.object(os, "setgroups"),
        mock.patch.object(os, "setgid"),
        mock.patch.object(os, "setuid"),
        mock.patch.object(os, "makedirs"),
    ):
        tool_server_mod.main()

    replies = [json.loads(line) for line in fake_stdout.getvalue().splitlines() if line.strip()]
    assert replies[0] == {"ready": True}
    assert replies[1]["ok"] is False and "fatal" not in replies[1]
    assert replies[2] == {"ok": True, "result": "pong"}
    assert replies[3]["ok"] is False and replies[3]["fatal"] is True and "-9" in replies[3]["error"]
    assert len(replies) == 4  # stopped immediately after fatal error


def test_compose_episode_and_composed_run_tools_fail_closed_on_fatal_tool_host():
    from dynbench.adapters.benchmarks.container import ContainerTaskRecord
    from dynbench.benchmarks.kinds.composed import Composed
    from dynbench.benchmarks.runner import retry_on_resume
    from dynbench.compose import tools as T
    from dynbench.core.models import ModelResponse, TaskSpec
    from dynbench.execution.docker import DockerTask

    class FakeSandbox:
        def __init__(self):
            self.ops: list[str] = []
            self.closed = False

        def request(self, msg: dict) -> dict:
            self.ops.append(msg["op"])
            if msg["op"] == "tools":
                return {"tools": [{"name": "cs_list_tickets", "description": "cs", "parameters": {"type": "object", "properties": {}}}]}
            if msg["op"] == "call":
                return {"ok": False, "fatal": True, "error": "EnvironmentInfrastructureError: MCP worker 'cs' exited unexpectedly (-9)"}
            if msg["op"] == "state":
                raise AssertionError("state() must not be called after fatal environment_error")
            raise AssertionError(f"unexpected op {msg['op']}")

        def close(self) -> None:
            self.closed = True

    class OneCallModel:
        def __init__(self):
            self.calls = 0

        def chat(self, messages, spec, tools=None):
            self.calls += 1
            if self.calls > 1:
                raise AssertionError("model must not be called again after fatal environment_error")
            return ModelResponse(
                "",
                "fake-model",
                {"input_tokens": 10, "output_tokens": 5},
                "tool_calls",
                tool_calls=({"id": "c1", "name": "cs_list_tickets", "arguments": {}, "raw_arguments": "{}"},),
            )

    sb = FakeSandbox()
    model = type("H", (), {
        "adapter": OneCallModel(),
        "endpoint": type("E", (), {"config_id": "fake", "model_name": "fake-model"})(),
        "fingerprint": "fp",
    })()
    ep = T.episode(None, model, TaskSpec(prompt_template="{question}", max_output_tokens=1024),
                   sb, [{"role": "user", "content": "check tickets"}], {"max_turns": 60}, {}, None)
    assert ep["status"] == "environment_error"
    assert "-9" in ep["environment_error"]
    assert ep["trace"][0]["fatal"] is True
    assert "state" not in sb.ops
    assert model.adapter.calls == 1

    # replay() must raise ToolHostError on fatal reply
    with pytest.raises(T.ToolHostError, match="-9"):
        T.replay(FakeSandbox(), [{"name": "cs_list_tickets", "arguments": {}}])

    # Composed.run_tools() must fail-closed with passed=None, status=environment_error, grader_status=grader_error
    kind = Composed()
    sb2 = FakeSandbox()
    model2 = type("H", (), {
        "adapter": OneCallModel(),
        "endpoint": type("E", (), {"config_id": "fake", "model_name": "fake-model"})(),
        "fingerprint": "fp",
    })()
    ctx = type("Ctx", (), {"max_output_tokens": 1024, "options": {}})()
    entry = {"benchmark_id": "devrev-enterprise-bench-upstream", "provenance": "upstream"}
    rec = ContainerTaskRecord(
        DockerTask("devrev-enterprise-bench:synthetic", {"question": "check tickets"}, source_revision="rev"),
        {"answer": "ok"},
    )
    comp = {"interaction": {"type": "tools", "max_turns": 60}, "grader": {"type": "judge"}}
    with (
        mock.patch.object(kind, "_sandbox", return_value=sb2),
        mock.patch.object(kind, "_grade_episode", side_effect=AssertionError("must not grade on fatal env error")),
    ):
        row = kind.run_tools(ctx, entry, rec, model2, comp, {}, [{"role": "user", "content": "check tickets"}])
    assert sb2.closed is True
    assert row["passed"] is None
    assert row["status"] == "environment_error"
    assert row["episode_status"] == "environment_error"
    assert row["grader_status"] == "grader_error"
    assert "-9" in row["environment_error"]
    assert retry_on_resume(row) is True


def test_external_harness_v2_fail_closed_on_fatal_tool_host():
    from dynbench.adapters.benchmarks.container import ContainerTaskRecord
    from dynbench.benchmarks.kinds.composed import Composed
    from dynbench.benchmarks.runner import retry_on_resume
    from dynbench.execution.docker import DockerTask
    from dynbench.execution.harness_v2 import ExternalHarnessSpec

    harness_script = (
        "import json, sys\n"
        "init = json.loads(sys.stdin.readline())\n"
        "print(json.dumps({'op': 'call', 'name': 'cs_list_tickets', 'arguments': {}}), flush=True)\n"
        "reply = sys.stdin.readline()\n"
        "if reply:\n"
        "    print(json.dumps({'op': 'final', 'text': 'gave up'}), flush=True)\n"
    )
    harness = ExternalHarnessSpec(
        harness_id="synthetic-v2",
        version="1.0",
        command=(sys.executable, "-u", "-c", harness_script),
        timeout_seconds=15,
        max_turns=10,
    )

    class FakeSandbox:
        def __init__(self):
            self.closed = False

        def request(self, msg: dict) -> dict:
            if msg["op"] == "tools":
                return {"tools": [{"name": "cs_list_tickets", "description": "cs", "parameters": {"type": "object", "properties": {}}}]}
            if msg["op"] == "call":
                return {"ok": False, "fatal": True, "error": "EnvironmentInfrastructureError: MCP worker 'cs' exited unexpectedly (-9)"}
            if msg["op"] == "state":
                raise AssertionError("state() must not be called after fatal environment_error")
            raise AssertionError(f"unexpected op {msg['op']}")

        def close(self) -> None:
            self.closed = True

    kind = Composed()
    sb = FakeSandbox()
    ctx = type("Ctx", (), {"max_output_tokens": 1024, "options": {}})()
    entry = {"benchmark_id": "devrev-enterprise-bench-upstream", "provenance": "upstream"}
    rec = ContainerTaskRecord(
        DockerTask("devrev-enterprise-bench:synthetic", {"question": "check tickets"}, source_revision="rev"),
        {"answer": "ok"},
    )
    comp = {"interaction": {"type": "tools", "max_turns": 60}, "grader": {"type": "judge"}}
    model = type("H", (), {
        "endpoint": type("E", (), {"config_id": "fake", "model_name": "fake-model", "url": "http://127.0.0.1:1"})(),
        "fingerprint": "fp",
    })()
    with (
        mock.patch.object(kind, "_sandbox", return_value=sb),
        mock.patch.object(kind, "_grade_episode", side_effect=AssertionError("must not grade on fatal env error")),
    ):
        row = kind._run_external_v2(ctx, entry, rec, model, comp, {}, "check tickets", harness)
    assert sb.closed is True
    assert row["passed"] is None
    assert row["status"] == "environment_error"
    assert row["episode_status"] == "environment_error"
    assert row["grader_status"] == "grader_error"
    assert "-9" in row["environment_error"]
    assert retry_on_resume(row) is True
