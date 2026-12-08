#!/usr/bin/env python3
"""Official MacAgentBench setup / evaluator bridge over SSH for DynBench ``desktop`` (``os="macos"``).

Parallel to ``scripts/desktop/official_eval_bridge.py`` (OSWorld / WAA over HTTP :5000) and
``benchmarks/androidworld-upstream/eval_bridge.py`` (AndroidWorld over ADB), this bridge
connects a DynBench-managed ``MacOSVM`` (hidden key-based verifier SSH channel on
``127.0.0.1:<port>``) to the pinned upstream ``JetAstra/MacAgentBench`` package:

1. ``--phase setup`` invokes ``MacOSEnv.init_task(task_path)`` over key-based Paramiko SSH
   (disables Caps Lock and executes every upstream task ``config`` step).
2. ``--phase evaluate`` invokes ``MacOSEnv.evaluate_task()`` over key-based Paramiko SSH
   (supporting both legacy binary ``evaluator`` specs and fine-grained multi-checkpoint
   ``scoring_components`` specs), emitting ``DYNBENCH_RESULT {json}``.

No model, prompt, or API key ever reaches this process.

Offline verification (no KVM / SSH required, e.g. on macOS):

    PYTHONPATH=src python benchmarks/macagentbench-upstream/eval_bridge.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any


def emit(data: dict[str, Any], stream: Any = None) -> None:
    out = stream if stream is not None else sys.stdout
    out.write("\nDYNBENCH_RESULT " + json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n")
    out.flush()


def normalize_eval_result(result: Any, task_id: str) -> dict[str, Any]:
    """Normalize upstream ``MacOSEnv.evaluate_task()`` return value (``bool`` or ``EvalResult``)."""
    if hasattr(result, "score") and hasattr(result, "completed"):
        score = max(0.0, min(1.0, float(result.score)))
        passed = bool(result.completed)
        payload: dict[str, Any] = {
            "ok": True,
            "phase": "evaluate",
            "task_id": str(getattr(result, "task_id", task_id)),
            "score": round(score, 6),
            "passed": passed,
            "evaluation_mode": "fine_grained",
        }
        if hasattr(result, "n_checkpoints"):
            payload["n_checkpoints"] = int(result.n_checkpoints)
        if hasattr(result, "n_checkpoints_passed"):
            payload["n_checkpoints_passed"] = int(result.n_checkpoints_passed)
        return payload
    passed = bool(result)
    return {
        "ok": True,
        "phase": "evaluate",
        "task_id": task_id,
        "score": 1.0 if passed else 0.0,
        "passed": passed,
        "evaluation_mode": "legacy",
    }


def build_macagentbench_env(
    host: str,
    port: int,
    user: str,
    key_file: str | None = None,
    *,
    connect_timeout: int = 30,
):
    """Instantiate a key-authenticated subclass of upstream ``controllers.env.MacOSEnv``."""
    import paramiko
    from controllers.env import MacOSEnv

    class _DynBenchMacOSEnv(MacOSEnv):
        def __init__(self) -> None:
            # Skip YAML config loading; bind directly to the DynBench verifier SSH endpoint.
            self.config = {}
            self.mode = "docker"
            self.platform = "linux"
            self.docker_name = "dynbench-macos"
            self.host_ip = host
            self.port = int(port)
            self.username = user
            self.password = ""
            self.key_file = key_file
            self.action_space = "pyautogui"
            self.ssh_client = None
            self.eval_ssh_client = None
            self.sftp_client = None
            self.task = None
            self.use_eval_ssh = False

        def _open_paramiko(self) -> paramiko.SSHClient:
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            kwargs: dict[str, Any] = {
                "port": self.port,
                "username": self.username,
                "timeout": connect_timeout,
                "banner_timeout": connect_timeout,
                "auth_timeout": connect_timeout,
                "allow_agent": False,
                "look_for_keys": False,
            }
            if self.key_file:
                kwargs["key_filename"] = self.key_file
            client.connect(self.host_ip, **kwargs)
            return client

        def connect_ssh(self) -> None:
            transport = self.ssh_client.get_transport() if self.ssh_client else None
            if self.ssh_client is None or not transport or not transport.is_active():
                self.ssh_client = self._open_paramiko()

        def connect_eval_ssh(self) -> None:
            transport = self.eval_ssh_client.get_transport() if self.eval_ssh_client else None
            if self.eval_ssh_client is None or not transport or not transport.is_active():
                self.eval_ssh_client = self._open_paramiko()

    return _DynBenchMacOSEnv()


def run_live_phase(args: argparse.Namespace) -> int:
    # Keep protocol output on a private stream so upstream print() calls go to stderr.
    proto_out = sys.stdout
    sys.stdout = sys.stderr

    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        os.environ.pop(key, None)

    if args.macagentbench_root:
        root = str(Path(args.macagentbench_root).resolve())
        if root not in sys.path:
            sys.path.insert(0, root)

    env = None
    try:
        task_path = Path(args.task).resolve()
        task_spec = json.loads(task_path.read_text(encoding="utf-8"))
        task_id = str(task_spec.get("id") or task_path.stem)
        env = build_macagentbench_env(
            host=args.host,
            port=args.port,
            user=args.user,
            key_file=args.key_file,
        )
        env.connect_ssh()
        if args.phase == "setup":
            env.init_task(str(task_path))
            emit(
                {
                    "ok": True,
                    "phase": "setup",
                    "task_id": task_id,
                    "goal": str(env.task.instruction) if env.task is not None else str(task_spec.get("instruction", "")),
                    "related_apps": list(env.task.related_apps) if env.task is not None else [],
                },
                proto_out,
            )
            return 0

        if args.phase == "evaluate":
            env.init_task_info(str(task_path))
            result = env.evaluate_task()
            emit(normalize_eval_result(result, task_id), proto_out)
            return 0

        emit({"ok": False, "phase": args.phase, "error": f"unsupported phase: {args.phase}"}, proto_out)
        return 0
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        emit({"ok": False, "phase": args.phase, "error": f"{type(exc).__name__}: {str(exc)[:240]}"}, proto_out)
        return 0
    finally:
        if env is not None:
            try:
                env.close_connection()
            except Exception:
                pass


def run_self_test() -> int:
    """Offline self-test validating result normalization without SSH or KVM."""

    class _FakeEvalResult:
        task_id = "macagentbench:multi_app/calendar_multi_1_1"
        score = 0.75
        completed = False
        n_checkpoints = 4
        n_checkpoints_passed = 3

    legacy_true = normalize_eval_result(True, "macagentbench:finder/2_1")
    assert legacy_true["score"] == 1.0 and legacy_true["passed"] is True and legacy_true["evaluation_mode"] == "legacy"

    legacy_false = normalize_eval_result(False, "macagentbench:finder/2_1")
    assert legacy_false["score"] == 0.0 and legacy_false["passed"] is False

    fg = normalize_eval_result(_FakeEvalResult(), "macagentbench:multi_app/calendar_multi_1_1")
    assert fg["score"] == 0.75 and fg["passed"] is False and fg["n_checkpoints"] == 4 and fg["n_checkpoints_passed"] == 3

    emit({"ok": True, "self_test": "passed", "modes": ["legacy", "fine_grained"]})
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="Run offline bridge self-test without SSH/KVM")
    parser.add_argument("--task", help="Path to materialized MacAgentBench task JSON")
    parser.add_argument("--host", default="127.0.0.1", help="Guest SSH host")
    parser.add_argument("--port", type=int, default=10022, help="Guest SSH port")
    parser.add_argument("--user", default="pipiwu", help="Guest SSH username")
    parser.add_argument("--key-file", help="Path to SSH private key for key-based verifier auth")
    parser.add_argument("--macagentbench-root", help="Path to pinned JetAstra/MacAgentBench checkout")
    parser.add_argument("--phase", choices=("setup", "evaluate"), help="Bridge phase to execute")
    parser.add_argument("--final-action", help="Final agent action (optional)")
    args = parser.parse_args()
    if args.self_test:
        return run_self_test()
    if not args.task or not args.phase:
        parser.error("--task and --phase are required unless --self-test is passed")
    return run_live_phase(args)


if __name__ == "__main__":
    raise SystemExit(main())
