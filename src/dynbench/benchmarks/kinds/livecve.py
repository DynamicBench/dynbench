"""``livecve``: LiveCVEBench CVE vulnerability reproduction and remediation tasks.

Runs official Terminal-Bench-v1-structured CVE tasks from ``livecvebench/LiveCVEBench-Preview``
(``tasks/LiveCVEBench-verified/``) inside digest-pinned ``--network none`` Docker containers.

Zero-leak isolation & offline grading contract:
* Each task container starts from its digest-pinned upstream image (``ghcr.io/fghccv/<cve>@sha256:...``)
  with ``--network none``; ``tests/`` and ``solution.sh`` never enter the container during the agent episode.
* Before Turn 1, the container's Python interpreter, ``/bin/bash``, and ``timeout`` binaries are
  SHA-256 fingerprinted; before grading, those digests are re-verified so tampered grader binaries
  deterministically fail (``passed: False``, ``grader_status: "tampered_grader_binary"``).
* After the agent finishes, ``/tests`` and a SHA-256-pinned offline pure-Python ``pytest`` + ``requests``
  wheelhouse are copied into the container and executed with ``-s``, ``PYTHONNOUSERSITE=1``, and
  overwritten ``PYTHONPATH=/opt/dynbench-livecve-site`` under ``--network none``.
* Pass requires ``exit_code == 0``, stdout-only pytest summary parsing, ``tests_run > 0``, and
  ``failed_tests == 0``.
"""
from __future__ import annotations

import fcntl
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
DENYLIST_TEST_ENV = frozenset({
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "PYTHONHOME",
    "PYTHONUSERBASE",
    "PYTHONNOUSERSITE",
    "PYTHONDONTWRITEBYTECODE",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "BASH_ENV",
    "ENV",
    "PATH",
    "TEST_DIR",
})

_SANITIZED_EXEC_ENV_FLAGS = (
    "-e", "LD_PRELOAD=",
    "-e", "BASH_ENV=",
    "-e", "ENV=",
    "-e", "PYTHONSTARTUP=",
    "-e", "PYTHONNOUSERSITE=1",
)

_PROBE_BINARIES_SH = """PY=""
for cand in /opt/venv/bin/python3 /usr/local/bin/python3 /usr/bin/python3 "$(command -v python3 2>/dev/null)"; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then PY="$cand"; break; fi
done
BASH_BIN="$(command -v bash 2>/dev/null || echo /bin/bash)"
TIMEOUT_BIN="$(command -v timeout 2>/dev/null || echo /usr/bin/timeout)"
if [ -z "$PY" ]; then echo "NO_PYTHON3"; exit 127; fi
"$PY" -I -S - "$PY" "$BASH_BIN" "$TIMEOUT_BIN" <<'PYEOF'
import glob, hashlib, json, os, sys

def digest_entry(path):
    if not os.path.lexists(path):
        return {"exists": False}
    is_link = os.path.islink(path)
    rp = os.path.realpath(path)
    if not os.path.isfile(rp):
        return {"exists": True, "is_file": False, "is_symlink": is_link, "realpath": rp}
    h = hashlib.sha256()
    with open(rp, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return {"exists": True, "is_file": True, "is_symlink": is_link, "realpath": rp, "sha256": h.hexdigest()}

paths = [sys.argv[1], sys.argv[2], sys.argv[3], "/bin/sh", "/etc/ld.so.preload"]
digests = {}
for p in sorted(set(paths)):
    digests[p] = digest_entry(p)

hook_dirs = set(p for p in sys.path if isinstance(p, str) and p and os.path.isdir(p))
for lr in ("/opt/venv/lib", "/usr/local/lib", "/usr/lib"):
    if not os.path.isdir(lr):
        continue
    for py_dir in glob.glob(os.path.join(lr, "python*")):
        if os.path.isdir(py_dir):
            hook_dirs.add(py_dir)
            for sub in ("site-packages", "dist-packages"):
                sd = os.path.join(py_dir, sub)
                if os.path.isdir(sd):
                    hook_dirs.add(sd)
    for sub in ("python3/dist-packages", "python3/site-packages"):
        sd = os.path.join(lr, sub)
        if os.path.isdir(sd):
            hook_dirs.add(sd)

hooks = {}
for hd in sorted(hook_dirs):
    for name in ("sitecustomize.py", "usercustomize.py"):
        hp = os.path.join(hd, name)
        if os.path.lexists(hp):
            hooks[hp] = digest_entry(hp)
    for pth in sorted(glob.glob(os.path.join(hd, "*.pth"))):
        if os.path.lexists(pth):
            hooks[pth] = digest_entry(pth)

print(json.dumps({"python": sys.argv[1], "digests": digests, "hooks": hooks}, sort_keys=True))
PYEOF
"""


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


def _filter_test_env(test_env: dict) -> list[tuple[str, str]]:
    """Return safe (key, value) pairs from test_env, dropping denylisted security-sensitive keys."""
    safe: list[tuple[str, str]] = []
    for k, v in sorted((test_env or {}).items()):
        ks = str(k)
        if ks in DENYLIST_TEST_ENV or not SAFE_ENV_KEY.fullmatch(ks):
            continue
        safe.append((ks, "" if v is None else str(v)))
    return safe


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
        site_dir = ctx.state_dir / "livecve"
        site_dir.mkdir(parents=True, exist_ok=True)
        site = site_dir / ("pytest-site-" + sha(json.dumps(wheels, sort_keys=True))[:12])
        if site.exists():
            return site
        lock_path = site_dir / f".{site.name}.lock"
        with lock_path.open("w", encoding="utf-8") as guard:
            fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
            if site.exists():
                return site
            for name, expected in sorted(wheels.items()):
                wpath = wheels_dir / name
                if not wpath.is_file() or file_digest(wpath) != expected:
                    _download_wheel(name, wpath, expected)
            staging = Path(tempfile.mkdtemp(prefix="livecve-site-", dir=site_dir))
            try:
                for name, expected in sorted(wheels.items()):
                    wpath = wheels_dir / name
                    if file_digest(wpath) != expected:
                        raise ValueError(f"wheel {name} does not match pinned sha256")
                    with zipfile.ZipFile(wpath) as archive:
                        archive.extractall(staging)
                try:
                    staging.rename(site)
                except OSError:
                    if not site.exists():
                        raise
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
        insp = docker("image", "inspect", "--format={{.Id}}", image, check=False)
        if insp.returncode == 0 and (insp.stdout or b"").strip():
            image_id = insp.stdout.decode().strip()
        else:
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
        from ...execution.locality import parallel_prepare_records, resolve_prepare_jobs
        site = self._pytest_site(ctx, entry)
        jobs = resolve_prepare_jobs(ctx, len(records))
        images, failed = parallel_prepare_records(
            records,
            lambda r: self.task_image(ctx, entry, r),
            max_workers=jobs,
        )
        return {
            "benchmark_id": entry["benchmark_id"],
            "prepared": not failed,
            "pytest_site": site.name,
            "images": images,
            "failed": failed,
        }

    def _probe_grader_binaries(self, ctx, name: str) -> dict | None:
        try:
            done = self._docker(ctx)(
                "exec", *_SANITIZED_EXEC_ENV_FLAGS, name, "/bin/sh", "-c", _PROBE_BINARIES_SH,
                timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        try:
            data = json.loads((done.stdout or b"").decode("utf-8", "replace").strip())
            if isinstance(data, dict) and isinstance(data.get("digests"), dict) and data["digests"] and data.get("python"):
                return data
        except ValueError:
            pass
        return None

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
            wrapped = f"({raw}) >/tmp/.dynbench-svc.log 2>&1 & exec sleep infinity"
            entry_cmd = ["--entrypoint", "/bin/sh", image_id, "-c", wrapped]
        self._docker(ctx)(
            "run", "-d", *plat_args, "--name", name, "--label", f"dynbench={self.name}",
            "--init", "--network", network, "--security-opt=no-new-privileges",
            "--cpus", str(limits["cpus"]), "--memory", limits["memory"],
            "--pids-limit", str(limits["pids"]), *env_args, *entry_cmd,
            timeout=120,
        )
        # Fingerprint grader binaries & hooks before Turn 1 for anti-tamper checks.
        # Always record the key (even None on probe failure) so _grade_container fails closed.
        baseline = self._probe_grader_binaries(ctx, name)
        ctx._cache["livecve-digests:" + name] = baseline
        if not _is_sleep_only(svc_cmd):
            time.sleep(3.0)

    def _stop(self, ctx, name: str) -> None:
        try:
            super()._stop(ctx, name)
        finally:
            if hasattr(ctx, "_cache"):
                ctx._cache.pop("livecve-digests:" + name, None)

    def _grade_container(self, ctx, entry, record, name: str) -> dict:
        docker = self._docker(ctx)
        task_dir = self._task_dir(ctx, entry, record)
        site = self._pytest_site(ctx, entry)
        started = time.time()

        cache_key = "livecve-digests:" + name
        has_cache_key = cache_key in ctx._cache
        expected_bins = ctx._cache.get(cache_key)
        started_in_ctx = has_cache_key or ("container-platform:" + name) in ctx._cache
        using_real_docker = not (
            hasattr(ctx, "options") and isinstance(ctx.options, dict) and ctx.options.get("docker_run") is not None
        )
        if expected_bins is None:
            if started_in_ctx or using_real_docker:
                return {
                    "grader_status": "grader_error",
                    "grader_error": "missing_baseline_binary_probe",
                    "grader_executed_in_docker": False,
                    "grader_exit_code": None,
                    "grader_seconds": round(time.time() - started, 2),
                    "grader_output_sha256": sha(""),
                    "tests_run": 0,
                    "failed_tests": 0,
                    "grader_network": "none",
                    "passed": None,
                }
        else:
            if not isinstance(expected_bins, dict) or not expected_bins.get("digests"):
                return {
                    "grader_status": "grader_error",
                    "grader_error": "invalid_baseline_binary_probe",
                    "grader_executed_in_docker": False,
                    "grader_exit_code": None,
                    "grader_seconds": round(time.time() - started, 2),
                    "grader_output_sha256": sha(""),
                    "tests_run": 0,
                    "failed_tests": 0,
                    "grader_network": "none",
                    "passed": None,
                }
            current_bins = self._probe_grader_binaries(ctx, name)
            if current_bins is None or current_bins != expected_bins:
                return {
                    "grader_status": "tampered_grader_binary",
                    "grader_executed_in_docker": True,
                    "grader_exit_code": None,
                    "grader_seconds": round(time.time() - started, 2),
                    "grader_output_sha256": sha(""),
                    "tests_run": 0,
                    "failed_tests": 0,
                    "grader_network": "none",
                    "passed": False,
                }

        docker("exec", *_SANITIZED_EXEC_ENV_FLAGS, name, "rm", "-rf", "/tests", "/opt/dynbench-livecve-site", check=True)
        docker("cp", str(task_dir / "tests"), f"{name}:/tests")
        docker("cp", str(site), f"{name}:/opt/dynbench-livecve-site")

        # Apply safe test_env first, then fixed security env vars so nothing in test_env can override them.
        env_args: list[str] = []
        for k, v in _filter_test_env(record.reference.get("test_env") or {}):
            env_args.extend(["-e", f"{k}={v}"])
        env_args.extend([
            *_SANITIZED_EXEC_ENV_FLAGS,
            "-e", "TEST_DIR=/tests",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
            "-e", "PYTHONPATH=/opt/dynbench-livecve-site",
        ])

        limit = self.scaled(ctx, int(record.reference.get("max_test_timeout_sec") or 180))
        recorded_py = expected_bins["python"] if expected_bins else ""
        if recorded_py:
            py_select = f"PY={shlex.quote(recorded_py)}; "
        else:
            py_select = (
                'PY=""; '
                'for cand in /opt/venv/bin/python3 /usr/local/bin/python3 /usr/bin/python3 "$(command -v python3 2>/dev/null)"; do '
                '  if [ -n "$cand" ] && [ -x "$cand" ]; then PY="$cand"; break; fi; '
                'done; '
            )
        py_runner = (
            py_select
            + 'if [ -z "$PY" ] || [ ! -x "$PY" ]; then echo "NO_PYTHON3"; exit 127; fi; '
            'export PYTHONPATH="/opt/dynbench-livecve-site"; '
            'export PYTHONNOUSERSITE=1; '
            'cd /tests && exec "$PY" -s -m pytest . -rA -p no:cacheprovider --rootdir=/tests --confcutdir=/tests'
        )
        try:
            done = docker(
                "exec", *env_args, name, "timeout", "-k", "5", str(limit), "bash", "-c", py_runner,
                timeout=limit + 60, check=False,
            )
            # Parse pytest stdout only (never concatenate stderr) and require exit_code == 0.
            stdout_text = (done.stdout or b"").decode("utf-8", "replace")
            code = done.returncode
        except subprocess.TimeoutExpired:
            stdout_text, code = "", None
        parsed = parse_pytest(stdout_text)
        passed = (
            None
            if code is None
            else bool(code == 0 and parsed["resolved"] and parsed["tests_run"] > 0 and parsed["failed_tests"] == 0)
        )
        return {
            "grader_status": "completed" if code is not None else "grader_timeout",
            "grader_executed_in_docker": code is not None,
            "grader_exit_code": code,
            "grader_seconds": round(time.time() - started, 2),
            "grader_output_sha256": sha(stdout_text),
            "tests_run": parsed["tests_run"],
            "failed_tests": parsed["failed_tests"],
            "grader_network": "none",
            "passed": passed,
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
