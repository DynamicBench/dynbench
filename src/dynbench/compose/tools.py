"""The ``tools`` interaction of composed tasks: a model calls functions served from a pinned environment script.

Composition::

    "interaction": {"type": "tools", "max_turns": 30, "environment": {"source": ..., "sha256": ...},
                    "image": <grader image spec, optional>, "user_simulator": {"template": <asset>, "stop": "###STOP###"}}

Each episode starts a fresh sandbox container (no network, read-only root, all capabilities dropped except
changing to the unprivileged tool uid) running ``tool_server.py`` with the environment script. The model is offered
the environment's tools; every call it makes is executed there and the result returned as a tool turn. When the
model answers in text, a ``user_simulator`` model role (if configured) plays the user's next turn from its hidden
instruction (``reference.user_instruction``) until it says the stop word; otherwise the text is the final answer.
The episode keeps a trace (call names, argument hashes, ok / error), the final environment state and the final text.

Graders that use it: ``calls`` (the calls made against ``reference.expected_calls``) and ``env-state`` (the final
state against ``reference.expected_state``); any text grader can grade the final answer as well.
"""
from __future__ import annotations

import json
import logging
import os
import re
import select
import subprocess
import time
from pathlib import Path

from ..benchmarks.base import TRUNCATED, sha
from ..core.models import TaskSpec

_LOG = logging.getLogger(__name__)
DEFAULT_STOP = "###STOP###"
_SAFE_MOUNT_PATH = re.compile(r"^/assets/[A-Za-z0-9._/+\- ()]+$")


class ToolHostError(RuntimeError):
    """Fatal tool-host / backend worker crash (e.g. MCP worker SIGKILL/OOM) requiring fail-closed abort."""


def json_pipe_send(proc, message: dict, *, timeout: float | None = None) -> None:
    """Write one JSON-line message to an unbuffered (or text) subprocess stdin pipe."""
    payload = json.dumps(message, ensure_ascii=False, default=str) + "\n"
    if timeout is not None:
        deadline = time.monotonic() + timeout
        remaining = memoryview(payload.encode("utf-8"))
        fd = proc.stdin.fileno()
        os.set_blocking(fd, False)
        while remaining:
            wait = deadline - time.monotonic()
            if wait <= 0 or not select.select([], [fd], [], wait)[1]:
                raise TimeoutError("tool server write timed out")
            remaining = remaining[os.write(fd, remaining):]
        return
    try:
        proc.stdin.write(payload.encode("utf-8"))
    except TypeError:
        proc.stdin.write(payload)
    proc.stdin.flush()


def json_pipe_readline(proc, buf: bytearray, deadline: float, timeout_msg: str, *, limit: int | None = None) -> str:
    """Read one newline-delimited UTF-8 line from ``proc.stdout`` before ``deadline``."""
    stdout = proc.stdout
    fd: int | None = None
    if hasattr(stdout, "fileno"):
        try:
            fd = stdout.fileno()
        except (OSError, ValueError):
            fd = None
    if fd is None:
        raw = stdout.readline()
        return raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else (raw or "")
    while True:
        nl = buf.find(b"\n")
        if nl != -1:
            raw = bytes(buf[:nl + 1])
            del buf[:nl + 1]
            return raw.decode("utf-8", "replace")
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(timeout_msg)
        ready, _, _ = select.select([fd], [], [], rem)
        if not ready:
            raise TimeoutError(timeout_msg)
        chunk = os.read(fd, 65536)
        if not chunk:
            if buf:
                raw = bytes(buf)
                buf.clear()
                return raw.decode("utf-8", "replace")
            return ""
        buf.extend(chunk)
        if limit is not None and len(buf) > limit:
            raise ToolHostError("tool server response exceeds size limit")


def close_container_proc(proc, docker: str, container: str) -> None:
    """Reap a container exec/run subprocess, close its pipes, and always remove the container."""
    try:
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream and not stream.closed:
                        try:
                            stream.close()
                        except OSError:
                            pass
    finally:
        subprocess.run([docker, "rm", "-f", container], capture_output=True, timeout=60)


def validate_mount_target(container_path: str) -> str:
    """Validate a read-only asset mount path inside the sandbox container."""
    if (
        not isinstance(container_path, str)
        or not _SAFE_MOUNT_PATH.fullmatch(container_path)
        or container_path.endswith("/")
        or "//" in container_path
    ):
        raise ValueError(f"unsafe mount target {container_path!r}: must be a normalized file path under /assets/")
    parts = [p for p in container_path.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError(f"unsafe mount target {container_path!r}: path traversal is forbidden")
    return container_path


def format_transcript(
    messages: list[dict],
    *,
    state: dict | None = None,
    include_state: bool = False,
    max_chars: int = 120_000,
    max_tool_output_chars: int = 8_000,
) -> str:
    """Format an episode's turns (assistant text, tool calls, tool outputs, optional final state) for judging."""
    sections: list[str] = []
    for msg in messages:
        role = str(msg.get("role") or "")
        if role == "assistant":
            text = str(msg.get("content") or "").strip()
            if text:
                sections.append(f"[ASSISTANT]\n{text}")
            for call in msg.get("tool_calls") or []:
                cname = str(call.get("name") or "")
                raw_args = call.get("arguments")
                if not isinstance(raw_args, str):
                    raw_args = json.dumps(raw_args, ensure_ascii=False, sort_keys=True, default=str)
                sections.append(f"[TOOL_CALL {cname}]\n{raw_args}")
        elif role == "tool":
            tname = str(msg.get("name") or "")
            out = str(msg.get("content") or "")
            if len(out) > max_tool_output_chars:
                out = out[:max_tool_output_chars] + f"\n...[tool output truncated; total {len(out)} chars]"
            sections.append(f"[TOOL_RESULT {tname}]\n{out}")
        elif role == "user":
            text = str(msg.get("content") or "").strip()
            if text:
                sections.append(f"[USER]\n{text}")
    if not sections:
        return ""
    if include_state and state:
        state_str = json.dumps(state, ensure_ascii=False, indent=2, default=str)
        sections.append(f"[FINAL_ENVIRONMENT_STATE]\n{state_str}")
    joined = "\n\n".join(sections)
    if len(joined) > max_chars:
        head = int(max_chars * 0.65)
        tail = max_chars - head - 64
        joined = joined[:head] + f"\n\n...[transcript truncated; total {len(joined)} chars]...\n\n" + joined[-max(0, tail):]
    return joined


class _ToolSession:
    """Shared tool-server/v1 transport. Docker retains its original pipe behavior."""

    write_timeout = None
    reply_limit = None

    def _send(self, message: dict) -> None:
        if self.write_timeout is None:
            json_pipe_send(self.proc, message)
        else:
            json_pipe_send(self.proc, message, timeout=self.write_timeout)

    def _read(self) -> dict:
        line = json_pipe_readline(
            self.proc, self._buf, time.monotonic() + self.timeout,
            f"tool server {self.name} timed out after {self.timeout}s", limit=self.reply_limit,
        )
        if not line:
            err_raw = self.proc.stderr.read() if self.proc.stderr else b""
            err_txt = err_raw.decode("utf-8", "replace") if isinstance(err_raw, (bytes, bytearray)) else (err_raw or "")
            raise RuntimeError("tool server stopped: " + err_txt[-300:])
        return json.loads(line)

    def request(self, message: dict) -> dict:
        self._send(message)
        return self._read()


class Sandbox(_ToolSession):
    """One episode's tool server: a container plus a long-lived ``docker exec -i`` process speaking JSON lines."""

    def __init__(self, image: str, script: str, task: dict, name: str, docker: str = "docker", timeout: int = 120,
                 *, memory_mb: int = 1024, cpus: float = 1.0, pids_limit: int = 128, tmpfs_mb: int = 64,
                 mounts: dict[str, str] | None = None):
        self.name, self.docker, self.timeout = name, docker, timeout
        self.proc = None
        self._buf = bytearray()
        mem = max(256, min(16384, int(memory_mb)))
        pids = max(16, min(512, int(pids_limit)))
        cpu = max(0.5, min(8.0, float(cpus)))
        tmpfs = max(32, min(2048, int(tmpfs_mb)))
        mount_args: list[str] = []
        for container_path, host_path in sorted((mounts or {}).items()):
            target = validate_mount_target(container_path)
            raw_host = Path(host_path)
            if raw_host.is_symlink():
                raise ValueError(f"mount source for {target} cannot be a symlink: {host_path}")
            resolved = raw_host.resolve()
            if not resolved.is_file():
                raise FileNotFoundError(f"mount source for {target} does not exist: {resolved}")
            if any(ch in str(resolved) for ch in (":", ",", "\n", "\r", "\x00")):
                raise ValueError(f"mount source for {target} contains unsafe path characters: {resolved}")
            # Ensure cached content-addressed assets (often created 0600 by mkstemp) are readable by unprivileged uid 52005 inside :ro mount.
            try:
                mode = resolved.stat().st_mode
                if (mode & 0o444) != 0o444:
                    os.chmod(resolved, mode | 0o444)
            except OSError:
                pass
            mount_args.extend(["--mount", f"type=bind,source={resolved},target={target},readonly"])
        subprocess.run([docker, "run", "-d", "--name", name, "--network", "none", "--read-only",
                        "--tmpfs", f"/tmp:rw,noexec,nosuid,size={tmpfs}m", "--cap-drop=ALL", "--cap-add=SETUID",
                        "--cap-add=SETGID", "--security-opt=no-new-privileges", "--pids-limit", str(pids),
                        "--memory", f"{mem}m", "--cpus", str(cpu), *mount_args, "--entrypoint", "sleep", image, "infinity"],
                       check=True, capture_output=True, timeout=120)
        try:
            self.proc = subprocess.Popen([docker, "exec", "-i", name, "python", "/opt/tool_server.py"],
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            self._send({"script": script, "task": task})
            if not self._read().get("ready"):
                raise RuntimeError("tool server did not start")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        close_container_proc(self.proc, self.docker, self.name)


class NonDockerSandbox(_ToolSession):
    """The same tool-server/v1 session, with a private mount, PID and network namespace."""

    def __init__(self, profile, script, task, name, *, timeout=120, memory_mb=1024, cpus=1,
                 pids_limit=128, tmpfs_mb=64, mounts=None):
        from ..execution.nondocker import SandboxProcess

        self.name, self.timeout = name, timeout
        self.write_timeout, self.reply_limit = timeout, 16 << 20
        self._buf = bytearray()
        if sha(script) != profile["script_sha256"]:
            raise ValueError("Tool script digest mismatch")
        bindings = dict(profile["mounts"])
        for target, path in (mounts or {}).items():
            target = validate_mount_target(target)
            source = Path(path).absolute()
            if (".." in source.parts or source.resolve(strict=True) != source or not source.is_file()
                    or not source.is_relative_to(profile["asset_root"]) or source.name.startswith(".")):
                raise ValueError("Sandbox assets must be regular files in the asset cache without symlinks")
            bindings[target] = source
        self.session = SandboxProcess(
            timeout=timeout, memory_mb=max(256, min(16384, int(memory_mb))),
            pids_limit=max(16, min(512, int(pids_limit))), tmpfs_mb=max(32, min(2048, int(tmpfs_mb))),
            mounts=bindings, cpus=cpus,
        )
        self.proc = self.session.proc
        try:
            if not self.request({"script": script, "task": task}).get("ready"):
                raise ToolHostError("tool server did not start")
        except BaseException:
            self.close()
            raise

    def request(self, message):
        try:
            reply = super().request(message)
            if not isinstance(reply, dict):
                raise ToolHostError("invalid tool reply")
            return reply
        except (ValueError, OSError, RuntimeError) as error:
            self.close()
            if isinstance(error, TimeoutError):
                raise
            raise ToolHostError(f"offline tool server stopped ({type(error).__name__})") from error

    def close(self):
        self.session.close()


def open_tool_sandbox(image, script, task, name, *, profile=None, **kwargs):
    if profile is None:
        return Sandbox(image, script, task, name, **kwargs)
    return NonDockerSandbox(profile, script, task, name, **kwargs)


class CompositeToolHost:
    """Combines multiple tool hosts (e.g. ``WebHost`` + ``Sandbox`` / ``McpHost``) into one ``tools`` episode."""

    def __init__(self, hosts: list[tuple[str, object]]):
        self.hosts = list(hosts)
        self._tool_map: dict[str, object] = {}

    def _refresh_tools(self) -> list[dict]:
        merged: list[dict] = []
        self._tool_map.clear()
        for label, host in self.hosts:
            for spec in host.request({"op": "tools"}).get("tools", []):
                name = spec["name"]
                if name in self._tool_map:
                    raise ValueError(f"duplicate tool name {name!r} across composite hosts (collision at {label!r})")
                self._tool_map[name] = host
                merged.append(spec)
        return merged

    def request(self, message: dict) -> dict:
        op = message.get("op")
        if op == "tools":
            return {"tools": self._refresh_tools()}
        if op == "call":
            if not self._tool_map:
                self._refresh_tools()
            name = message.get("name")
            target = self._tool_map.get(name)
            if target is None:
                return {"ok": False, "error": f"unknown tool: {name}"}
            return target.request(message)
        if op == "state":
            combined = {}
            for label, host in self.hosts:
                combined[label] = host.request({"op": "state"}).get("state")
            return {"state": combined}
        return {"ok": False, "error": f"unknown op: {op}"}

    def close(self) -> None:
        for label, host in reversed(self.hosts):
            try:
                host.close()
            except Exception as exc:
                _LOG.warning("composite tool host %r close() failed: %s", label, exc)


def simulate_user(ctx, instruction: str, template: str, messages: list[dict], max_tokens: int):
    """The next user turn from the ``user_simulator`` role, or None when it has no model configured."""
    handle = ctx.role("user_simulator")
    flipped = [{"role": "system", "content": template.format(instruction=instruction)}]
    for m in messages:
        if m["role"] == "user":
            flipped.append({"role": "assistant", "content": m["content"]})
        elif m["role"] == "assistant" and m.get("content"):
            flipped.append({"role": "user", "content": m["content"]})
    return handle.adapter.chat(flipped, TaskSpec(prompt_template="{question}", max_output_tokens=max_tokens))


def episode(ctx, model, spec, sandbox: Sandbox, messages: list[dict], interaction: dict, reference: dict,
            user_template: str | None) -> dict:
    """Run the conversation; returns trace, final text, transcript hash, usage and status."""
    from ..adapters.models.api import ModelError
    tools = sandbox.request({"op": "tools"})["tools"]
    max_turns, stop = int(interaction.get("max_turns", 30)), interaction.get("user_simulator", {}).get("stop", DEFAULT_STOP)
    initial_messages = len(messages)
    trace, usage, final, status, finish, env_error = [], {}, "", "max_turns", None, None
    for turn in range(max_turns):
        try:
            response = model.adapter.chat(messages, spec, tools)
        except ModelError as error:
            status = "model_error" if not trace else "model_error_mid_episode"
            trace.append({"turn": turn, "status": error.status})
            break
        for key, value in (response.usage or {}).items():
            if isinstance(value, int):
                usage[key] = usage.get(key, 0) + value
        finish = response.finish_reason
        if response.tool_calls:
            messages.append({"role": "assistant", "content": response.text,
                             "tool_calls": [{"id": c["id"], "name": c["name"], "arguments": c["raw_arguments"]}
                                            for c in response.tool_calls]})
            for call in response.tool_calls:
                if call["arguments"] is None:
                    result = {"ok": False, "error": "arguments are not a JSON object"}
                else:
                    try:
                        result = sandbox.request({"op": "call", "name": call["name"], "arguments": call["arguments"]})
                    except (OSError, RuntimeError, TimeoutError) as error:
                        status = "environment_error"
                        env_error = str(error)[:500]
                        trace.append({"turn": turn, "name": call["name"], "arguments": call["arguments"],
                                      "arguments_sha256": sha(call["raw_arguments"]), "ok": False,
                                      "fatal": True, "error": env_error})
                        break
                    if result.get("fatal"):
                        status = "environment_error"
                        env_error = str(result.get("error") or "tool host fatal error")[:500]
                        trace.append({"turn": turn, "name": call["name"], "arguments": call["arguments"],
                                      "arguments_sha256": sha(call["raw_arguments"]), "ok": False,
                                      "fatal": True, "error": env_error})
                        break
                trace.append({"turn": turn, "name": call["name"], "arguments": call["arguments"],
                              "arguments_sha256": sha(call["raw_arguments"]), "ok": result.get("ok", False)})
                messages.append({"role": "tool", "tool_call_id": call["id"], "name": call["name"],
                                 "content": result.get("result") if result.get("ok") else "ERROR: " + result.get("error", "")})
            if status == "environment_error":
                break
            continue
        messages.append({"role": "assistant", "content": response.text})
        final = response.text
        if response.finish_reason in TRUNCATED:
            status = "truncated"
            break
        if user_template is None:
            status = "answered"
            break
        try:
            user = simulate_user(ctx, reference["user_instruction"], user_template, messages, spec.max_output_tokens)
        except ModelError as error:
            status = "model_error_mid_episode"
            trace.append({"turn": turn, "role": "user_simulator", "status": error.status})
            break
        if stop in user.text:
            status = "user_stopped"
            break
        messages.append({"role": "user", "content": user.text})
    if status == "environment_error":
        state = {}
    else:
        try:
            state_reply = sandbox.request({"op": "state"})
            if state_reply.get("fatal"):
                status = "environment_error"
                env_error = str(state_reply.get("error") or "tool host fatal error")[:500]
                state = {}
            else:
                state = state_reply["state"]
        except (OSError, RuntimeError, TimeoutError) as error:
            status = "environment_error"
            env_error = str(error)[:500]
            state = {}
    include_state = bool(interaction.get("include_state_in_transcript"))
    transcript = format_transcript(messages[initial_messages:], state=state, include_state=include_state)
    out = {"trace": trace, "final_text": final, "transcript": transcript, "state": state, "status": status,
           "finish_reason": finish, "usage": usage,
           "turns": len([m for m in messages if m["role"] == "assistant"]),
           "transcript_sha256": sha(json.dumps(messages, sort_keys=True, default=str))}
    if env_error is not None:
        out["environment_error"] = env_error
    return out


def replay(sandbox: Sandbox, calls: list[dict], *, final_text: str | None = None,
           include_state: bool = False) -> dict:
    """Controls: run a fixed call sequence (a reference solution, or nothing) with no model."""
    trace = []
    replay_messages: list[dict] = []
    for i, call in enumerate(calls):
        result = sandbox.request({"op": "call", "name": call["name"], "arguments": call["arguments"]})
        if result.get("fatal"):
            raise ToolHostError(str(result.get("error") or "tool host fatal error"))
        trace.append({"name": call["name"], "arguments": call["arguments"], "ok": result.get("ok", False)})
        raw_args = json.dumps(call["arguments"], ensure_ascii=False, sort_keys=True, default=str)
        replay_messages.append({
            "role": "assistant",
            "content": str(call.get("thought") or ""),
            "tool_calls": [{"id": f"replay_{i}", "name": call["name"], "arguments": raw_args}],
        })
        replay_messages.append({
            "role": "tool",
            "tool_call_id": f"replay_{i}",
            "name": call["name"],
            "content": result.get("result") if result.get("ok") else "ERROR: " + result.get("error", ""),
        })
    resolved_final = calls[-1].get("final_text", "") if calls else (final_text or "")
    if not resolved_final and final_text:
        resolved_final = final_text
    if resolved_final:
        replay_messages.append({"role": "assistant", "content": resolved_final})
    state_reply = sandbox.request({"op": "state"})
    if state_reply.get("fatal"):
        raise ToolHostError(str(state_reply.get("error") or "tool host fatal error"))
    state = state_reply["state"]
    transcript = format_transcript(replay_messages, state=state, include_state=include_state)
    return {"trace": trace, "final_text": resolved_final, "transcript": transcript,
            "state": state, "status": "replayed"}


def _value_ok(value, allowed) -> bool:
    options = allowed if isinstance(allowed, list) else [allowed]
    return any(value == option or (isinstance(option, str) and isinstance(value, str)
                                   and value.strip().lower() == option.strip().lower()) for option in options)


def grade_calls(trace: list[dict], reference: dict, options: dict) -> dict:
    """Calls against ``reference.expected_calls`` ([{"name", "arguments": {arg: value | [allowed values]}}]).

    Every expected call must be matched by a distinct call with the same name whose arguments take an allowed value
    (an argument whose allowed list contains ``null`` may be omitted); extra arguments fail unless
    ``allow_extra_arguments``. ``order``: ``any`` (default) or ``strict``. Extra calls fail unless ``allow_extra_calls``.
    """
    made = [c for c in trace if "name" in c and c.get("arguments") is not None]
    expected = reference["expected_calls"]

    def matches(call, want):
        if call["name"] != want["name"]:
            return False
        args, spec = call["arguments"], want.get("arguments", {})
        for key, allowed in spec.items():
            if key not in args:
                if not (isinstance(allowed, list) and None in allowed):
                    return False
            elif not _value_ok(args[key], allowed):
                return False
        return options.get("allow_extra_arguments") or set(args) <= set(spec)

    used, matched = set(), 0
    for i, want in enumerate(expected):
        pool = range(len(made)) if options.get("order", "any") == "any" else range(max(used, default=-1) + 1, len(made))
        hit = next((j for j in pool if j not in used and matches(made[j], want)), None)
        if hit is None:
            return {"passed": False, "calls_matched": matched, "calls_expected": len(expected), "calls_made": len(made)}
        used.add(hit)
        matched += 1
    extra = len(made) - len(used)
    return {"passed": extra == 0 or bool(options.get("allow_extra_calls")), "calls_matched": matched,
            "calls_expected": len(expected), "calls_made": len(made)}


def _at(value, path: str):
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def grade_state(state, reference: dict, options: dict) -> dict:
    """The final environment state against ``reference.expected_state`` (or its ``expected_state_sha256``), or, with
    ``score_key`` (a dotted path into the state, e.g. ``game.score`` for an environment that scores itself), the
    number there as ``score``, passed when it reaches ``pass_score``."""
    blob = json.dumps(state, sort_keys=True, default=str)
    if options.get("score_key"):
        value = state
        for part in options["score_key"].split("."):
            value = value[part]
        score = float(value)
        return {"passed": score >= float(options["pass_score"]), "score": score, "state_sha256": sha(blob)}
    if "expected_state_sha256" in reference:
        return {"passed": sha(blob) == reference["expected_state_sha256"], "state_sha256": sha(blob)}
    want = reference["expected_state"]
    keys = options.get("keys")
    if keys:
        # Dotted paths (``tickets.closed``); a path the expected state lacks would compare None with None.
        missing = [k for k in keys if _at(want, k) is None]
        if missing:
            raise ValueError(f"env-state keys {missing} are not in reference.expected_state")
        return {"passed": all(_at(state, k) == _at(want, k) for k in keys), "state_sha256": sha(blob)}
    return {"passed": state == want, "state_sha256": sha(blob)}
