from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, replace

from ...core.contracts import AgentInput, AgentResult, DependencyUnavailable, EnvironmentSpec, ToolTransport
from ...core.io import canonical, digest
from ...core.models import TaskInput, TaskSpec
from ..models.api import ModelError


class RemoteTextEnvironment:
    """Session lifecycle for API-only tasks; never executes host commands."""
    def __init__(self):
        self.sessions = set()

    def check(self, spec: EnvironmentSpec) -> dict:
        ready = (spec.platform == "remote" and set(spec.capabilities) <= {"text", "tools"}
                 and spec.network in {"model-api-only", "allowlisted-tools"}
                 and 1 <= spec.max_steps <= 100 and spec.max_seconds > 0)
        return {"ready": ready, "environment_id": spec.environment_id,
                "missing": [] if ready else ["Register a dedicated reviewed environment adapter"]}

    def create(self, spec: EnvironmentSpec) -> str:
        if not self.check(spec)["ready"]:
            raise DependencyUnavailable("Unsupported dedicated environment")
        session = uuid.uuid4().hex
        self.sessions.add(session)
        return session

    def reset(self, session_id: str) -> None:
        if session_id not in self.sessions:
            raise ValueError("Unknown session")

    def close(self, session_id: str) -> None:
        self.sessions.discard(session_id)


class ToolRegistry:
    def __init__(self):
        self.definitions, self.handlers, self.validators = {}, {}, {}

    def register(self, name: str, handler, input_schema: dict, *, revision: str, description: str = "", validator=None) -> None:
        if name in self.handlers or not name or not revision or not callable(handler) or input_schema.get("type") != "object":
            raise ValueError("Invalid or duplicate reviewed tool")
        self.definitions[name] = {"name": name, "inputSchema": input_schema, "description": description, "revision": revision}
        self.handlers[name] = handler
        from ...core.schema import validate
        self.validators[name] = validator or validate

    def call(self, name: str, arguments: dict):
        if name not in self.handlers or not isinstance(arguments, dict):
            raise DependencyUnavailable("Tool not explicitly allowed")
        schema = self.definitions[name]["inputSchema"]
        self.validators[name](arguments, schema)
        if set(schema.get("required", [])) - arguments.keys():
            raise ValueError("Missing required tool arguments")
        if schema.get("additionalProperties") is False and arguments.keys() - schema.get("properties", {}).keys():
            raise ValueError("Unexpected tool arguments")
        result = self.handlers[name](arguments)
        if len(canonical(result).encode()) > 1024 * 1024:
            raise ValueError("Tool output exceeds limit")
        return result


class MCPToolProvider:
    """MCP tools bridge over an already initialized SDK transport.

    Authentication, initialization, cancellation and wire transport are owned by
    the supplied client. This bridge never starts arbitrary server processes.
    """
    def __init__(self, transport: ToolTransport, allowed: set[str], revision: str):
        if not allowed or not revision:
            raise ValueError("MCP requires a nonempty allowlist and pinned server revision")
        self.transport, self.allowed, self.revision = transport, allowed, revision

    def register(self, registry: ToolRegistry) -> None:
        cursor, seen, definitions = None, set(), {}
        for _ in range(100):
            page = self.transport.call("tools/list", {"cursor": cursor} if cursor else {})
            for tool in page["tools"]:
                if tool["name"] in self.allowed:
                    definitions[tool["name"]] = tool
            cursor = page.get("nextCursor")
            if not cursor:
                break
            if cursor in seen:
                raise ValueError("MCP tool pagination loop")
            seen.add(cursor)
        else:
            raise ValueError("MCP tool pagination limit")
        if self.allowed - definitions.keys():
            raise DependencyUnavailable("Allowlisted MCP tool missing from server")
        for name, tool in definitions.items():
            def invoke(arguments, tool_name=name):
                result = self.transport.call("tools/call", {"name": tool_name, "arguments": arguments})
                if result.get("isError"):
                    raise ValueError("MCP tool execution failed")
                return result
            registry.register(name, invoke, tool["inputSchema"], revision=self.revision, description=tool.get("description", ""))

    def close(self):
        self.transport.close()


class DirectAgent:
    def __init__(self, model, *, tools: ToolRegistry | None = None, environment=None):
        self.model, self.tools = model, tools or ToolRegistry()
        self.environment = environment or RemoteTextEnvironment()
        self.cancelled = False
        self.calls = 0

    def cancel(self) -> None:
        self.cancelled = True

    def protocol(self, spec: TaskSpec, environment: EnvironmentSpec) -> dict:
        result = {**asdict(spec), "agent_implementation": "direct-agent-json-actions/v1",
                  "environment_spec": asdict(environment),
                  "tool_definitions": [self.tools.definitions[name] for name in sorted(self.tools.definitions)]}
        from ...core.config import ModelEndpoint, routing_policy
        endpoint = getattr(self.model, "endpoint", None)
        if isinstance(endpoint, ModelEndpoint) and (policy := routing_policy([endpoint])):
            result["routing_policy"] = policy
        return result

    def run(self, task: AgentInput, spec: TaskSpec, environment: EnvironmentSpec) -> AgentResult:
        if not isinstance(task.task, TaskInput):
            raise DependencyUnavailable("Register a dedicated agent for generic/non-choice inputs")
        if task.assets:
            raise DependencyUnavailable("Register an asset-capable agent for image/audio/video inputs")
        if set(spec.tools) != set(self.tools.definitions):
            raise ValueError("Task tool permissions do not match registered tools")
        if self.tools.definitions and environment.network != "allowlisted-tools":
            raise ValueError("Tool calls require the allowlisted-tools environment policy")
        session = self.environment.create(environment)
        trace, deadline = [], time.monotonic() + environment.max_seconds
        protocol_hash = digest(self.protocol(spec, environment))
        def finish(response, status):
            return AgentResult(response, status, tuple(trace), protocol_hash=protocol_hash)
        try:
            self.environment.reset(session)
            for step in range(environment.max_steps):
                if self.cancelled:
                    return finish(None, "cancelled_error")
                if time.monotonic() >= deadline:
                    return finish(None, "environment_timeout_error")
                current, current_spec = task.task, spec
                if self.tools.definitions:
                    prompt = (spec.render(task.task) + '\nChoose an action. Return only JSON: '
                              '{"action":"tool","name":"tool name","arguments":{}} or '
                              '{"action":"final","answer":"FINAL: <letter>"}.\n'
                              + canonical({"tools": list(self.tools.definitions.values()), "trace": trace}))
                    current = TaskInput(task.task.task_id, prompt, task.task.options, task.task.category)
                    current_spec = replace(spec, prompt_template="{question}")
                self.calls += 1
                response = self.model.generate(current, current_spec, step)
                trace.append({"step": step, "response": response.text, "returned_model": response.returned_model,
                              "usage": response.usage, "http_requests": response.http_requests})
                if not self.tools.definitions:
                    return finish(response, "completed")
                action = json.loads(response.text)
                if action["action"] == "final" and isinstance(action["answer"], str):
                    return finish(replace(response, text=action["answer"]), "completed")
                if action["action"] != "tool":
                    raise ValueError("Invalid agent action")
                result = self.tools.call(action["name"], action["arguments"])
                trace.append({"step": step, "tool": action["name"], "result": result})
            return finish(None, "step_budget_error")
        except ModelError as error:
            return finish(None, error.status)
        except (ValueError, KeyError, TypeError, OSError):
            return finish(None, "agent_or_tool_error")
        finally:
            self.environment.close(session)
