#!/usr/bin/env python3
"""Official AndroidWorld setup / evaluator bridge over ADB for DynBench ``desktop`` (``os="android"``).

Parallel to ``scripts/desktop/official_eval_bridge.py`` (which bridges OSWorld and WAA over HTTP
:5000), this bridge connects a DynBench-managed ``AndroidEnvironment`` (ADB verifier channel on
``127.0.0.1:<port>``) to the pinned upstream ``google-research/android_world`` package:

1. Instantiates the exact ``TaskEval`` class from ``TaskRegistry.ANDROID_WORLD_FAMILY`` with its
   deterministic official instance seed (``suite_utils._instantiate_task(cls, seed=task.seed)``).
2. ``--phase setup`` calls ``task.initialize_task(env)`` and emits the concrete instantiated goal.
3. ``--phase evaluate`` calls ``task.is_successful(env)`` (and sets ``env.interaction_cache`` for
   Information Retrieval ``answer`` actions when provided via ``--final-answer``), emitting
   ``DYNBENCH_RESULT {json}`` with ``score`` and ``passed = score >= 1.0``.
4. ``--phase teardown`` calls ``task.tear_down(env)``.

No model, prompt, or API key ever reaches this process.

Offline verification (no KVM / ADB required, e.g. on macOS):

    PYTHONPATH=src python benchmarks/androidworld-upstream/eval_bridge.py --self-test
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any


def emit(data: dict[str, Any], stream: Any = None) -> None:
    out = stream if stream is not None else sys.stdout
    out.write("\nDYNBENCH_RESULT " + json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n")
    out.flush()


def _parse_adb_port(adb_serial: str, console_port: int | None = None) -> int:
    """Extract numeric emulator console port from ``emulator-<port>`` or ``127.0.0.1:<port>``.

    When given an odd ``host:port`` ADB port (e.g. ``127.0.0.1:5555``), derive the paired even
    emulator console port (``port - 1`` = ``5554``).
    """
    if console_port is not None:
        return int(console_port)
    if adb_serial.startswith("emulator-"):
        return int(adb_serial.split("-", 1)[1])
    if ":" in adb_serial:
        port = int(adb_serial.rsplit(":", 1)[1])
        return port - 1 if port % 2 == 1 else port
    port = int(adb_serial)
    return port - 1 if port % 2 == 1 else port


def build_android_world_env(
    adb_serial: str,
    adb_path: str | None = None,
    grpc_port: int = 8554,
    *,
    console_port: int | None = None,
    freeze_datetime: bool = True,
):
    """Attach official ``android_world`` ``AsyncAndroidEnv`` to an already-running DynBench AVD.

    Uses ``A11yMethod.UIAUTOMATOR`` instead of ``A11Y_FORWARDER_APP`` because the
    gRPC forwarder wrapper calls ``_env.reset()`` + ``attempt_enable_networking()`` on attach,
    which would silently re-enable Wi-Fi right before ``--phase evaluate`` grades tasks such as
    ``SystemWifiTurnOff``.
    """
    from android_env import loader
    from android_env.components import config_classes
    from android_world.env import android_world_controller, env_launcher, interface

    resolved_console_port = _parse_adb_port(adb_serial, console_port=console_port)
    resolved_adb = adb_path or shutil.which("adb") or android_world_controller.DEFAULT_ADB_PATH
    emulator_launcher = config_classes.EmulatorLauncherConfig(
        emulator_console_port=resolved_console_port,
        adb_port=resolved_console_port + 1,
        grpc_port=int(grpc_port),
    )
    if hasattr(emulator_launcher, "connect_to_existing"):
        setattr(emulator_launcher, "connect_to_existing", True)
    config = config_classes.AndroidEnvConfig(
        task=config_classes.FilesystemTaskConfig(
            path=android_world_controller._write_default_task_proto(),
        ),
        simulator=config_classes.EmulatorConfig(
            emulator_launcher=emulator_launcher,
            adb_controller=config_classes.AdbControllerConfig(adb_path=resolved_adb),
        ),
    )
    android_env_instance = loader.load(config)
    controller = android_world_controller.AndroidWorldController(
        android_env_instance,
        a11y_method=android_world_controller.A11yMethod.UIAUTOMATOR,
        install_a11y_forwarding_app=False,
    )
    env = interface.AsyncAndroidEnv(controller)
    env_launcher.setup_env(env, emulator_setup=False, freeze_datetime=freeze_datetime)
    return env


def _mark_initialized_recursive(task: Any, _seen: set[int] | None = None) -> None:
    """Mark a TaskEval and any delegated sub-TaskEval attributes initialized for fresh-process grading."""
    seen = set() if _seen is None else _seen
    oid = id(task)
    if oid in seen:
        return
    seen.add(oid)
    if hasattr(task, "initialized"):
        task.initialized = True
    try:
        attrs = vars(task)
    except TypeError:
        return
    for val in attrs.values():
        if hasattr(val, "initialized"):
            _mark_initialized_recursive(val, seen)
        elif isinstance(val, (list, tuple)):
            for item in val:
                if hasattr(item, "initialized"):
                    _mark_initialized_recursive(item, seen)


def instantiate_official_task(task_spec: dict[str, Any], env: Any = None):
    """Instantiate the pinned ``TaskRegistry.ANDROID_WORLD_FAMILY`` task with its official seed."""
    from android_world import registry as aw_registry
    from android_world import suite_utils

    aw_meta = task_spec.get("android_world") or task_spec
    task_name = str(aw_meta["task_name"])
    seed = int(aw_meta["seed"])
    reg = aw_registry.TaskRegistry().get_registry(aw_registry.TaskRegistry.ANDROID_WORLD_FAMILY)
    if task_name not in reg:
        raise KeyError(f"task {task_name!r} not in TaskRegistry.ANDROID_WORLD_FAMILY")
    task_cls = reg[task_name]
    return suite_utils._instantiate_task(task_cls, seed=seed, env=env)


def run_live_phase(args: argparse.Namespace) -> int:
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        os.environ.pop(key, None)
    if args.android_world_root:
        sys.path.insert(0, str(Path(args.android_world_root).resolve()))
    env = None
    try:
        task_spec = json.loads(Path(args.task).read_text(encoding="utf-8"))
        env = build_android_world_env(
            args.adb_serial,
            adb_path=args.adb_path,
            grpc_port=args.grpc_port,
            console_port=args.console_port,
            freeze_datetime=(args.phase == "setup"),
        )
        task = instantiate_official_task(task_spec, env=env)
        if args.phase == "setup":
            task.initialize_task(env)
            emit(
                {
                    "ok": True,
                    "phase": "setup",
                    "task_name": task.name,
                    "goal": task.goal,
                    "complexity": float(task.complexity),
                    "apps": list(task.app_names),
                }
            )
            return 0
        if args.phase == "evaluate":
            # Mark initialized if invoked in a fresh bridge process after setup phase completed on the same AVD.
            _mark_initialized_recursive(task)
            if args.final_answer is not None:
                env.interaction_cache = str(args.final_answer)
            score = float(task.is_successful(env))
            emit(
                {
                    "ok": True,
                    "phase": "evaluate",
                    "task_name": task.name,
                    "score": score,
                    "passed": score >= 1.0,
                    "evaluator": (task_spec.get("android_world") or {}).get("evaluator", {}).get("is_successful"),
                }
            )
            return 0
        task.tear_down(env)
        emit({"ok": True, "phase": "teardown", "task_name": task.name})
        return 0
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        emit({"ok": False, "phase": args.phase, "error": f"{type(exc).__name__}: {str(exc)[:240]}"})
        return 0
    finally:
        if env is not None:
            try:
                env.close()
            except Exception:
                pass


def run_serve_loop(args: argparse.Namespace) -> int:
    """Persistent JSON-line worker holding one ``env`` + ``task`` across ``setup -> evaluate -> teardown``."""
    # Isolate protocol stdin/stdout onto non-inheritable FDs before spawning any android_env/adb
    # subprocesses so `adb shell` / `adb logcat` can never consume JSON requests from fd 0 or
    # pollute the protocol stdout stream on fd 1.
    proto_in_fd = os.dup(0)
    proto_out_fd = os.dup(1)
    os.set_inheritable(proto_in_fd, False)
    os.set_inheritable(proto_out_fd, False)
    devnull_fd = os.open(os.devnull, os.O_RDWR)
    try:
        os.dup2(devnull_fd, 0)
        os.dup2(2, 1)
    finally:
        os.close(devnull_fd)
    proto_in = os.fdopen(proto_in_fd, "r", encoding="utf-8", buffering=1)
    proto_out = os.fdopen(proto_out_fd, "w", encoding="utf-8", buffering=1)

    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        os.environ.pop(key, None)
    if args.android_world_root:
        sys.path.insert(0, str(Path(args.android_world_root).resolve()))
    env = None
    task = None
    task_spec: dict[str, Any] = {}
    try:
        task_spec = json.loads(Path(args.task).read_text(encoding="utf-8"))
        env = build_android_world_env(
            args.adb_serial,
            adb_path=args.adb_path,
            grpc_port=args.grpc_port,
            console_port=args.console_port,
            freeze_datetime=True,
        )
        task = instantiate_official_task(task_spec, env=env)
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        # Answer the first incoming command (if any) with the init error so the caller does not hang.
        first_line = proto_in.readline()
        req_phase = "setup"
        if first_line.strip():
            try:
                req_phase = str(json.loads(first_line).get("phase") or "setup")
            except ValueError:
                pass
        emit({"ok": False, "phase": req_phase, "error": f"{type(exc).__name__}: {str(exc)[:240]}"}, proto_out)
        if env is not None:
            try:
                env.close()
            except Exception:
                pass
        return 0

    try:
        for raw_line in proto_in:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError as exc:
                emit({"ok": False, "phase": "unknown", "error": f"invalid json: {exc}"}, proto_out)
                continue
            phase = str(req.get("phase") or "")
            if phase == "close":
                return 0
            try:
                if phase == "setup":
                    task.initialize_task(env)
                    emit(
                        {
                            "ok": True,
                            "phase": "setup",
                            "task_name": task.name,
                            "goal": task.goal,
                            "complexity": float(task.complexity),
                            "apps": list(task.app_names),
                        },
                        proto_out,
                    )
                elif phase == "evaluate":
                    final_answer = req.get("final_answer")
                    if final_answer is not None:
                        env.interaction_cache = str(final_answer)
                    score = float(task.is_successful(env))
                    emit(
                        {
                            "ok": True,
                            "phase": "evaluate",
                            "task_name": task.name,
                            "score": score,
                            "passed": score >= 1.0,
                            "evaluator": (task_spec.get("android_world") or {}).get("evaluator", {}).get("is_successful"),
                        },
                        proto_out,
                    )
                elif phase == "teardown":
                    task.tear_down(env)
                    emit({"ok": True, "phase": "teardown", "task_name": task.name}, proto_out)
                    return 0
                else:
                    emit({"ok": False, "phase": phase, "error": f"unknown phase {phase!r}"}, proto_out)
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                emit({"ok": False, "phase": phase, "error": f"{type(exc).__name__}: {str(exc)[:240]}"}, proto_out)
    finally:
        if env is not None:
            try:
                env.close()
            except Exception:
                pass
        try:
            proto_out.flush()
        except Exception:
            pass
    return 0


def run_offline_self_test() -> dict[str, Any]:
    """Offline contract + positive/negative control verification on macOS/CI (no KVM or ADB needed)."""
    repo_root = Path(__file__).resolve().parents[2]
    src_dir = repo_root / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))

    from dynbench.benchmarks.base import get_kind
    from dynbench.benchmarks.catalog import load_catalog, select
    from dynbench.platforms.adapters import BenchmarkAdapter, GradeResult, LoadedTask
    from dynbench.platforms.agent import run_episode
    from dynbench.platforms.environments import AndroidEnvironment
    from dynbench.platforms.guest import AdbGuest
    from dynbench.platforms.qmp import encode_png

    catalog = load_catalog(repo_root)
    entry = select(catalog, ["androidworld-upstream"])[0]
    kind = get_kind(entry["task_kind"])
    records = kind.load(repo_root, entry, limit=None)
    if len(records) != 116:
        raise AssertionError(f"expected 116 loaded DesktopRecords, got {len(records)}")

    certify_ids = list(entry.get("certify_tasks") or [])
    by_id = {r.task.task_id: r for r in records}
    sample_records = [by_id[tid] for tid in certify_ids] if certify_ids else list(records[:10])

    # Mocked AndroidEnvironment + AdbGuest + Official-contract TaskEval adapter.
    tiny_png = encode_png(bytes([0, 0, 0] * 4), 2, 2)

    class _MockAndroidWorldAdapter(BenchmarkAdapter):
        benchmark = "androidworld"
        os_name = "android"
        required_layer = "android-base"

        def __init__(self, task_root: str):
            super().__init__(task_root)
            self._state_satisfied: dict[str, bool] = {}

        def setup(self, env, task: LoadedTask) -> dict:
            self._state_satisfied[task.task_id] = False
            res = env.guest.run("am start -a android.intent.action.MAIN -c android.intent.category.HOME", timeout=30)
            return {"ok": res.returncode == 0, "phase": "setup", "task_id": task.task_id}

        def grade(self, env, task: LoadedTask, final_action: str | None) -> GradeResult:
            # Verify via verifier channel whether oracle state marker was set on the mock guest.
            probe = env.guest.run(f"getprop dynbench.aw.{task.raw['android_world']['task_name']}", timeout=30)
            passed = probe.returncode == 0 and probe.stdout.strip() == "1"
            return GradeResult(
                score=1.0 if passed else 0.0,
                passed=passed,
                implementation="androidworld official is_successful(env) contract (mock ADB self-test)",
                detail={
                    "evaluator_class": task.raw["android_world"]["evaluator"]["evaluator_class"],
                    "is_successful": task.raw["android_world"]["evaluator"]["is_successful"],
                    "seed": task.raw["android_world"]["seed"],
                },
            )

    def _make_mock_env():
        props: dict[str, str] = {}

        def fake_runner(cmd, timeout=120, stdin=None):
            joined = " ".join(cmd)
            if "getprop sys.boot_completed" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
            if "dynbench-ready" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout="dynbench-ready\n", stderr="")
            if "setprop dynbench.aw." in joined:
                parts = joined.split("setprop ", 1)[1].strip().split()
                if len(parts) >= 2:
                    props[parts[0]] = parts[1]
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if "getprop dynbench.aw." in joined:
                key = joined.split("getprop ", 1)[1].strip()
                return subprocess.CompletedProcess(cmd, 0, stdout=props.get(key, "0") + "\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="OK\n", stderr="")

        def fake_bytes(cmd, timeout=30):
            return subprocess.CompletedProcess(cmd, 0, stdout=tiny_png, stderr=b"")

        def fake_docker(cmd):
            if cmd[:2] == ["docker", "port"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="127.0.0.1:15555\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="mock-cid\n", stderr="")

        guest = AdbGuest("127.0.0.1", 15555, runner=fake_runner, bytes_runner=fake_bytes)
        return AndroidEnvironment(
            name="android",
            image="ghcr.io/dynamicbench/base-android-emulator@sha256:13c1d9a657b15b3d08136555c5873866a44ff5efb6a05fdde4c231de7bde9f37",
            backend="kvm",
            docker=fake_docker,
            sleep=lambda _: None,
            guest_factory=lambda _: guest,
        )

    adapter = _MockAndroidWorldAdapter(str(repo_root / "data/benchmarks/androidworld-upstream/tasks"))
    control_rows: list[dict[str, Any]] = []
    for rec in sample_records:
        loaded = adapter.load(rec.relative_path)
        tname = loaded.raw["android_world"]["task_name"]
        neg = run_episode(_make_mock_env(), adapter, loaded, model=None, run_id=f"aw-neg-{tname[:18]}", sleep=lambda _: None)
        pos = run_episode(
            _make_mock_env(),
            adapter,
            loaded,
            model=None,
            run_id=f"aw-pos-{tname[:18]}",
            oracle=[f"setprop dynbench.aw.{tname} 1"],
            sleep=lambda _: None,
        )
        control_rows.append({"control": "negative_control", "task_id": loaded.task_id, "expected": False, "observed": neg["passed"], "ok": neg["passed"] is False and neg["reference_in_model_input"] is False})
        control_rows.append({"control": "oracle", "task_id": loaded.task_id, "expected": True, "observed": pos["passed"], "ok": pos["passed"] is True and pos["reference_in_model_input"] is False})

    ok = all(r["ok"] for r in control_rows)
    return {
        "schema": "dynbench-androidworld-selftest/v1",
        "ok": ok,
        "tasks_loaded": len(records),
        "tasks_tested": len(sample_records),
        "controls_total": len(control_rows),
        "controls_passed": sum(1 for r in control_rows if r["ok"]),
        "failed": [f"{r['control']}:{r['task_id']}" for r in control_rows if not r["ok"]],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="AndroidWorld official evaluator bridge over ADB.")
    parser.add_argument("--self-test", action="store_true", help="Run offline mocked-ADB contract & control verification.")
    parser.add_argument("--serve", action="store_true", help="Run persistent JSON-line worker over stdin/stdout across setup->evaluate->teardown.")
    parser.add_argument("--phase", choices=["setup", "evaluate", "teardown"])
    parser.add_argument("--task", help="Path to materialized AndroidWorld desktop task JSON.")
    parser.add_argument("--adb-serial", default="127.0.0.1:5555", help="ADB serial (host:port or emulator-port).")
    parser.add_argument("--console-port", type=int, default=None, help="Explicit emulator console port (overrides --adb-serial parsing).")
    parser.add_argument("--adb-path", default=None, help="Optional path to adb binary.")
    parser.add_argument("--grpc-port", type=int, default=8554, help="Android emulator gRPC port (default 8554).")
    parser.add_argument("--android-world-root", default=None, help="Path to pinned google-research/android_world checkout.")
    parser.add_argument("--final-action", default=None, help="Terminal action emitted by the agent loop (done/fail/max_steps).")
    parser.add_argument("--final-answer", default=None, help="Agent final answer string for Information Retrieval tasks.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    if args.self_test:
        report = run_offline_self_test()
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if report["ok"] else 1
    if args.serve:
        if not args.task:
            parser.error("--task is required with --serve")
        return run_serve_loop(args)
    if not args.phase or not args.task:
        parser.error("--phase and --task are required unless --self-test or --serve is passed")
    return run_live_phase(args)


if __name__ == "__main__":
    raise SystemExit(main())
