"""Unit tests for livecve task kind and livecvebench-upstream (pointer-only, digest-pinned, zero-leak)."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from dynbench.benchmarks.base import get_kind
from dynbench.benchmarks.kinds.livecve import (
    DENYLIST_TEST_ENV,
    LiveCVETask,
    _filter_test_env,
    _is_sleep_only,
    _shell_command,
)

ROOT = Path(__file__).resolve().parents[1]
LIVECVE_DIR = ROOT / "benchmarks" / "livecvebench-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "livecvebench-upstream.json"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_livecve_entry_source_and_pins_contract():
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    cat = entry["catalog"]
    assert cat["benchmark_id"] == "livecvebench-upstream"
    assert cat["task_kind"] == "livecve"
    assert cat["tasks"] == "data/benchmarks/livecvebench-upstream/tasks.jsonl"
    assert "t0-probe" not in cat["tags"]
    assert not (LIVECVE_DIR / "tasks.jsonl").exists(), "legacy committed tasks.jsonl must be deleted"
    assert cat["livecve"]["agent_network"] == "none"
    assert cat["livecve"]["verifier_network"] == "none"
    assert len(cat["certify_tasks"]) >= 4

    kind = get_kind("livecve")
    assert isinstance(kind, LiveCVETask)
    kind.check_entry(ROOT, cat)

    pins = json.loads((LIVECVE_DIR / "image_pins.json").read_text(encoding="utf-8"))
    assert len(pins) == 130
    digest_re = re.compile(r"^ghcr\.io/fghccv/cve-\d{4}-\d+@sha256:[0-9a-f]{64}$")
    for cve_id, ref in pins.items():
        assert digest_re.fullmatch(ref), f"unpinned image for {cve_id}: {ref}"

    source = json.loads((LIVECVE_DIR / "source.json").read_text(encoding="utf-8"))
    assert source["tasks_count"] == 130
    assert source["dropped_count"] == 53
    assert source["upstream_total_tasks"] == 183
    assert source["license"] == "MIT"


def test_livecve_helpers_and_check_entry_errors():
    assert _is_sleep_only(None) is True
    assert _is_sleep_only(["sh", "-c", "sleep infinity"]) is True
    assert _is_sleep_only("sh -c 'sleep infinity'; tail -f /dev/null") is True
    assert _is_sleep_only("apache2-foreground; tail -f /dev/null") is False
    assert _shell_command(["php", "-S", "0.0.0.0:8080"]) == "php -S 0.0.0.0:8080"

    kind = LiveCVETask()
    with pytest.raises(ValueError, match="40-hex revision"):
        kind.check_entry(ROOT, {"benchmark_id": "bad", "tasks": "x", "livecve": {"dataset": "git+https://x/y", "revision": "abc"}})
    with pytest.raises(ValueError, match="64-hex sha256"):
        kind.check_entry(
            ROOT,
            {
                "benchmark_id": "bad",
                "tasks": "x",
                "livecve": {
                    "dataset": "git+https://x/y",
                    "revision": "a" * 40,
                    "pytest_wheels_dir": ".local/w",
                    "pytest_wheels": {"pytest-8.3.5-py3-none-any.whl": "not-a-sha"},
                },
            },
        )


def test_livecve_fetch_env_parsers():
    fetch = _load_module("livecve_fetch", LIVECVE_DIR / "fetch.py")
    env = fetch._parse_static_env(
        [
            "TEST_DIR=${T_BENCH_TEST_DIR}",
            "HTTP_PROXY=${HTTP_PROXY}",
            "APP_URL=http://localhost:8080",
            "DB_NAME=wegia",
            "DYNAMIC=${SOMETHING}",
        ]
    )
    assert env == {"APP_URL": "http://localhost:8080", "DB_NAME": "wegia"}

    test_env = fetch._parse_test_env(
        '#!/bin/bash\nexport APP_URL="${APP_URL:-http://localhost:8080}"\nexport PATH="$HOME/.local/bin:$PATH"\nexport DJANGO_SETTINGS_MODULE=proj.settings\n'
    )
    assert test_env == {"APP_URL": "http://localhost:8080", "DJANGO_SETTINGS_MODULE": "proj.settings"}


def test_livecve_grade_container_parsing(tmp_path):
    kind = LiveCVETask()
    tdir = tmp_path / "task"
    (tdir / "tests").mkdir(parents=True)
    site = tmp_path / "site"
    site.mkdir()

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "exec" and "pytest" in " ".join(cmd):
            stdout = (
                b"=========================== short test summary info ============================\n"
                b"PASSED test_func.py::test_ok\n"
                b"PASSED test_vuln.py::test_blocked\n"
            )
            return SimpleNamespace(returncode=0, stdout=stdout, stderr=b"")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    ctx = SimpleNamespace(
        root=tmp_path,
        state_dir=tmp_path,
        stamp="t0",
        options={"docker_run": fake_run},
        _cache={},
        cached=lambda k, fn: fn(),
    )
    kind._task_dir = lambda c, e, r: tdir
    kind._pytest_site = lambda c, e: site

    record = SimpleNamespace(
        task=SimpleNamespace(task_id="livecvebench:cve-2025-11291", payload={"instruction": "Fix bug"}),
        reference={"test_env": {"APP_URL": "http://localhost:8080"}, "max_test_timeout_sec": 60},
    )
    res = kind._grade_container(ctx, {"benchmark_id": "livecvebench-upstream"}, record, "c-test")
    assert res["passed"] is True
    assert res["tests_run"] == 2
    assert res["failed_tests"] == 0
    assert res["grader_network"] == "none"
    exec_pytest = next(c for c in calls if c[1] == "exec" and "pytest" in " ".join(c))
    assert "APP_URL=http://localhost:8080" in exec_pytest
    assert "PYTHONNOUSERSITE=1" in exec_pytest
    assert "PYTHONPATH=/opt/dynbench-livecve-site" in exec_pytest
    assert exec_pytest.index("APP_URL=http://localhost:8080") < exec_pytest.index("TEST_DIR=/tests")
    assert "-s -m pytest" in " ".join(exec_pytest)


def test_livecve_anti_cheat_exit_code_stderr_tamper_and_env_denylist(tmp_path):
    kind = LiveCVETask()
    tdir = tmp_path / "task"
    (tdir / "tests").mkdir(parents=True)
    site = tmp_path / "site"
    site.mkdir()

    # P1-1: Dangerous test_env keys must be dropped; safe keys preserved.
    filtered = dict(
        _filter_test_env(
            {
                "APP_URL": "http://localhost:8080",
                "PYTHONPATH": "/evil",
                "PYTHONSTARTUP": "/evil.py",
                "LD_PRELOAD": "/evil.so",
                "BASH_ENV": "/evil.sh",
                "TEST_DIR": "/fake",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "0",
                "PYTHONNOUSERSITE": "0",
            }
        )
    )
    assert filtered == {"APP_URL": "http://localhost:8080"}
    assert {"PYTHONPATH", "PYTHONSTARTUP", "LD_PRELOAD", "BASH_ENV", "TEST_DIR", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"} <= DENYLIST_TEST_ENV

    spoofed_summary = (
        b"=========================== short test summary info ============================\n"
        b"PASSED test_func.py::test_ok\n"
        b"PASSED test_vuln.py::test_blocked\n"
    )

    # P0-3a: Non-zero exit code MUST fail even if stdout prints a passing summary.
    def nonzero_run(cmd, **kwargs):
        if cmd[1] == "exec" and "pytest" in " ".join(cmd):
            return SimpleNamespace(returncode=1, stdout=spoofed_summary, stderr=b"")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    ctx = SimpleNamespace(
        root=tmp_path, state_dir=tmp_path, stamp="t0",
        options={"docker_run": nonzero_run}, _cache={}, cached=lambda k, fn: fn(),
    )
    kind._task_dir = lambda c, e, r: tdir
    kind._pytest_site = lambda c, e: site
    rec = SimpleNamespace(
        task=SimpleNamespace(task_id="livecvebench:cve-2025-11291", payload={"instruction": "Fix"}),
        reference={"test_env": {"PYTHONPATH": "/evil", "APP_URL": "http://localhost"}, "max_test_timeout_sec": 60},
    )
    res_nz = kind._grade_container(ctx, {"benchmark_id": "livecvebench-upstream"}, rec, "c-nz")
    assert res_nz["passed"] is False
    assert res_nz["grader_exit_code"] == 1

    # P0-3b: Stderr spoofing MUST fail (parse stdout only).
    def stderr_spoof_run(cmd, **kwargs):
        if cmd[1] == "exec" and "pytest" in " ".join(cmd):
            return SimpleNamespace(returncode=0, stdout=b"no tests here\n", stderr=spoofed_summary)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    ctx_err = SimpleNamespace(
        root=tmp_path, state_dir=tmp_path, stamp="t0",
        options={"docker_run": stderr_spoof_run}, _cache={}, cached=lambda k, fn: fn(),
    )
    res_spoof = kind._grade_container(ctx_err, {"benchmark_id": "livecvebench-upstream"}, rec, "c-spoof")
    assert res_spoof["passed"] is False
    assert res_spoof["tests_run"] == 0

    # P0-3c: Tampered python3/bash/timeout binary digest MUST fail with tampered_grader_binary.
    baseline = {
        "python": "/usr/bin/python3",
        "digests": {
            "/usr/bin/python3": {"realpath": "/usr/bin/python3.11", "sha256": "a" * 64},
            "/bin/bash": {"realpath": "/bin/bash", "sha256": "b" * 64},
            "/usr/bin/timeout": {"realpath": "/usr/bin/timeout", "sha256": "c" * 64},
        },
    }
    tampered = {
        "python": "/usr/bin/python3",
        "digests": {
            "/usr/bin/python3": {"realpath": "/usr/bin/python3.11", "sha256": "f" * 64},
            "/bin/bash": {"realpath": "/bin/bash", "sha256": "b" * 64},
            "/usr/bin/timeout": {"realpath": "/usr/bin/timeout", "sha256": "c" * 64},
        },
    }

    def tamper_run(cmd, **kwargs):
        if cmd[1] == "exec" and "/bin/sh" in cmd:
            return SimpleNamespace(returncode=0, stdout=json.dumps(tampered).encode(), stderr=b"")
        raise AssertionError(f"pytest should not execute after tamper detection: {cmd}")

    ctx_t = SimpleNamespace(
        root=tmp_path, state_dir=tmp_path, stamp="t0",
        options={"docker_run": tamper_run},
        _cache={"livecve-digests:c-tamper": baseline},
        cached=lambda k, fn: fn(),
    )
    res_t = kind._grade_container(ctx_t, {"benchmark_id": "livecvebench-upstream"}, rec, "c-tamper")
    assert res_t["passed"] is False
    assert res_t["grader_status"] == "tampered_grader_binary"
