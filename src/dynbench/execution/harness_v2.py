"""Universal Harness Protocol v2, 6-Tuple Protocol Fingerprint, and ATIF-compatible Trace Envelope.

Extends DynBench's container-only injection (``dynbench-injected-harness/v1``) to cover:

* **6-Tuple Protocol Fingerprint** (``ProtocolFingerprint``): decouples
  ``(model_id, harness_id, harness_version, env_profile, reasoning_effort, tool_budget)`` so
  leaderboards and paired comparisons never silently mix incompatible evaluation protocols.
* **ATIF-Compatible Trajectory Trace Envelope** (``dynbench-trace/v1``): structured step-by-step
  record of messages, tool calls, observations, artifacts, and final state persisted via
  ``TraceStore`` so episodes can be audited and offline re-graded (e.g. OSWorld-Pro, AgentDoG,
  ProcessBench) without re-running models.
* **External Harness Adapter** (``dynbench-harness/v2``): a line-delimited JSON-RPC bridge over
  stdio allowing external agents (Claude Code, Codex, OpenHands, Browser-Use, custom ReAct loops)
  to drive ``composed`` (tools / MCP / web) and ``desktop`` episodes through one uniform protocol.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import select
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

HARNESS_V2_SCHEMA = "dynbench-harness/v2"
TRACE_SCHEMA = "dynbench-trace/v1"
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,100}\Z")


def _sha(data: str | bytes) -> str:
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ProtocolFingerprint:
    """Six-tuple identity for a model-under-test run; any change produces a distinct sha256."""

    model_id: str
    harness_id: str = "direct-api"
    harness_version: str = "builtin"
    env_profile: str = "official"
    reasoning_effort: str | None = None
    tool_budget: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "harness_id": self.harness_id,
            "harness_version": self.harness_version,
            "env_profile": self.env_profile,
            "reasoning_effort": self.reasoning_effort,
            "tool_budget": self.tool_budget,
        }

    @property
    def sha256(self) -> str:
        return _sha(json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")))

    def describe(self) -> dict[str, Any]:
        return {**self.to_dict(), "protocol_fingerprint_sha256": self.sha256}


@dataclass(frozen=True)
class TraceStep:
    index: int
    role: str
    kind: str  # message | tool_call | tool_result | observation | action | error
    name: str | None = None
    content_sha256: str | None = None
    ok: bool | None = None
    latency_s: float | None = None
    tokens: dict[str, int] = field(default_factory=dict)
    artifact_hashes: dict[str, str] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TraceEnvelope:
    """ATIF-compatible offline-regradable episode trajectory."""

    benchmark_id: str
    task_id: str
    protocol: dict[str, Any]
    steps: tuple[TraceStep, ...]
    status: str
    final_text: str = ""
    final_state: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    schema: str = TRACE_SCHEMA

    @property
    def trace_sha256(self) -> str:
        payload = {
            "schema": self.schema,
            "benchmark_id": self.benchmark_id,
            "task_id": self.task_id,
            "protocol": self.protocol,
            "steps": [s.to_dict() for s in self.steps],
            "status": self.status,
            "final_text_sha256": _sha(self.final_text),
            "final_state": self.final_state,
        }
        return _sha(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str))

    def to_dict(self, *, keep_final_text: bool = False) -> dict[str, Any]:
        out = {
            "schema": self.schema,
            "benchmark_id": self.benchmark_id,
            "task_id": self.task_id,
            "protocol": self.protocol,
            "steps": [s.to_dict() for s in self.steps],
            "status": self.status,
            "final_text_sha256": _sha(self.final_text),
            "final_state": self.final_state,
            "usage": self.usage,
            "created_at": self.created_at,
            "trace_sha256": self.trace_sha256,
        }
        if keep_final_text:
            out["final_text"] = self.final_text
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TraceEnvelope":
        if data.get("schema") != TRACE_SCHEMA:
            raise ValueError(f"Expected trace schema {TRACE_SCHEMA}, got {data.get('schema')!r}")
        steps = tuple(TraceStep(**s) for s in data.get("steps", []))
        return cls(
            benchmark_id=data["benchmark_id"],
            task_id=data["task_id"],
            protocol=dict(data.get("protocol") or {}),
            steps=steps,
            status=data["status"],
            final_text=data.get("final_text", ""),
            final_state=dict(data.get("final_state") or {}),
            usage=dict(data.get("usage") or {}),
            created_at=data.get("created_at", ""),
            schema=data["schema"],
        )


class TraceStore:
    """Persist and reload ``TraceEnvelope`` JSON files under ``<state>/traces/<benchmark_id>/``."""

    def __init__(self, state_dir: Path):
        self.root = Path(state_dir) / "traces"

    def save(self, envelope: TraceEnvelope, *, keep_final_text: bool = False) -> Path:
        safe_bench = re.sub(r"[^A-Za-z0-9_.-]+", "_", envelope.benchmark_id)
        safe_task = re.sub(r"[^A-Za-z0-9_.-]+", "_", envelope.task_id)
        folder = self.root / safe_bench
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{safe_task}.{envelope.trace_sha256[:12]}.json"
        path.write_text(
            json.dumps(envelope.to_dict(keep_final_text=keep_final_text), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return path

    def load(self, path: Path) -> TraceEnvelope:
        return TraceEnvelope.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


@dataclass(frozen=True)
class ExternalHarnessSpec:
    """Declarative spec for an external harness speaking ``dynbench-harness/v2`` over NDJSON stdio."""

    harness_id: str
    command: tuple[str, ...]
    version: str = "0.1.0"
    modalities: tuple[str, ...] = ("text",)
    actions: tuple[str, ...] = ("mcp", "browser")
    max_turns: int = 30
    timeout_seconds: int = 600
    env_allowlist: tuple[str, ...] = ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL")

    def __post_init__(self):
        if not _SAFE_ID.fullmatch(self.harness_id):
            raise ValueError(f"Invalid harness_id: {self.harness_id!r}")
        if not self.command:
            raise ValueError("command must be non-empty")
        if not 1 <= int(self.max_turns) <= 500:
            raise ValueError("max_turns out of range [1, 500]")
        if not 1 <= int(self.timeout_seconds) <= 24 * 3600:
            raise ValueError("timeout_seconds out of range")

    @classmethod
    def load(cls, path: Path) -> "ExternalHarnessSpec":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data.pop("schema", HARNESS_V2_SCHEMA) != HARNESS_V2_SCHEMA:
            raise ValueError(f"harness v2 file must have schema {HARNESS_V2_SCHEMA}")
        data.pop("comment", None)
        for key in ("command", "modalities", "actions", "env_allowlist"):
            if key in data and isinstance(data[key], list):
                data[key] = tuple(data[key])
        return cls(**data)

    def describe(self) -> dict[str, Any]:
        return {
            "schema": HARNESS_V2_SCHEMA,
            "harness_id": self.harness_id,
            "version": self.version,
            "modalities": list(self.modalities),
            "actions": list(self.actions),
            "max_turns": self.max_turns,
            "timeout_seconds": self.timeout_seconds,
        }


def load_harness_spec(path: Path):
    """Load either a container-injected harness (v1) or an external stdio harness (v2)."""
    from .injection import InjectedHarness, SCHEMA as V1_SCHEMA
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    schema = data.get("schema")
    if schema == HARNESS_V2_SCHEMA:
        return ExternalHarnessSpec.load(path)
    if schema in (None, V1_SCHEMA):
        return InjectedHarness.load(path)
    raise ValueError(f"unsupported harness schema {schema!r}; expected {V1_SCHEMA} or {HARNESS_V2_SCHEMA}")


def envelope_from_row(row: dict[str, Any], *, keep_final_text: bool = False) -> TraceEnvelope:
    """Convert any completed DynBench run row into a standardized ATIF-compatible ``TraceEnvelope``."""
    raw_trace = row.get("trace") or []
    steps: list[TraceStep] = []
    if isinstance(raw_trace, list) and raw_trace:
        for idx, item in enumerate(raw_trace):
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or item.get("action") or ("tool_call" if "name" in item else "step"))
            steps.append(TraceStep(
                index=idx,
                role=str(item.get("role") or "assistant"),
                kind=kind,
                name=item.get("name"),
                content_sha256=item.get("response_sha256") or item.get("command_sha256") or item.get("content_sha256"),
                ok=item.get("ok") if isinstance(item.get("ok"), bool) else (item.get("exit_code") == 0 if "exit_code" in item else None),
                latency_s=item.get("seconds") or item.get("latency_s"),
                meta={k: v for k, v in item.items() if k in ("step", "finish_reason", "exit_code", "timed_out", "truncated", "status")},
            ))
    else:
        steps.append(TraceStep(
            index=0,
            role="assistant",
            kind="message",
            content_sha256=row.get("response_sha256"),
            ok=row.get("passed") if isinstance(row.get("passed"), bool) else None,
            latency_s=row.get("latency_s"),
            meta={"status": row.get("status"), "finish_reason": row.get("finish_reason")},
        ))
    usage = {
        k: int(v)
        for k, v in (row.get("usage") or {}).items()
        if isinstance(v, int) and not isinstance(v, bool)
    }
    protocol = {
        "model_config_id": row.get("model_config_id"),
        "requested_model": row.get("requested_model"),
        "protocol_fingerprint_sha256": row.get("protocol_fingerprint_sha256"),
        "task_protocol_hash": row.get("task_protocol_hash"),
        "env_profile_selected": row.get("env_profile_selected"),
        "env_profile_status": row.get("env_profile_status"),
    }
    final_text = str(row.get("answer_extracted") or "") if keep_final_text else ""
    final_state = {
        "passed": row.get("passed"),
        "score": row.get("score"),
        "grader": row.get("grader"),
        "status": row.get("status"),
    }
    return TraceEnvelope(
        benchmark_id=str(row.get("benchmark_id") or "unknown"),
        task_id=str(row.get("task_id") or "unknown"),
        protocol=protocol,
        steps=tuple(steps),
        status=str(row.get("status") or "unknown"),
        final_text=final_text,
        final_state=final_state,
        usage=usage,
    )


def run_external_episode(
    spec: ExternalHarnessSpec,
    *,
    benchmark_id: str,
    task_id: str,
    prompt: str,
    tools: list[dict[str, Any]],
    dispatch_tool: Callable[[str, dict[str, Any]], dict[str, Any]],
    protocol: ProtocolFingerprint,
    env: Mapping[str, str] | None = None,
    final_state_fn: Callable[[], dict[str, Any]] | None = None,
) -> TraceEnvelope:
    """Run an external ``dynbench-harness/v2`` subprocess against any tool/MCP/web/GUI dispatcher.

    Protocol (NDJSON over stdin/stdout):
      Host -> Harness: ``{"op": "init", "benchmark_id", "task_id", "prompt", "tools", "max_turns"}``
      Harness -> Host: ``{"op": "call", "name": "...", "arguments": {...}}``
      Host -> Harness: ``{"op": "tool_result", "name": "...", "ok": true|false, "result"|"error": ...}``
      Harness -> Host: ``{"op": "final", "text": "...", "usage": {...}}``
    """
    filtered_env = {k: v for k, v in (env or {}).items() if k in spec.env_allowlist}
    proc_env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL")}
    proc_env.update(filtered_env)
    proc = subprocess.Popen(
        list(spec.command),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=proc_env,
    )
    steps: list[TraceStep] = []
    final_text, status, usage = "", "max_turns", {}
    deadline = time.monotonic() + spec.timeout_seconds
    try:
        assert proc.stdin and proc.stdout
        try:
            proc.stdin.write(json.dumps({
                "op": "init", "schema": HARNESS_V2_SCHEMA,
                "benchmark_id": benchmark_id, "task_id": task_id,
                "prompt": prompt, "tools": tools, "max_turns": spec.max_turns,
            }, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError:
            status = "harness_error"
            return TraceEnvelope(
                schema=TRACE_SCHEMA, benchmark_id=benchmark_id, task_id=task_id,
                protocol=protocol, steps=tuple(steps), final_text="", status=status,
                usage=usage, final_state=None,
            )
        for turn in range(spec.max_turns + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                status = "timeout"
                break
            try:
                ready, _, _ = select.select([proc.stdout], [], [], remaining)
            except (ValueError, OSError):
                ready = [proc.stdout]
            if not ready:
                status = "timeout"
                break
            line = proc.stdout.readline()
            if not line:
                status = "harness_error"
                break
            try:
                msg = json.loads(line)
            except ValueError:
                status = "harness_error"
                steps.append(TraceStep(index=len(steps), role="harness", kind="error", ok=False,
                                       meta={"error": "invalid_json"}))
                break
            if not isinstance(msg, dict):
                status = "harness_error"
                steps.append(TraceStep(index=len(steps), role="harness", kind="error", ok=False,
                                       meta={"error": "non_object_json"}))
                break
            op = msg.get("op")
            if op == "call":
                name = str(msg.get("name") or "")
                arguments = msg.get("arguments")
                if not isinstance(arguments, dict):
                    res = {"ok": False, "error": "arguments must be a JSON object"}
                else:
                    t0 = time.monotonic()
                    try:
                        res = dispatch_tool(name, arguments)
                    except Exception as exc:
                        res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:260]}"}
                    lat = round(time.monotonic() - t0, 4)
                    steps.append(TraceStep(
                        index=len(steps), role="assistant", kind="tool_call", name=name,
                        content_sha256=_sha(json.dumps(arguments, sort_keys=True, default=str)),
                        ok=bool(res.get("ok")), latency_s=lat,
                    ))
                    if res.get("fatal"):
                        status = "environment_error"
                        steps.append(TraceStep(index=len(steps), role="environment", kind="error", ok=False,
                                               meta={"error": str(res.get("error") or "tool host fatal error")[:260]}))
                        break
                reply = {"op": "tool_result", "name": name, "ok": bool(res.get("ok")),
                         "result": res.get("result"), "error": res.get("error")}
                try:
                    proc.stdin.write(json.dumps(reply, ensure_ascii=False, default=str) + "\n")
                    proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    status = "harness_error"
                    steps.append(TraceStep(index=len(steps), role="harness", kind="error", ok=False,
                                           meta={"error": "broken_pipe"}))
                    break
                continue
            if op == "final":
                final_text = str(msg.get("text") or "")
                usage = {
                    k: int(v)
                    for k, v in (msg.get("usage") or {}).items()
                    if isinstance(v, int) and not isinstance(v, bool)
                }
                steps.append(TraceStep(
                    index=len(steps), role="assistant", kind="message",
                    content_sha256=_sha(final_text), ok=True, tokens=usage,
                ))
                status = "answered"
                break
            status = "harness_error"
            steps.append(TraceStep(index=len(steps), role="harness", kind="error", ok=False,
                                   meta={"error": f"unknown op {op!r}"}))
            break
    finally:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            if status in ("timeout", "harness_error", "environment_error") and proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=1)
            else:
                proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait(timeout=5)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass
    state = final_state_fn() if (final_state_fn and status != "environment_error") else {}
    return TraceEnvelope(
        benchmark_id=benchmark_id,
        task_id=task_id,
        protocol=protocol.describe(),
        steps=tuple(steps),
        status=status,
        final_text=final_text,
        final_state=state,
        usage=usage,
    )
