"""Find which models an OpenAI-compatible endpoint can actually serve, and what they accept.

``GET {url}/models`` only says what the endpoint lists; a listed model may still be refused
(no quota, upstream policy, wrong protocol). Each probe is one small real request, so a
scan costs at most ``len(models) * len(probes)`` calls. Keys never enter results.
"""
from __future__ import annotations

import http.client
import io
import json
import math
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
import zlib
from dataclasses import dataclass, field
from typing import Callable

# (url, headers, body or None for GET, timeout) -> (status, parsed json or None)
Transport = Callable[[str, dict, dict | None, int], tuple[int | None, dict | None]]
PROBES = ("text", "image", "tools")
ALL_PROBES = ("text", "image", "audio", "tools")
MAX_CONFIG_ID_LEN = 101


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not forward authentication headers to redirects.
        return None


def _validate_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("endpoint url must be a non-empty https:// (or loopback http://) URL")
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return url
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return url
    raise ValueError("endpoint url must use https:// (or http:// on loopback)")


def _http(url: str, headers: dict, body: dict | None, timeout: int) -> tuple[int | None, dict | None]:
    _validate_url(url)
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers={"User-Agent": "dynbench/0.4", **headers, "Content-Type": "application/json"},
                                     method="POST" if body is not None else "GET")
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(4 * 1024 * 1024)
            status = response.status
    except urllib.error.HTTPError as error:
        try:
            raw, status = (error.read(64 * 1024) if getattr(error, "fp", None) is not None else b""), error.code
        finally:
            if getattr(error, "fp", None) is not None:
                error.close()
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def solid_png(rgb: tuple[int, int, int], size: int = 32) -> bytes:
    """A tiny solid-colour PNG, built without image libraries."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    row = b"\x00" + bytes(rgb) * size
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * size)) + chunk(b"IEND", b""))


def tone_wav(freq_hz: float = 440.0, duration_s: float = 0.5, sample_rate: int = 16000) -> bytes:
    """A tiny pure sine-wave WAV clip, built without audio libraries."""
    n_samples = max(1, int(sample_rate * duration_s))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        samples = [int(16000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)) for i in range(n_samples)]
        wf.writeframes(struct.pack("<" + "h" * n_samples, *samples))
    return buf.getvalue()


def _probe_body(model: str, probe: str) -> dict:
    if probe == "text":
        return {"model": model, "messages": [{"role": "user", "content": "Reply with the single word: pong"}]}
    if probe == "image":
        import base64
        url = "data:image/png;base64," + base64.b64encode(solid_png((220, 20, 20))).decode()
        return {"model": model, "messages": [{"role": "user", "content": [
            {"type": "text", "text": "What is the colour of this image? Answer with one English word."},
            {"type": "image_url", "image_url": {"url": url}}]}]}
    if probe == "audio":
        import base64
        data = base64.b64encode(tone_wav(440.0, 0.5, 16000)).decode()
        return {"model": model, "messages": [{"role": "user", "content": [
            {"type": "text", "text": "What sound do you hear in this audio clip? Describe briefly in English."},
            {"type": "input_audio", "input_audio": {"data": data, "format": "wav"}}]}]}
    if probe == "tools":
        return {"model": model, "messages": [{"role": "user", "content": "What is the weather in Paris? Use the tool."}],
                "tools": [{"type": "function", "function": {
                    "name": "get_weather", "description": "Current weather for a city",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}]}
    raise ValueError(f"unknown probe {probe}")


_AUDIO_MISSING_PHRASES = (
    "no audio",
    "cannot hear",
    "can't hear",
    "cannot access",
    "can't access",
    "not attached",
    "was not attached",
    "did not receive",
    "didn't receive",
    "[attachment",
    "placeholder",
    "unable to hear",
    "unable to listen",
)
_AUDIO_TONE_WORDS = (
    "tone", "tones", "beep", "beeps", "beeping", "sine", "hum", "humming",
    "pitch", "pitched", "whistle", "whistling", "buzz", "buzzing", "note",
    "440", "440hz", "hz", "frequency", "continuous", "steady",
)
_AUDIO_TONE_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(word) for word in _AUDIO_TONE_WORDS) + r")\b"
)


def _judge(probe: str, data: dict | None) -> tuple[bool, str]:
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return False, "response_error"
    text = (message.get("content") or "") if isinstance(message.get("content"), str) else ""
    if probe == "text":
        return ("pong" in text.lower(), "ok" if "pong" in text.lower() else "unexpected_reply")
    if probe == "image":
        # The model must see the image, not just accept the request (an API may silently drop images).
        return ("red" in text.lower(), "ok" if "red" in text.lower() else "image_not_seen")
    if probe == "audio":
        # The model must genuinely hear the sine-wave tone, not receive a dropped placeholder.
        low = text.lower()
        if any(phrase in low for phrase in _AUDIO_MISSING_PHRASES):
            return False, "audio_not_heard"
        heard = bool(_AUDIO_TONE_RE.search(low))
        return (heard, "ok" if heard else "audio_not_heard")
    calls = message.get("tool_calls") or []
    named = any((c.get("function") or {}).get("name") == "get_weather" for c in calls if isinstance(c, dict))
    return named, "ok" if named else "no_tool_call"


def _error_kind(status: int | None, data: dict | None) -> str:
    if status is None:
        return "transport_error"
    message = json.dumps(data or {}).lower()
    if status in (401, 403):
        return "auth_error"
    if status == 404 or "model_not_found" in message or "does not exist" in message:
        return "model_unavailable"
    if status == 429:
        return "rate_limited"
    if "flagged" in message or "usage policy" in message:
        return "upstream_policy_refusal"
    return f"http_{status}"


@dataclass
class ModelScan:
    model: str
    listed: bool = True
    probes: dict = field(default_factory=dict)

    @property
    def callable(self) -> bool:
        return bool(self.probes.get("text", {}).get("ok"))

    @property
    def capabilities(self) -> list[str]:
        return [p for p in ALL_PROBES if self.probes.get(p, {}).get("ok")]

    def as_dict(self) -> dict:
        return {"model": self.model, "listed": self.listed, "callable": self.callable,
                "capabilities": self.capabilities, "probes": self.probes}


def list_models(url: str, key: str, *, transport: Transport = _http, timeout: int = 30) -> list[str]:
    _validate_url(url)
    status, data = transport(url.rstrip("/") + "/models", {"Authorization": f"Bearer {key}"}, None, timeout)
    if status != 200 or not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise RuntimeError(f"GET /models failed: {_error_kind(status, data)}")
    return sorted({m["id"] for m in data["data"] if isinstance(m, dict) and isinstance(m.get("id"), str)})


def probe_model(url: str, key: str, model: str, probes=PROBES, *, transport: Transport = _http,
                timeout: int = 120) -> ModelScan:
    _validate_url(url)
    scan = ModelScan(model)
    for probe in probes:
        if probe != "text" and not scan.probes.get("text", {}).get("ok"):
            scan.probes[probe] = {"ok": False, "reason": "skipped_not_callable"}
            continue
        started = time.time()
        try:
            status, data = transport(url.rstrip("/") + "/chat/completions", {"Authorization": f"Bearer {key}"},
                                     _probe_body(model, probe), timeout)
        except (OSError, ValueError, http.client.HTTPException):
            status, data = None, None
        latency = round(time.time() - started, 2)
        if status == 200:
            ok, reason = _judge(probe, data)
        else:
            ok, reason = False, _error_kind(status, data)
        scan.probes[probe] = {"ok": ok, "reason": reason, "http_status": status, "latency_s": latency}
    return scan


def scan(url: str, key: str, *, models: list[str] | None = None, probes=PROBES,
         transport: Transport = _http) -> dict:
    listed = list_models(url, key, transport=transport)
    wanted = models or listed
    results = []
    for model in wanted:
        result = probe_model(url, key, model, probes, transport=transport)
        result.listed = model in listed
        results.append(result.as_dict())
    return {"url": url.rstrip("/"), "listed": listed, "models": results,
            "callable": [r["model"] for r in results if r["callable"]]}


def sanitize_config_id(model_id: str, used: set[str] | None = None) -> str:
    """Turn an arbitrary model name into a SAFE_ID-valid config_id (<=101 chars), with deterministic collision suffixing."""
    cleaned = "".join(c if (c.isascii() and (c.isalnum() or c in "_.-")) else "-" for c in str(model_id))
    base = cleaned.lstrip("_.-").rstrip("-.")
    if not base:
        base = "model"
    base = base[:MAX_CONFIG_ID_LEN]
    candidate = base
    if used is not None:
        if candidate in used:
            n = 2
            while True:
                suffix = f"-{n}"
                candidate = f"{base[:MAX_CONFIG_ID_LEN - len(suffix)]}{suffix}"
                if candidate not in used:
                    break
                n += 1
        used.add(candidate)
    return candidate


def _toml_string(value: object) -> str:
    return json.dumps(str(value), ensure_ascii=False).replace("\x7f", "\\u007f")


def to_toml(report: dict, key_env: str, *, family: str = "unknown", requests_per_minute: int = 30) -> str:
    """Model config entries for every callable model, capabilities as probed."""
    lines = ["schema_version = 1", ""]
    used: set[str] = set()
    for result in report["models"]:
        if not result["callable"]:
            continue
        config_id = sanitize_config_id(result["model"], used)
        caps = [c for c in result["capabilities"] if c in ("text", "image", "audio", "tools")]
        lines += [
            "[[models]]",
            f"config_id = {_toml_string(config_id)}",
            f"model_name = {_toml_string(result['model'])}",
            f"capabilities = {json.dumps(caps)}",
            'protocol = "openai_compatible"',
            f"url = {_toml_string(report['url'])}",
            f"key_env = {_toml_string(key_env)}",
            f"family = {_toml_string(family)}",
            'revision = "unknown"',
            f"requests_per_minute = {int(requests_per_minute)}",
            "timeout_s = 900",
            "",
        ]
    return "\n".join(lines)
