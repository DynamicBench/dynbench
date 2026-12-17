from __future__ import annotations

import hashlib
import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable

from ...core.config import ModelEndpoint
from ...core.models import ModelResponse, TaskInput, TaskSpec


def content_for(protocol: str, content, *, audio_data_uri: bool = False):
    """Chat-completions content (a string, or text, ``image_url``, and ``input_audio`` parts) in another protocol's shape."""
    if isinstance(content, str):
        return content
    if protocol == "openai_compatible":
        if not audio_data_uri or not isinstance(content, (list, tuple)):
            return content
        parts = []
        for part in content:
            if part.get("type") == "input_audio":
                audio = part["input_audio"]
                data = audio["data"]
                if not data.startswith(("data:", "https://", "http://")):
                    subtype = "mpeg" if audio["format"] == "mp3" else audio["format"]
                    part = {**part, "input_audio": {**audio, "data": f"data:audio/{subtype};base64,{data}"}}
            parts.append(part)
        return parts
    out = []
    for part in content:
        kind = part.get("type")
        if kind == "text":
            out.append({"type": "input_text" if protocol == "openai_responses" else "text", "text": part["text"]})
            continue
        if kind == "input_audio":
            if protocol == "openai_responses":
                out.append({"type": "input_audio", "input_audio": dict(part["input_audio"])})
                continue
            raise ValueError(f"{protocol} protocol does not support raw input_audio parts")
        if kind == "image_url":
            url = part["image_url"]["url"]
            if protocol == "openai_responses":
                out.append({"type": "input_image", "image_url": url})
            else:
                media, data = url.removeprefix("data:").split(";base64,", 1)
                out.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": data}})
            continue
        raise ValueError(f"unsupported content part type {kind!r} for protocol {protocol!r}")
    return out


def _arguments(raw) -> tuple[dict | None, str]:
    """(parsed object or None, raw text): a model's argument text is data; malformed JSON is reported, not fixed."""
    if isinstance(raw, dict):
        return raw, json.dumps(raw, ensure_ascii=False, sort_keys=True)
    text = raw if isinstance(raw, str) else ""
    try:
        value = json.loads(text) if text.strip() else {}
    except ValueError:
        return None, text
    return (value, text) if isinstance(value, dict) else (None, text)


def wire_tools(protocol: str, tools: list[dict]) -> list[dict]:
    """Tool definitions ({"name", "description", "parameters": JSON Schema}) in a protocol's shape."""
    if protocol == "openai_compatible":
        return [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                                  "parameters": t["parameters"]}} for t in tools]
    if protocol == "openai_responses":
        return [{"type": "function", "name": t["name"], "description": t.get("description", ""),
                 "parameters": t["parameters"]} for t in tools]
    return [{"name": t["name"], "description": t.get("description", ""), "input_schema": t["parameters"]} for t in tools]


def wire_messages(protocol: str, messages: list[dict], *, audio_data_uri: bool = False) -> list:
    """The conversation in a protocol's shape. Besides system / user / assistant text turns, an assistant turn may
    carry ``tool_calls`` ([{"id", "name", "arguments"}]) and a ``tool`` turn answers one call
    ({"role": "tool", "tool_call_id", "name", "content"})."""
    out = []
    for m in messages:
        calls = m.get("tool_calls") or []
        if m["role"] == "tool":
            if protocol == "openai_compatible":
                out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
            elif protocol == "openai_responses":
                out.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": m["content"]})
            else:  # Anthropic: tool results are user content blocks; consecutive results share one user turn
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) \
                        and out[-1]["content"] and out[-1]["content"][-1].get("type") == "tool_result":
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
            continue
        if m["role"] == "assistant" and calls:
            text = m.get("content") or ""
            args = lambda c: c["arguments"] if isinstance(c["arguments"], str) else json.dumps(c["arguments"])  # noqa: E731
            if protocol == "openai_compatible":
                out.append({"role": "assistant", "content": text or None, "tool_calls": [
                    {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": args(c)}} for c in calls]})
            elif protocol == "openai_responses":
                if text:
                    out.append({"role": "assistant", "content": text})
                out += [{"type": "function_call", "call_id": c["id"], "name": c["name"], "arguments": args(c)} for c in calls]
            else:
                blocks = ([{"type": "text", "text": text}] if text else []) + [
                    {"type": "tool_use", "id": c["id"], "name": c["name"],
                     "input": c["arguments"] if isinstance(c["arguments"], dict) else _arguments(c["arguments"])[0] or {}}
                    for c in calls]
                out.append({"role": "assistant", "content": blocks})
            continue
        out.append({**{k: v for k, v in m.items() if k in ("role", "content")},
                    "content": content_for(protocol, m["content"], audio_data_uri=audio_data_uri)})
    return out


class ModelError(Exception):
    def __init__(self, status: str, *, retryable: bool = False):
        self.status = status
        self.retryable = retryable
        super().__init__(status)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not forward authentication headers to redirects.
        return None


def status_error(status: int) -> str:
    return "auth_error" if status in {401, 403} else "rate_limited" if status == 429 else "api_error"


# Phrases providers use when they refuse the prompt itself; such a refusal is final, not a transient 5xx.
POLICY_REFUSAL = ("flagged as potentially violating", "usage policy", "content_policy_violation",
                  "content management policy", "blocked by content safety filter")

# Unambiguous warning-prefixed executor/gateway error envelopes occasionally returned inside HTTP 200 content.
_GATEWAY_ERROR_PREFIXES = ("⚠ failed to construct executor:", "⚠ agent executor error:")


def _gateway_error_status(text: str) -> tuple[str, bool] | None:
    stripped = text.lstrip().lower()
    if not stripped.startswith(_GATEWAY_ERROR_PREFIXES):
        return None
    if refusal_in(text.encode("utf-8", "replace")):
        return "upstream_policy_refusal", False
    return "api_error", True


def refusal_in(body: bytes) -> bool:
    """Classify, never record: the body is only searched for refusal phrases and then dropped."""
    text = body.decode("utf-8", "replace").lower()
    return any(phrase in text for phrase in POLICY_REFUSAL)


# Transient HTTP status codes worth retrying (including Cloudflare 520/522/523/524 origin errors & 529 overload).
RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 520, 522, 523, 524, 529})


def validate_router_response(result: dict) -> None:
    metadata = result.get("routify_response")
    if not isinstance(metadata, dict) or type(metadata.get("status")) is not int or type(metadata.get("success")) is not bool:
        raise ModelError("response_error")
    if not metadata["success"] or not 200 <= metadata["status"] < 300:
        raise ModelError(status_error(metadata["status"]),
                         retryable=metadata["status"] in RETRYABLE_HTTP_STATUSES)
    fallback = metadata.get("is_fall_back_triggered")
    if fallback is not None and fallback is not False:
        raise ModelError("fallback_error")


# Response headers kept for the record: who served the call. Everything else is discarded.
KEPT_HEADERS = ("x-magpie-provider", "x-magpie-model")


def http_error_status(code: int, headers, *, magpie: bool = False) -> tuple[str, bool]:
    """Map an HTTP error to (status, retryable) without reading its body."""
    final = (headers.get("X-Should-Retry") or "").strip().lower() == "false" if headers is not None else False
    if magpie and code == 403:
        # A gateway key held to other models is refused before any provider is asked.
        return "gateway_refused", False
    if code == 429 and final:
        # A spent budget (magpie: gateway_key_limit) does not come back by retrying.
        return "budget_exhausted", False
    return status_error(code), code in RETRYABLE_HTTP_STATUSES and not final


def served_by(endpoint: ModelEndpoint, result: dict) -> str | None:
    """The gateway's word on who answered; a magpie reply from any other model is a fallback."""
    if endpoint.gateway != "magpie":
        return None
    served = (result.get("_dynbench_headers") or {}).get("x-magpie-model")
    if not isinstance(served, str) or not served:
        raise ModelError("response_error")
    if served != endpoint.model_name:
        raise ModelError("fallback_error")
    return served


def _parse_openai_sse(response, *, max_bytes: int = 16 * 1024 * 1024,
                      first_data_timeout_s: float | None = None) -> dict:
    """Assemble an OpenAI Chat Completions JSON response from a ``text/event-stream`` reply."""
    total_bytes = 0
    model: str | None = None
    resp_id: str | None = None
    content_parts: list[str] = []
    refusal_parts: list[str] = []
    finish_reason: str | None = None
    usage: dict | None = None
    tool_calls: dict[int, dict] = {}
    saw_data = False
    saw_done = False
    started = time.monotonic()

    for raw_line in response:
        total_bytes += len(raw_line)
        if total_bytes > max_bytes:
            raise ModelError("response_error")
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line or line.startswith(":"):
            if first_data_timeout_s is not None and not saw_data and (time.monotonic() - started) > first_data_timeout_s:
                raise ModelError("transport_error", retryable=True)
            continue
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        if payload == "[DONE]":
            saw_done = True
            break
        chunk = json.loads(payload)
        if not isinstance(chunk, dict):
            raise ModelError("response_error")
        saw_data = True
        if isinstance(chunk.get("error"), dict):
            err_bytes = json.dumps(chunk["error"]).encode("utf-8", errors="replace")
            if refusal_in(err_bytes):
                raise ModelError("upstream_policy_refusal", retryable=False)
            raise ModelError("api_error", retryable=True)
        if chunk.get("model"):
            model = str(chunk["model"])
        if chunk.get("id"):
            resp_id = str(chunk["id"])
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        choices = chunk.get("choices")
        if not isinstance(choices, list):
            choices = ()
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            if choice.get("index", 0) not in (0, None):
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                delta = {}
            if isinstance(delta.get("content"), str):
                content_parts.append(delta["content"])
            if isinstance(delta.get("refusal"), str):
                refusal_parts.append(delta["refusal"])
            tc_list = delta.get("tool_calls")
            if not isinstance(tc_list, list):
                tc_list = ()
            for tc in tc_list:
                if not isinstance(tc, dict):
                    continue
                raw_idx = tc.get("index")
                idx = 0 if raw_idx is None else int(raw_idx)
                slot = tool_calls.setdefault(idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                if tc.get("type"):
                    slot["type"] = str(tc["type"])
                fn = tc.get("function")
                if not isinstance(fn, dict):
                    fn = {}
                if isinstance(fn.get("name"), str):
                    slot["function"]["name"] += fn["name"]
                if isinstance(fn.get("arguments"), str):
                    slot["function"]["arguments"] += fn["arguments"]
            if choice.get("finish_reason") is not None:
                finish_reason = str(choice["finish_reason"])

    if not saw_data:
        raise ModelError("response_error", retryable=True)
    if finish_reason is None and not saw_done:
        # Premature EOF mid-stream (neither finish_reason nor [DONE]): retry as transport_error
        # rather than silently returning truncated text as finish_reason="unknown".
        raise ModelError("transport_error", retryable=True)
    message: dict = {"role": "assistant"}
    if content_parts or (not refusal_parts and not tool_calls):
        message["content"] = "".join(content_parts)
    else:
        message["content"] = None
    if refusal_parts:
        message["refusal"] = "".join(refusal_parts)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    result: dict = {
        "id": resp_id or "",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason or "unknown"}],
    }
    if model is not None:
        result["model"] = model
    if usage is not None:
        result["usage"] = usage
    return result


def _validate_reply_envelope(protocol: str, result: dict) -> None:
    """Raise retryable/final ModelError inside post_json() for HTTP-200 gateway error envelopes and empty-stop replies."""
    try:
        calls = []
        if protocol == "openai_compatible":
            choice = result["choices"][0]
            text = choice["message"].get("content")
            finish = choice.get("finish_reason", "unknown")
            if text is None and choice["message"].get("refusal"):
                text = ""
                finish = "refusal"
            calls = choice["message"].get("tool_calls") or []
            if text is None and calls:
                text = ""
        elif protocol == "openai_responses":
            text = "".join(part.get("text", "") for item in result["output"]
                           if item.get("type") == "message" for part in item.get("content", [])
                           if part.get("type") == "output_text")
            calls = [item for item in result["output"] if item.get("type") == "function_call"]
            finish = result.get("status", "unknown")
        else:
            text = "".join(part["text"] for part in result["content"] if part.get("type") == "text")
            finish = result.get("stop_reason", "unknown")
            calls = [part for part in result["content"] if part.get("type") == "tool_use"]
        if not isinstance(text, str) or not isinstance(finish, str):
            return
        usage_raw = result.get("usage") or {}
        if not isinstance(usage_raw, dict):
            return
        output_tokens = usage_raw.get("output_tokens", usage_raw.get("completion_tokens"))
        details = usage_raw.get("completion_tokens_details") or usage_raw.get("output_tokens_details") or {}
        reasoning_tokens = details.get("reasoning_tokens") if isinstance(details, dict) else None
    except (KeyError, IndexError, TypeError, AttributeError):
        return
    gw_err = _gateway_error_status(text)
    if gw_err is not None:
        raise ModelError(gw_err[0], retryable=gw_err[1])
    if (
        finish == "stop"
        and not text.strip()
        and not calls
        and (output_tokens or 0) == 0
        and (reasoning_tokens or 0) == 0
    ):
        raise ModelError("response_error", retryable=True)


def post_json(url: str, headers: dict, body: dict, *, timeout: int = 120, retries: int = 2,
              retry_base_delay_s: float = 1.0, retry_max_delay_s: float = 4.0,
              before_request: Callable[[], None] | None = None, modelrouter: bool = False,
              magpie: bool = False, validate: Callable[[dict], None] | None = None) -> dict:
    opener = urllib.request.build_opener(NoRedirect)
    for retry in range(retries + 1):
        if before_request:
            before_request()
        request = urllib.request.Request(url, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "User-Agent": "dynbench/0.4", **headers}, method="POST")
        try:
            with opener.open(request, timeout=timeout) as response:
                received = getattr(response, "headers", None) or {}
                kept = {name: received.get(name) for name in KEPT_HEADERS if received.get(name)}
                content_type = str(received.get("Content-Type") or "").lower()
                if body.get("stream") and "text/event-stream" in content_type:
                    result = _parse_openai_sse(response, first_data_timeout_s=float(timeout))
                else:
                    payload = response.read(16 * 1024 * 1024 + 1)
                    if len(payload) > 16 * 1024 * 1024:
                        raise ModelError("response_error")
                    if not payload.strip():
                        raise ModelError("response_error", retryable=True)
                    result = json.loads(payload)
            if not isinstance(result, dict):
                raise ModelError("response_error")
            if modelrouter:
                validate_router_response(result)
            if kept:
                result["_dynbench_headers"] = kept
            if validate is not None:
                validate(result)
            result["_dynbench_http_requests"] = retry + 1
            return result
        except urllib.error.HTTPError as error:
            # Provider error bodies, URLs and request headers never enter logs or result records.
            status, retryable = http_error_status(error.code, error.headers, magpie=magpie)
            try:
                peek = error.read(8192) if error.code in {400, 403, 500, 502} else b""
            except (OSError, http.client.HTTPException):
                peek = b""
            finally:
                error.close()
            if peek and refusal_in(peek):
                status, retryable = "upstream_policy_refusal", False
            if not retryable or retry == retries:
                raise ModelError(status) from None
        except ModelError as error:
            # Router or upstream may signal a transient failure (empty body, keepalive-only SSE, HTTP 200 envelope).
            if not error.retryable or retry == retries:
                raise
        except (urllib.error.URLError, http.client.HTTPException, socket.timeout, TimeoutError, OSError):
            if retry == retries:
                raise ModelError("transport_error") from None
        except (ValueError, UnicodeError, TypeError, AttributeError):
            raise ModelError("response_error") from None
        delay = min(float(retry_base_delay_s) * (2 ** retry), float(retry_max_delay_s))
        if delay > 0:
            time.sleep(delay)
    raise ModelError("api_error")


class APIModelAdapter:
    def __init__(self, endpoint: ModelEndpoint, limiter=None):
        self.endpoint = endpoint
        self._pace_lock = threading.Lock()
        self.limiter = limiter
        self._last_request: float | None = None

    def _pace(self) -> None:
        rpm = self.endpoint.effective_rpm
        if self.limiter is not None:
            bucket = hashlib.sha256(f"{self.endpoint.url}:{self.endpoint.model_name}".encode()).hexdigest()
            self.limiter.wait(bucket, rpm)
            return
        # Reserve the next slot under a lock so parallel tasks share one rate limit.
        with self._pace_lock:
            now = time.monotonic()
            start = now
            if rpm and self._last_request is not None:
                start = max(now, self._last_request + 60 / rpm)
            self._last_request = start
        if start > now:
            time.sleep(start - now)

    def generate(self, task: TaskInput, spec: TaskSpec, slot: int) -> ModelResponse:
        endpoint = self.endpoint
        prompt = spec.render(task)
        if endpoint.is_mock:
            value = int(hashlib.sha256(f"{endpoint.model_name}:{task.task_id}:{slot}".encode()).hexdigest(), 16)
            if value % 29 == 0:
                raise ModelError("transport_error")
            text = "No final answer supplied." if value % 31 == 0 else f"FINAL: {chr(65 + value % len(task.options))}"
            return ModelResponse(text, endpoint.model_name, {"input_tokens": 0, "output_tokens": 0}, "synthetic", http_requests=0)
        return self.chat([{"role": "user", "content": prompt}], spec)

    def chat(self, messages: list[dict], spec: TaskSpec, tools: list[dict] | None = None) -> ModelResponse:
        """Send a full conversation (system/user/assistant/tool turns); used by interactive task kinds.

        ``tools`` (``[{"name", "description", "parameters"}]``) are offered as functions; the calls the model makes
        come back in ``ModelResponse.tool_calls`` in the same shape whatever the protocol."""
        endpoint = self.endpoint
        if endpoint.is_mock:
            raise ModelError("configuration_error")
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        try:
            messages = wire_messages(endpoint.protocol, messages, audio_data_uri=endpoint.audio_data_uri)
        except ValueError:
            raise ModelError("configuration_error") from None
        if not endpoint.send_system_prompt:
            system = ""
            messages = [m for m in messages if m.get("role") != "system"]
        # Responses-protocol function_call items carry no role.
        turns = [m for m in messages if m.get("role") != "system"]
        headers = {} if endpoint.auth == "none" else {"Authorization": f"Bearer {endpoint.key()}"}
        body = {"model": endpoint.model_name}
        if spec.temperature is not None:
            body["temperature"] = spec.temperature
        if endpoint.protocol == "openai_compatible":
            route = "/chat/completions"
            body.update(messages=list(messages), **{endpoint.token_parameter: spec.max_output_tokens})
            if spec.reasoning_effort:
                body["reasoning_effort"] = spec.reasoning_effort
            if endpoint.thinking is not None:
                body["thinking"] = {"type": endpoint.thinking}
            if endpoint.stream:
                body["stream"] = True
                body["stream_options"] = {"include_usage": True}
        elif endpoint.protocol == "openai_responses":
            route = "/responses"
            single = len(messages) == 1 and messages[0].get("role") == "user" and isinstance(messages[0].get("content"), str)
            body.update(input=messages[0]["content"] if single else list(messages), max_output_tokens=spec.max_output_tokens)
            if spec.reasoning_effort:
                body["reasoning"] = {"effort": spec.reasoning_effort}
        elif endpoint.protocol == "anthropic_messages":
            route = "/messages"
            headers = {"anthropic-version": "2023-06-01"}
            if endpoint.auth != "none":
                if endpoint.gateway in {"modelrouter", "magpie"}:
                    headers["Authorization"] = f"Bearer {endpoint.key()}"
                else:
                    headers["x-api-key"] = endpoint.key()
            if endpoint.prompt_cache and len(turns) > 1:
                # Multi-turn (agent) requests resend the whole conversation: mark the newest user turn as a
                # cache breakpoint so the next turn reads the shared prefix from the provider's cache.
                last = max((i for i, t in enumerate(turns) if t.get("role") == "user"), default=None)
                if last is not None:
                    turns = [dict(t) for t in turns]
                    content = turns[last]["content"]
                    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else [dict(b) for b in content]
                    if blocks:
                        blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
                    turns[last] = {**turns[last], "content": blocks}
            body.update(messages=turns, max_tokens=spec.max_output_tokens)
            if system:
                body["system"] = system
            if spec.reasoning_effort:
                body["thinking"] = {"type": "adaptive"}
                body["output_config"] = {"effort": spec.reasoning_effort}
        else:
            raise ModelError("configuration_error")
        if tools:
            body["tools"] = wire_tools(endpoint.protocol, tools)
        router = endpoint.gateway == "modelrouter"
        if router:
            body["routifyConfig"] = {"disableAutoFallback": True}
        magpie = endpoint.gateway == "magpie"
        result = post_json(endpoint.url.rstrip("/") + route, headers, body, timeout=endpoint.timeout_s,
                           retries=endpoint.max_retries, retry_base_delay_s=endpoint.retry_base_delay_s,
                           retry_max_delay_s=endpoint.retry_max_delay_s,
                           before_request=self._pace, modelrouter=router, magpie=magpie,
                           validate=lambda r: _validate_reply_envelope(endpoint.protocol, r))
        if router and "_dynbench_http_requests" not in result:
            validate_router_response(result)
        served_model = served_by(endpoint, result)
        try:
            calls = []
            if endpoint.protocol == "openai_compatible":
                choice = result["choices"][0]
                text = choice["message"].get("content")
                finish = choice.get("finish_reason", "unknown")
                if text is None and choice["message"].get("refusal"):
                    text = ""
                    finish = "refusal"
                for call in choice["message"].get("tool_calls") or []:
                    calls.append((call["id"], call["function"]["name"], call["function"].get("arguments")))
                if text is None and calls:
                    text = ""
            elif endpoint.protocol == "openai_responses":
                text = "".join(part.get("text", "") for item in result["output"]
                               if item.get("type") == "message" for part in item.get("content", [])
                               if part.get("type") == "output_text")
                calls = [(item["call_id"], item["name"], item.get("arguments")) for item in result["output"]
                         if item.get("type") == "function_call"]
                finish = result.get("status", "unknown")
                if finish not in {"completed", "incomplete"}:
                    raise ModelError("response_error")
            else:
                text = "".join(part["text"] for part in result["content"] if part.get("type") == "text")
                finish = result.get("stop_reason", "unknown")
                calls = [(part["id"], part["name"], part.get("input")) for part in result["content"]
                         if part.get("type") == "tool_use"]
            if not isinstance(text, str):
                raise ModelError("response_error")
            returned_model = result.get("model") or "unknown"
            if not isinstance(returned_model, str):
                raise ModelError("response_error")
            routed_model = result["routify_response"].get("model_name") if router else None
            if routed_model is not None and not isinstance(routed_model, str):
                raise ModelError("response_error")
            usage_raw = result.get("usage") or {}
            usage = {"input_tokens": usage_raw.get("input_tokens", usage_raw.get("prompt_tokens")),
                     "output_tokens": usage_raw.get("output_tokens", usage_raw.get("completion_tokens"))}
            # Optional numeric details (DeepSeek/OpenAI style). Reasoning tokens are part of output_tokens.
            details = usage_raw.get("completion_tokens_details") or usage_raw.get("output_tokens_details") or {}
            if isinstance(details, dict) and details.get("reasoning_tokens") is not None:
                usage["reasoning_tokens"] = details["reasoning_tokens"]
            prompt_details = usage_raw.get("prompt_tokens_details") or usage_raw.get("input_tokens_details") or {}
            for cached in (usage_raw.get("prompt_cache_hit_tokens"), usage_raw.get("cache_read_input_tokens"),
                           prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else None):
                if cached is not None:
                    usage["cached_input_tokens"] = cached
                    break
            if usage_raw.get("cache_creation_input_tokens") is not None:
                usage["cache_write_input_tokens"] = usage_raw["cache_creation_input_tokens"]
            for key, value in usage.items():
                if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                    raise ModelError("response_error")
            if not isinstance(finish, str):
                raise ModelError("response_error")
            gw_err = _gateway_error_status(text)
            if gw_err is not None:
                raise ModelError(gw_err[0], retryable=gw_err[1])
            if (
                finish == "stop"
                and not text.strip()
                and not calls
                and (usage.get("output_tokens") or 0) == 0
                and (usage.get("reasoning_tokens") or 0) == 0
            ):
                raise ModelError("response_error", retryable=True)
            # Only explicit allowlisted fields are stored; provider metadata and headers are discarded.
            secret = endpoint.key() or ""
            def redact(value: str) -> str:
                return value.replace(secret, "[REDACTED]") if secret else value
            text, returned_model, finish = redact(text), redact(returned_model), redact(finish)
            if routed_model is not None:
                routed_model = redact(routed_model)
            tool_calls = []
            for cid, name, raw in calls:
                _, raw_text = _arguments(raw)
                raw_text = redact(raw_text)   # a model may echo a key into arguments, as into text
                tool_calls.append({"id": str(cid), "name": str(name), "arguments": _arguments(raw_text)[0],
                                   "raw_arguments": raw_text})
            tool_calls = tuple(tool_calls)
            return ModelResponse(text, returned_model, usage, finish, routed_model,
                                 result.get("_dynbench_http_requests", 1),
                                 served_model or routed_model or returned_model, tool_calls=tool_calls)
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ModelError("response_error") from None

