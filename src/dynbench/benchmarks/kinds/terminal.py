"""Terminal-Bench tasks: a model drives a shell in the task's own container.

Shape follows Terminal-Bench (laude-institute/terminal-bench, pinned commit):
the task image is built from the upstream Dockerfile, the agent works in it,
then the upstream ``tests/`` are copied to ``/tests`` and run with pytest; the
task is resolved only if every test passes (upstream ``PytestParser`` rules).

Differences from upstream, all recorded in each row:

* the agent container has ``--network none`` (upstream allows egress), so
  pytest comes from pinned wheels copied in at grading time instead of
  ``uv pip install`` from the Internet;
* every ``FROM`` must resolve to a pinned digest before building;
* tests, ``solution.*`` and ``run-tests.sh`` are excluded from the build
  context, so nothing the grader uses is visible to the agent;
* the agent protocol is ours (one bash block per turn, ``DONE`` to stop);
  Terminal-Bench's own agents use tmux keystrokes.

Like upstream, tests run inside the container the agent used, so an agent
that sabotages the interpreter can break grading; that shows up as a test
failure, never as a pass.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from ...core.io import file_digest
from ..base import TRUNCATED, TaskKind, register, run_id, sha
from ..images import context_digest

HIDDEN_FROM_AGENT = ("tests", "solution.sh", "solution.yaml", "run-tests.sh", "task.yaml", "docker-compose.yaml")
PASS_STATUSES = {"PASSED", "XFAIL", "SKIPPED"}
FAIL_STATUSES = {"FAILED", "XPASS", "ERROR"}
SYSTEM_PROMPT = """You are operating a Linux terminal inside a container to complete a task.
Each turn, reply with exactly one fenced ```bash code block containing the next command(s) to run.
Commands run non-interactively with bash in the container's working directory and a {timeout}s time limit;
do not start editors, pagers or other interactive programs. There is no Internet access.
You will see the exit code and the last part of the output.
When the task is complete, reply with the single word DONE and no code block.
You have at most {steps} turns."""


def parse_pytest(output: str) -> dict:
    """Upstream PytestParser semantics: read the ``short test summary info`` section."""
    parts = re.split(r"=+\s*short test summary info\s*=+", output, flags=re.I)
    results = {}
    if len(parts) > 1:
        for line in parts[-1].splitlines():
            fields = line.split(maxsplit=1)
            if len(fields) == 2 and fields[0] in PASS_STATUSES | FAIL_STATUSES:
                name = fields[1].split(" - ")[0].strip().split("::", 1)[-1]
                if name:
                    results[name] = fields[0] in PASS_STATUSES
    return {"tests_run": len(results), "failed_tests": sum(not ok for ok in results.values()),
            "resolved": bool(results) and all(results.values())}


def parse_reply(text: str) -> tuple[str, str | None]:
    blocks = re.findall(r"```(?:bash|sh|shell)?[ \t]*\n(.*?)```", text, re.S)
    if blocks and blocks[-1].strip():
        return "command", blocks[-1].strip()
    if re.search(r"(?m)^\s*\**DONE\**\s*$", text):
        return "done", None
    return "invalid", None


def oracle_commands(path: Path) -> list[str]:
    """solution.yaml: the simple ``- command: ...`` list form used by the selected tasks."""
    commands = [m.group(1).strip() for m in re.finditer(r"(?m)^-\s*command:\s*(.+)$", path.read_text(encoding="utf-8"))]
    if not commands:
        raise ValueError(f"no commands in {path}")
    return commands


def writable_path(ctx, relative: str) -> Path:
    """Catalog paths under ``.local/`` are downloads: they belong in the state directory.

    In a checkout the state directory is ``.local`` and nothing moves; an installed package
    keeps them in the user cache instead of inside site-packages.
    """
    if relative.startswith(".local/"):
        return ctx.state_dir / relative[len(".local/"):]
    return ctx.root / relative


class Docker:
    def __init__(self, docker: str = "docker", run=subprocess.run):
        self.docker, self._run = docker, run

    def __call__(self, *args, timeout: float = 120, check: bool = True, input_bytes: bytes | None = None, env=None):
        extra = {"env": env} if env is not None else {}
        return self._run([self.docker, *args], check=check, capture_output=True, timeout=timeout, input=input_bytes, **extra)


@register
class TerminalTask(TaskKind):
    name = "terminal"
    grader_id = "docker/terminal-bench-pytest/v1"
    environment = "docker-task"
    interactive = True
    harness = "terminal-loop"
    needs_actions = ("shell",)
    max_steps = 100
    command_timeout = 60
    output_tail = 4000
    limits = {"cpus": 2, "memory": "2g", "pids": 256}
    # Prepended to every agent command (a kind whose image needs an environment activated sets it).
    exec_prefix = ""
    # Platform the task images are published for (``linux/amd64`` for SWE-bench); None = native.
    image_platform: str | None = None
    # Under CPU emulation (e.g. amd64 images on Apple Silicon) commands and tests run several times
    # slower; their wall-clock limits are stretched by this factor so slowness is not scored as failure.
    # The limits the model is told stay the same, so the protocol is identical across hosts.
    emulation_timeout_scale = 4

    # ---- platform
    def docker_arch(self, ctx) -> str:
        def probe():
            done = self._docker(ctx)("info", "--format", "{{.Architecture}}", check=False)
            raw = (done.stdout or b"").decode().strip().lower()
            return {"aarch64": "arm64", "x86_64": "amd64"}.get(raw, raw)
        return ctx.cached("docker-arch", probe)

    def emulated(self, ctx, platform: str | None = None) -> bool:
        platform = platform or self.image_platform
        if not platform:
            return False
        return platform.split("/")[1] != self.docker_arch(ctx)

    def scaled(self, ctx, seconds: int, platform: str | None = None) -> int:
        return int(seconds * (int(ctx.options.get("emulation_timeout_scale") or self.emulation_timeout_scale)
                              if self.emulated(ctx, platform) else 1))

    def container_platform(self, ctx, name: str) -> str | None:
        """The platform a container was started with (native and emulated containers can run side by side)."""
        return ctx._cache.get("container-platform:" + name, self.image_platform)

    def platform_fields(self, ctx, platform: str | None = None) -> dict:
        platform = platform or self.image_platform
        if not platform:
            return {}
        return {"image_platform": platform, "docker_arch": self.docker_arch(ctx),
                "emulated": self.emulated(ctx, platform),
                "timeout_scale": self.scaled(ctx, 1, platform)}

    # ---- catalog / preparation
    def check_entry(self, root, entry) -> None:
        super().check_entry(root, entry)
        for key in ("upstream_checkout", "upstream_commit", "base_image_pins", "pytest_wheels"):
            if not entry.get(key):
                raise ValueError(f"{entry['benchmark_id']}: {key} required for terminal tasks")

    def requirements(self, root, entry) -> dict:
        return {"environment": self.environment, "upstream": f"{entry['upstream_repo']}@{entry['upstream_commit']}",
                "base_images": sorted(entry["base_image_pins"].values()), "network": "none",
                "pytest_wheels": sorted(entry["pytest_wheels"])}

    def question(self, payload: dict) -> str:
        return payload["instruction"]

    def leaks(self, record, prompt: str) -> bool:
        # The reference holds only hashes and upstream paths; tests never leave the upstream checkout.
        return "reference" in record.task.payload

    def _docker(self, ctx) -> Docker:
        return ctx.cached("terminal-docker", lambda: Docker(run=ctx.options.get("docker_run", subprocess.run)))

    def _checkout(self, ctx, entry) -> Path:
        path = writable_path(ctx, entry["upstream_checkout"])
        if not path.exists():
            subprocess.run(["git", "clone", "-q", entry["upstream_repo"], str(path)], check=True, timeout=1800)
        head = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        if head != entry["upstream_commit"]:
            subprocess.run(["git", "-C", str(path), "checkout", "-q", entry["upstream_commit"]], check=True, timeout=300)
        return path

    def _pytest_site(self, ctx, entry) -> Path:
        wheels = writable_path(ctx, entry["pytest_wheels_dir"])
        # Download whenever a pinned wheel is missing: a failed earlier download must not leave
        # an empty directory that later runs mistake for a complete one.
        if any(not (wheels / name).exists() for name in entry["pytest_wheels"]):
            wheels.mkdir(parents=True, exist_ok=True)
            subprocess.run([sys.executable, "-m", "pip", "download", "-q", "--only-binary=:all:", "--no-deps", "-d", str(wheels),
                            *[name.split("-py3")[0].replace("-", "==", 1) for name in entry["pytest_wheels"]]],
                           check=True, timeout=600)
        site = ctx.state_dir / "terminal-bench" / ("pytest-site-" + sha(json.dumps(entry["pytest_wheels"], sort_keys=True))[:12])
        if not site.exists():
            staging = Path(tempfile.mkdtemp(prefix="pytest-site-", dir=ctx.state_dir))
            for name, expected in sorted(entry["pytest_wheels"].items()):
                wheel = wheels / name
                if file_digest(wheel) != expected:
                    raise ValueError(f"pytest wheel {name} does not match its pinned sha256")
                with zipfile.ZipFile(wheel) as archive:
                    archive.extractall(staging)
            site.parent.mkdir(parents=True, exist_ok=True)
            staging.rename(site)
        return site

    def _task_dir(self, ctx, entry, record) -> Path:
        checkout = ctx.cached("tb-checkout:" + entry["benchmark_id"], lambda: self._checkout(ctx, entry))
        path = checkout / record.reference["upstream_task"]
        if context_digest(path / "tests") != record.reference["tests_sha256"]:
            raise ValueError(f"{record.task.task_id}: upstream tests do not match the pinned hash")
        return path

    def _build(self, ctx, entry, record) -> dict:
        task_dir = self._task_dir(ctx, entry, record)
        docker = self._docker(ctx)
        with tempfile.TemporaryDirectory(prefix="tb-build-") as tmp:
            build = Path(tmp) / "ctx"
            shutil.copytree(task_dir, build, ignore=lambda d, names: [n for n in names if Path(d) == task_dir and n in HIDDEN_FROM_AGENT])
            dockerfile = build / "Dockerfile"
            lines, bases = [], []
            for line in dockerfile.read_text(encoding="utf-8").splitlines():
                match = re.match(r"(?i)^(\s*FROM\s+(?:--platform=\S+\s+)?)(\S+)(.*)$", line)
                if match:
                    image = entry["base_image_pins"].get(match.group(2), match.group(2))
                    if "@sha256:" not in image:
                        raise ValueError(f"{record.task.task_id}: base image {match.group(2)} is not pinned")
                    bases.append(image)
                    line = match.group(1) + image + match.group(3)
                lines.append(line)
            dockerfile.write_text("\n".join(lines) + "\n", encoding="utf-8")
            digest = context_digest(build)
            tag = f"dynbench-tb/{record.reference['upstream_task'].rsplit('/', 1)[-1]}:{digest[:12]}"
            docker("build", "-q", "-t", tag, str(build), timeout=3600)
        image_id = docker("image", "inspect", "--format={{.Id}}", tag).stdout.decode().strip()
        return {"image": tag, "image_id": image_id, "context_sha256": digest, "base_images": bases}

    def task_image(self, ctx, entry, record) -> dict:
        return ctx.cached(f"tb-image:{entry['benchmark_id']}:{record.task.task_id}", lambda: self._build(ctx, entry, record))

    def prepare(self, ctx, entry, records) -> dict:
        site = self._pytest_site(ctx, entry)
        images, failed = {}, {}
        for r in records:
            # One task image that will not build here must not stop the others from being prepared.
            try:
                images[r.task.task_id] = self.task_image(ctx, entry, r)
            except subprocess.CalledProcessError as error:
                stderr = error.stderr.decode("utf-8", "replace") if isinstance(error.stderr, bytes) else str(error.stderr or "")
                failed[r.task.task_id] = stderr.strip()[-800:] or f"exit {error.returncode}"
        return {"benchmark_id": entry["benchmark_id"], "prepared": not failed, "pytest_site": site.name,
                "images": images, "failed": failed}

    # ---- container lifecycle
    def _start(self, ctx, image_id: str, name: str, network: str = "none", platform: str | None = None,
               limits: dict | None = None) -> None:
        limits = limits or self.limits
        chosen = platform or self.image_platform
        ctx._cache["container-platform:" + name] = chosen
        platform = ["--platform", chosen] if chosen else []
        self._docker(ctx)("run", "-d", *platform, "--name", name, "--label", f"dynbench={self.name}", "--init", "--network", network,
                          "--security-opt=no-new-privileges", "--cpus", str(limits["cpus"]), "--memory", limits["memory"],
                          "--pids-limit", str(limits["pids"]), image_id, "sleep", "infinity", timeout=120)

    def _exec(self, ctx, name: str, command: str, timeout: int) -> dict:
        started = time.time()
        try:
            done = self._docker(ctx)("exec", name, "timeout", "-k", "5", str(timeout), "bash", "-c", self.exec_prefix + command,
                                     timeout=timeout + 30, check=False)
            code, out = done.returncode, (done.stdout or b"") + (done.stderr or b"")
        except subprocess.TimeoutExpired:
            code, out = None, b""
        return {"exit_code": code, "timed_out": code in (None, 124, 137), "output": out.decode("utf-8", "replace"),
                "seconds": round(time.time() - started, 2)}

    def _stop(self, ctx, name: str) -> None:
        self._docker(ctx)("rm", "-f", "-v", name, timeout=60, check=False)

    def _grade_container(self, ctx, entry, record, name: str) -> dict:
        docker = self._docker(ctx)
        task_dir = self._task_dir(ctx, entry, record)
        site = self._pytest_site(ctx, entry)
        # The agent had root in this container: drop anything it may have planted where the tests go.
        docker("exec", name, "rm", "-rf", "/tests", "/opt/dynbench-pytest", check=False)
        docker("cp", str(task_dir / "tests"), f"{name}:/tests")
        docker("cp", str(site), f"{name}:/opt/dynbench-pytest")
        limit = int(record.reference.get("max_test_timeout_sec") or 180)
        started = time.time()
        try:
            done = docker("exec", "-e", "TEST_DIR=/tests", "-e", "PYTHONPATH=/opt/dynbench-pytest",
                          "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", name, "timeout", "-k", "5", str(limit),
                          "python3", "-s", "-m", "pytest", "/tests/test_outputs.py", "-rA", "-p", "no:cacheprovider",
                          "--rootdir=/tests", "--confcutdir=/tests", timeout=limit + 60, check=False)
            output, code = (done.stdout or b"").decode("utf-8", "replace"), done.returncode
        except subprocess.TimeoutExpired:
            output, code = "", None
        parsed = parse_pytest(output)
        return {"grader_status": "completed" if code is not None else "grader_timeout",
                "grader_executed_in_docker": code is not None, "grader_exit_code": code,
                "grader_seconds": round(time.time() - started, 2), "grader_output_sha256": sha(output),
                "tests_run": parsed["tests_run"], "failed_tests": parsed["failed_tests"],
                "grader_network": "none", "passed": parsed["resolved"] if code is not None else None}

    def _environment(self, info: dict, ctx=None) -> dict:
        return {**(self.platform_fields(ctx) if ctx is not None else {}), "task_image": info["image"], "task_image_id": info["image_id"],
                "task_context_sha256": info["context_sha256"], "base_images": info["base_images"],
                "network": "none", "limits": info.get("limits") or self.limits}

    def resolve_max_steps(self, ctx, entry: dict | None = None) -> int:
        """Resolve step budget: ctx.options['max_steps'] > DYNBENCH_MAX_STEPS > entry max_steps > class default."""
        opt = ctx.options.get("max_steps") if hasattr(ctx, "options") and isinstance(ctx.options, dict) else None
        if opt is not None:
            val = int(opt)
            if val < 1:
                raise ValueError(f"max_steps must be >= 1, got {val}")
            return val
        env_raw = (os.environ.get("DYNBENCH_MAX_STEPS") or "").strip()
        if env_raw:
            try:
                val = int(env_raw)
            except ValueError as exc:
                raise ValueError(f"DYNBENCH_MAX_STEPS must be a positive integer, got {env_raw!r}") from exc
            if val < 1:
                raise ValueError(f"DYNBENCH_MAX_STEPS must be >= 1, got {val}")
            return val
        if isinstance(entry, dict):
            harbor_spec = entry.get("harbor") if isinstance(entry.get("harbor"), dict) else None
            entry_steps = entry.get("max_steps")
            if entry_steps is None and harbor_spec is not None:
                entry_steps = harbor_spec.get("max_steps")
            if entry_steps is not None:
                val = int(entry_steps)
                if val < 1:
                    raise ValueError(f"entry max_steps must be >= 1, got {val}")
                return val
        return int(self.max_steps)

    # ---- model episode
    def run_task(self, ctx, entry, record, model) -> dict:
        if ctx.options.get("harness") is not None:
            return self.run_injected(ctx, entry, record, model)
        info = self.task_image(ctx, entry, record)
        steps = self.resolve_max_steps(ctx, entry)
        spec = self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model))
        system = SYSTEM_PROMPT.format(timeout=self.command_timeout, steps=steps)
        instruction = self.question(record.task.payload)
        row = self.base_row(ctx, entry, record, model, spec, system + "\n" + instruction)
        row.update(environment=self._environment(info, ctx), max_steps=steps, agent_protocol="bash-block-per-turn/v1")
        messages = [{"role": "system", "content": system}, {"role": "user", "content": instruction}]
        import uuid
        name = "dynbench-tb-" + sha(run_id(ctx.stamp, model.endpoint.config_id, record.task.task_id, uuid.uuid4().hex[:8]))[:16]
        started = time.time()
        self._start(ctx, info["image_id"], name, platform=info.get("platform"), limits=info.get("limits"))
        try:
            episode = self.episode(ctx, model, spec, messages, name, steps)
            fields = self.episode_fields(episode)
            if fields["status"] == "model_error":
                grading = {
                    "grader_status": "abstained",
                    "grader_executed_in_docker": False,
                    "grader_exit_code": None,
                    "grader_seconds": 0.0,
                    "grader_network": "none",
                    "passed": None,
                }
            else:
                grading = self._grade_container(ctx, entry, record, name)
        finally:
            self._stop(ctx, name)
        passed = grading["passed"] if grading["grader_executed_in_docker"] and fields["status"] != "model_error" else None
        if passed is None and grading.get("passed") is not None:
            grading = {**grading, "passed": None}
        row.update(fields, latency_s=round(time.time() - started, 2), grading=grading, passed=passed)
        return row

    # ---- injected harness (M2)
    def harness_access(self, ctx, model) -> tuple[str, dict]:
        """(task container network, env for the agent). Gateway keys come from ``ctx.options["harness_gateway"]``."""
        from ...execution import injection
        harness = ctx.options["harness"]
        endpoint = model.endpoint
        api_proto = getattr(harness, "api_protocol", "openai")
        if harness.credential == "gateway-key":
            gateway = ctx.options.get("harness_gateway")
            if not gateway:
                raise ValueError("credential gateway-key needs a gateway (--gateway); or set credential host-key")
            return gateway["network"], injection.build_harness_env(
                api_proto, base_url=gateway["base_url"], api_key=gateway["key"], model_name=endpoint.model_name
            )
        ep_proto = str(getattr(endpoint, "protocol", "openai_compatible") or "openai_compatible")
        compatible = {
            "openai": {"openai_compatible", "openai", "openai_responses"},
            "anthropic": {"anthropic", "anthropic_messages", "openai_compatible"},
            "gemini": {"gemini", "google", "openai_compatible"},
            "dual": {"openai_compatible", "openai", "openai_responses", "anthropic", "anthropic_messages", "gemini", "google"},
        }
        if ep_proto not in compatible.get(api_proto, set()):
            raise ValueError(f"injected harness api_protocol={api_proto!r} is incompatible with model protocol={ep_proto!r}")
        return "bridge", injection.build_harness_env(
            api_proto, base_url=endpoint.url, api_key=endpoint.key(), model_name=endpoint.model_name
        )

    def agent_workdir(self, record) -> str | None:
        return None

    def before_agent(self, ctx, entry, record, name: str):
        """State a kind needs from the container before the agent touches it (swe-patch: start commit)."""
        return None

    def collect_submission(self, ctx, entry, record, name: str, state):
        """Hook for kinds whose submission is read out of the container (swe-patch); None here."""
        return None

    def grade_injected(self, ctx, entry, record, name: str, submission) -> dict:
        return self._grade_container(ctx, entry, record, name)

    def injected_scored(self, grading: dict, submission) -> bool:
        return bool(grading.get("grader_executed_in_docker"))

    def run_injected(self, ctx, entry, record, model) -> dict:
        from ...execution import injection
        harness = ctx.options["harness"]
        info = self.task_image(ctx, entry, record)
        instruction = self.injected_instruction(ctx, entry, record)
        spec = self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model))
        row = self.base_row(ctx, entry, record, model, spec, instruction)
        network, env = self.harness_access(ctx, model)
        environment = {**self._environment(info, ctx), "network": network}
        row.update(environment=environment, agent_protocol=injection.SCHEMA, harness=harness.describe())
        import uuid
        name = "dynbench-inj-" + sha(run_id(ctx.stamp, model.endpoint.config_id, record.task.task_id, uuid.uuid4().hex[:8]))[:16]
        started = time.time()
        self._start(ctx, info["image_id"], name, network=network, platform=info.get("platform"), limits=info.get("limits"))
        grading, agent, health, submission, trace, cut = None, None, {}, None, [], False
        try:
            docker = self._docker(ctx)
            placed = injection.inject(docker, harness, name, instruction)
            health = injection.healthcheck(docker, harness, name)
            if health["healthy"]:
                # The agent clock starts only after a passing health check.
                state = self.before_agent(ctx, entry, record, name)
                agent = injection.run(docker, harness, name, env, self.agent_workdir(record))
                trace = agent.pop("trace")
                # Same rule as the built-in loop: a model call that failed before the agent acted (endpoint unreachable,
                # refused, throttled) says nothing about the model, so the row is unscored, never a failure; --resume retries it.
                cut = any(s.get("status") == "model_error" for s in trace) and not any(
                    s.get("action") in ("command", "done") for s in trace)
                if cut:
                    grading = {
                        "grader_status": "abstained",
                        "grader_executed_in_docker": False,
                        "grader_exit_code": None,
                        "grader_seconds": 0.0,
                        "grader_network": "none",
                        "passed": None,
                    }
                else:
                    submission = self.collect_submission(ctx, entry, record, name, state)
                    if network != "none":
                        # The agent is done: cut the container off before the tests run.
                        docker("network", "disconnect", "-f", network, name, check=False)
                    grading = self.grade_injected(ctx, entry, record, name, submission)
        finally:
            self._stop(ctx, name)
        row["harness"].update(placed, **health)
        if not health.get("healthy"):
            row.update(status="harness_error", passed=None, latency_s=round(time.time() - started, 2),
                       harness_error={"phase": "healthcheck", "exit_code": health.get("health_exit_code")})
            return row
        passed = None if cut else (grading["passed"] if self.injected_scored(grading, submission) else None)
        if passed is None and isinstance(grading, dict) and grading.get("passed") is not None:
            grading = {**grading, "passed": None}
        row.update(status="model_error" if cut else "agent_episode",
                   finish_reason="timeout" if agent["agent_timed_out"] else "exited",
                   agent=agent, trace=trace, agent_steps=len(trace), grading=grading,
                   latency_s=round(time.time() - started, 2), passed=passed)
        return row

    def injected_instruction(self, ctx, entry, record) -> str:
        return self.question(record.task.payload)

    def episode(self, ctx, model, spec, messages: list, name: str, steps: int) -> dict:
        """One bash block per turn in container ``name`` until DONE, a model error or ``steps`` turns."""
        from ...adapters.models.api import ModelError
        trace, usage, returned, served, final, cached = [], {}, set(), set(), "max_steps", 0
        for step in range(steps):
            try:
                response = model.adapter.chat(messages, spec)
            except ModelError as error:
                trace.append({"step": step, "status": error.status})
                final = "model_error"
                break
            returned.add(response.returned_model)
            served.add(response.served_model or response.returned_model)
            cached += bool(getattr(response, "cache_hit", False))
            for key, value in (response.usage or {}).items():
                usage[key] = usage.get(key, 0) + (value or 0)
            kind, command = parse_reply(response.text)
            entry_step = {"step": step, "finish_reason": response.finish_reason, "response_sha256": sha(response.text),
                          "action": kind, "truncated": response.finish_reason in TRUNCATED}
            messages.append({"role": "assistant", "content": response.text})
            if kind == "done":
                trace.append(entry_step)
                final = "done"
                break
            if kind == "invalid":
                feedback = ("Your reply was cut off before a command; keep it shorter." if entry_step["truncated"]
                            else "Reply with exactly one ```bash code block, or DONE.")
            else:
                result = self._exec(ctx, name, command,
                                    self.scaled(ctx, self.command_timeout, self.container_platform(ctx, name)))
                entry_step.update(command_sha256=sha(command), exit_code=result["exit_code"],
                                  timed_out=result["timed_out"], output_chars=len(result["output"]),
                                  seconds=result["seconds"])
                tail = result["output"][-self.output_tail:]
                feedback = f"exit_code: {result['exit_code']}{' (timed out)' if result['timed_out'] else ''}\noutput:\n{tail}"
            trace.append(entry_step)
            messages.append({"role": "user", "content": feedback})
        return {"trace": trace, "usage": usage, "returned": returned, "served": served, "final": final,
                "cached_turns": cached}

    @staticmethod
    def episode_fields(episode: dict) -> dict:
        trace, returned, served, final = episode["trace"], episode["returned"], episode["served"], episode["final"]
        truncated = sum(s.get("truncated") is True for s in trace)
        return {"status": "model_error" if final == "model_error" else "agent_episode",
                "returned_model": sorted(returned)[0] if len(returned) == 1 else (sorted(returned) or None),
                "served_model": sorted(served)[0] if len(served) == 1 else (sorted(served) or None),
                "finish_reason": final, "usage": episode["usage"], "output_truncated": truncated > 0,
                "truncated_turns": truncated, "agent_steps": len(trace),
                "commands_run": sum(s.get("action") == "command" for s in trace),
                "cached_turns": episode.get("cached_turns", 0),
                "response_sha256": sha(json.dumps([s.get("response_sha256") for s in trace])), "trace": trace}

    def grade(self, ctx, entry, record, text, *, model=None) -> dict:
        raise NotImplementedError("terminal tasks are graded on the container, not on text")

    # ---- controls
    def _control(self, ctx, entry, record, control: str) -> dict:
        info = self.task_image(ctx, entry, record)
        name = "dynbench-tb-" + sha(run_id(ctx.stamp, control, record.task.task_id))[:16]
        self._start(ctx, info["image_id"], name, platform=info.get("platform"), limits=info.get("limits"))
        oracle = None
        try:
            if control == "oracle":
                task_dir = self._task_dir(ctx, entry, record)
                solution = task_dir / record.reference["solution_file"]
                commands = ([f"bash /oracle/{solution.name}"] if solution.suffix == ".sh" else oracle_commands(solution))
                self._docker(ctx)("exec", name, "mkdir", "-p", "/oracle")
                self._docker(ctx)("cp", str(solution), f"{name}:/oracle/{solution.name}")
                results = [self._exec(ctx, name, c, 600) for c in commands]
                oracle = {"commands": len(commands), "exit_codes": [r["exit_code"] for r in results],
                          "solution_sha256": file_digest(solution)}
            grading = self._grade_container(ctx, entry, record, name)
        finally:
            self._stop(ctx, name)
        expected = control == "oracle"
        return {"control": control, "task_id": record.task.task_id, "expected_pass": expected,
                "observed_pass": grading["passed"], "ok": grading["passed"] is expected and grading["grader_executed_in_docker"],
                "oracle": oracle, "environment": self._environment(info, ctx), **{k: v for k, v in grading.items() if k != "passed"}}

    def controls(self, ctx, entry, records) -> list[dict]:
        rows = []
        for record in records:
            rows.append(self._control(ctx, entry, record, "no_op"))
            rows.append(self._control(ctx, entry, record, "oracle"))
        return rows
