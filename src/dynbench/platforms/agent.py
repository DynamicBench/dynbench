"""One model-driven desktop episode, identical for every OS and benchmark.

The model receives only the task instruction, its own previous actions and a
QMP screenshot; it never sees the verifier, task evaluator config, gold files
or guest command channel. The record stores hashes only (no prompt, screenshot,
response or API key) in the ``dynbench-desktop-episode/v2`` schema.
"""
from __future__ import annotations

import base64
import hashlib
import inspect
import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from .actions import TERMINAL, ActionError, parse_action, system_prompt
from .adapters import BenchmarkAdapter, GradeResult, LoadedTask
from .environments import DesktopEnvironment

SCHEMA = "dynbench-desktop-episode/v3"
# v3 agent loop: wait for the screen to settle after each action and give the model its
# own previous thoughts plus whether each action visibly changed the screen.
AGENT_LOOP = {"version": 3, "history_items": 10, "history_fields": ["action", "thought", "screen_changed"],
              "settle": "min settle_s, then until two identical screenshots or stable_timeout_s"}


def sha(data) -> str:
    return hashlib.sha256(data if isinstance(data, bytes) else str(data).encode("utf-8", "replace")).hexdigest()


# A transport returns (status, body) or (status, body, response headers with lowercase names).
Transport = Callable[[str, dict, dict, int], tuple]
RETRYABLE = {408, 429, 500, 502, 503, 504}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _http(url: str, headers: dict, payload: dict, timeout: int) -> tuple[int, bytes, dict]:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
            hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else ())}
            return exc.code, body, hdrs
        finally:
            exc.close()


class AdapterModelClient:
    """Bridges ``dynbench.benchmarks.base.ModelHandle`` (CachingAdapter, RPM pacing, Anthropic/Responses) into ``run_episode``."""

    def __init__(self, handle, *, max_tokens: int = 400, reasoning_effort: str | None = None):
        self.handle = handle
        self.max_tokens = max_tokens
        self.reasoning_effort = reasoning_effort

    def complete(self, system: str, user_text: str, png: bytes) -> tuple[str | None, dict]:
        from ..adapters.models.api import ModelError
        from ..core.models import TaskSpec
        endpoint = self.handle.endpoint
        messages = []
        if getattr(endpoint, "send_system_prompt", True) and system:
            messages.append({"role": "system", "content": system})
        messages.append({
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
            ],
        })
        spec = TaskSpec(max_output_tokens=self.max_tokens, temperature=0.0, reasoning_effort=self.reasoning_effort)
        started = time.time()
        try:
            resp = self.handle.adapter.chat(messages, spec)
        except ModelError as exc:
            return None, {"http_status": None, "error": exc.status, "attempts": 1,
                          "latency_s": round(time.time() - started, 2)}
        except Exception as exc:
            return None, {"http_status": None, "error": type(exc).__name__, "attempts": 1,
                          "latency_s": round(time.time() - started, 2)}
        raw_usage = resp.usage or {}
        norm_usage = {
            "prompt_tokens": raw_usage.get("prompt_tokens", raw_usage.get("input_tokens")),
            "completion_tokens": raw_usage.get("completion_tokens", raw_usage.get("output_tokens")),
            "completion_tokens_details": raw_usage.get("completion_tokens_details")
            or ({"reasoning_tokens": raw_usage.get("reasoning_tokens")} if raw_usage.get("reasoning_tokens") is not None else {}),
        }
        info = {
            "http_status": 200,
            "attempts": 0 if getattr(resp, "cache_hit", False) else max(1, int(getattr(resp, "http_requests", 1) or 1)),
            "latency_s": round(time.time() - started, 2),
            "returned_model": resp.returned_model,
            "served_model": resp.served_model,
            "finish_reason": resp.finish_reason,
            "usage": norm_usage,
            "cache_hit": bool(getattr(resp, "cache_hit", False)),
            "response_sha256": sha(resp.text or ""),
            "content_chars": len(resp.text or ""),
            "reasoning_chars": 0,
        }
        return resp.text or "", info

    def describe(self) -> dict:
        ep = self.handle.endpoint
        return {
            "requested_model": ep.model_name,
            "model_config_id": ep.config_id,
            "model_config_fingerprint": self.handle.fingerprint,
            "max_tokens": self.max_tokens,
            "protocol": getattr(ep, "protocol", "openai_compatible"),
        }


@dataclass
class ModelClient:
    """OpenAI-compatible chat completions client (key held in memory only)."""

    model: str
    base_url: str
    api_key: str
    config_id: str | None = None
    config_fingerprint: str | None = None
    max_tokens: int = 400
    timeout: int = 180
    transport: Transport = _http
    # Provider-specific request switches, e.g. DeepSeek {"thinking": {"type": "disabled"}}.
    extra_body: dict | None = None
    # "magpie": every reply must name this exact model in X-Magpie-Model, else it is a fallback.
    gateway: str = "direct"
    # Same policy as the single-shot API client: transient statuses and network errors are retried.
    retries: int = 2
    sleep: Callable[[float], None] = time.sleep
    send_system_prompt: bool = True

    def complete(self, system: str, user_text: str, png: bytes) -> tuple[str | None, dict]:
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": [
                        {"type": "text", "text": user_text},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," +
                                                            base64.b64encode(png).decode()}}]}]
        if not self.send_system_prompt:
            messages = [m for m in messages if m["role"] != "system"]
        started = time.time()
        for attempt in range(self.retries + 1):
            try:
                status, body, *rest = self.transport(self.base_url.rstrip("/") + "/chat/completions",
                                              {"Authorization": f"Bearer {self.api_key}",
                                               "Content-Type": "application/json"},
                                              {"model": self.model, "messages": messages, "max_tokens": self.max_tokens,
                                               "temperature": 0, **(self.extra_body or {})}, self.timeout)
            except Exception as exc:  # network failures are recorded, not raised
                status, error = None, type(exc).__name__
            else:
                error = None
                if status not in RETRYABLE or (rest and (rest[0] or {}).get("x-should-retry", "").lower() == "false"):
                    break
            if attempt < self.retries:
                self.sleep(min(2 ** attempt, 4))
        if status is None:
            return None, {"http_status": None, "error": error, "attempts": attempt + 1,
                          "latency_s": round(time.time() - started, 2)}
        info = {"http_status": status, "attempts": attempt + 1, "latency_s": round(time.time() - started, 2)}
        if status != 200:
            info["error_sha256"] = sha(body)
            return None, info
        served = (rest[0] if rest else {}).get("x-magpie-model")
        if self.gateway == "magpie":
            if served != self.model:
                info["error"] = "fallback_error" if served else "response_error"
                return None, info
            info["served_model"] = served
        try:
            data = json.loads(body)
            choice = data["choices"][0]
            text = choice["message"].get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError):
            info["error"] = "malformed_response"
            return None, info
        info.update(returned_model=data.get("model"), finish_reason=choice.get("finish_reason"),
                    usage=data.get("usage"), response_sha256=sha(text), content_chars=len(text),
                    reasoning_chars=len(choice["message"].get("reasoning_content") or ""))
        return text, info

    def describe(self) -> dict:
        data = {"requested_model": self.model, "model_config_id": self.config_id,
                "model_config_fingerprint": self.config_fingerprint, "max_tokens": self.max_tokens}
        if self.gateway != "direct":
            data["gateway"] = self.gateway
        if self.extra_body:
            data["extra_body_keys"] = sorted(self.extra_body)
            if "thinking" in self.extra_body:
                data["thinking"] = self.extra_body["thinking"]
        return data


def _settle(env: DesktopEnvironment, max_width: int, timeout_s: float, sleep, poll_s: float = 1.0):
    """Screenshot until two consecutive frames are identical (or timeout); return the last one.

    Slow hosts open applications after the fixed settle delay; acting on a stale frame
    made models repeat actions (e.g. typing an app name into the app it just opened).
    """
    shot = env.observe(max_width)
    waited = 0.0
    while waited < timeout_s:
        sleep(poll_s)
        waited += poll_s
        nxt = env.observe(max_width)
        if nxt[0] == shot[0]:
            return nxt, waited
        shot = nxt
    return shot, waited


def run_episode(env: DesktopEnvironment, adapter: BenchmarkAdapter, task: LoadedTask, *,
                model: ModelClient | None, run_id: str, max_steps: int = 20, max_width: int = 1280,
                settle_s: float = 1.5, stable_timeout_s: float = 8.0, sleep=time.sleep,
                debug_sink: Callable[[int, bytes, dict], None] | None = None,
                keep_running: bool = False, oracle: list[str] | dict | None = None) -> dict:
    """Start a fresh environment, run setup, (optionally) the agent, grade, stop.

    ``model=None`` is the negative control: no actions are taken and the
    official/ported verifier must fail. ``oracle`` (with ``model=None``) is the
    positive control: harness-authored guest commands complete the task through
    the verifier channel, proving the verifier can pass. Neither is a model score.
    A dict oracle ``{"commands": [...], "final_action": "fail"}`` also ends the
    episode with that action, which is how an infeasible task is solved.
    """
    if oracle and model:
        raise ValueError("oracle control cannot be combined with a model")
    oracle_final = None
    oracle_answer = None
    if isinstance(oracle, dict):
        oracle_final = oracle.get("final_action")
        if oracle_final not in (None, "fail"):
            raise ValueError("oracle final_action must be 'fail'")
        if oracle.get("final_answer") is not None:
            oracle_answer = str(oracle["final_answer"])
        oracle = list(oracle.get("commands") or []) or ([] if (oracle_final or oracle_answer is not None) else None)
    adapter.check_environment(env)
    record = {"schema": SCHEMA, "run_id": run_id, "benchmark": task.benchmark, "task_id": task.task_id,
              "task_source": task.source_path, "task_sha256": task.sha256, "instruction_sha256": sha(task.instruction),
              "mode": "agent" if model else ("oracle_control" if oracle is not None else "negative_control"),
              "adapter": adapter.describe(),
              "observation": "QMP screenshot only (no accessibility tree, no guest shell)",
              "action_channel": "QMP keyboard + absolute tablet (hypervisor level)",
              "reference_in_model_input": False, "steps": [],
              "generated_at": datetime.now(timezone.utc).isoformat()}
    if model:
        record["model"] = model.describe()
        record["agent_loop"] = {**AGENT_LOOP, "max_steps": max_steps, "settle_s": settle_s,
                                "stable_timeout_s": stable_timeout_s}
    try:
        record["environment"] = env.start(run_id)
        record["setup"] = adapter.setup(env, task)
        setup_goal = (record.get("setup") or {}).get("goal")
        effective_instruction = (
            str(setup_goal) if isinstance(setup_goal, str) and setup_goal.strip() else task.instruction
        )
        record["instruction_sha256"] = sha(effective_instruction)
        if not record["setup"].get("ok", False):
            record["harness_error"] = {"phase": "setup", "detail": record["setup"].get("error")}
        final_action = None
        final_answer: str | None = None
        if oracle is not None and "harness_error" not in record:
            results = [env.guest.run(command, timeout=120) for command in oracle]
            record["oracle"] = {
                "commands_sha256": sha(json.dumps(oracle)),
                "returncodes": [r.returncode for r in results],
                "final_action": oracle_final,
                **({"final_answer_sha256": sha(oracle_answer)} if oracle_answer is not None else {}),
            }
            final_action = oracle_final
            final_answer = oracle_answer
            sleep(settle_s)
        if model and "harness_error" not in record:
            history: list = []
            pending = None      # screenshot already taken while waiting for the screen to settle
            for step in range(max_steps):
                png, guest_size, shown = pending or env.observe(max_width)
                pending = None
                system = system_prompt(env.os_name, *shown)
                user_text = (f"Task: {effective_instruction}\n"
                             f"Previous actions (most recent last): {json.dumps(history[-10:])}")
                text, info = model.complete(system, user_text, png)
                entry = {"step": step, "screenshot_sha256": sha(png), "guest_screen": list(guest_size),
                         "shown_screen": list(shown), "prompt_sha256": sha(system + user_text), **info}
                record["steps"].append(entry)
                if debug_sink:
                    debug_sink(step, png, {"reply": text})
                if text is None:
                    entry["action_kind"] = "model_error"
                    final_action = "model_error"
                    break
                try:
                    action = parse_action(text, *shown)
                except ActionError as exc:
                    entry["action_kind"] = "invalid"
                    entry["action_error"] = str(exc)[:120]
                    history.append({"invalid": str(exc)[:80]})
                    continue
                entry["action_kind"] = action.kind
                entry["action_sha256"] = sha(json.dumps(action.public(), sort_keys=True))
                if action.kind in TERMINAL:
                    final_action = action.kind
                    if action.kind == "done":
                        ans = action.extra.get("answer") or action.extra.get("thought") or ""
                        if ans:
                            final_answer = ans
                    break
                env.act(action, shown)
                sleep(settle_s)
                pending, waited = _settle(env, max_width, stable_timeout_s, sleep)
                changed = sha(pending[0]) != entry["screenshot_sha256"]
                entry.update(screen_changed=changed, settle_extra_s=waited)
                item = {**action.public(), "screen_changed": changed}
                thought = action.extra.get("thought")
                if thought:
                    item["thought"] = thought[:200]
                history.append(item)
            else:
                final_action = "max_steps"
        if "harness_error" not in record:
            grade_action = "FAIL" if final_action == "fail" else final_action
            grade_sig = inspect.signature(adapter.grade)
            if "final_answer" in grade_sig.parameters:
                grade: GradeResult = adapter.grade(env, task, grade_action, final_answer=final_answer)
            else:
                grade = adapter.grade(env, task, grade_action)
            record["verifier"] = grade.to_dict()
            if grade.error:
                record["harness_error"] = {"phase": "verifier", "detail": str(grade.error)[:300]}
                record["passed"] = False
            else:
                record["passed"] = grade.passed
        else:
            record.setdefault("passed", False)
        record["final_action"] = final_action
        record["agent_steps"] = len(record["steps"])
        if model:
            usage = [s.get("usage") or {} for s in record["steps"]]
            record["token_usage"] = {"prompt_tokens": sum(u.get("prompt_tokens", 0) or 0 for u in usage),
                                     "completion_tokens": sum(u.get("completion_tokens", 0) or 0 for u in usage),
                                     "reasoning_tokens": sum(((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
                                                             for u in usage)}
            record["truncated_steps"] = sum(
                s.get("finish_reason") in {"length", "max_tokens", "incomplete"} for s in record["steps"]
            )
            record["returned_models"] = sorted({s["returned_model"] for s in record["steps"] if s.get("returned_model")})
            record["served_models"] = sorted({s.get("served_model") or s["returned_model"] for s in record["steps"]
                                              if s.get("served_model") or s.get("returned_model")})
    except Exception as exc:  # keep real harness failures in the record
        record["harness_error"] = {"phase": "runtime", "error": type(exc).__name__, "message": str(exc)[:300]}
        record.setdefault("passed", False)
    finally:
        if hasattr(adapter, "close"):
            try:
                adapter.close()
            except Exception as close_exc:
                logging.getLogger(__name__).warning("desktop adapter.close() failed: %s", close_exc)
        if not keep_running:
            record["teardown"] = env.stop()
    return record
