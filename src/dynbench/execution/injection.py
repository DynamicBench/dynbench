"""Inject a harness into a task container, health-check it, then run it (M2).

A harness bundle is a Docker image, pinned by digest, that carries everything under
``/opt/dynbench-harness``:

* ``bin/healthcheck`` - exits 0 and prints ``{"name": ..., "version": ...}`` as JSON;
* ``bin/run``         - the agent. It reads ``/task/instruction.md`` and
  ``/opt/dynbench-harness/config.json``, works in the task's working directory and
  reaches the model only through ``OPENAI_BASE_URL`` / ``OPENAI_API_KEY`` /
  ``OPENAI_MODEL``. Whatever it leaves in the container is what gets graded.

Per run the bundle is copied out of its image into the *task* container, the host
writes the config, the health check runs (its failure is a ``harness_error``, never a
model failure) and only then does the agent clock start. Rows record the bundle digest,
the version the health check reported, the config hash and the health-check time.

Credential values go to ``docker exec`` by name through the client's environment, so they
never appear in argv, rows or traces.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping

ROOT_DIR = "/opt/dynbench-harness"
SCHEMA = "dynbench-injected-harness/v1"
_DIGEST = re.compile(r"^[A-Za-z0-9._/:-]+@sha256:[0-9a-f]{64}$|^sha256:[0-9a-f]{64}$")
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,100}\Z")
CREDENTIALS = {"gateway-key", "host-key"}
API_PROTOCOLS = {"openai", "anthropic", "gemini", "dual"}
ENV_NAMES = (
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL",
    "GEMINI_BASE_URL",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "DYNBENCH_MODEL_BASE_URL",
    "DYNBENCH_MODEL_API_KEY",
    "DYNBENCH_MODEL_NAME",
)
_PROTOCOL_ENVS: dict[str, tuple[str, ...]] = {
    "openai": ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL"),
    "anthropic": ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL"),
    "gemini": ("GEMINI_BASE_URL", "GEMINI_API_KEY", "GEMINI_MODEL"),
    "dual": (
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_MODEL",
        "DYNBENCH_MODEL_BASE_URL",
        "DYNBENCH_MODEL_API_KEY",
        "DYNBENCH_MODEL_NAME",
    ),
}


def build_harness_env(api_protocol: str, *, base_url: str, api_key: str, model_name: str) -> dict[str, str]:
    """Map host model/gateway credentials into the env vars declared by ``api_protocol``."""
    if api_protocol not in API_PROTOCOLS:
        raise ValueError(f"api_protocol must be one of {sorted(API_PROTOCOLS)}")
    url = base_url.rstrip("/")
    env: dict[str, str] = {}
    if api_protocol in {"openai", "dual"}:
        env.update({"OPENAI_BASE_URL": url, "OPENAI_API_KEY": api_key, "OPENAI_MODEL": model_name})
    if api_protocol in {"anthropic", "dual"}:
        env.update({"ANTHROPIC_BASE_URL": url, "ANTHROPIC_API_KEY": api_key, "ANTHROPIC_MODEL": model_name})
    if api_protocol == "gemini":
        env.update({"GEMINI_BASE_URL": url, "GEMINI_API_KEY": api_key, "GEMINI_MODEL": model_name})
    if api_protocol == "dual":
        env.update({"DYNBENCH_MODEL_BASE_URL": url, "DYNBENCH_MODEL_API_KEY": api_key, "DYNBENCH_MODEL_NAME": model_name})
    return env


def _sha(data: str | bytes) -> str:
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


@dataclass(frozen=True)
class InjectedHarness:
    harness_id: str
    image: str
    config: dict = field(default_factory=dict)
    max_seconds: int = 1800
    health_timeout: int = 60
    # How the agent reaches the model: a temporary gateway key (default) or, opt-in, the host key.
    credential: str = "gateway-key"
    # Model wire protocol exposed inside the task container: openai (default), anthropic, gemini, or dual.
    api_protocol: str = "openai"

    def __post_init__(self):
        if not _SAFE_ID.fullmatch(self.harness_id):
            raise ValueError("Invalid harness_id")
        if not _DIGEST.fullmatch(self.image):
            raise ValueError("Injected harness image must be pinned by digest")
        if self.credential not in CREDENTIALS:
            raise ValueError(f"credential must be one of {sorted(CREDENTIALS)}")
        if self.api_protocol not in API_PROTOCOLS:
            raise ValueError(f"api_protocol must be one of {sorted(API_PROTOCOLS)}")
        if not isinstance(self.config, dict):
            raise ValueError("config must be an object")
        if not 1 <= int(self.max_seconds) <= 24 * 3600 or not 1 <= int(self.health_timeout) <= 600:
            raise ValueError("max_seconds / health_timeout out of range")

    @classmethod
    def load(cls, path: Path) -> "InjectedHarness":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data.pop("schema", SCHEMA) != SCHEMA:
            raise ValueError(f"harness file must have schema {SCHEMA}")
        data.pop("comment", None)
        return cls(**data)

    @property
    def config_json(self) -> str:
        return json.dumps(self.config, sort_keys=True, separators=(",", ":"))

    @property
    def config_sha256(self) -> str:
        return _sha(self.config_json)

    def describe(self) -> dict:
        return {"harness_id": self.harness_id, "harness_image": self.image, "harness_config_sha256": self.config_sha256,
                "credential": self.credential, "api_protocol": self.api_protocol, "max_seconds": self.max_seconds}


Docker = Callable[..., subprocess.CompletedProcess]


def inject(docker: Docker, harness: InjectedHarness, container: str, instruction: str) -> dict:
    """Copy the bundle and the task instruction into ``container``; return timing and sizes."""
    started = time.time()
    holder = "dynbench-harness-src-" + _sha(f"{container}:{time.time_ns()}")[:12]
    with tempfile.TemporaryDirectory(prefix="dynbench-harness-") as tmp:
        created = docker("create", "--name", holder, harness.image, "true", timeout=300, check=False)
        if created.returncode != 0 and "@sha256:" in harness.image:
            # A locally built bundle has no registry name record; with the containerd image store
            # name@<id> does not resolve but the bare ID (same content hash) does.
            created = docker("create", "--name", holder, harness.image.rsplit("@", 1)[1], "true", timeout=300, check=False)
        if created.returncode != 0:
            raise RuntimeError(f"harness image {harness.image} is not on this Docker host")
        try:
            docker("cp", f"{holder}:{ROOT_DIR}", f"{tmp}/bundle", timeout=600)
        finally:
            docker("rm", "-f", holder, timeout=60, check=False)
        Path(tmp, "bundle").mkdir(exist_ok=True)
        Path(tmp, "bundle", "config.json").write_text(harness.config_json, encoding="utf-8")
        task = Path(tmp, "task")
        task.mkdir()
        (task / "instruction.md").write_text(instruction, encoding="utf-8")
        docker("exec", container, "rm", "-rf", ROOT_DIR, "/task", timeout=60, check=False)
        docker("exec", container, "mkdir", "-p", "/opt", timeout=60)
        docker("cp", f"{tmp}/bundle", f"{container}:{ROOT_DIR}", timeout=600)
        docker("cp", str(task), f"{container}:/task", timeout=60)
    return {"inject_seconds": round(time.time() - started, 2), "instruction_sha256": _sha(instruction)}


def healthcheck(docker: Docker, harness: InjectedHarness, container: str) -> dict:
    started = time.time()
    try:
        done = docker("exec", container, "timeout", str(harness.health_timeout), f"{ROOT_DIR}/bin/healthcheck",
                      timeout=harness.health_timeout + 30, check=False)
        code, out = done.returncode, (done.stdout or b"")
    except subprocess.TimeoutExpired:
        code, out = None, b""
    info = {"health_seconds": round(time.time() - started, 2), "health_exit_code": code, "healthy": False,
            "harness_name": None, "harness_version": None}
    if code == 0:
        try:
            data = json.loads(out.decode("utf-8", "replace").strip().splitlines()[-1])
            if isinstance(data, dict) and isinstance(data.get("version"), str) and data["version"]:
                info.update(healthy=True, harness_name=data.get("name"), harness_version=data["version"])
        except (ValueError, IndexError):
            pass
    return info


def run(docker: Docker, harness: InjectedHarness, container: str, env: Mapping[str, str], workdir: str | None = None) -> dict:
    """Run ``bin/run`` with ``env`` passed by name; values never enter argv or the result."""
    if set(env) - set(ENV_NAMES):
        raise ValueError(f"injected harness env is limited to {ENV_NAMES}")
    names = [a for name in sorted(env) for a in ("-e", name)]
    where = ["-w", workdir] if workdir else []
    started = time.time()
    try:
        done = docker("exec", *names, *where, container, "timeout", "-k", "10", str(harness.max_seconds),
                      f"{ROOT_DIR}/bin/run", timeout=harness.max_seconds + 60, check=False,
                      env={**os.environ, **env})
        code, out = done.returncode, (done.stdout or b"") + (done.stderr or b"")
    except subprocess.TimeoutExpired:
        code, out = None, b""
    text = out.decode("utf-8", "replace")
    for secret in env.values():
        if len(secret) >= 8:
            text = text.replace(secret, "[REDACTED]")
    trace = []
    for line in text.splitlines():
        # The agent may print one JSON object per line prefixed with DYNBENCH_TRACE for its trajectory.
        if line.startswith("DYNBENCH_TRACE "):
            try:
                trace.append(json.loads(line[len("DYNBENCH_TRACE "):]))
            except ValueError:
                continue
    return {"agent_exit_code": code, "agent_timed_out": code in (None, 124, 137),
            "agent_seconds": round(time.time() - started, 2), "agent_output_sha256": _sha(text),
            "agent_output_tail": text[-2000:], "trace": trace}
