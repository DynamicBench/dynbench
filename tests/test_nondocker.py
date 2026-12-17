"""Contract tests plus live, model-free namespace tests on capable Linux hosts."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from dynbench.benchmarks.base import RunContext
from dynbench.benchmarks.kinds.composed import Composed
from dynbench.benchmarks.runner import _resume_fingerprint
from dynbench.cli.main import parser
from dynbench.compose import tools
from dynbench.environments import agent, profiles
from dynbench.execution import (BackendRegistry, DockerRunner, DockerTask, HarnessSpec,
                                NonDockerSandboxBackend, RunEvidence, probe_nondocker_capabilities)
from dynbench.execution.nondocker import SandboxProcess
from dynbench.selection.frozen_panel import freeze_panel, graduation_rows_for_panel, rows_for_panel
from dynbench.selection.screen import independent_rows

ROOT = Path(__file__).resolve().parents[1]
BID = "tau2-bench-upstream"
TASK = DockerTask("fixture", {"number": 17})
SPEC = HarnessSpec("test", "test@sha256:" + "0" * 64, ("python", "-c", "pass"),
                   environment="linux-sandbox", result_mode="stdout-json")


@pytest.fixture(scope="module")
def live():
    report = probe_nondocker_capabilities()
    if not report["ready"]:
        pytest.skip(str(report["missing"]))
    return NonDockerSandboxBackend()


def test_fail_closed_without_namespaces(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    registry = BackendRegistry()
    for platform in ("linux-sandbox", "macos-sandbox"):
        backend = NonDockerSandboxBackend(platform)
        registry.register(platform, backend)
        assert not registry.check(platform)["ready"]
        row = registry.run(replace(SPEC, environment=platform), TASK)
        assert isinstance(row, RunEvidence) and row.status == "runtime_unavailable" and row.stderr
    with pytest.raises(ValueError, match="BackendRegistry"):
        DockerRunner().run(SPEC, TASK)
    for change in ({"env_passthrough": ("HF_TOKEN",)}, {"cap_add": ("SETUID",)}, {"network": "gateway-only"}):
        with pytest.raises(ValueError, match="offline"):
            registry.run(replace(SPEC, **change), TASK)


def test_profile_needs_all_gates_and_matching_recipe(tmp_path):
    def resolve(key, requested="auto"):
        return profiles.resolve_profile(tmp_path, "composed-agent", requested, fingerprint=key)["status"]
    assert resolve("a") == "official-fallback"
    assert resolve("a", "lite") == "lite-unverified"
    gates = dict(manifest_ok=True, oracle_parity=True, noop_parity=True, tasks_checked=2)
    for gate in gates:
        profiles.record_alignment(tmp_path, "agent-nondocker", fingerprint="a", **{**gates, gate: False})
        assert resolve("a") == "official-fallback"
    profiles.record_alignment(tmp_path, "agent-nondocker", fingerprint="a", **gates)
    assert resolve("a") == "lite-aligned"
    assert resolve("a", "official") == "official"
    assert resolve("b") == "official-fallback"
    assert parser().parse_args(["bench", "controls", "--env-profile", "lite"]).env_profile == "lite"


def test_manifest_and_resume_are_scoped(tmp_path, monkeypatch):
    monkeypatch.setattr(NonDockerSandboxBackend, "check", lambda self: {"ready": True})
    entry = json.loads((ROOT / f"configs/benchmarks/entries/{BID}.json").read_text())["catalog"]
    directory = agent.cache_dir(tmp_path, BID, agent.recipe_digest(ROOT, BID))
    (directory / "root/packages").mkdir(parents=True)
    (directory / "root/data").mkdir()
    (directory / "manifest.sha256").write_text(agent.tree_digest(directory / "root"))
    model = SimpleNamespace(fingerprint="model", endpoint=SimpleNamespace(reasoning_effort=None))
    ctx = RunContext(ROOT, tmp_path)
    official = _resume_fingerprint(ctx, Composed(), entry, model)
    assert not agent.agent_fields(ctx, entry)
    ctx = RunContext(ROOT, tmp_path, options={"env_profile": "lite"})
    lite = agent.agent_fields(ctx, entry)
    assert lite["env_profile"] == "lite-unverified"
    assert _resume_fingerprint(ctx, Composed(), entry, model) != official
    profiles.record_alignment(tmp_path, "agent-nondocker", fingerprint=lite["env_fingerprint"],
                              manifest_ok=True, oracle_parity=True, noop_parity=True, tasks_checked=2)
    aligned = RunContext(ROOT, tmp_path)
    assert agent.agent_fields(aligned, entry)["env_profile"] == "lite-aligned"
    assert _resume_fingerprint(aligned, Composed(), entry, model) != official
    (directory / "root/data/changed").write_text("changed")
    with pytest.raises(ValueError, match="manifest"):
        agent.agent_fields(RunContext(ROOT, tmp_path), entry)


def test_unverified_panel_cannot_mix_even_across_models():
    official = dict(benchmark_id=BID, task_id="x", model_config_id="a", model_config_fingerprint="model",
                    protocol_fingerprint_sha256="p", max_output_tokens=128, passed=False)
    lite = {**official, "model_config_id": "b", "env_profile": "lite-unverified", "env_fingerprint": "r"}
    with pytest.raises(ValueError, match="separate panel"):
        independent_rows([official, lite])
    with pytest.raises(ValueError, match="separate panel"):
        freeze_panel([official, lite], ["a", "b"], min_attempts=1)
    frozen = freeze_panel([lite], ["b"], min_attempts=1)
    kept, dropped = rows_for_panel([lite, {**official, "model_config_id": "b"}], frozen)
    assert kept == [lite] and dropped == {"protocol_mismatch": 1}


def test_frozen_panel_checks_environment_errors_and_challengers():
    official = dict(benchmark_id=BID, task_id="x", model_config_id="panel", model_config_fingerprint="m",
                    max_output_tokens=128, composition_sha256="c", judge_model_config_fingerprint="j", passed=False)
    lite = {**official, "env_profile": "lite-unverified", "env_fingerprint": "r"}
    other = {**lite, "env_fingerprint": "other"}
    for source, wrong in ((official, lite), (lite, official), (lite, other)):
        frozen = freeze_panel([source], ["panel"], min_attempts=1)
        error = dict(status="environment_error", passed=None, max_output_tokens=None)
        valid = {**source, **error}
        kept, dropped = rows_for_panel([valid, {**wrong, **error}, {**valid, "benchmark_id": "unknown"}], frozen)
        assert kept == [valid]
        assert dropped == {"protocol_mismatch": 1, "benchmark_not_in_panel": 1}

        challenger = dict(model_config_id="challenger", protocol_fingerprint_sha256="new", passed=True)
        match = {**source, **challenger}
        mismatch = {**wrong, **challenger}
        no_judge = dict(passed=None, judge_model_config_fingerprint=None)
        valid_unscored = {**match, **no_judge}
        raw = [match, mismatch, valid_unscored, {**mismatch, **no_judge}]
        assert graduation_rows_for_panel(raw, [source], frozen) == [source, match, valid_unscored]

    # Older single-benchmark journals store the protocol directly on the member.
    legacy = {**lite, "benchmark_id": None}
    frozen = freeze_panel([legacy], ["panel"], min_attempts=1)
    kept, dropped = rows_for_panel([legacy, {**official, "benchmark_id": None}], frozen)
    assert kept == [legacy] and dropped == {"protocol_mismatch": 1}


def test_docker_factory_and_mount_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "Sandbox", lambda *args, **kwargs: args)
    assert tools.open_tool_sandbox("img", "script", {}, "test") == ("img", "script", {}, "test")
    asset = tmp_path / "asset"
    asset.write_text("fixture")
    (tmp_path / "link").symlink_to(asset)
    (tmp_path / "dir").symlink_to(tmp_path, target_is_directory=True)
    profile = {"asset_root": tmp_path, "mounts": {}, "script_sha256": tools.sha("")}
    for target, source in (("/tmp/x", asset), ("/assets/../x", asset), ("/assets/x", tmp_path / "link"),
                           ("/assets/x", tmp_path / "dir/asset"), ("/assets/x", ROOT / "AGENTS.md"),
                           ("/assets/x", tmp_path / "dir/../asset")):
        with pytest.raises(ValueError):
            tools.open_tool_sandbox(None, "", {}, "fixture", profile=profile, mounts={target: source})


def test_harness_limits_network_files_and_identity(live, monkeypatch, tmp_path):
    monkeypatch.setenv("HF_TOKEN", "synthetic-only")
    secret = tmp_path / ".env"
    secret.write_text("synthetic-only")
    script = f"""
import json, os, resource, socket
from pathlib import Path
assert 'HF_TOKEN' not in os.environ and not Path({str(secret)!r}).exists()
assert not any(Path(p).exists() for p in ('/proc', '/sys', '/root', '/.env'))
assert os.getuid() == os.getgid() == 52005 and os.getgroups() == [] and os.getpid() == 1
assert [name for _, name in socket.if_nameindex()] == ['lo']
with socket.socket() as s:
    s.settimeout(0.2)
    assert s.connect_ex(('192.0.2.1', 80)) != 0
for name, limit in dict(CPU=6, AS=512<<20, FSIZE=65536, NOFILE=256, NPROC=32).items():
    assert resource.getrlimit(getattr(resource, 'RLIMIT_' + name)) == (limit, limit)
data = json.loads(Path('/input/task.json').read_text())
Path('/output/trace.jsonl').write_text('{{"step":1}}\\n')
Path('/output/result.json').write_text(json.dumps(data['payload']))
"""
    spec = replace(SPEC, command=("python", "-c", script), result_mode="file", max_seconds=6, memory_mb=512,
                   pids_limit=32, max_output_bytes=65536)
    row = live.run(spec, TASK, run_id="fixture", state_dir=tmp_path)
    assert row.status == "completed", row.stderr
    assert row.result == TASK.payload and row.trace == ({"step": 1},)
    assert live.run(spec, TASK, run_id="fixture", state_dir=tmp_path) == row
    with pytest.raises(ValueError, match="different task"):
        live.run(spec, replace(TASK, task_id="another"), run_id="fixture", state_dir=tmp_path)


def test_timeout_reaps_process_tree_and_cleans_workspace(live):
    with SandboxProcess(harness="import os,time;os.fork();time.sleep(30)", timeout=4) as session:
        root = session.root
        pid = session.pgid
        with pytest.raises(TimeoutError):
            session.read_output(0.2, 1024)
    assert not root.exists() and not Path(f"/proc/{pid}").exists()
    session.close()
    spec = replace(SPEC, command=("python", "-c", "import time;time.sleep(10)"), max_seconds=1)
    assert live.run(spec, TASK).status == "environment_timeout_error"


def test_same_tool_server_readonly_assets_and_fresh_state(live, tmp_path):
    asset = tmp_path / "file"
    asset.write_text("hello")
    asset.chmod(0o600)
    profile = {"asset_root": tmp_path, "mounts": {"/opt/tool_server.py": ROOT / f"benchmarks/{BID}/env/tool_server.py"}}
    script = """
from pathlib import Path
class Environment:
    tools = []
    def __init__(self, task):
        self.file = Path('/tmp/marker')
        assert not self.file.exists()
        self.file.touch()
    def state(self):
        return {'value': Path('/assets/file').read_text()}
    def call(self, name, arguments):
        Path('/assets/file').write_text('changed')
"""
    profile["script_sha256"] = tools.sha(script)
    for _ in range(2):
        sb = tools.open_tool_sandbox(None, script, {}, "fixture", profile=profile, mounts={"/assets/file": asset})
        try:
            assert sb.request({"op": "tools"}) == {"tools": []}
            assert not sb.request({"op": "call", "name": "write", "arguments": {}})["ok"]
            assert sb.request({"op": "state"}) == {"state": {"value": "hello"}}
        finally:
            sb.close()
        assert not sb.session.root.exists()
    assert asset.stat().st_mode & 0o777 == 0o600


def test_composed_routes_lite_without_resolving_an_image(tmp_path, monkeypatch):
    kind = Composed()
    ctx = RunContext(ROOT, tmp_path, options={"env_profile": "lite"})
    script = tmp_path / "script"
    script.write_text("pinned")
    entry = {"benchmark_id": BID, "composition": {"interaction": {"type": "tools", "environment": {"source": "fixture"}}}}
    profile = {"env_profile": "lite-unverified", "env_fingerprint": "fixture"}
    monkeypatch.setattr(agent, "agent_profile", lambda *args: profile)
    monkeypatch.setattr(kind, "_fetch", lambda *args: script)
    monkeypatch.setattr(tools, "open_tool_sandbox", lambda image, text, task, name, **kw: (image, text, task, kw["profile"]))
    record = SimpleNamespace(task=SimpleNamespace(task_id="id", payload={"environment": {"case": 1}}))
    got = kind._sandbox(ctx, entry, record, entry["composition"], "test")
    assert got == (None, "pinned", {"environment": {"case": 1}, "assets": {}}, profile)
    assert ctx._runner is None


def test_tool_timeout_and_source_integrity(live, tmp_path):
    script = """
import time
class Environment:
    tools = []
    def __init__(self, task): pass
    def call(self, name, arguments): time.sleep(10)
"""
    profile = {"asset_root": tmp_path, "script_sha256": tools.sha(script),
               "mounts": {"/opt/tool_server.py": ROOT / f"benchmarks/{BID}/env/tool_server.py"}}
    with pytest.raises(ValueError, match="digest"):
        tools.open_tool_sandbox(None, script + "# changed", {}, "fixture", profile=profile)
    sb = tools.open_tool_sandbox(None, script, {}, "fixture", profile=profile, timeout=1)
    with pytest.raises(TimeoutError):
        sb.request({"op": "call", "name": "wait", "arguments": {}})
    assert sb.proc.poll() is not None and not sb.session.root.exists()
    sb.close()


def test_harness_rejects_unbounded_or_unsafe_outputs(live):
    for code in ("print('X' * 10000)", "import os;os.symlink('/input/task.json','/output/result.json')",
                 "import os;os.mkfifo('/output/trace.jsonl')"):
        row = live.run(replace(SPEC, command=("python", "-c", code), max_output_bytes=1024), TASK)
        assert row.status == "protocol_error" and row.result is None
