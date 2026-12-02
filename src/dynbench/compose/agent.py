"""The ``agent`` interaction of composed tasks: the model works a shell in a pinned image, then its answer is graded.

Composition::

    "interaction": {"type": "agent", "image": {"build": "benchmarks/<id>/env"} | {"image": "<repo>@sha256:..."},
                    "workdir": "/workspace", "files": {"/workspace/repo.tar": "<asset>", ...},
                    "answer_file": "/workspace/answer.txt", "max_steps": 30, "command_timeout": 120}

The container starts with no network and the terminal kind's limits; ``files`` (assets, read-only inputs) are copied
in before the agent's first turn. The agent uses the terminal loop (one bash block per turn, DONE to stop); the prompt
tells it to write its final answer to ``answer_file``. That file's text is the answer every text grader sees (rubric
judge, judge, exact, script ...): a repository Q&A, a report, a computed value.

Sidecar services (simulated business apps: mail, calendar, tickets) are pinned images on the episode's own internal
network, reachable by name::

    "services": [{"name": "mail", "image": {...}, "env": {...}, "command": [...],
                  "health_command": ["curl", "-sf", "http://localhost:8025/health"],
                  "state_command": ["cat", "/data/state.json"]}]

Each runs with capabilities dropped and limits; the agent starts once every ``health_command`` succeeds (120 s at
most). After the episode each ``state_command`` prints the service's state as JSON (records, audit log), which the
``env-state`` grader reads as ``{<service>: <state>}``.

Deliverables (``"deliverables": ["/workspace/out/report.docx", ...]``) are copied out after the episode and rendered
to text in the grader image (docx, xlsx, pptx and text formats; benchmarks/script-grader/office_render.py); that text,
one section per file, is the answer the graders see instead of ``answer_file``.
"""
from __future__ import annotations

import io
import json
import tarfile
import time
from pathlib import Path

from types import SimpleNamespace

from ..benchmarks.base import sha
from ..core.models import ModelResponse
from .assets import content
from ..benchmarks.kinds.terminal import SYSTEM_PROMPT, TerminalTask

ANSWER_NOTE = ("\n\nWhen you are done, write your final answer to {answer_file} (plain text), then reply DONE. "
               "Only that file is graded.")


class AgentRunner(TerminalTask):
    """The terminal loop on an arbitrary image; not a catalog kind of its own."""
    name = "composed-agent"

    def _start(self, ctx, image_id: str, name: str, network: str = "none", platform: str | None = None,
               limits: dict | None = None) -> None:
        # Any image: its own ENTRYPOINT is replaced so the container just waits for the agent's commands.
        limits = limits or self.limits
        self._docker(ctx)("run", "-d", "--name", name, "--label", f"dynbench={self.name}", "--init", "--network", network,
                          "--security-opt=no-new-privileges", "--cpus", str(limits["cpus"]), "--memory", limits["memory"],
                          "--pids-limit", str(limits["pids"]), "--entrypoint", "sleep", image_id, "infinity", timeout=120)


class Services:
    """The sidecar services of one episode, on an internal network named after the episode."""
    health_timeout = 120

    def __init__(self, docker, tag: str, specs: list[tuple[dict, str]]):
        self.docker, self.network, self.containers, self.specs = docker, "dynbench-net-" + tag, {}, specs
        docker("network", "create", "--internal", "--label", "dynbench=composed-services", self.network, timeout=60)
        try:
            for spec, ref in specs:
                name = f"{self.network}-{spec['name']}"
                args = ["run", "-d", "--name", name, "--label", "dynbench=composed-service", "--network", self.network,
                        "--network-alias", spec["name"], "--cap-drop=ALL", "--security-opt=no-new-privileges",
                        "--pids-limit", "256", "--memory", "1g", "--cpus", "1"]
                for key, value in spec.get("env", {}).items():
                    args += ["-e", f"{key}={value}"]
                command = spec.get("command")
                docker(*args, *(["--entrypoint", command[0], ref, *command[1:]] if command else [ref]), timeout=120)
                self.containers[spec["name"]] = name
            for spec, _ in specs:
                if spec.get("health_command"):
                    self._wait(spec)
        except BaseException:
            self.close()
            raise

    def _wait(self, spec: dict) -> None:
        deadline = time.time() + self.health_timeout
        while self.docker("exec", self.containers[spec["name"]], *spec["health_command"], check=False,
                          timeout=30).returncode != 0:
            if time.time() > deadline:
                logs = self.docker("logs", "--tail", "20", self.containers[spec["name"]], check=False, timeout=30)
                raise RuntimeError(f"service {spec['name']} not healthy after {self.health_timeout}s: "
                                   + ((logs.stdout or b"") + (logs.stderr or b"")).decode("utf-8", "replace")[-500:])
            time.sleep(1)

    def state(self) -> dict:
        out = {}
        for spec, _ in self.specs:
            if spec.get("state_command"):
                done = self.docker("exec", self.containers[spec["name"]], *spec["state_command"], timeout=60)
                out[spec["name"]] = json.loads(done.stdout)
        return out

    def close(self) -> None:
        for name in self.containers.values():
            self.docker("rm", "-f", "-v", name, check=False, timeout=60)
        self.docker("network", "rm", self.network, check=False, timeout=60)


class Scripted:
    """A model-free agent for controls: runs the given commands in order, then replies DONE."""

    def __init__(self, commands: list[str]):
        self.adapter, self.replies = self, [f"```bash\n{c}\n```" for c in commands] + ["DONE"]
        self.endpoint = SimpleNamespace(config_id="control", model_name="control")

    def chat(self, messages, spec, tools=None):
        return ModelResponse(self.replies.pop(0), "control", {}, "stop")


def _tar(name: str, data: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo(name)
        info.size, info.mode = len(data), 0o644
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def run(ctx, model, spec, image_ref: str, prompt: str, interaction: dict, files: dict[str, bytes], tag: str,
        images: list[bytes], services: list[tuple[dict, str]]) -> dict:
    runner = AgentRunner()
    runner.command_timeout = int(interaction.get("command_timeout", runner.command_timeout))
    steps = int(interaction.get("max_steps", runner.max_steps))
    answer_file = interaction.get("answer_file", "/workspace/answer.txt")
    workdir = interaction.get("workdir", "/workspace")
    import uuid
    name = "dynbench-agent-" + sha(f"{ctx.stamp}{tag}{uuid.uuid4().hex[:8]}")[:16]
    docker = runner._docker(ctx)
    sidecars = Services(docker, name[len("dynbench-agent-"):], services) if services else None
    network = sidecars.network if sidecars else "none"
    started = time.time()
    try:
        runner._start(ctx, image_ref, name, network=network)
        docker("exec", name, "mkdir", "-p", workdir, str(Path(answer_file).parent))
        for path, data in files.items():
            docker("exec", name, "mkdir", "-p", str(Path(path).parent))
            docker("cp", "-", f"{name}:{Path(path).parent}", input_bytes=_tar(Path(path).name, data))
        system = SYSTEM_PROMPT.format(timeout=runner.command_timeout, steps=steps)
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": content(prompt + ANSWER_NOTE.format(answer_file=answer_file), images)}]
        episode = runner.episode(ctx, model, spec, messages, name, steps)
        read = docker("exec", name, "cat", answer_file, check=False)
        answer = (read.stdout or b"").decode("utf-8", "replace") if read.returncode == 0 else ""
        delivered = {path: _copy_out(docker, name, path) for path in interaction.get("deliverables") or []}
        state = sidecars.state() if sidecars else {}
    finally:
        runner._stop(ctx, name)
        if sidecars:
            sidecars.close()
    environment = {"image": image_ref, "network": "internal" if sidecars else "none", "limits": runner.limits}
    if sidecars:
        environment["services"] = {spec["name"]: ref for spec, ref in services}
    return {**runner.episode_fields(episode), "answer": answer, "answer_file_found": bool(answer.strip()), "state": state,
            "delivered": delivered, "seconds": round(time.time() - started, 2), "environment": environment}


MAX_DELIVERABLE_BYTES = 50 * 1024 * 1024


def _copy_out(docker, name: str, path: str) -> bytes | None:
    """One regular file from the container (None when it is missing, not a file, or exceeds MAX_DELIVERABLE_BYTES)."""
    size_check = docker("exec", name, "stat", "-c", "%s", path, check=False, timeout=30)
    if size_check.returncode == 0:
        try:
            if int((size_check.stdout or b"0").decode().strip()) > MAX_DELIVERABLE_BYTES:
                return None
        except ValueError:
            pass
    done = docker("cp", f"{name}:{path}", "-", check=False, timeout=120)
    if done.returncode != 0 or len(done.stdout) > MAX_DELIVERABLE_BYTES + 1024 * 1024:
        return None
    with tarfile.open(fileobj=io.BytesIO(done.stdout)) as tar:
        member = next(iter(tar.getmembers()), None)
        if member is None or not member.isfile() or member.size > MAX_DELIVERABLE_BYTES:
            return None
        return tar.extractfile(member).read(MAX_DELIVERABLE_BYTES + 1)[:MAX_DELIVERABLE_BYTES]
