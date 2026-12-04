"""tau2-bench Telecom solo-mode tool sandbox (sierra-research/tau2-bench, MIT).

Instantiates Sierra's official ``tau2.domains.telecom.environment.get_environment(solo_mode=True)``
inside an offline ``--network none --read-only`` Docker container, replays the task's
``initialization_actions``, exposes all official Telecom assistant + user tools in solo mode,
syncs user surroundings after every tool call via ``env.sync_tools()``, and returns the pure
observable environment state (zero reference or expected values ever enter the sandbox).
"""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

from loguru import logger

# Keep stdout clean for tool-server/v1 JSON-lines IPC.
logger.remove()

# Load tau2.domains.telecom directly without importing top-level tau2.runner / litellm in the offline sandbox.
if "tau2" not in sys.modules:
    _tau2_dir = Path("/usr/local/lib/python3.12/site-packages/tau2")
    _tau2_pkg = types.ModuleType("tau2")
    _tau2_pkg.__path__ = [str(_tau2_dir)]
    sys.modules["tau2"] = _tau2_pkg

from tau2.data_model.tasks import EnvFunctionCall
from tau2.domains.telecom.environment import get_environment


def _to_tool_spec(tool: Any) -> dict[str, Any]:
    fn = tool.openai_schema["function"]
    params = fn.get("parameters") or {"type": "object", "properties": {}}
    return {
        "name": str(fn["name"]),
        "description": str(fn.get("description") or ""),
        "parameters": params,
    }


class Environment:
    """Official tau2-bench Telecom solo-mode environment."""

    def __init__(self, task: dict[str, Any]):
        env_cfg = task.get("environment") or {}
        init_actions = [EnvFunctionCall(**act) for act in (env_cfg.get("initialization_actions") or [])]

        self.env = get_environment(solo_mode=True, policy_type="manual")
        self.env.set_state(
            initialization_data=None,
            initialization_actions=init_actions or None,
            message_history=[],
        )
        self.env.sync_tools()

        assistant_tools = self.env.get_tools()
        user_tools = self.env.get_user_tools()
        self._assistant_names: set[str] = {t.name for t in assistant_tools}
        self._user_names: set[str] = {t.name for t in user_tools}
        if self._assistant_names & self._user_names:
            raise RuntimeError(f"overlapping solo tool names: {sorted(self._assistant_names & self._user_names)}")

        self.tools: list[dict[str, Any]] = (
            [_to_tool_spec(t) for t in assistant_tools]
            + [_to_tool_spec(t) for t in user_tools]
        )
        self.transferred_to_human: bool = False
        self.calls_made: int = 0

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        args = dict(arguments or {})
        self.calls_made += 1
        if name in self._assistant_names:
            if name == "transfer_to_human_agents":
                self.transferred_to_human = True
            resp = self.env.make_tool_call(name, requestor="assistant", **args)
            self.env.sync_tools()
            return self.env.to_json_str(resp)
        if name in self._user_names:
            resp = self.env.make_tool_call(name, requestor="assistant", **args)
            self.env.sync_tools()
            return self.env.to_json_str(resp)
        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict[str, Any]:
        """Pure observable Telecom DB + UserDevice state (no oracle/reference data)."""
        self.env.sync_tools()
        t = self.env.tools
        u = self.env.user_tools
        line = t._get_target_line("C1001", "L1002")
        return {
            "mobile_data_working": bool(u.assert_mobile_data_status(expected_status=True)),
            "internet_speed_excellent_200": bool(
                u.assert_internet_speed(expected_speed=200, expected_desc="excellent")
            ),
            "data_refueling_gb_L1002": round(float(line.data_refueling_gb), 6),
            "service_status": str(u.device.network_connection_status.value),
            "bill_B1234321_no_overdue": bool(t.assert_no_overdue_bill(overdue_bill_id="B1234321")),
            "can_send_mms": bool(u.assert_can_send_mms(expected_status=True)),
            "transferred_to_human": bool(self.transferred_to_human),
            "calls_made": int(self.calls_made),
        }
