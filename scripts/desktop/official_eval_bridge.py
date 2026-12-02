#!/usr/bin/env python3
"""Run a benchmark's *official* task setup and evaluator against a DynBench guest.

This process imports the benchmark's own package (WAA ``desktop_env`` inside the
pinned winarena image, or OSWorld's ``desktop_env`` from its venv), builds the
benchmark's DesktopEnv object *without* its VM provider (DynBench owns the VM),
fills in the attributes the official getters/metrics read, and calls the
official ``SetupController.setup`` (phase=setup) or ``DesktopEnv.evaluate``
(phase=evaluate). The last stdout line is ``DYNBENCH_RESULT {json}``.

No model, prompt or API key ever reaches this process.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import traceback


def emit(data: dict) -> None:
    sys.stdout.write("\nDYNBENCH_RESULT " + json.dumps(data, sort_keys=True) + "\n")
    sys.stdout.flush()


def build_waa(args, task):
    from desktop_env.envs.desktop_env import DesktopEnv
    from desktop_env.controllers.python import PythonController
    from desktop_env.controllers.setup import SetupController
    env = DesktopEnv.__new__(DesktopEnv)
    env.vm_ip = args.host
    env.cache_dir_base = args.cache_dir
    env.controller = PythonController(vm_ip=args.host)
    env.setup_controller = SetupController(vm_ip=args.host, cache_dir=args.cache_dir)
    env.action_history = []
    env._set_task_info(task)
    env.setup_controller.reset_cache_dir(env.cache_dir)
    return env


def build_osworld(args, task):
    from desktop_env.desktop_env import DesktopEnv
    from desktop_env.controllers.python import PythonController
    from desktop_env.controllers.setup import SetupController
    env = DesktopEnv.__new__(DesktopEnv)
    env.vm_ip, env.server_port, env.chromium_port, env.vlc_port = args.host, args.port, 9222, 8080
    env.cache_dir_base = args.cache_dir
    env.os_type, env.client_password = "Ubuntu", "password"
    env.screen_width, env.screen_height = 1920, 1080
    env.enable_proxy = env.current_use_proxy = False
    env.is_environment_used = True
    env.controller = PythonController(vm_ip=args.host, server_port=args.port)
    env.setup_controller = SetupController(vm_ip=args.host, server_port=args.port, chromium_port=9222, vlc_port=8080,
                                           cache_dir=args.cache_dir, client_password="password",
                                           screen_width=1920, screen_height=1080, os_type="Ubuntu")
    env.action_history = []
    env._set_task_info(task)
    env.setup_controller.reset_cache_dir(env.cache_dir)
    return env


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--flavor", choices=["waa", "osworld"], required=True)
    parser.add_argument("--phase", choices=["setup", "evaluate"], required=True)
    parser.add_argument("--package-root", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--cache-dir", required=True)
    parser.add_argument("--final-action")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        os.environ.pop(key, None)
    sys.path.insert(0, args.package_root)
    try:
        with open(args.task, encoding="utf-8") as handle:
            task = json.load(handle)
        env = (build_waa if args.flavor == "waa" else build_osworld)(args, task)
        if args.phase == "setup":
            if args.flavor == "waa":
                env.setup_controller._clean_up_files()   # what WAA DesktopEnv.reset does before setup
                result = env.setup_controller.setup(env.config)
            else:
                result = env.setup_controller.setup(env.config, False)
            emit({"ok": result is not False, "phase": "setup", "config_steps": len(env.config)})
            return 0
        if args.final_action == "FAIL":
            env.action_history.append("FAIL")
        score = env.evaluate()
        emit({"ok": True, "phase": "evaluate", "score": float(score)})
        return 0
    except Exception as exc:  # report, never raise: the harness records the failure
        traceback.print_exc(file=sys.stderr)
        emit({"ok": False, "phase": args.phase, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
