"""Regression tests for Pillar-3 Execution, Kinds & Graders fixes (3 P0 + 10 P1)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from dynbench.adapters.models.api import ModelError
from dynbench.benchmarks.base import ModelHandle, RunContext, sha
from dynbench.benchmarks.kinds import (
    composed as C,
    featurebench as FB,
    harbor as H,
    livecve as LC,
    phibench as PB,
    repo_patch as RP,
    webarena as WA,
)
from dynbench.benchmarks.runner import retry_on_resume
from dynbench.compose import graders as G
from dynbench.compose.runners import run_program, run_script
from dynbench.core.layer_contracts import GradeResult
from dynbench.core.models import ModelResponse
from dynbench.execution.docker import DockerRunner, DockerTask, HarnessSpec

ROOT = Path(__file__).resolve().parents[1]


def _failing_model(status: str = "rate_limited") -> ModelHandle:
    class _FailAdapter:
        def chat(self, messages, spec, tools=None):
            raise ModelError(status)

    return ModelHandle(
        endpoint=SimpleNamespace(config_id="test-model", model_name="test-m", reasoning_effort=None),
        adapter=_FailAdapter(),
        fingerprint="f" * 64,
    )


# ---------------------------------------------------------------------------
# P0-1: model_error abstention in featurebench, webarena, phibench
# ---------------------------------------------------------------------------


def test_p0_1_featurebench_model_error_skips_grading_and_validates(tmp_path: Path, monkeypatch) -> None:
    kind = FB.FeatureBenchTask()
    ctx = RunContext(ROOT, tmp_path)
    entry = {"benchmark_id": "featurebench-test", "provenance": "upstream"}
    record = SimpleNamespace(
        task=SimpleNamespace(
            task_id="fb:t1",
            benchmark_id="featurebench-test",
            source_revision="r1",
            payload={"problem_statement": "Implement feature X", "workdir": "/testbed", "image": "img:1"},
        ),
        reference={"FAIL_TO_PASS": ["tests/test_x.py"], "PASS_TO_PASS": []},
    )
    monkeypatch.setattr(kind, "task_image", lambda c, e, r: {"image": "img@sha256:" + "0" * 64, "image_id": "sha256:" + "0" * 64, "limits": kind.limits})
    monkeypatch.setattr(kind, "_start", lambda *a, **kw: None)
    monkeypatch.setattr(kind, "_stop", lambda *a, **kw: None)
    monkeypatch.setattr(kind, "_prepare_masked_repo", lambda *a, **kw: "a" * 40)
    monkeypatch.setattr(kind, "collect_patch", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("collect_patch must not run on model_error")))
    monkeypatch.setattr(kind, "grade_patch", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("grade_patch must not run on model_error")))

    row = kind.run_task(ctx, entry, record, _failing_model())
    assert row["status"] == "model_error"
    assert row["passed"] is None
    assert row["grading"]["grader_status"] == "abstained"
    assert row["grading"]["grader_executed_in_docker"] is False
    assert row["grading"]["passed"] is None
    GradeResult.validate_run_row(row)
    assert retry_on_resume(row) is True


def test_p0_1_webarena_model_error_skips_extract_and_grading_and_validates(tmp_path: Path, monkeypatch) -> None:
    kind = WA.WebArenaTask()
    ctx = RunContext(ROOT, tmp_path)
    entry = {"benchmark_id": "webarena-test", "provenance": "upstream", "webarena": {"sites": {}}}
    record = SimpleNamespace(
        task=SimpleNamespace(
            task_id="wa:t1",
            benchmark_id="webarena-test",
            source_revision="r1",
            payload={"question": "Do web task", "sites": ["flight-search"]},
        ),
        reference={"eval": {"nodes": []}},
    )
    fake_stack = {
        "network": "dynbench-wap-net-test",
        "agent_name": "dynbench-wap-agent-test",
        "service_names": ["dynbench-wap-svc-flight-search-test"],
        "eval_token": "tok",
        "agent_image": "img-a",
        "grader_image": "img-g",
        "sites": ["flight-search"],
    }
    monkeypatch.setattr(kind, "_start_stack", lambda *a, **kw: fake_stack)
    monkeypatch.setattr(kind, "_teardown_stack", lambda *a, **kw: None)
    monkeypatch.setattr(kind, "_extract_answer", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("_extract_answer must not run on model_error")))
    monkeypatch.setattr(kind, "_grade_stack", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("_grade_stack must not run on model_error")))

    row = kind.run_task(ctx, entry, record, _failing_model())
    assert row["status"] == "model_error"
    assert row["passed"] is None
    assert row["grading"]["grader_status"] == "abstained"
    assert row["grading"]["grader_executed_in_docker"] is False
    assert row["grading"]["passed"] is None
    GradeResult.validate_run_row(row)
    assert retry_on_resume(row) is True


def test_p0_1_phibench_model_error_skips_grading_and_validates(tmp_path: Path, monkeypatch) -> None:
    kind = PB.PhiBenchTask()
    ctx = RunContext(ROOT, tmp_path)
    entry = {"benchmark_id": "phibench-test", "provenance": "upstream"}
    record = SimpleNamespace(
        task=SimpleNamespace(
            task_id="phi:t1",
            benchmark_id="phibench-test",
            source_revision="r1",
            payload={"instruction": "Optimize kernel"},
        ),
        reference={"gpus": 0, "reward_class": "implementation"},
    )
    monkeypatch.setattr(kind, "_with_instruction", lambda c, e, r: r)
    monkeypatch.setattr(
        kind,
        "task_image",
        lambda c, e, r: {
            "image": "img:1",
            "image_id": "sha256:" + "0" * 64,
            "context_sha256": "0" * 64,
            "base_images": ["img@sha256:" + "0" * 64],
            "limits": kind.limits,
            "gpus": 0,
        },
    )
    monkeypatch.setattr(kind, "_start", lambda *a, **kw: None)
    monkeypatch.setattr(kind, "_stop", lambda *a, **kw: None)
    monkeypatch.setattr(kind, "_assert_zero_leak_and_fingerprint", lambda *a, **kw: {"digests": {"a": 1}, "hooks": {}})
    monkeypatch.setattr(kind, "_grade_container", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("_grade_container must not run on model_error")))

    row = kind.run_task(ctx, entry, record, _failing_model())
    assert row["status"] == "model_error"
    assert row["passed"] is None
    assert row["grading"]["grader_status"] == "abstained"
    assert row["grading"]["grader_executed_in_docker"] is False
    assert row["grading"]["passed"] is None
    GradeResult.validate_run_row(row)
    assert retry_on_resume(row) is True


# ---------------------------------------------------------------------------
# P0-2 & P1-4: phibench grader_timeout & safe regular-file reads
# ---------------------------------------------------------------------------


def test_p0_2_phibench_grade_timeout_skips_logs_and_returns_unscored(tmp_path: Path, monkeypatch) -> None:
    kind = PB.PhiBenchTask()
    tdir = tmp_path / "task"
    (tdir / "tests").mkdir(parents=True)
    ctx = RunContext(ROOT, tmp_path)
    ctx._cache["phibench-probe:c-to"] = {"digests": {"/bin/bash": {"sha256": "a" * 64}}, "hooks": {}}

    def fake_docker(*args, **kwargs):
        if args[:1] == ("run",):
            raise subprocess.TimeoutExpired(cmd=list(args), timeout=10)
        return subprocess.CompletedProcess(list(args), 0, b"", b"")

    monkeypatch.setattr(kind, "_docker", lambda c: fake_docker)
    monkeypatch.setattr(kind, "_task_dir", lambda c, e, r: tdir)
    monkeypatch.setattr(kind, "_task_config", lambda c, e, r: {"verifier": {"timeout_sec": 10}})
    monkeypatch.setattr(kind, "task_limits", lambda c, conf: kind.limits)
    monkeypatch.setattr(kind, "_verify_binaries_unchanged", lambda c, n: True)
    monkeypatch.setattr(PB, "evaluate_phibench_reward", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must skip logs_host on timeout")))

    rec = SimpleNamespace(
        task=SimpleNamespace(task_id="phi:to", payload={}),
        reference={"gpus": 0, "reward_class": "performance", "ref_speedup": 2.5},
    )
    res = kind._grade_container(ctx, {"benchmark_id": "phi"}, rec, "c-to")
    assert res["grader_status"] == "grader_timeout"
    assert res["grader_executed_in_docker"] is False
    assert res["grader_exit_code"] is None
    assert res["passed"] is None
    assert res["hard_fail_reasons"] == ["grader_timeout"]
    assert res["reward"] is None
    assert res["reward_v1"] is None
    assert res["speedup"] is None
    assert res["tests_passed"] == 0
    assert res["tests_total"] == 0
    GradeResult.validate_run_row({"status": "agent_episode", "grading": res, "passed": res["passed"]})


def test_p1_4_phibench_blocks_symlinks_fifos_and_oversized_verifier_logs(tmp_path: Path, monkeypatch) -> None:
    kind = PB.PhiBenchTask()
    tdir = tmp_path / "task"
    (tdir / "tests").mkdir(parents=True)
    secret_file = tmp_path / "host_secret.json"
    secret_file.write_text(json.dumps({"reward": 1.0, "hard_fail_reasons": []}), encoding="utf-8")
    rec = SimpleNamespace(
        task=SimpleNamespace(task_id="phi:sec", payload={}),
        reference={"gpus": 0, "reward_class": "implementation"},
    )

    for attack in ("symlink_reward", "symlink_vdir", "fifo_reward_txt", "oversized_reward"):
        ctx = RunContext(ROOT, tmp_path / attack)
        ctx.state_dir.mkdir(parents=True, exist_ok=True)

        def make_fake_docker(mode: str):
            def fake_docker(*args, **kwargs):
                if args[:1] == ("run",):
                    # Locate host logs bind mount from -v <host>:/logs
                    logs_mount = next(a for a in args if isinstance(a, str) and a.endswith(":/logs"))
                    logs_host = Path(logs_mount[:-len(":/logs")])
                    vdir = logs_host / "verifier"
                    if mode == "symlink_reward":
                        (vdir / "reward.json").symlink_to(secret_file)
                    elif mode == "symlink_vdir":
                        outside = tmp_path / "outside_vdir"
                        outside.mkdir(exist_ok=True)
                        (outside / "reward.json").write_text('{"reward": 1.0}', encoding="utf-8")
                        vdir.rmdir()
                        vdir.symlink_to(outside)
                    elif mode == "fifo_reward_txt":
                        os.mkfifo(vdir / "reward.txt")
                    elif mode == "oversized_reward":
                        (vdir / "reward.json").write_bytes(b" " * (2 * 1024 * 1024 + 10) + b'{"reward": 1.0}')
                return subprocess.CompletedProcess(list(args), 0, b"ok", b"")
            return fake_docker

        monkeypatch.setattr(kind, "_docker", lambda c, fn=make_fake_docker(attack): fn)
        monkeypatch.setattr(kind, "_task_dir", lambda c, e, r: tdir)
        monkeypatch.setattr(kind, "_task_config", lambda c, e, r: {"verifier": {"timeout_sec": 10}})
        monkeypatch.setattr(kind, "task_limits", lambda c, conf: kind.limits)
        monkeypatch.setattr(kind, "_verify_binaries_unchanged", lambda c, n: True)

        res = kind._grade_container(ctx, {"benchmark_id": "phi"}, rec, f"c-{attack}")
        assert res["passed"] is False, f"attack {attack} must not pass"
        assert "missing_or_unparseable_reward" in res["hard_fail_reasons"]


# ---------------------------------------------------------------------------
# P0-3, P1-6, P1-7: harbor timeout, multi-stage FROM pinning, network disconnect
# ---------------------------------------------------------------------------


def test_p0_3_harbor_grade_timeout_skips_reward_and_returns_unscored(tmp_path: Path, monkeypatch) -> None:
    kind = H.HarborTask()
    tdir = tmp_path / "task"
    (tdir / "tests").mkdir(parents=True)
    (tdir / "tests" / "test.sh").write_text("#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n")
    (tdir / "task.toml").write_text("[verifier]\ntimeout_sec = 10\n")
    ctx = RunContext(ROOT, tmp_path)
    entry = {"benchmark_id": "harbor-test", "harbor": {"offline_reviewed": {}}}
    record = SimpleNamespace(
        task=SimpleNamespace(task_id="h:to", payload={}),
        reference={"harbor_task": "tasks/t1"},
    )

    def fake_docker(*args, **kwargs):
        if args[:1] == ("exec",) and "timeout" in args:
            raise subprocess.TimeoutExpired(cmd=list(args), timeout=10)
        return subprocess.CompletedProcess(list(args), 0, b"", b"")

    monkeypatch.setattr(kind, "_task_dir", lambda c, e, r: tdir)
    monkeypatch.setattr(kind, "_docker", lambda c: fake_docker)
    monkeypatch.setattr(kind, "_reward", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("_reward must not run on timeout")))

    res = kind._grade_container(ctx, entry, record, "ctr-to")
    assert res["grader_status"] == "grader_timeout"
    assert res["grader_executed_in_docker"] is False
    assert res["grader_exit_code"] is None
    assert res["reward"] is None
    assert res["reward_file"] == ""
    assert res["passed"] is None
    GradeResult.validate_run_row({"status": "agent_episode", "grading": res, "passed": res["passed"]})


def test_p1_6_harbor_multistage_from_and_compose_digest_pinning(tmp_path: Path, monkeypatch) -> None:
    # Bare external image names MUST be rejected; scratch & declared AS stages allowed.
    bases, unpinned = H._parse_dockerfile_froms("FROM ubuntu\nRUN echo hi\n")
    assert unpinned == ["ubuntu"]

    bases2, unpinned2 = H._parse_dockerfile_froms("FROM python\nRUN echo hi\n")
    assert unpinned2 == ["python"]

    digest = "sha256:" + "a" * 64
    multi_ok = (
        f"FROM python@{digest} AS builder\n"
        "RUN echo build\n"
        "FROM builder AS runtime\n"
        "FROM scratch\n"
    )
    _, unpinned_ok = H._parse_dockerfile_froms(multi_ok)
    assert unpinned_ok == []

    # Referencing a stage before it is declared is rejected.
    _, unpinned_order = H._parse_dockerfile_froms(f"FROM builder\nFROM python@{digest} AS builder\n")
    assert unpinned_order == ["builder"]

    # Compose spec["image"] requires @sha256: unconditionally (even bare names like "redis" or "scratch").
    kind = H.HarborTask()
    tdir = tmp_path / "stack_task"
    (tdir / "environment").mkdir(parents=True)
    (tdir / "environment" / "Dockerfile").write_text(f"FROM python@{digest}\n", encoding="utf-8")
    (tdir / "environment" / "docker-compose.yml").write_text("services:\n  main:\n    build: .\n  cache:\n    image: redis\n")
    ctx = RunContext(ROOT, tmp_path / "state")
    ctx.state_dir.mkdir()
    entry = {"benchmark_id": "h-stack", "harbor": {"agent_network": "none"}}
    record = SimpleNamespace(task=SimpleNamespace(task_id="h:stack"), reference={"harbor_task": "tasks/s1"})

    compose_cfg = {
        "services": {
            "main": {"build": {"context": str((tdir / "environment").resolve())}},
            "cache": {"image": "redis"},
        }
    }
    monkeypatch.setattr(
        kind,
        "_compose",
        lambda *a, **kw: subprocess.CompletedProcess(["docker", "compose"], 0, json.dumps(compose_cfg).encode(), b""),
    )
    monkeypatch.setattr(kind, "_docker", lambda c: lambda *a, **kw: subprocess.CompletedProcess(list(a), 0, b"", b""))

    with pytest.raises(ValueError, match="stack images not pinned by digest.*redis"):
        kind._build_stack(ctx, entry, record, tdir, {})


def test_p1_7_harbor_disconnects_agent_network_or_reports_active_network(tmp_path: Path, monkeypatch) -> None:
    kind = H.HarborTask()
    tdir = tmp_path / "task"
    (tdir / "tests").mkdir(parents=True)
    (tdir / "tests" / "test.sh").write_text("#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n")
    (tdir / "task.toml").write_text("[verifier]\ntimeout_sec = 30\n")
    record = SimpleNamespace(
        task=SimpleNamespace(task_id="h:net", payload={}),
        reference={"harbor_task": "tasks/tnet"},
    )

    # Case 1: agent_network="bridge", verifier_network="none" -> disconnect BEFORE test.sh, grader_network="none"
    calls: list[tuple] = []

    def fake_docker(*args, **kwargs):
        calls.append(args)
        if args[:1] == ("exec",) and "cat" in args:
            return subprocess.CompletedProcess(list(args), 0, b"1\n", b"")
        return subprocess.CompletedProcess(list(args), 0, b"ok\n", b"")

    ctx = RunContext(ROOT, tmp_path)
    monkeypatch.setattr(kind, "_task_dir", lambda c, e, r: tdir)
    monkeypatch.setattr(kind, "_docker", lambda c: fake_docker)

    entry_cut = {"benchmark_id": "b", "harbor": {"agent_network": "bridge", "verifier_network": "none"}}
    res_cut = kind._grade_container(ctx, entry_cut, record, "ctr-1")
    assert res_cut["grader_network"] == "none"
    disc_idx = next(i for i, c in enumerate(calls) if c[:4] == ("network", "disconnect", "-f", "bridge"))
    test_idx = next(i for i, c in enumerate(calls) if c[:1] == ("exec",) and "timeout" in c)
    assert disc_idx < test_idx

    # Case 2: agent_network="bridge", verifier_network="bridge" (shared) -> NO disconnect, grader_network="bridge"
    calls.clear()
    entry_keep = {"benchmark_id": "b", "harbor": {"agent_network": "bridge", "verifier_network": "bridge"}}
    res_keep = kind._grade_container(ctx, entry_keep, record, "ctr-2")
    assert res_keep["grader_network"] == "bridge"
    assert not any(c[:2] == ("network", "disconnect") for c in calls)


# ---------------------------------------------------------------------------
# P1-5: livecve hardened binary/hook probe & fail-closed missing baseline
# ---------------------------------------------------------------------------


def test_p1_5_livecve_hardened_probe_env_and_fail_closed_missing_baseline(tmp_path: Path) -> None:
    assert '"$PY" -I -S' in LC._PROBE_BINARIES_SH
    assert "/bin/sh" in LC._PROBE_BINARIES_SH
    assert "/etc/ld.so.preload" in LC._PROBE_BINARIES_SH
    assert "sitecustomize.py" in LC._PROBE_BINARIES_SH
    assert "usercustomize.py" in LC._PROBE_BINARIES_SH
    assert "*.pth" in LC._PROBE_BINARIES_SH
    for flag in ("LD_PRELOAD=", "BASH_ENV=", "ENV=", "PYTHONSTARTUP=", "PYTHONNOUSERSITE=1"):
        assert flag in LC._SANITIZED_EXEC_ENV_FLAGS

    # Execute the actual probe shell script locally to prove syntax and JSON contract.
    probe_proc = subprocess.run(["/bin/sh", "-c", LC._PROBE_BINARIES_SH], capture_output=True, text=True, timeout=15)
    assert probe_proc.returncode == 0, probe_proc.stderr
    probe_data = json.loads(probe_proc.stdout)
    assert probe_data["python"]
    assert "/bin/sh" in probe_data["digests"]
    assert "/etc/ld.so.preload" in probe_data["digests"]
    assert isinstance(probe_data["hooks"], dict)

    kind = LC.LiveCVETask()
    tdir = tmp_path / "task"
    (tdir / "tests").mkdir(parents=True)
    site = tmp_path / "site"
    site.mkdir()
    kind._task_dir = lambda c, e, r: tdir
    kind._pytest_site = lambda c, e: site

    calls: list[list[str]] = []

    def fail_probe_docker(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[1] == "exec" and "/bin/sh" in cmd:
            return subprocess.CompletedProcess(cmd, 1, b"", b"probe failed")
        if cmd[1] == "run":
            return subprocess.CompletedProcess(cmd, 0, b"cid\n", b"")
        raise AssertionError(f"pytest must not run when baseline probe failed: {cmd}")

    ctx = RunContext(ROOT, tmp_path, options={"docker_run": fail_probe_docker})
    rec = SimpleNamespace(
        task=SimpleNamespace(task_id="livecve:cve-1", payload={"instruction": "Fix"}),
        reference={"test_env": {}, "max_test_timeout_sec": 30},
    )
    kind._start(ctx, "sha256:" + "1" * 64, "c-nobase")
    assert "livecve-digests:c-nobase" in ctx._cache
    assert ctx._cache["livecve-digests:c-nobase"] is None

    # Verify probe invocation passed all sanitized env flags
    probe_cmd = next(c for c in calls if c[1] == "exec" and "/bin/sh" in c)
    for flag in ("LD_PRELOAD=", "BASH_ENV=", "ENV=", "PYTHONSTARTUP=", "PYTHONNOUSERSITE=1"):
        assert flag in probe_cmd

    res = kind._grade_container(ctx, {"benchmark_id": "livecve-test"}, rec, "c-nobase")
    assert res["passed"] is None
    assert res["grader_status"] == "grader_error"
    assert res["grader_executed_in_docker"] is False
    GradeResult.validate_run_row({"status": "agent_episode", "grading": res, "passed": res["passed"]})


# ---------------------------------------------------------------------------
# P1-8: compose/graders.py _bbox comma coordinates & _numbers thousands grouping
# ---------------------------------------------------------------------------


def test_p1_8_bbox_no_space_commas_and_numbers_strict_thousands() -> None:
    # _bbox parses compact comma-separated points and boxes cleanly
    ref_px = {"answer": [500, 350, 550, 400]}
    assert G.GRADERS["bbox"].grade("(512,384)", ref_px, {}, {})["passed"] is True
    assert G.GRADERS["bbox"].grade("[500,350,550,400]", ref_px, {}, {})["passed"] is True
    assert G.GRADERS["bbox"].grade("[100,200,300,400]", {"answer": [100, 200, 300, 400]}, {}, {})["passed"] is True
    assert G.GRADERS["bbox"].grade("(0.5,0.5)", {"answer": [0.2, 0.2, 0.8, 0.8]}, {}, {})["passed"] is True

    # _numbers accepts valid thousands grouping and rejects "1,2" merging into 12.0
    assert G._numbers("1,234") == [1234.0]
    assert G._numbers("-1,234,567.89") == [-1234567.89]
    assert G._numbers("1,2") == [1.0, 2.0]
    assert G._numbers("1,2345") == [1.0, 2345.0]
    assert G.GRADERS["number"].grade("1,2", {"answer": 12}, {}, {})["passed"] is False
    assert G.GRADERS["number"].grade("1,234", {"answer": 1234}, {}, {})["passed"] is True


# ---------------------------------------------------------------------------
# P1-9: docker.py preserve_infra_status & runners.py status + grader_error
# ---------------------------------------------------------------------------


def test_p1_9_docker_artifact_scan_preserves_infra_timeout_status(tmp_path: Path) -> None:
    digest = "sha256:" + "d" * 64
    spec = HarnessSpec("h1", f"img@{digest}", ("python3", "run.py"), transfer="bind", max_output_bytes=1024)

    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, digest + "\n", "")
        if cmd[:2] == ["docker", "run"]:
            out_mount = next(a for a in cmd if isinstance(a, str) and a.endswith(":/output:rw"))
            out_dir = Path(out_mount[:-len(":/output:rw")])
            # Plant both a symlink and an oversized artifact before timing out.
            (out_dir / "bad_link").symlink_to(tmp_path)
            (out_dir / "huge.bin").write_bytes(b"x" * 2048)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    runner = DockerRunner(run=fake_run)
    ev = runner.run(spec, DockerTask("t1", {"q": 1}))
    assert ev.status == "environment_timeout_error"


def test_p1_9_runners_preserve_infra_statuses_and_program_grader_error(tmp_path: Path) -> None:
    img = "dynbench/script-grader@sha256:" + "e" * 64
    for infra_status in ("environment_timeout_error", "runtime_unavailable", "protocol_error"):
        # Direct DockerRunner path
        direct_runner = SimpleNamespace(
            run=lambda spec, task, **kw: SimpleNamespace(
                status=infra_status,
                exit_code=None,
                image=img,
                image_id="sha256:" + "e" * 64,
                result=None,
                stderr=f"simulated {infra_status}",
            )
        )
        ctx_direct = RunContext(ROOT, tmp_path, _runner=direct_runner)
        s_out = run_script(ctx_direct, img, {"script": "pass"}, "t1", "rid1", 30)
        assert s_out["grader_status"] == infra_status
        assert s_out["passed"] is None
        assert infra_status in (s_out["grader_error"] or "")

        p_out = run_program(ctx_direct, img, {"code": "print(1)", "tests": []}, "t1", "rid2", 30)
        assert p_out["grader_status"] == infra_status
        assert p_out["passed"] is None
        assert infra_status in (p_out["grader_error"] or "")

        # Pooled path
        fake_pool = SimpleNamespace(
            execute_stateless=lambda base_spec, job, **kw: {
                "status": infra_status,
                "exit_code": None,
                "pool_reused": True,
                "result": None,
                "stderr": f"pooled {infra_status}",
            }
        )
        ctx_pool = RunContext(ROOT, tmp_path, options={"container_pool": fake_pool})
        sp_out = run_script(ctx_pool, img, {"script": "pass"}, "t1", "rid3", 30)
        assert sp_out["grader_status"] == infra_status
        assert sp_out["passed"] is None
        pp_out = run_program(ctx_pool, img, {"code": "print(1)", "tests": []}, "t1", "rid4", 30)
        assert pp_out["grader_status"] == infra_status
        assert pp_out["passed"] is None
        assert infra_status in (pp_out["grader_error"] or "")


# ---------------------------------------------------------------------------
# P1-10 & P1-11: composed.py TLS parquet cache, eval_images, _combine,
# SubprocessError catch, and run_multi_turn partial usage/trace on ModelError
# ---------------------------------------------------------------------------


def test_p1_10_composed_parquet_cache_is_thread_local(tmp_path: Path, monkeypatch) -> None:
    kind = C.Composed()
    big_pq = tmp_path / "big.parquet"
    big_pq.write_bytes(b"PAR1")
    fake_stat = os.stat_result((stat.S_IFREG | 0o644, 0, 0, 1, 0, 0, 32 * 1024 * 1024, 0, 0, 0))
    orig_stat = Path.stat

    def patched_stat(self, *args, **kwargs):
        if self == big_pq:
            return fake_stat
        return orig_stat(self, *args, **kwargs)

    reads: list[tuple[int, int]] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2, timeout=3.0)

    def fake_parquet_row(path, spec, idx):
        with lock:
            reads.append((threading.get_ident(), idx))
        return {"col_a": f"a-{idx}", "col_b": f"b-{idx}"}

    monkeypatch.setattr(Path, "stat", patched_stat)
    monkeypatch.setattr(C.asset_store, "is_parquet", lambda spec, path: True)
    monkeypatch.setattr(C.asset_store, "parquet_row", fake_parquet_row)

    ctx = RunContext(ROOT, tmp_path, options={})
    spec = {"source": "file:big.parquet", "sha256": "0" * 64}
    assets = {"ds": spec}
    monkeypatch.setattr(kind, "_fetch", lambda c, n, s: big_pq)

    results: dict[int, tuple[str, str]] = {}

    def worker(idx: int):
        a = kind._field(ctx, {"asset": "ds", "row": idx, "column": "col_a"}, {}, {}, assets)
        barrier.wait()
        b = kind._field(ctx, {"asset": "ds", "row": idx, "column": "col_b"}, {}, {}, assets)
        results[idx] = (a, b)

    t0 = threading.Thread(target=worker, args=(0,))
    t1 = threading.Thread(target=worker, args=(1,))
    t0.start()
    t1.start()
    t0.join()
    t1.join()

    assert results == {0: ("a-0", "b-0"), 1: ("a-1", "b-1")}
    # Each thread read its row exactly once (second column lookup hit its own thread-local cache)
    assert len(reads) == 2
    assert "_last_parquet_row" not in ctx.options


def test_p1_10_composed_passes_eval_images_without_double_render(tmp_path: Path, monkeypatch) -> None:
    kind = C.Composed()
    img_path = tmp_path / "img.png"
    img_bytes = b"\x89PNG\r\n\x1a\nfake"
    img_path.write_bytes(img_bytes)
    tpl_path = tmp_path / "judge.txt"
    tpl_path.write_text("Q: {question}\nA: {predicted_answer}", encoding="utf-8")

    entry = {
        "benchmark_id": "mm-bench",
        "provenance": "upstream",
        "roles": {"judge": {}},
        "composition": {
            "assets": {"pic": {"source": "file:img.png", "sha256": sha(img_bytes)}},
            "inputs": {"template": "{question}", "images": ["pic"]},
            "answer": {"extract": "whole"},
            "grader": {
                "type": "judge",
                "include_images": True,
                "template": {"source": "file:judge.txt", "sha256": sha(tpl_path.read_bytes())},
                "verdict": {"format": "word", "pass": ["YES"], "fail": ["NO"]},
            },
        },
    }
    rec = SimpleNamespace(
        task=SimpleNamespace(task_id="mm:1", benchmark_id="mm-bench", source_revision="r1", payload={"question": "Describe"}),
        reference={"answer": "cat"},
    )
    render_calls = 0
    orig_render = kind.render

    def counting_render(ctx, e, r):
        nonlocal render_calls
        render_calls += 1
        return orig_render(ctx, e, r)

    monkeypatch.setattr(kind, "render", counting_render)
    seen_judge_images: list = []

    def fake_judge(answer, reference, payload, options, ctx, task_id, template, images=None):
        seen_judge_images.append(images)
        return {"passed": True, "judge_status": "judge_response"}

    monkeypatch.setitem(C.JUDGES, "judge", fake_judge)

    class _OkAdapter:
        def chat(self, messages, spec, tools=None):
            return ModelResponse(text="A cat", returned_model="m1", finish_reason="stop", usage={"input_tokens": 5})

    model = ModelHandle(SimpleNamespace(config_id="m1", model_name="m1", reasoning_effort=None), _OkAdapter(), "a" * 64)
    ctx = RunContext(tmp_path, tmp_path / "state", judge=model, options={"judge_cache": False})

    # Single-turn
    row = kind.run_task(ctx, entry, rec, model)
    assert row["passed"] is True
    assert render_calls == 1
    assert seen_judge_images == [[img_bytes]]

    # Multi-turn
    render_calls = 0
    seen_judge_images.clear()
    mt_entry = json.loads(json.dumps(entry))
    mt_entry["composition"]["interaction"] = {"type": "multi-turn"}
    mt_rec = SimpleNamespace(
        task=SimpleNamespace(
            task_id="mm:mt", benchmark_id="mm-bench", source_revision="r1",
            payload={"question": "Describe", "turns": ["Confirm?"]},
        ),
        reference={"answer": "cat"},
    )
    row_mt = kind.run_task(ctx, mt_entry, mt_rec, model)
    assert row_mt["passed"] is True
    assert render_calls == 1
    assert seen_judge_images == [[img_bytes]]


def test_p1_11_composed_combine_hoists_failures_truncation_and_grader_status() -> None:
    out_judge = C.Composed._combine([
        ("judge", {"passed": True, "judge_status": "judge_response", "judge_usage": {"input_tokens": 10}}),
        ("judge", {"passed": None, "judge_status": "judge_unparsed", "judge_truncated": True, "judge_usage": {"input_tokens": 20}}),
    ])
    assert out_judge["passed"] is None
    assert out_judge["judge_status"] == "judge_unparsed"
    assert out_judge["judge_truncated"] is True
    assert out_judge["judge_usage"] == {"input_tokens": 30}
    GradeResult.validate_run_row({"status": "model_response", **out_judge})

    out_grader = C.Composed._combine([
        ("script", {"passed": True, "grader_status": "completed"}),
        ("script", {"passed": None, "grader_status": "environment_timeout_error"}),
    ])
    assert out_grader["passed"] is None
    assert out_grader["grader_status"] == "environment_timeout_error"
    GradeResult.validate_run_row({"status": "model_response", **out_grader})


def test_p1_11_composed_catches_subprocess_error_in_container_graders(tmp_path: Path, monkeypatch) -> None:
    kind = C.Composed()
    script_path = tmp_path / "grade.py"
    script_path.write_text("def grade(answer, ref, task): return {'passed': True}\n")
    ctx = RunContext(ROOT, tmp_path / "state")
    rec = SimpleNamespace(
        task=SimpleNamespace(task_id="sub:1", payload={"question": "q"}),
        reference={"tests": [{"input": "", "output": ""}], "reference_code": "pass"},
    )
    monkeypatch.setattr(kind, "_fetch", lambda c, n, s: script_path)
    monkeypatch.setattr("dynbench.compose.runners.image", lambda *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("docker", 10)))

    for gspec in (
        {"type": "program", "language": "python"},
        {"type": "script", "script": {"source": "file:grade.py", "sha256": sha(script_path.read_bytes())}},
        {"type": "kernel-opt", "backend": "cpu-docker"},
    ):
        entry = {
            "benchmark_id": "sub-bench",
            "composition": {"answer": {"extract": "whole"}, "grader": gspec},
        }
        out = kind.grade(ctx, entry, rec, "print(1)")
        assert out["passed"] is None
        assert out["grader_status"] == "grader_error"
        assert "timed out" in out["grader_error"]


def test_p1_11_composed_multi_turn_model_error_preserves_usage_and_trace(tmp_path: Path) -> None:
    kind = C.Composed()
    entry = {
        "benchmark_id": "mt-bench",
        "provenance": "upstream",
        "composition": {
            "inputs": {"template": "{question}"},
            "interaction": {"type": "multi-turn"},
            "answer": {"extract": "whole"},
            "grader": {"type": "exact"},
        },
    }
    rec = SimpleNamespace(
        task=SimpleNamespace(
            task_id="mt:1", benchmark_id="mt-bench", source_revision="r1",
            payload={"question": "Turn 0", "turns": ["Turn 1", "Turn 2"]},
        ),
        reference={"answer": "final"},
    )
    turn_idx = {"n": 0}

    class _FlakyAdapter:
        def chat(self, messages, spec, tools=None):
            if turn_idx["n"] == 0:
                turn_idx["n"] += 1
                return ModelResponse(
                    text="Reply 0",
                    returned_model="m1",
                    finish_reason="stop",
                    usage={"input_tokens": 15, "output_tokens": 7},
                    http_requests=1,
                )
            raise ModelError("rate_limited")

    model = ModelHandle(SimpleNamespace(config_id="m1", model_name="m1", reasoning_effort=None), _FlakyAdapter(), "b" * 64)
    ctx = RunContext(tmp_path, tmp_path / "state")
    row = kind.run_task(ctx, entry, rec, model)
    assert row["status"] == "rate_limited"
    assert row["passed"] is None
    assert row["turns_completed"] == 1
    assert row["usage"] == {"input_tokens": 15, "output_tokens": 7}
    assert row["http_requests"] == 1
    assert len(row["turn_trace"]) == 1
    assert row["turn_trace"][0]["turn"] == 0
    GradeResult.validate_run_row(row)


# ---------------------------------------------------------------------------
# P1-12 & P1-13: featurebench test_patch restore & fail-closed + deduplication
# ---------------------------------------------------------------------------


def test_p1_12_and_p1_13_featurebench_restores_test_patch_paths_handles_failure_and_dedupes(tmp_path: Path, monkeypatch) -> None:
    # P1-13: Shared helpers are imported from repo_patch (no copy-paste divergence)
    assert FB._pull_ref is RP._pull_ref
    assert FB.build_test_restore_commands is RP.build_test_restore_commands
    assert FB.extract_diff_paths is RP.extract_diff_paths
    assert FB.host_capped_limits is RP.host_capped_limits

    # P1-12: grade_patch restores extract_diff_paths(test_patch) and returns test_patch_apply_failed on rc != 0
    kind = FB.FeatureBenchTask()
    copied: dict[str, bytes] = {}
    stopped: list[str] = []

    def fake_copy_in(ctx, name, data, target):
        copied[target] = data

    def fake_docker(*args, **kwargs):
        if args[:1] == ("exec",) and any("dynbench_fb_restore.sh" in str(a) for a in args):
            assert kwargs.get("check") is False
            return subprocess.CompletedProcess(list(args), 1, b"", b"error: patch does not apply")
        return subprocess.CompletedProcess(list(args), 0, b"", b"")

    monkeypatch.setattr(kind, "_docker", lambda c: fake_docker)
    monkeypatch.setattr(kind, "_start", lambda *a, **kw: None)
    monkeypatch.setattr(kind, "_stop", lambda c, n: stopped.append(n))
    monkeypatch.setattr(kind, "_prepare_masked_repo", lambda *a, **kw: "a" * 40)
    monkeypatch.setattr(kind, "_copy_in", fake_copy_in)

    test_patch = (
        "diff --git a/tests/conftest_helper.py b/tests/conftest_helper.py\n"
        "--- a/tests/conftest_helper.py\n"
        "+++ b/tests/conftest_helper.py\n"
        "@@ -1 +1 @@\n"
        "-OLD = 1\n"
        "+NEW = 2\n"
    )
    rec = SimpleNamespace(
        task=SimpleNamespace(task_id="fb:tp-fail", payload={"repo": "org/repo", "image": "img:1"}),
        reference={"FAIL_TO_PASS": ["tests/test_f2p.py"], "PASS_TO_PASS": ["tests/test_p2p.py"], "test_patch": test_patch},
    )
    info = {"image": "img@sha256:" + "0" * 64, "image_id": "sha256:" + "0" * 64, "source": "official", "limits": kind.limits}
    ctx = RunContext(ROOT, tmp_path)

    res = kind.grade_patch(ctx, {"benchmark_id": "fb"}, rec, b"diff --git a/x b/x\n", info=info)
    assert res["grader_status"] == "test_patch_apply_failed"
    assert res["grader_executed_in_docker"] is False
    assert res["passed"] is None
    assert len(stopped) == 1
    restore_script = copied["/tmp/dynbench_fb_restore.sh"].decode("utf-8")
    assert "tests/conftest_helper.py" in restore_script
    assert "tests/test_p2p.py" in restore_script
    assert "tests/test_f2p.py" in restore_script
    GradeResult.validate_run_row({"status": "agent_episode", "grading": res, "passed": res["passed"]})
