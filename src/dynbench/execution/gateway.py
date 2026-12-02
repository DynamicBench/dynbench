"""Short-lived magpie gateway keys for one run.

The host issues a key held to the run's exact ``provider/model`` ids, a TTL and
optionally a token or cost budget, hands only that key to the model client or
harness container, and revokes it when the run ends. Real provider credentials
stay inside the gateway. Key secrets never enter logs, records or reprs.
"""
from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Iterator, Sequence

from ..core.config import magpie_model_error

KEY_PREFIX = "sk-magpie-"
_TTL = re.compile(r"([1-9][0-9]*)(m|h)\Z")
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_SAFE_KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
MAX_TTL_MINUTES = 30 * 24 * 60


@dataclass(frozen=True)
class GatewayKey:
    key_id: str
    name: str
    expires: str
    models: tuple[str, ...]
    limit: dict | None
    secret: str = field(repr=False)

    def public(self) -> dict:
        """What a run record may keep about the key."""
        return {"key_id": self.key_id, "name": self.name, "expires": self.expires,
                "models": list(self.models), "limit": self.limit}


def ttl_minutes(ttl: str) -> int:
    match = _TTL.fullmatch(ttl)
    if not match:
        raise ValueError("ttl must look like 30m or 2h")
    minutes = int(match[1]) * (60 if match[2] == "h" else 1)
    if not 1 <= minutes <= MAX_TTL_MINUTES:
        raise ValueError("ttl must be between 1m and 30 days")
    return minutes


class MagpieGateway:
    """Drive ``magpie gateway-key`` through a fixed command prefix.

    ``command`` is how to reach the pinned binary, e.g. ``("magpie",)`` or
    ``("docker", "exec", "<container>", "/magpie")``.
    """

    def __init__(self, command: Sequence[str] = ("magpie",), run: Callable | None = None, timeout: int = 60):
        if not command:
            raise ValueError("magpie command is empty")
        self.command = tuple(command)
        self._run = run or subprocess.run
        self.timeout = timeout

    def _call(self, args: list[str]) -> str:
        try:
            completed = self._run([*self.command, "gateway-key", *args], check=False, capture_output=True,
                                  text=True, timeout=self.timeout)
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError(f"magpie gateway-key {args[0]} could not run") from None
        if completed.returncode != 0:
            # stderr may echo arguments; keep only the subcommand name.
            raise RuntimeError(f"magpie gateway-key {args[0]} failed with exit code {completed.returncode}")
        return completed.stdout

    def issue(self, models: Sequence[str], *, ttl: str = "1h", name: str = "dynbench-run",
              tokens: int | None = None, cost_usd: float | None = None) -> GatewayKey:
        models = tuple(models)
        if not models or len(set(models)) != len(models):
            raise ValueError("a temporary key needs distinct provider/model ids")
        for model in models:
            problem = "a key may not cover a whole provider" if model.endswith("/*") else magpie_model_error(model)
            if problem:
                raise ValueError(f"{model}: {problem}")
        if not _SAFE_NAME.fullmatch(name):
            raise ValueError("Invalid key name")
        ttl_minutes(ttl)
        args = ["issue", "--ttl", ttl, "--name", name, "--models", ",".join(models), "--json"]
        if tokens is not None:
            if type(tokens) is not int or tokens < 1:
                raise ValueError("tokens must be a positive integer")
            args += ["--tokens", str(tokens)]
        if cost_usd is not None:
            if isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float)) or cost_usd <= 0:
                raise ValueError("cost_usd must be positive")
            args += ["--cost", repr(float(cost_usd))]
        try:
            data = json.loads(self._call(args))
            key = GatewayKey(data["id"], data.get("name", name), data["expires"], tuple(data.get("models") or ()),
                             data.get("limit"), data["key"])
        except (ValueError, KeyError, TypeError):
            raise RuntimeError("magpie gateway-key issue printed no key record") from None
        if not isinstance(key.secret, str) or not key.secret.startswith(KEY_PREFIX) or not _SAFE_KEY_ID.fullmatch(str(key.key_id)):
            raise RuntimeError("magpie gateway-key issue printed an unexpected key record")
        if set(key.models) != set(models):
            # A key that may use more than asked would let a run reach other models.
            self.revoke(key.key_id)
            raise RuntimeError("issued key is not held to exactly the requested models")
        return key

    def revoke(self, key_id: str) -> None:
        if not _SAFE_KEY_ID.fullmatch(key_id):
            raise ValueError("Invalid key id")
        self._call(["remove", key_id])

    @contextmanager
    def temporary_key(self, models: Sequence[str], **options) -> Iterator[GatewayKey]:
        key = self.issue(models, **options)
        try:
            yield key
        finally:
            self.revoke(key.key_id)


def probe_key(base_url: str, secret: str, *, timeout: int = 10) -> int:
    """HTTP status of ``GET {base_url}/models`` with this key; 401/403 once it is revoked."""
    request = urllib.request.Request(base_url.rstrip("/") + "/models", headers={"Authorization": f"Bearer {secret}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as error:
        error.close()
        return error.code


def harness_env(base_url: str, key: GatewayKey, protocol: str = "openai") -> dict[str, str]:
    """Environment a harness container gets instead of provider credentials."""
    if protocol == "openai":
        return {"OPENAI_BASE_URL": base_url.rstrip("/"), "OPENAI_API_KEY": key.secret}
    if protocol == "anthropic":
        return {"ANTHROPIC_BASE_URL": base_url.rstrip("/").removesuffix("/v1"), "ANTHROPIC_API_KEY": key.secret}
    raise ValueError("protocol must be openai or anthropic")


@dataclass(frozen=True)
class GatewayConfig:
    """Local, uncommitted description of how this host reaches its magpie gateway."""

    command: tuple[str, ...]
    host_base_url: str
    # The address a harness container uses (on the gateway-only network); "" if none.
    container_base_url: str = ""
    # Models a harness run may use; API runs use their endpoints' model names instead.
    models: tuple[str, ...] = ()
    ttl: str = "1h"
    tokens: int | None = None
    cost_usd: float | None = None
    protocol: str = "openai"
    name: str = "dynbench-run"

    @classmethod
    def load(cls, path) -> "GatewayConfig":
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or data.pop("gateway", None) != "magpie":
            raise ValueError("gateway config must say \"gateway\": \"magpie\"")
        data.pop("comment", None)
        for name in ("command", "models"):
            if name in data:
                data[name] = tuple(data[name])
        config = cls(**data)
        ttl_minutes(config.ttl)
        if config.protocol not in {"openai", "anthropic"}:
            raise ValueError("protocol must be openai or anthropic")
        return config

    def gateway(self, run: Callable | None = None) -> MagpieGateway:
        return MagpieGateway(self.command, run=run)

    @contextmanager
    def run_key(self, models: Sequence[str] = (), run: Callable | None = None) -> Iterator[GatewayKey]:
        """A key for one run: issued here, revoked on exit, then checked dead."""
        gateway = self.gateway(run)
        key = gateway.issue(models or self.models, ttl=self.ttl, name=self.name, tokens=self.tokens,
                            cost_usd=self.cost_usd)
        try:
            yield key
        finally:
            gateway.revoke(key.key_id)


def revoked(config: GatewayConfig, key: GatewayKey) -> bool:
    """Whether the gateway now refuses the key (it must, once the run ends)."""
    try:
        return probe_key(config.host_base_url, key.secret) in {401, 403}
    except OSError:
        return False
