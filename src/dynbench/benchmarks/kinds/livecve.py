"""``livecve``: LiveCVEBench CVE vulnerability reproduction and remediation tasks.

Runs official Terminal-Bench-v1-structured CVE tasks from ``livecvebench/LiveCVEBench-Preview``
(``tasks/LiveCVEBench-verified/``) inside digest-pinned ``--network none`` Docker containers.

Zero-leak isolation & offline grading contract:
* Each task container starts from its digest-pinned upstream image (``ghcr.io/fghccv/<cve>@sha256:...``)
  with ``--network none``; ``tests/`` and ``solution.sh`` never enter the container during the agent episode.
* If ``docker-compose.yaml`` defines a background service command (e.g. ``apache2-foreground``,
  ``php -S ...``, ``/entrypoint.sh``), the container starts it alongside ``sleep infinity`` so the
  vulnerable service is live on localhost before Turn 1.
* After the agent finishes, ``/tests`` and a SHA-256-pinned offline pure-Python ``pytest`` + ``requests``
  wheelhouse are copied into the container and executed with ``--network none``.
* Controls verify both ``noop`` (unpatched container fails ``test_vuln.py`` -> ``passed: False``) and
  ``oracle`` (upstream ``solution.sh`` passes all ``test_func.py`` + ``test_vuln.py`` -> ``passed: True``).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from ...compose.assets import _opener
from ...core.io import file_digest
from ..base import register, sha
from .harbor import GIT, fetch_task
from .terminal import TerminalTask, parse_pytest, writable_path

DIGEST_RE = re.compile(r".+@sha256:[0-9a-f]{64}")
SAFE_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SLEEP_ONLY_RE = re.compile(r"^\s*(?:sh\s+-c\s+['\"]?)?sleep\s+infinity['\"]?(?:\s*;\s*tail\s+-f\s+/dev/null)?\s*$")


def _is_sleep_only(cmd) -> bool:
    if not cmd:
        return True
    if isinstance(cmd, list):
        joined = " ".join(str(x) for x in cmd)
    else:
        joined = str(cmd)
    return bool(SLEEP_ONLY_RE.fullmatch(joined.strip()))


def _shell_command(cmd) -> str:
    if isinstance(cmd, list):
        return " ".join(shlex.quote(str(x)) for x in cmd)
    return str(cmd)


def _download_wheel(name: str, dest: Path, expected_sha256: str) -> None:
    """Download one pinned wheel directly from PyPI JSON API (works without pip in uv venvs)."""
    pkg, ver = name.split("-py3", 1)[0].rsplit("-", 1)
    pkg_norm = pkg.replace("_", "-")
    api_url = f"https://pypi.org/pypi/{pkg_norm}/{ver}/json"
    opener = _opener()
    meta_req = urllib.request.Request(api_url, headers={"User-Agent": "dynbench-livecve"})
    with opener.open(meta_req, timeout=60) as resp:
        meta = json.loads(resp.read().decode("utf-8"))
    url = next((item["url"] for item in meta.get("urls") or [] if item.get("filename") == name), None)
    if not url:
        raise ValueError(f"PyPI release {pkg_norm}=={ver} has no wheel named {name}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=str(dest.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "dynbench-livecve"})
        with opener.open(req, timeout=180) as resp, tmp.open("wb") as out:
            while chunk := resp.read(1 << 20):
                out.write(chunk)
        if file_digest(tmp) != expected_sha256:
            raise ValueError(f"wheel {name}: downloaded sha256 does not match pinned {expected_sha256}")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


@register
class LiveCVETask(TerminalTask):
    name = "livecve"
    grader_id = "docker/livecve-pytest/v1"
    environment = "docker-task"
    interactive = True
    harness = "terminal-loop"
    needs_actions = ("shell",)
    max_steps = 25
    command_timeout = 90
    limits = {"cpus": 2, "memory": "4g", "pids": 512}

    def check_entry(self, root, entry) -> None:
        if not entry.get("tasks"):
            raise ValueError(f"{entry['benchmark_id']}: tasks file required")
        spec = entry.get("livecve") or {}
        dataset = str(spec.get("dataset", ""))
        if not GIT.fullmatch(dataset) or not re.fullmatch(r"[0-9a-f]{40}", str(spec.get("revision", ""))):
            raise ValueError(f"{entry['benchmark_id']}: livecve needs dataset git+https://<repo> and a 40-hex revision")
        if not spec.get("pytest_wheels_dir") or not isinstance(spec.get("pytest_wheels"), dict) or not spec["pytest_wheels"]:
            raise ValueError(f"{entry['benchmark_id']}: livecve needs pytest_wheels_dir and pinned pytest_wheels")
        for wname, whash in spec["pytest_wheels"].items():
            if not re.fullmatch(r"[0-9a-f]{64}", str(whash)):
                raise ValueError(f"{entry['benchmark_id']}: wheel {wname!r} needs a 64-hex sha256")

    def requirements(self, root, entry) -> dict:
        spec = entry["livecve"]
        return {
            "environment": self.environment,
            "dataset": f"{spec['dataset']}@{spec['revision']}",
            "network": spec.get("agent_network", "none"),
            "pytest_wheels": sorted(spec["pytest_wheels"]),
        }

    def question(self, payload: dict) -> str:
        return str(payload.get("instruction") or "")

    def leaks(self, record, prompt: str) -> bool:
        return "reference" in record.task.payload

    def _task_dir(self, ctx, entry, record) -> Path:
        spec = entry["livecve"]
        ref = record.reference
        return ctx.cached(
            f"livecve-task:{ref['task_path']}:{ref['tree_sha256']}",
            lambda: fetch_task(ctx.state_dir, spec["dataset"], spec["revision"], ref["task_path"], ref["tree_sha256"]),
        )

    def _pytest_site(self, ctx, entry) -> Path:
        spec = entry["livecve"]
        wheels_dir = writable_path(ctx, spec["pytest_wheels_dir"])
        wheels = spec["pytest_wheels"]
        for name, expected in sorted(wheels.items()):
            wpath = wheels_dir / name
            if not wpath.is_file() or file_digest(wpath) != expected:
                _download_wheel(name, wpath, expected)
        site = ctx.state_dir / "livecve" / ("pytest-site-" + sha(json.dumps(wheels, sort_keys=True))[:12])
        if not site.exists():
            staging = Path(tempfile.mkdtemp(prefix="livecve-site-", dir=ctx.state_dir))
            try:
                for name, expected in sorted(wheels.items()):
                    wpath = wheels_dir / name
                    if file_digest(wpath) != expected:
                        raise ValueError(f"wheel {name} does not match pinned sha256")
                    with zipfile.ZipFile(wpath) as archive:
                        archive.extractall(staging)
                site.parent.mkdir(parents=True, exist_ok=True)
                staging.rename(site)
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
        return site

    def _build(self, ctx, entry, record) -> dict:
        ref = record.reference
        image = str(ref.get("image_ref") or "")
        if not DIGEST_RE.fullmatch(image):
            raise ValueError(f"{record.task.task_id}: image_ref {image!r} must be pinned by @sha256 digest")
        docker = self._docker(ctx)
        if docker("image", "inspect", image, check=False).returncode != 0:
            docker("pull", image, timeout=3600)
        image_id = docker("image", "inspect", "--format={{.Id}}", image).stdout.decode().strip()
        info = {
            "image": image,
            "image_id": image_id,
            "context_sha256": None,
            "base_images": [image],
            "service_command": ref.get("service_command"),
            "service_env": dict(ref.get("service_env") or {}),
        }
        ctx._cache["livecve-info:" + image_id] = info
        return info

    def task_image(self, ctx, entry, record) -> dict:
        return ctx.cached(
            f"livecve-image:{entry['benchmark_id']}:{record.task.task_id}",
            lambda: self._build(ctx, entry, record),
        )

    def prepare(self, ctx, entry, records) -> dict:
        site = self._pytest_site(ctx, entry)
        images, failed = {}, {}
        for r in records:
            try:
                images[r.task.task_id] = self.task_image(ctx, entry, r)
            except Exception as error:
                failed[r.task.task_id] = f"{type(error).__name__}: {str(error)[-600:]}"
        return {
            "benchmark_id": entry["benchmark_id"],
            "prepared": not failed,
            "pytest_site": site.name,
            "images": images,
            "failed": failed,
        }

    def _start(self, ctx, image_id: str, name: str, network: str = "none", platform: str | None = None,
               limits: dict | None = None) -> None:
        limits = limits or self.limits
        chosen = platform or self.image_platform
        ctx._cache["container-platform:" + name] = chosen
        plat_args = ["--platform", chosen] if chosen else []
        info = ctx._cache.get("livecve-info:" + image_id) or {}
        env_args: list[str] = []
        for k, v in sorted((info.get("service_env") or {}).items()):
            if SAFE_ENV_KEY.fullmatch(str(k)):
                env_args.extend(["-e", f"{k}={v}"])
        svc_cmd = info.get("service_command")
        if _is_sleep_only(svc_cmd):
            entry_cmd = ["--entrypoint", "sleep", image_id, "infinity"]
        else:
            raw = _shell_command(svc_cmd)
            # Launch the task's background service (e.g. apache2-foreground, php -S, /entrypoint.sh)
            # while keeping the container alive with sleep infinity.
            wrapped = f"({raw}) >/tmp/.dynbench-svc.log 2>&1 & exec sleep infinity"
            entry_cmd = ["--entrypoint", "/bin/sh", image_id, "-c", wrapped]
        self._docker(ctx)(
            "run", "-d", *plat_args, "--name", name, "--label", f"dynbench={self.name}",
            "--init", "--network", network, "--security-opt=no-new-privileges",
            "--cpus", str(limits["cpus"]), "--memory", limits["memory"],
            "--pids-limit", str(limits["pids"]), *env_args, *entry_cmd,
            timeout=120,
        )
        if not _is_sleep_only(svc_cmd):
            # Give local web/app daemons a moment to bind localhost ports before Turn 1.
            time.sleep(3.0)

    def _grade_container(self, ctx, entry, record, name: str) -> dict:
        docker = self._docker(ctx)
        task_dir = self._task_dir(ctx, entry, record)
        site = self._pytest_site(ctx, entry)
        docker("exec", name, "rm", "-rf", "/tests", "/opt/dynbench-livecve-site", check=False)
        docker("cp", str(task_dir / "tests"), f"{name}:/tests")
        docker("cp", str(site), f"{name}:/opt/dynbench-livecve-site")

        test_env = dict(record.reference.get("test_env") or {})
        env_args = [
            "-e", "TEST_DIR=/tests",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
        ]
        for k, v in sorted(test_env.items()):
            if SAFE_ENV_KEY.fullmatch(str(k)):
                env_args.extend(["-e", f"{k}={v}"])

        limit = self.scaled(ctx, int(record.reference.get("max_test_timeout_sec") or 180))
        py_runner = (
            'PY=""; '
            'for cand in /opt/venv/bin/python3 /usr/local/bin/python3 /usr/bin/python3 "$(command -v python3 2>/dev/null)"; do '
            '  if [ -n "$cand" ] && [ -x "$cand" ]; then PY="$cand"; break; fi; '
            'done; '
            'if [ -z "$PY" ]; then echo "NO_PYTHON3"; exit 127; fi; '
            'export PYTHONPATH="/opt/dynbench-livecve-site${PYTHONPATH:+:$PYTHONPATH}"; '
            'cd /tests && exec "$PY" -m pytest . -rA -p no:cacheprovider --rootdir=/tests --confcutdir=/tests'
        )
        started = time.time()
        try:
            done = docker(
                "exec", *env_args, name, "timeout", "-k", "5", str(limit), "bash", "-c", py_runner,
                timeout=limit + 60, check=False,
            )
            output = ((done.stdout or b"") + (done.stderr or b"")).decode("utf-8", "replace")
            code = done.returncode
        except subprocess.TimeoutExpired:
            output, code = "", None
        parsed = parse_pytest(output)
        return {
            "grader_status": "completed" if code is not None else "grader_timeout",
            "grader_executed_in_docker": code is not None,
            "grader_exit_code": code,
            "grader_seconds": round(time.time() - started, 2),
            "grader_output_sha256": sha(output),
            "tests_run": parsed["tests_run"],
            "failed_tests": parsed["failed_tests"],
            "grader_network": "none",
            "passed": None if code is None else bool(parsed["resolved"]),
        }

    def _control(self, ctx, entry, record, control: str) -> dict:
        import uuid
        info = self.task_image(ctx, entry, record)
        name = "dynbench-livecve-" + sha(f"{ctx.stamp}{control}{record.task.task_id}{uuid.uuid4().hex[:8]}")[:16]
        self._start(ctx, info["image_id"], name, platform=info.get("platform"), limits=info.get("limits"))
        oracle = None
        try:
            if control == "oracle":
                sol_path = self._task_dir(ctx, entry, record) / "solution.sh"
                self._docker(ctx)("cp", str(sol_path), f"{name}:/tmp/.dynbench-solution.sh")
                result = self._exec(ctx, name, "bash /tmp/.dynbench-solution.sh", self.scaled(ctx, 300))
                self._docker(ctx)("exec", name, "rm", "-f", "/tmp/.dynbench-solution.sh", check=False)
                oracle = {"exit_code": result["exit_code"], "solution_sha256": file_digest(sol_path)}
            grading = self._grade_container(ctx, entry, record, name)
        finally:
            self._stop(ctx, name)
        expected = control == "oracle"
        return {
            "control": control,
            "task_id": record.task.task_id,
            "expected_pass": expected,
            "observed_pass": grading["passed"],
            "ok": grading["passed"] is expected and grading["grader_executed_in_docker"],
            "oracle": oracle,
            **{k: v for k, v in grading.items() if k != "passed"},
        }
