"""Benchmark adapters on top of the unified desktop environments.

``BenchmarkAdapter`` turns a benchmark's native task file into: an instruction
for the model, guest setup steps, and a grade computed *outside* the agent loop.

* ``WAAAdapter`` / ``OSWorldAdapter`` reuse the benchmark's official setup
  controller, getters and metrics. They run in a sidecar process using the
  benchmark's own Python package (``scripts/desktop/official_eval_bridge.py``)
  pointed at our guest server; the adapter only provides the env shim
  attributes those functions read (controller, setup_controller, cache_dir, vm_ip ...).
* ``PortedTaskAdapter`` handles DynBench-ported tasks whose checks are shell
  commands run through the verifier channel (used for macOS where no official
  open evaluator exists on x86).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from .environments import DesktopEnvironment
from .paths import expand_path, public_path

logger = logging.getLogger(__name__)


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


@dataclass
class GradeResult:
    score: float
    passed: bool
    implementation: str
    detail: dict = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict:
        return {"score": self.score, "passed": self.passed, "implementation": self.implementation,
                "detail": self.detail, "error": self.error}


@dataclass
class LoadedTask:
    task_id: str
    instruction: str
    raw: dict
    source_path: str
    benchmark: str

    @property
    def sha256(self) -> str:
        return sha256_text(json.dumps(self.raw, sort_keys=True))


class BenchmarkAdapter:
    """Base class. Subclasses set ``benchmark``/``os_name`` and implement setup/grade."""

    benchmark = "abstract"
    os_name = "abstract"
    required_layer = None    # adapter layer that must be in the environment's chain

    def __init__(self, task_root: str, options: dict | None = None):
        self.task_root = Path(expand_path(task_root))
        self.options = dict(options or {})

    def load(self, relative_path: str) -> LoadedTask:
        path = (self.task_root / relative_path).resolve()
        if self.task_root.resolve() not in path.parents:
            raise ValueError("task path escapes task root")
        raw = json.loads(path.read_text(encoding="utf-8"))
        return LoadedTask(task_id=str(raw["id"]), instruction=str(raw["instruction"]), raw=raw,
                          source_path=relative_path, benchmark=self.benchmark)

    def run_resets(self, env: DesktopEnvironment, task: LoadedTask) -> dict | None:
        """Harness-authored pre-setup commands that move the guest away from the goal state.

        Needed when the golden image already satisfies a task (e.g. its time zone is
        the target one), which would make the negative control pass. Only hashes and
        return codes are recorded.
        """
        commands = (self.options.get("reset") or {}).get(task.source_path)
        if not commands:
            return None
        codes = [env.guest.run(command, timeout=120).returncode for command in commands]
        return {"ok": all(code == 0 for code in codes), "commands_sha256": sha256_text(json.dumps(commands)),
                "returncodes": codes}

    def check_environment(self, env: DesktopEnvironment) -> None:
        if getattr(env, "os_name", None) != self.os_name:
            raise ValueError(f"{self.benchmark} tasks need a {self.os_name} environment")
        if self.required_layer and getattr(env, "vm_backend", "vm") == "vm" and hasattr(env, "chain"):
            # VM backends must boot the benchmark's base layer; container/Android backends carry their own image.
            chain = [layer.name for layer in env.chain.chain(env.top_layer)]
            if self.required_layer not in chain:
                raise ValueError(f"{self.benchmark} needs layer {self.required_layer}; chain is {chain}")

    def setup(self, env: DesktopEnvironment, task: LoadedTask) -> dict:
        raise NotImplementedError

    def grade(self, env: DesktopEnvironment, task: LoadedTask, final_action: str | None,
              final_answer: str | None = None) -> GradeResult:
        raise NotImplementedError

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        return {"benchmark": self.benchmark, "os": self.os_name, "task_root": public_path(str(self.task_root)),
                "required_layer": self.required_layer}


BridgeRunner = Callable[[Sequence[str], dict, int], subprocess.CompletedProcess]


def _bridge_runner(cmd: Sequence[str], env: dict, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, env=env)


class OfficialEvaluatorAdapter(BenchmarkAdapter):
    """Shared logic for benchmarks whose official evaluator talks to a guest HTTP server."""

    flavor = "abstract"

    def __init__(self, task_root: str, *, bridge_command: Sequence[str], package_root: str, bridge_script: str,
                 cache_dir: str, options: dict | None = None, runner: BridgeRunner | None = None):
        super().__init__(task_root, options)
        # e.g. ["${DYNBENCH_NATIVE}/OSWorld/.venv/bin/python"] or a pinned ``docker run --network host ... python``.
        self.bridge_command = [expand_path(part) for part in bridge_command]
        self.package_root = expand_path(package_root)
        self.bridge_script = expand_path(bridge_script)
        self.cache_dir = expand_path(cache_dir)
        self.runner = runner or _bridge_runner

    def bridge_argv(self, task_path: Path, host: str, port: int, cache_dir: str) -> list[str]:
        """Command for one bridge call; subclasses may wrap it (e.g. in the benchmark's own image)."""
        return [*self.bridge_command, self.bridge_script, "--flavor", self.flavor, "--package-root",
                self.package_root, "--task", str(task_path), "--host", host, "--port", str(port),
                "--cache-dir", cache_dir]

    def _bridge(self, env: DesktopEnvironment, task: LoadedTask, phase: str, final_action: str | None = None,
                timeout: int = 900) -> dict:
        # Official evaluators talk to the guest server directly on the private Docker network.
        host, port = env.guest_endpoint()
        args = self.bridge_argv((self.task_root / task.source_path).resolve(), host, port, self.cache_dir)
        args += ["--phase", phase]
        if final_action:
            args += ["--final-action", final_action]
        child_env = {k: v for k, v in os.environ.items()
                     if not k.endswith("_API_KEY") and k not in {"DYNBENCH_API_KEY"} and "proxy" not in k.lower()}
        started = time.time()
        try:
            proc = self.runner(args, child_env, timeout)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "bridge timeout", "duration_s": round(time.time() - started, 2)}
        lines = [line for line in (proc.stdout or "").splitlines() if line.startswith("DYNBENCH_RESULT ")]
        if proc.returncode != 0 or not lines:
            return {"ok": False, "error": f"bridge exit {proc.returncode}",
                    "stderr_sha256": sha256_text(proc.stderr or ""), "stderr_tail": (proc.stderr or "")[-600:],
                    "duration_s": round(time.time() - started, 2)}
        data = json.loads(lines[-1][len("DYNBENCH_RESULT "):])
        if not data.get("ok"):
            data["stderr_tail"] = (proc.stderr or "")[-600:]
        data["duration_s"] = round(time.time() - started, 2)
        return data

    def setup(self, env: DesktopEnvironment, task: LoadedTask) -> dict:
        reset = self.run_resets(env, task)
        if reset and not reset["ok"]:
            return {"ok": False, "error": "pre-setup reset failed", "reset": reset}
        data = self._bridge(env, task, "setup")
        if reset:
            data["reset"] = reset
        return data

    def grade(self, env: DesktopEnvironment, task: LoadedTask, final_action: str | None,
              final_answer: str | None = None) -> GradeResult:
        data = self._bridge(env, task, "evaluate", final_action)
        impl = f"{self.benchmark} official evaluator ({self.flavor} getters+metrics via bridge)"
        if not data.get("ok"):
            return GradeResult(0.0, False, impl, {k: v for k, v in data.items() if k != "ok"}, data.get("error"))
        score = float(data["score"])
        return GradeResult(score, score == 1.0, impl, {"funcs": task.raw["evaluator"]["func"],
                                                       "conj": task.raw["evaluator"].get("conj"),
                                                       "duration_s": data.get("duration_s")})

    def describe(self) -> dict:
        return {**super().describe(), "package_root": public_path(self.package_root), "flavor": self.flavor,
                "bridge_command": [public_path(part) for part in self.bridge_command]}


class WAAAdapter(OfficialEvaluatorAdapter):
    """WAA's official evaluator runs either in the pinned ``windowsarena/winarena`` image
    (``client_image``) or in a lightweight host Python venv (``bridge_command``, mirroring
    ``OSWorldAdapter``) against ``${DYNBENCH_NATIVE}/WindowsAgentArena/src/win-arena-container/client``."""

    benchmark = "windows-agent-arena"
    os_name = "windows"
    flavor = "waa"

    def __init__(self, task_root: str, *, client_image: str | None = None,
                 network: str = "dynbench-egress", **kwargs):
        if client_image is not None:
            kwargs.setdefault("bridge_command", [])
        super().__init__(task_root, **kwargs)
        self.client_image, self.network = client_image, network

    def bridge_argv(self, task_path: Path, host: str, port: int, cache_dir: str) -> list[str]:
        if not self.client_image:
            return super().bridge_argv(task_path, host, port, cache_dir)
        rel = task_path.relative_to(self.task_root.resolve())
        script_dir = os.path.dirname(self.bridge_script)
        return ["docker", "run", "--rm", "--network", self.network, "--entrypoint", "python",
                "-v", f"{script_dir}:/bridge:ro", "-v", f"{self.task_root.resolve()}:/tasks:ro",
                "-v", f"{cache_dir}:/cache", self.client_image,
                f"/bridge/{os.path.basename(self.bridge_script)}", "--flavor", self.flavor,
                "--package-root", self.package_root, "--task", f"/tasks/{rel}", "--host", host,
                "--port", str(port), "--cache-dir", "/cache"]

    def describe(self) -> dict:
        base = super().describe()
        if self.client_image:
            base["client_image"] = self.client_image
        return base


class OSWorldAdapter(OfficialEvaluatorAdapter):
    benchmark = "osworld"
    os_name = "linux"
    flavor = "osworld"


class AndroidWorldAdapter(OfficialEvaluatorAdapter):
    """Official AndroidWorld adapter connecting an ADB-backed ``AndroidEnvironment`` to ``eval_bridge.py``.

    During live episodes (when no custom one-shot ``runner`` is injected), runs ``eval_bridge.py --serve``
    as a persistent JSON-line worker for the lifetime of the episode so stateful/composite/IR ``TaskEval``
    instances retain in-memory state (``before`` snapshots, sub-tasks, initialized IR protos) across
    ``setup -> evaluate -> teardown``.
    """

    benchmark = "androidworld"
    os_name = "android"
    flavor = "androidworld"

    def __init__(self, task_root: str, *, session_factory=None, **kwargs):
        self._custom_runner = kwargs.get("runner") is not None
        super().__init__(task_root, **kwargs)
        self._session_factory = session_factory
        self._session: subprocess.Popen | None = None
        self._session_queue: queue.Queue[str | None] | None = None
        self._session_task_id: str | None = None

    @staticmethod
    def _clean_child_env() -> dict[str, str]:
        return {
            k: v for k, v in os.environ.items()
            if not k.endswith("_API_KEY") and k not in {"DYNBENCH_API_KEY"} and "proxy" not in k.lower()
        }

    def bridge_argv(self, task_path: Path, host: str, port: int, cache_dir: str, *,
                    console_port: int | None = None, grpc_port: int | None = None,
                    serve: bool = False) -> list[str]:
        serial = f"emulator-{console_port}" if console_port is not None else f"{host}:{port}"
        args = [*self.bridge_command, self.bridge_script, "--task", str(task_path),
                "--adb-serial", serial]
        if console_port is not None:
            args += ["--console-port", str(console_port)]
        if grpc_port is not None:
            args += ["--grpc-port", str(grpc_port)]
        if self.package_root:
            args += ["--android-world-root", self.package_root]
        if serve:
            args += ["--serve"]
        return args

    def _use_persistent_session(self) -> bool:
        return self._session_factory is not None or not self._custom_runner

    def _start_session(self, env: DesktopEnvironment, task: LoadedTask) -> subprocess.Popen:
        self.close()
        host, port = env.guest_endpoint()
        args = self.bridge_argv(
            (self.task_root / task.source_path).resolve(),
            host,
            port,
            self.cache_dir,
            console_port=getattr(env, "console_port", None),
            grpc_port=getattr(env, "grpc_port", None),
            serve=True,
        )
        child_env = self._clean_child_env()
        if self._session_factory is not None:
            proc = self._session_factory(args, child_env)
        else:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=child_env,
            )
        self._session = proc
        self._session_task_id = task.task_id
        line_q: queue.Queue[str | None] = queue.Queue()
        self._session_queue = line_q
        stderr_buf: list[str] = []
        self._session_stderr = stderr_buf

        def _reader() -> None:
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    line_q.put(raw)
            except (OSError, ValueError) as exc:
                logger.debug("bridge stdout reader stopped: %s", exc)
            finally:
                line_q.put(None)

        def _stderr_drainer() -> None:
            if proc.stderr is None:
                return
            try:
                for raw in proc.stderr:
                    stderr_buf.append(raw)
                    if len(stderr_buf) > 200:
                        del stderr_buf[:100]
            except (OSError, ValueError) as exc:
                logger.debug("bridge stderr drainer stopped: %s", exc)

        threading.Thread(target=_reader, daemon=True).start()
        threading.Thread(target=_stderr_drainer, daemon=True).start()
        return proc

    def _read_session_result(self, proc: subprocess.Popen, timeout: int) -> tuple[dict | None, str | None]:
        line_q = self._session_queue
        if line_q is None:
            return None, "bridge session queue missing"
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "bridge timeout"
            try:
                line = line_q.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                if proc.poll() is not None and line_q.empty():
                    return None, f"bridge exit {proc.returncode}"
                continue
            if line is None:
                rc = proc.poll()
                return None, f"bridge exit {rc if rc is not None else -1}"
            if line.startswith("DYNBENCH_RESULT "):
                return json.loads(line[len("DYNBENCH_RESULT "):]), None

    def _session_call(self, payload: dict, timeout: int = 900) -> dict:
        proc = self._session
        if proc is None or proc.stdin is None or proc.stdout is None:
            return {"ok": False, "error": "bridge session not started"}
        started = time.time()
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            data, err = self._read_session_result(proc, timeout)
        except Exception as exc:
            err = f"bridge io error: {type(exc).__name__}"
            data = None
        if err is not None or data is None:
            stderr_tail = "".join(getattr(self, "_session_stderr", []))
            return {
                "ok": False,
                "error": err or "bridge empty response",
                "stderr_sha256": sha256_text(stderr_tail),
                "stderr_tail": stderr_tail[-600:],
                "duration_s": round(time.time() - started, 2),
            }
        data["duration_s"] = round(time.time() - started, 2)
        return data

    @staticmethod
    def _drain_stderr(proc: subprocess.Popen) -> str:
        if proc.stderr is None:
            return ""
        try:
            if proc.poll() is not None:
                return proc.stderr.read() or ""
        except (OSError, ValueError) as exc:
            logger.debug("bridge stderr drain failed: %s", exc)
        return ""

    def close(self) -> None:
        proc = self._session
        self._session = None
        self._session_queue = None
        self._session_task_id = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write(json.dumps({"phase": "close"}) + "\n")
                    proc.stdin.flush()
                except (OSError, ValueError) as exc:
                    logger.debug("bridge close signal failed: %s", exc)
                try:
                    proc.stdin.close()
                except OSError as exc:
                    logger.debug("bridge stdin close failed: %s", exc)
            if proc.poll() is None:
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError as exc:
                        logger.debug("bridge stream close failed: %s", exc)

    def _bridge(self, env: DesktopEnvironment, task: LoadedTask, phase: str, final_action: str | None = None,
                final_answer: str | None = None, timeout: int = 900) -> dict:
        host, port = env.guest_endpoint()
        args = self.bridge_argv(
            (self.task_root / task.source_path).resolve(),
            host,
            port,
            self.cache_dir,
            console_port=getattr(env, "console_port", None),
            grpc_port=getattr(env, "grpc_port", None),
        )
        args += ["--phase", phase]
        if final_action:
            args += ["--final-action", final_action]
        if final_answer is not None:
            args += ["--final-answer", str(final_answer)]
        child_env = self._clean_child_env()
        started = time.time()
        try:
            proc = self.runner(args, child_env, timeout)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "bridge timeout", "duration_s": round(time.time() - started, 2)}
        lines = [line for line in (proc.stdout or "").splitlines() if line.startswith("DYNBENCH_RESULT ")]
        if proc.returncode != 0 or not lines:
            return {"ok": False, "error": f"bridge exit {proc.returncode}",
                    "stderr_sha256": sha256_text(proc.stderr or ""), "stderr_tail": (proc.stderr or "")[-600:],
                    "duration_s": round(time.time() - started, 2)}
        data = json.loads(lines[-1][len("DYNBENCH_RESULT "):])
        if not data.get("ok"):
            data["stderr_tail"] = (proc.stderr or "")[-600:]
        data["duration_s"] = round(time.time() - started, 2)
        return data

    def setup(self, env: DesktopEnvironment, task: LoadedTask) -> dict:
        reset = self.run_resets(env, task)
        if reset and not reset["ok"]:
            return {"ok": False, "error": "pre-setup reset failed", "reset": reset}
        if self._use_persistent_session():
            self._start_session(env, task)
            data = self._session_call({"phase": "setup"})
            if not data.get("ok"):
                self.close()
        else:
            data = self._bridge(env, task, "setup")
        if reset:
            data["reset"] = reset
        return data

    def grade(self, env: DesktopEnvironment, task: LoadedTask, final_action: str | None,
              final_answer: str | None = None) -> GradeResult:
        impl = "androidworld official evaluator (TaskRegistry is_successful via ADB bridge)"
        if self._use_persistent_session() and self._session is not None and self._session_task_id == task.task_id:
            try:
                req: dict = {"phase": "evaluate"}
                if final_action is not None:
                    req["final_action"] = final_action
                if final_answer is not None:
                    req["final_answer"] = str(final_answer)
                data = self._session_call(req)
                if data.get("ok"):
                    self._session_call({"phase": "teardown"}, timeout=120)
            finally:
                self.close()
        else:
            data = self._bridge(env, task, "evaluate", final_action, final_answer=final_answer)
        if not data.get("ok"):
            return GradeResult(0.0, False, impl, {k: v for k, v in data.items() if k != "ok"}, data.get("error"))
        score = float(data.get("score", 0.0))
        passed = bool(data.get("passed", score >= 1.0))
        return GradeResult(score, passed, impl, {"task_name": (task.raw.get("android_world") or {}).get("task_name"),
                                                 "duration_s": data.get("duration_s")})


class MacAgentBenchAdapter(OfficialEvaluatorAdapter):
    """Official MacAgentBench adapter connecting an SSH-backed ``MacOSVM`` to ``eval_bridge.py``.

    Runs upstream ``JetAstra/MacAgentBench`` ``MacOSEnv.init_task`` (setup) and
    ``MacOSEnv.evaluate_task`` (deterministic getters + metrics, including fine-grained
    multi-checkpoint scoring) over the hidden key-based verifier SSH channel.
    """

    benchmark = "macagentbench"
    os_name = "macos"
    flavor = "macagentbench"

    def _ssh_params(self, env: DesktopEnvironment) -> tuple[str, int, str, str | None]:
        guest = getattr(env, "guest", None)
        if guest is not None and getattr(guest, "kind", None) == "ssh":
            return (
                str(guest.host),
                int(guest.port),
                str(guest.user),
                str(guest.key_file) if getattr(guest, "key_file", None) else None,
            )
        host, port = env.guest_endpoint()
        user = str(self.options.get("ssh_user", "pipiwu"))
        raw_key = self.options.get("ssh_key")
        key_file = expand_path(str(raw_key)) if raw_key else None
        return host, int(port), user, key_file

    def bridge_argv(self, task_path: Path, host: str, port: int, cache_dir: str, *,
                    ssh_user: str = "pipiwu", ssh_key: str | None = None) -> list[str]:
        args = [
            *self.bridge_command,
            self.bridge_script,
            "--task", str(task_path),
            "--host", host,
            "--port", str(port),
            "--user", ssh_user,
        ]
        if ssh_key:
            args += ["--key-file", ssh_key]
        if self.package_root:
            args += ["--macagentbench-root", self.package_root]
        return args

    def _bridge(self, env: DesktopEnvironment, task: LoadedTask, phase: str, final_action: str | None = None,
                timeout: int = 900) -> dict:
        host, port, ssh_user, ssh_key = self._ssh_params(env)
        args = self.bridge_argv(
            (self.task_root / task.source_path).resolve(),
            host,
            port,
            self.cache_dir,
            ssh_user=ssh_user,
            ssh_key=ssh_key,
        )
        args += ["--phase", phase]
        if final_action:
            args += ["--final-action", final_action]
        child_env = {
            k: v for k, v in os.environ.items()
            if not k.endswith("_API_KEY") and k not in {"DYNBENCH_API_KEY"} and "proxy" not in k.lower()
        }
        started = time.time()
        try:
            proc = self.runner(args, child_env, timeout)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "bridge timeout", "duration_s": round(time.time() - started, 2)}
        lines = [line for line in (proc.stdout or "").splitlines() if line.startswith("DYNBENCH_RESULT ")]
        if proc.returncode != 0 or not lines:
            return {
                "ok": False,
                "error": f"bridge exit {proc.returncode}",
                "stderr_sha256": sha256_text(proc.stderr or ""),
                "stderr_tail": (proc.stderr or "")[-600:],
                "duration_s": round(time.time() - started, 2),
            }
        data = json.loads(lines[-1][len("DYNBENCH_RESULT "):])
        if not data.get("ok"):
            data["stderr_tail"] = (proc.stderr or "")[-600:]
        data["duration_s"] = round(time.time() - started, 2)
        return data

    def grade(self, env: DesktopEnvironment, task: LoadedTask, final_action: str | None,
              final_answer: str | None = None) -> GradeResult:
        data = self._bridge(env, task, "evaluate", final_action)
        impl = "macagentbench official evaluator (SSH getters+metrics via bridge)"
        if not data.get("ok"):
            return GradeResult(0.0, False, impl, {k: v for k, v in data.items() if k != "ok"}, data.get("error"))
        score = float(data.get("score", 0.0))
        passed = bool(data.get("passed", score >= 1.0))
        detail: dict = {
            "category": (task.raw.get("macagentbench") or {}).get("category"),
            "duration_s": data.get("duration_s"),
        }
        if "n_checkpoints" in data:
            detail["n_checkpoints"] = data["n_checkpoints"]
            detail["n_checkpoints_passed"] = data.get("n_checkpoints_passed")
        elif isinstance(task.raw.get("evaluator"), dict):
            detail["funcs"] = task.raw["evaluator"].get("func")
            detail["conj"] = task.raw["evaluator"].get("conj")
        return GradeResult(score, passed, impl, detail)


class PortedTaskAdapter(BenchmarkAdapter):
    """DynBench-ported task with explicit reset/check shell commands (verifier channel only).

    Task JSON: {id, instruction, source, setup: [cmd...], check: {command, expect_stdout}}
    An infeasible task has ``check: {"infeasible": true}`` and passes only when the
    agent ends with ``fail``; any other task ending with ``fail`` scores 0, as in
    OSWorld and WAA.
    """

    benchmark = "dynbench-ported"

    def __init__(self, task_root: str, os_name: str, options: dict | None = None):
        super().__init__(task_root, options)
        self.os_name = os_name

    def setup(self, env: DesktopEnvironment, task: LoadedTask) -> dict:
        results = []
        for command in task.raw.get("setup", []):
            res = env.guest.run(command, timeout=120)
            results.append(res.returncode)
        return {"ok": all(code == 0 for code in results), "setup_returncodes": results}

    def grade(self, env: DesktopEnvironment, task: LoadedTask, final_action: str | None,
              final_answer: str | None = None) -> GradeResult:
        check = task.raw["check"]
        impl = "DynBench ported-task verifier (guest shell check over verifier channel)"
        if check.get("infeasible") or final_action == "FAIL":
            passed = bool(check.get("infeasible")) and final_action == "FAIL"
            return GradeResult(1.0 if passed else 0.0, passed, impl,
                               {"infeasible": bool(check.get("infeasible")), "final_action": final_action})
        res = env.guest.run(check["command"], timeout=120)
        if res.returncode not in (0, 1):
            return GradeResult(0.0, False, impl, {"returncode": res.returncode}, "check command failed")
        out = res.stdout.strip()
        passed = out == check["expect_stdout"]
        return GradeResult(1.0 if passed else 0.0, passed, impl,
                           {"check_sha256": sha256_text(check["command"]), "stdout_sha256": sha256_text(out),
                            "expected_sha256": sha256_text(check["expect_stdout"])})


ADAPTER_CLASSES = {
    "waa": WAAAdapter,
    "osworld": OSWorldAdapter,
    "androidworld": AndroidWorldAdapter,
    "macagentbench": MacAgentBenchAdapter,
}


def adapter_from_config(config: dict, name: str, repo_root: str = ".") -> BenchmarkAdapter:
    spec = config["adapters"][name]
    kind = spec["kind"]
    root = spec["task_root"]
    if not root.startswith(("/", "~", "$")):
        root = os.path.join(repo_root, root)
    if kind == "ported":
        adapter: BenchmarkAdapter = PortedTaskAdapter(root, spec["os"], spec.get("options"))
    else:
        raw_script = spec.get("bridge_script")
        if raw_script:
            bridge_script = raw_script if raw_script.startswith(("/", "~", "$")) else os.path.join(repo_root, raw_script)
        else:
            bridge_script = os.path.join(repo_root, "scripts/desktop/official_eval_bridge.py")
        common = dict(package_root=spec["package_root"], cache_dir=spec["cache_dir"], options=spec.get("options"),
                      bridge_script=bridge_script)
        if kind == "waa":
            if spec.get("bridge_command") and not spec.get("bridge_runtime"):
                adapter = WAAAdapter(root, bridge_command=spec["bridge_command"], **common)
            else:
                adapter = WAAAdapter(root, client_image=config["runtimes"][spec["bridge_runtime"]]["image"],
                                     network=spec.get("network", "dynbench-egress"), **common)
        else:
            adapter = ADAPTER_CLASSES[kind](root, bridge_command=spec["bridge_command"], **common)
    adapter.required_layer = spec.get("required_layer")
    return adapter
