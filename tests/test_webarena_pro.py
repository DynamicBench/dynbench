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


def test_webarena_locality_key_and_clustering(tmp_path: Path):
    """WebArenaTask.load exposes canonical sorted sites & site_images while preserving primary sites[0]."""
    from dynbench.execution.locality import default_locality_key, extract_image_refs, order_tasks_by_locality

    digest_a = "sha256:" + "1" * 64
    digest_b = "sha256:" + "2" * 64
    digest_c = "sha256:" + "3" * 64
    (tmp_path / "env").mkdir()
    (tmp_path / "grader").mkdir()
    tasks_path = tmp_path / "tasks.jsonl"
    rows = [
        {
            "task_id": "t1",
            "payload": {"question": "q1", "sites": ["nextcloud", "flight-search"]},
            "reference": {"eval": {"nodes": []}},
        },
        {
            "task_id": "t2",
            "payload": {"question": "q2", "sites": ["acidwave"]},
            "reference": {"eval": {"nodes": []}},
        },
        {
            "task_id": "t3",
            "payload": {"question": "q3", "sites": ["flight-search", "nextcloud", "flight-search"]},
            "reference": {"eval": {"nodes": []}},
        },
        {
            "task_id": "t4",
            "payload": {"question": "q4", "sites": ["acidwave"]},
            "reference": {"eval": {"nodes": []}},
        },
    ]
    tasks_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    entry = {
        "benchmark_id": "synthetic-wap",
        "task_kind": "webarena",
        "revision": "rev-1",
        "tasks": "tasks.jsonl",
        "webarena": {
            "agent_image": {"build": "env"},
            "grader_image": {"build": "grader"},
            "sites": {
                "acidwave": {"image": f"webarenapro/acidwave@{digest_a}", "port": 80},
                "flight-search": {"image": f"webarenapro/flight-search@{digest_b}", "port": 7860},
                "nextcloud": {"image": f"webarenapro/nextcloud@{digest_c}", "port": 80},
            },
        },
    }

    kind = WebArenaTask()
    records = kind.load(tmp_path, entry, limit=10, state_dir=tmp_path / ".local")
    assert len(records) == 4
    # Primary site order preserved for upstream grader's `website = sites[0]`, duplicates removed.
    assert records[0].task.payload["sites"] == ["nextcloud", "flight-search"]
    assert records[2].task.payload["sites"] == ["flight-search", "nextcloud"]
    # Canonical sorted site list + site_images populated for locality & AsyncImagePrefetcher.
    assert records[0].task.payload["webarena_sites"] == ["flight-search", "nextcloud"]
    assert records[2].task.payload["webarena_sites"] == ["flight-search", "nextcloud"]
    assert set(extract_image_refs(records[0])) == {
        f"webarenapro/flight-search@{digest_b}",
        f"webarenapro/nextcloud@{digest_c}",
    }

    # locality_key matches default_locality_key on runner work tuples (kind, entry, record).
    for rec in records:
        assert kind.locality_key(rec) == default_locality_key((kind, entry, rec))
    assert kind.locality_key(records[0]) == "sites:flight-search+nextcloud"
    assert kind.locality_key(records[2]) == "sites:flight-search+nextcloud"
    assert kind.locality_key(records[1]) == "sites:acidwave"

    # order_tasks_by_locality clusters identical site-sets together: [t1, t3, t2, t4].
    work = [(kind, entry, r) for r in records]
    ordered = order_tasks_by_locality(work, key_fn=default_locality_key)
    assert [r.task.task_id for _, _, r in ordered] == ["t1", "t3", "t2", "t4"]


def _synthetic_webarena_stack_fixtures(tmp_path: Path):
    from dynbench.benchmarks.base import RunContext

    digests = {
        "acidwave": "sha256:" + "a" * 64,
        "flight-search": "sha256:" + "b" * 64,
        "minerva-lite": "sha256:" + "c" * 64,
    }
    (tmp_path / "env").mkdir(exist_ok=True)
    (tmp_path / "grader").mkdir(exist_ok=True)
    entry = {
        "benchmark_id": "synthetic-wap",
        "task_kind": "webarena",
        "webarena": {
            "agent_image": {"build": "env"},
            "grader_image": {"build": "grader"},
            "sites": {
                "acidwave": {"image": f"webarenapro/acidwave@{digests['acidwave']}", "port": 80},
                "flight-search": {"image": f"webarenapro/flight-search@{digests['flight-search']}", "port": 7860},
                "minerva-lite": {"image": f"webarenapro/minerva-lite@{digests['minerva-lite']}", "port": 8000},
            },
        },
    }
    record = SimpleNamespace(
        task=SimpleNamespace(
            task_id="wap-3site",
            payload={"question": "q", "sites": ["acidwave", "flight-search", "minerva-lite"]},
        ),
        reference={"eval": {"nodes": []}},
    )
    ctx = RunContext(tmp_path, tmp_path / ".local")
    return ctx, entry, record


def test_webarena_parallel_multi_site_startup_and_isolation(tmp_path: Path, monkeypatch):
    """3-site WebArenaTask launches containers & polls health concurrently in max(site_boot) with strict isolation."""
    import subprocess
    import threading
    import time

    ctx, entry, record = _synthetic_webarena_stack_fixtures(tmp_path)
    kind = WebArenaTask()
    monkeypatch.setattr(kind, "_build_local_image", lambda c, e, k: f"dynbench/fake-{k}:lock")
    monkeypatch.setattr(kind, "_ensure_site_image", lambda c, img: "sha256:present")

    launch_barrier = threading.Barrier(3, timeout=3.0)
    probe_barrier = threading.Barrier(3, timeout=3.0)
    lock = threading.Lock()
    networks_created: list[tuple[str, ...]] = []
    networks_removed: list[str] = []
    containers_started: dict[str, tuple[str, ...]] = {}
    containers_removed: list[str] = []

    def fake_docker(*args, timeout=120, check=True, input_bytes=None, env=None):
        if args[:2] == ("network", "create"):
            with lock:
                networks_created.append(args)
            return subprocess.CompletedProcess(["docker", *args], 0, b"net-id\n", b"")
        if args[:2] == ("network", "rm"):
            with lock:
                networks_removed.append(args[2])
            return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")
        if args[:1] == ("run",):
            cname = args[args.index("--name") + 1]
            if "-svc-" in cname:
                # Barrier proves all 3 site `docker run` calls execute concurrently!
                launch_barrier.wait()
                time.sleep(0.05)
            with lock:
                containers_started[cname] = args
            return subprocess.CompletedProcess(["docker", *args], 0, b"cid\n", b"")
        if args[:1] == ("exec",):
            # Barrier proves all 3 site health-check probes execute concurrently!
            probe_barrier.wait()
            time.sleep(0.05)
            return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")
        if args[:1] == ("rm",):
            with lock:
                containers_removed.append(args[-1])
            return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")
        return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")

    monkeypatch.setattr(kind, "_docker", lambda c: fake_docker)

    stack = kind._start_stack(ctx, entry, record, "run1")
    try:
        assert len(stack["service_names"]) == 3
        # Network MUST be --internal (zero internet egress).
        assert any("--internal" in cmd for cmd in networks_created)
        # Per-episode WP_EVAL_TOKEN passed to every site container, NEVER to agent container!
        token = stack["eval_token"]
        assert len(token) == 48
        agent_cmd = containers_started[stack["agent_name"]]
        assert not any("WP_EVAL_TOKEN" in str(a) for a in agent_cmd)
        assert "--cap-drop=ALL" in agent_cmd
        assert "--security-opt=no-new-privileges" in agent_cmd
        for svc_name in stack["service_names"]:
            svc_cmd = containers_started[svc_name]
            assert f"WP_EVAL_TOKEN={token}" in svc_cmd
    finally:
        kind._teardown_stack(ctx, [stack["agent_name"], *stack["service_names"]], stack["network"])

    assert set(containers_removed) == {stack["agent_name"], *stack["service_names"]}
    assert networks_removed == [stack["network"]]


def test_webarena_partial_site_failure_rolls_back_cleanly(tmp_path: Path, monkeypatch):
    """Partial failure during either parallel container launch OR parallel health polling rolls back all resources."""
    import subprocess
    import threading
    import time

    # Case A: Site 2 fails during parallel `docker run` while sites 1 and 3 succeed concurrently.
    ctx_a, entry_a, record_a = _synthetic_webarena_stack_fixtures(tmp_path)
    kind = WebArenaTask()
    monkeypatch.setattr(kind, "_build_local_image", lambda c, e, k: f"dynbench/fake-{k}:lock")
    monkeypatch.setattr(kind, "_ensure_site_image", lambda c, img: "sha256:present")

    lock_a = threading.Lock()
    removed_a: list[str] = []
    nets_removed_a: list[str] = []
    barrier_a = threading.Barrier(3, timeout=3.0)

    def docker_fail_launch(*args, timeout=120, check=True, input_bytes=None, env=None):
        if args[:1] == ("run",):
            cname = args[args.index("--name") + 1]
            barrier_a.wait()
            if "flight-search" in cname:
                raise subprocess.CalledProcessError(125, ["docker", *args], stderr=b"boom")
            time.sleep(0.05)  # sibling finishes slightly after failing site
            return subprocess.CompletedProcess(["docker", *args], 0, b"cid\n", b"")
        if args[:1] == ("rm",):
            with lock_a:
                removed_a.append(args[-1])
            return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")
        if args[:2] == ("network", "rm"):
            with lock_a:
                nets_removed_a.append(args[2])
            return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")
        return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")

    monkeypatch.setattr(kind, "_docker", lambda c: docker_fail_launch)
    with pytest.raises(subprocess.CalledProcessError):
        kind._start_stack(ctx_a, entry_a, record_a, "fail-launch")

    # All 3 planned site containers + agent + internal network must be torn down!
    assert any("acidwave" in c for c in removed_a)
    assert any("flight-search" in c for c in removed_a)
    assert any("minerva-lite" in c for c in removed_a)
    assert any("-agent-" in c for c in removed_a)
    assert len(nets_removed_a) == 1

    # Case B: All 3 site containers start, then site 2 fails health probe while siblings are still probing.
    ctx_b, entry_b, record_b = _synthetic_webarena_stack_fixtures(tmp_path)
    lock_b = threading.Lock()
    removed_b: list[str] = []
    nets_removed_b: list[str] = []
    agent_killed = threading.Event()

    def docker_fail_probe(*args, timeout=120, check=True, input_bytes=None, env=None):
        if args[:1] == ("exec",):
            script = args[-1]
            if "flight-search" in script:
                return subprocess.CompletedProcess(["docker", *args], 1, b"", b"connection refused")
            # Sibling probes wait for agent removal to prove fast unblock on failure!
            agent_killed.wait(timeout=3.0)
            return subprocess.CompletedProcess(["docker", *args], 1, b"", b"container removed")
        if args[:1] == ("rm",):
            cname = args[-1]
            with lock_b:
                removed_b.append(cname)
            if "-agent-" in cname:
                agent_killed.set()
            return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")
        if args[:2] == ("network", "rm"):
            with lock_b:
                nets_removed_b.append(args[2])
            return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")
        return subprocess.CompletedProcess(["docker", *args], 0, b"ok\n", b"")

    monkeypatch.setattr(kind, "_docker", lambda c: docker_fail_probe)
    with pytest.raises(RuntimeError, match="flight-search"):
        kind._start_stack(ctx_b, entry_b, record_b, "fail-probe")

    assert agent_killed.is_set()
    assert any("acidwave" in c for c in removed_b)
    assert any("flight-search" in c for c in removed_b)
    assert any("minerva-lite" in c for c in removed_b)
    assert any("-agent-" in c for c in removed_b)
    assert len(nets_removed_b) == 1

