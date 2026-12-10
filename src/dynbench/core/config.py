from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit


PROTOCOLS = {"mock", "openai_compatible", "openai_responses", "anthropic_messages"}
# What a model endpoint may declare it accepts or does; task kinds ask for the same words.
MODEL_CAPABILITIES = frozenset({"text", "image", "audio", "video", "tools", "code"})
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\Z")
GATEWAYS = {"direct", "modelrouter", "magpie"}
# magpie names: provider/model. Groups (group/<id>) and found groups (auto/<model>) fail over between providers.
MAGPIE_ROUTES = {"group", "auto"}


ROUTING_POLICIES = {"modelrouter": "modelrouter/disable-auto-fallback-and-reject-fallback/v1",
                    "magpie": "magpie/one-provider-model-reject-other-served-model/v1"}


def routing_policy(models) -> str | None:
    """The no-fallback rule a run's protocol records for the gateways its models use."""
    policies = sorted({ROUTING_POLICIES[m.gateway] for m in models if m.gateway in ROUTING_POLICIES})
    return "+".join(policies) or None


def magpie_model_error(name: str) -> str | None:
    provider, _, model = name.partition("/")
    if not model:
        return "magpie models must name one provider/model; a bare name may fail over between providers"
    if provider in MAGPIE_ROUTES:
        return f"magpie routing groups ({provider}/...) fail over between providers; name one provider/model"
    if not SAFE_ID.fullmatch(provider):
        return "Invalid magpie provider id"
    return None


@dataclass(frozen=True)
class ModelEndpoint:
    config_id: str
    model_name: str
    protocol: str
    url: str = ""
    key_env: str = ""
    auth: str = "bearer"
    family: str = "unknown"
    revision: str = "unknown"
    token_parameter: str = "max_tokens"
    gateway: str = "direct"
    requests_per_minute: int | None = None
    capabilities: tuple[str, ...] = ("text",)
    # DeepSeek-style thinking switch for openai_compatible: "enabled", "disabled" or unset (provider default).
    thinking: str | None = None
    # Reasoning effort for reasoning models (OpenAI chat/responses, Anthropic messages): none/minimal/low/medium/high/xhigh/max/ultra.
    reasoning_effort: str | None = None
    # Seconds to wait for one HTTP reply; long reasoning replies can outlast the default.
    timeout_s: int = 120
    # Maximum retries after a retryable HTTP/transport error (total HTTP tries = max_retries + 1).
    # Transport-only: deliberately excluded from local_fingerprint() so --resume and caches stay compatible.
    max_retries: int = 2
    # Base exponential backoff delay in seconds between retries (delay = min(base * 2**retry, max)).
    retry_base_delay_s: float = 1.0
    # Upper cap on per-retry backoff delay in seconds.
    retry_max_delay_s: float = 4.0
    # A model served from a local container (e.g. a reward model or judge): DynBench starts the pinned
    # image for the run, binds container_port to 127.0.0.1 and sets ``url`` to it; removed when the run ends.
    container_image: str | None = None
    container_port: int = 8000
    container_args: tuple[str, ...] = ()
    # anthropic_messages: mark multi-turn requests with a cache breakpoint (providers cache shared prefixes).
    prompt_cache: bool = True
    # Some compatible gateways reject the client's fixed system prompt; omit system messages when false.
    send_system_prompt: bool = True
    # Use SSE streaming (stream=true) for openai_compatible chat completions to keep long reasoning
    # requests alive across reverse proxies / CDNs with idle read timeouts.
    stream: bool = False
    # Some Chat Completions endpoints accept local audio as a data URI.
    audio_data_uri: bool = False

    def __post_init__(self):
        if type(self.audio_data_uri) is not bool or (self.audio_data_uri and self.protocol != "openai_compatible"):
            raise ValueError("audio_data_uri requires a boolean and an OpenAI-compatible chat endpoint when enabled")
        if not isinstance(self.capabilities, (tuple, list)) or not self.capabilities or any(
            value not in MODEL_CAPABILITIES for value in self.capabilities
        ):
            raise ValueError("Invalid declared model capabilities")
        object.__setattr__(self, "capabilities", tuple(self.capabilities))
        object.__setattr__(self, "container_args", tuple(self.container_args))

    @property
    def effective_rpm(self) -> int:
        return self.requests_per_minute if self.requests_per_minute is not None else (5 if self.gateway == "modelrouter" else 0)

    @property
    def is_mock(self) -> bool:
        return self.protocol == "mock"

    def key(self) -> str:
        return os.environ.get(self.key_env, "") if self.key_env else ""

    def identity(self) -> dict:
        result = {
            "config_id": self.config_id,
            "requested_model": self.model_name,
            "family": self.family,
            "declared_revision": self.revision,
            "identity_status": "synthetic" if self.is_mock else "unverified",
        }
        if self.capabilities != ("text",):
            result["capabilities"] = list(self.capabilities)
        return result

    def local_fingerprint(self) -> dict:
        # Credential values and even credential references are deliberately excluded.
        result = {**self.identity(), "url": self.url, "protocol": self.protocol,
                  "auth": self.auth, "token_parameter": self.token_parameter}
        # Keep the existing direct-endpoint fingerprint stable.
        if self.gateway != "direct" or self.requests_per_minute is not None:
            result.update(gateway=self.gateway, requests_per_minute=self.effective_rpm)
        if self.thinking is not None:
            result["thinking"] = self.thinking
        if self.reasoning_effort is not None:
            result["reasoning_effort"] = self.reasoning_effort
        if not self.prompt_cache:
            result["prompt_cache"] = False
        if not self.send_system_prompt:
            result["send_system_prompt"] = False
        if self.audio_data_uri:
            result["audio_data_uri"] = True
        if self.container_image:
            # The host port changes every run; the pinned image is what identifies the endpoint.
            result.update(url=None, container_image=self.container_image, container_args=list(self.container_args))
        return result


def load_config(path: Path, selected: list[str] | None = None) -> list[ModelEndpoint]:
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    if data.get("schema_version") != 1:
        raise ValueError("Unsupported model config schema_version")
    entries = data.get("models", [])
    ids = [entry.get("config_id") for entry in entries]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate model config_id")
    if selected and set(selected) - set(ids):
        raise ValueError("Selected model config_id not found")
    models = []
    for entry in entries:
        if selected and entry.get("config_id") not in selected:
            continue
        model = ModelEndpoint(**entry)
        if not SAFE_ID.fullmatch(model.config_id) or not SAFE_ID.fullmatch(
            model.model_name.replace("/", ".").replace(":", ".").replace("@", ".")
        ):
            raise ValueError("Invalid model identifier")
        if model.protocol not in PROTOCOLS:
            raise ValueError(f"Unsupported protocol for {model.config_id}")
        if model.gateway not in GATEWAYS:
            raise ValueError("Unsupported gateway")
        if model.gateway == "magpie" and (problem := magpie_model_error(model.model_name)):
            raise ValueError(f"{model.config_id}: {problem}")
        if model.requests_per_minute is not None and (type(model.requests_per_minute) is not int or not 1 <= model.requests_per_minute <= 60000):
            raise ValueError("requests_per_minute must be an integer between 1 and 60000")
        if type(model.timeout_s) is not int or not 1 <= model.timeout_s <= 3600:
            raise ValueError("timeout_s must be an integer between 1 and 3600")
        if type(model.max_retries) is not int or not 0 <= model.max_retries <= 10:
            raise ValueError("max_retries must be an integer between 0 and 10")
        if type(model.retry_base_delay_s) not in {int, float} or not 0.0 <= float(model.retry_base_delay_s) <= 60.0:
            raise ValueError("retry_base_delay_s must be a number between 0 and 60")
        if type(model.retry_max_delay_s) not in {int, float} or not 0.0 <= float(model.retry_max_delay_s) <= 120.0:
            raise ValueError("retry_max_delay_s must be a number between 0 and 120")
        if type(model.stream) is not bool:
            raise ValueError("stream must be a boolean")
        if model.token_parameter not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("Unsupported token_parameter")
        if model.thinking is not None and (model.thinking not in {"enabled", "disabled"} or model.protocol != "openai_compatible"):
            raise ValueError("thinking must be enabled or disabled and requires openai_compatible")
        if model.reasoning_effort is not None and model.reasoning_effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}:
            raise ValueError(f"Unsupported reasoning_effort for {model.config_id}: {model.reasoning_effort}")
        if model.container_image is not None:
            if not re.fullmatch(r"[A-Za-z0-9._/:-]+@sha256:[0-9a-f]{64}|sha256:[0-9a-f]{64}", model.container_image):
                raise ValueError(f"{model.config_id}: container_image must be pinned by digest")
            if type(model.container_port) is not int or not 1 <= model.container_port <= 65535:
                raise ValueError(f"{model.config_id}: container_port must be a TCP port")
            if model.url:
                raise ValueError(f"{model.config_id}: leave url empty for a container endpoint; it is set at run time")
            model = replace(model, url="http://127.0.0.1:1/v1")  # placeholder, replaced when the container starts
        if not model.is_mock:
            url = urlsplit(model.url)
            local = url.hostname in {"localhost", "127.0.0.1", "::1"}
            if not url.hostname or (url.scheme != "https" and not (url.scheme == "http" and local)):
                raise ValueError(f"{model.config_id}: HTTPS required except for a local service")
            if url.username or url.password or url.query or url.fragment:
                raise ValueError("Credentials, query strings and fragments are forbidden in endpoint URLs")
            if model.auth not in {"bearer", "none"}:
                raise ValueError("auth must be bearer or none")
            if model.auth != "none" and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", model.key_env):
                raise ValueError(f"{model.config_id}: set key_env to an environment variable name")
        models.append(model)
    if not models:
        raise ValueError("Select at least one model")
    if any(model.is_mock for model in models) and not all(model.is_mock for model in models):
        raise ValueError("Synthetic and real models must use separate runs")
    return models


def doctor(models: list[ModelEndpoint], required_capabilities: tuple[str, ...] = ("text",)) -> dict:
    checks = []
    for model in models:
        authenticated = model.is_mock or model.auth == "none" or bool(model.key())
        missing = set(required_capabilities) - set(model.capabilities)
        ready = authenticated and not missing
        checks.append({"config_id": model.config_id, "protocol": model.protocol,
                       "ready": ready, "declared_capabilities": list(model.capabilities),
                       "issue": ("Missing declared capabilities: " + ", ".join(sorted(missing))) if missing else
                                None if authenticated else f"Set environment variable {model.key_env}"})
    return {"ready": all(check["ready"] for check in checks), "network_probed": False,
            "paid_requests": 0, "models": checks}


def load_role_models(path: Path, role: str) -> list[ModelEndpoint]:
    if not SAFE_ID.fullmatch(role):
        raise ValueError("Invalid judge role")
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    selected = data.get("bindings", {}).get("judges", {}).get(role)
    if not isinstance(selected, list) or not selected or any(not isinstance(v, str) for v in selected) or len(set(selected)) != len(selected):
        raise ValueError("Missing or invalid judge role binding")
    return load_config(path, selected)

