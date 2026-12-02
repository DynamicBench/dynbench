#!/usr/bin/env python3
"""Reference `dynbench-harness/v2` NDJSON stdio adapter for DynBench.

Bridges `ExternalHarnessSpec` / `run_external_episode` (`src/dynbench/execution/harness_v2.py`)
to headless coding agents (`codex`, `claude-code`, `cursor`, `antigravity`) or a deterministic
`mock` agent for offline testing.

Wire format (one JSON object per line on stdin/stdout):
  Host -> Harness : {"op": "init", "schema": "dynbench-harness/v2", "benchmark_id", "task_id", "prompt", "tools", "max_turns"}
  Harness -> Host : {"op": "call", "name": "...", "arguments": {...}}
  Host -> Harness : {"op": "tool_result", "name": "...", "ok": true|false, "result": ..., "error": ...}
  Harness -> Host : {"op": "final", "text": "...", "usage": {"input_tokens": ..., "output_tokens": ...}}
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Any

SUPPORTED_AGENTS = ("mock", "codex", "claude-code", "cursor", "antigravity")


def send(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def recv() -> dict[str, Any]:
    line = sys.stdin.readline()
    if not line:
        raise EOFError("stdin closed by host")
    data = json.loads(line)
    if not isinstance(data, dict):
        raise ValueError("expected JSON object from host")
    return data


def _tool_name(tool: dict[str, Any]) -> str:
    if isinstance(tool.get("name"), str) and tool["name"]:
        return tool["name"]
    fn = tool.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"]:
        return fn["name"]
    return ""


def _mock_arguments(tool: dict[str, Any]) -> dict[str, Any]:
    params = tool.get("parameters") or (tool.get("function") or {}).get("parameters") or {}
    props = params.get("properties") if isinstance(params, dict) else None
    if not isinstance(props, dict) or not props:
        return {}
    required = params.get("required") if isinstance(params.get("required"), list) else list(props.keys())
    args: dict[str, Any] = {}
    for key in required:
        spec = props.get(key) if isinstance(props.get(key), dict) else {}
        if "default" in spec:
            args[key] = spec["default"]
        elif isinstance(spec.get("enum"), list) and spec["enum"]:
            args[key] = spec["enum"][0]
        else:
            t = spec.get("type")
            if t == "integer":
                args[key] = 1
            elif t == "number":
                args[key] = 1.0
            elif t == "boolean":
                args[key] = True
            elif t == "array":
                args[key] = []
            elif t == "object":
                args[key] = {}
            else:
                args[key] = "mock"
    return args


def run_mock(init: dict[str, Any]) -> None:
    task_id = str(init.get("task_id") or "")
    prompt = str(init.get("prompt") or "")
    tools = [t for t in (init.get("tools") or []) if isinstance(t, dict) and _tool_name(t)]
    in_tokens = max(1, len(prompt.split()))
    if tools:
        first = tools[0]
        name = _tool_name(first)
        args = _mock_arguments(first)
        send({"op": "call", "name": name, "arguments": args})
        reply = recv()
        result_text = json.dumps(
            {
                "agent": "mock",
                "task_id": task_id,
                "tool": name,
                "ok": bool(reply.get("ok")),
                "result": reply.get("result"),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
    else:
        result_text = f"mock:{task_id}"
    send({
        "op": "final",
        "text": result_text,
        "usage": {"input_tokens": in_tokens, "output_tokens": max(1, len(result_text.split()))},
    })


def _cli_command(agent: str, prompt_text: str) -> tuple[list[str], str | None]:
    model = (
        os.environ.get("DYNBENCH_MODEL_NAME")
        or os.environ.get("OPENAI_MODEL")
        or os.environ.get("ANTHROPIC_MODEL")
        or ""
    )
    if agent == "codex":
        cmd = ["codex", "exec", "--skip-git-repo-check"]
        if model:
            cmd += ["-m", model]
        cmd.append("-")
        return cmd, prompt_text
    if agent == "claude-code":
        cmd = ["claude", "-p", "--output-format", "text"]
        if model:
            cmd += ["--model", model]
        cmd.append(prompt_text)
        return cmd, None
    if agent == "cursor":
        cmd = ["cursor-agent", "-p", "--output-format", "text"]
        if model:
            cmd += ["--model", model]
        cmd.append(prompt_text)
        return cmd, None
    if agent == "antigravity":
        cmd = ["agy", "run"]
        if model:
            cmd += ["--model", model]
        cmd.append(prompt_text)
        return cmd, None
    raise ValueError(f"unsupported agent: {agent!r}")


def _extract_protocol_message(raw_text: str) -> dict[str, Any] | None:
    """Parse a JSON object `{"op": "call"|"final", ...}` from CLI output if present."""
    stripped = raw_text.strip()
    candidates = [stripped]
    for block in re.findall(r"```(?:json)?\s*\n(.*?)```", stripped, re.S):
        candidates.append(block.strip())
    for line in reversed(stripped.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            candidates.append(line)
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("op") in ("call", "final"):
            return obj
    return None


def _build_turn_prompt(init: dict[str, Any], history: list[dict[str, Any]]) -> str:
    tools = init.get("tools") or []
    parts = [
        f"Benchmark: {init.get('benchmark_id')} | Task: {init.get('task_id')}",
        "",
        "Task prompt:",
        str(init.get("prompt") or ""),
    ]
    if tools:
        parts += [
            "",
            "Available host tools (JSON schema):",
            json.dumps(tools, ensure_ascii=False, indent=2),
            "",
            'To call a tool, respond ONLY with JSON: {"op": "call", "name": "<tool>", "arguments": {...}}',
            'When ready to answer, respond ONLY with JSON: {"op": "final", "text": "<answer>"}',
        ]
    if history:
        parts += ["", "Previous tool results:", json.dumps(history, ensure_ascii=False, indent=2)]
    return "\n".join(parts)


def run_cli_agent(agent: str, init: dict[str, Any]) -> None:
    max_turns = max(1, int(init.get("max_turns") or 10))
    history: list[dict[str, Any]] = []
    for _ in range(max_turns):
        turn_prompt = _build_turn_prompt(init, history)
        cmd, stdin_data = _cli_command(agent, turn_prompt)
        proc = subprocess.run(cmd, input=stdin_data, capture_output=True, text=True, check=False)
        output = (proc.stdout or "").strip()
        if proc.returncode != 0 and not output:
            err = (proc.stderr or "").strip()[:300] or f"{agent} exited with code {proc.returncode}"
            send({"op": "final", "text": f"[adapter-error] {err}", "usage": {}})
            return
        parsed = _extract_protocol_message(output)
        if parsed and parsed.get("op") == "call" and isinstance(parsed.get("name"), str):
            arguments = parsed.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}
            send({"op": "call", "name": parsed["name"], "arguments": arguments})
            tool_res = recv()
            history.append({
                "call": {"name": parsed["name"], "arguments": arguments},
                "result": tool_res,
            })
            continue
        final_text = str(parsed.get("text")) if (parsed and parsed.get("op") == "final") else output
        send({
            "op": "final",
            "text": final_text,
            "usage": {"input_tokens": max(1, len(turn_prompt.split())), "output_tokens": max(1, len(final_text.split()))},
        })
        return
    send({"op": "final", "text": "", "usage": {}})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DynBench harness/v2 NDJSON stdio reference adapter")
    parser.add_argument("--agent", choices=SUPPORTED_AGENTS, default="mock", help="backend agent mode")
    args = parser.parse_args(argv)
    init = recv()
    if init.get("op") != "init":
        raise SystemExit(f"expected init op, got {init.get('op')!r}")
    if args.agent == "mock":
        run_mock(init)
    else:
        run_cli_agent(args.agent, init)
    return 0


if __name__ == "__main__":
    sys.exit(main())
