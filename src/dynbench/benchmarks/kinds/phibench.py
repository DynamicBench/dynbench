"""``phibench``: Φ-Bench (Frontier AI Infrastructure Benchmark, Apache-2.0) tasks.

Runs official offline LLM-infrastructure engineering tasks from
``one2piece2hello/faibench_Frontier_InfraBench`` (``kfc``, ``lh``, ``e2e``)
inside digest-pinned ``--network none`` CPU and single-GPU Docker containers.

Zero-leak isolation & fresh offline grading contract:
* Pinned upstream commit verified via ``harbor.git_checkout``; every task
  directory is verified against its pinned git tree SHA-1 and
  ``instruction.md`` SHA-256.
* Build contexts copy ONLY ``environment/`` and ``.dockerignore`` (physically
  excluding ``tests/``, ``solution/``, and ``*.patch``) and rewrite every
  external ``FROM`` to its exact pinned OCI ``@sha256:...`` digest from
  ``base_image_pins.json``.
* Agent containers launch with ``--network none``, ``--entrypoint /bin/bash``,
  ``--security-opt=no-new-privileges``, and ``--gpus`` for GPU tasks.
* Before Turn 1, zero-leak postconditions (absence of ``/tests`` and
  ``/solution``) and SHA-256 digests of ``/bin/bash``, ``timeout``, and the
  task's Python interpreter are recorded. Before grading, digests are
  re-verified so tampered grader binaries deterministically fail
  (``passed: False``, ``grader_status: "tampered_grader_binary"``).
* Grading commits the candidate container filesystem and runs ``tests/test.sh``
  inside a BRAND-NEW ``--network none`` container with ``--entrypoint /bin/bash``
  (never sourcing solver rc files) and read-only ``/tests:ro`` bind mount.
* Scoring matches upstream ``SCORING.md``:
  - Implementation tasks: binary ``reward >= 1.0``, zero ``hard_fail_reasons``,
    and all hidden cases passed.
  - Performance tasks: zero ``hard_fail_reasons``, all hidden cases passed, and
    either upstream ``reward > 0.0`` (beats oracle) or ``speedup >= 0.90 * ref_speedup``
    (matches calibrated oracle within cross-hardware tolerance), while reporting
    exact upstream ``reward`` (v2 oracle-zero), ``reward_v1``, ``speedup``, and
    ``ref_speedup``.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any

from ...environments.swe_native import build_proxy_args
from ...execution.docker import DockerRunner
from ...execution.gpu import (
    GPUAllocator,
    default_gpu_allocator,
    detect_cuda_arch_list,
    gpu_docker_flags,
)
from ..base import register, run_id, sha
from ..images import context_digest
from .harbor import GIT, git_checkout
from .terminal import SYSTEM_PROMPT, TerminalTask

VALID_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")
VALID_SHA1_RE = re.compile(r"^[0-9a-f]{40}\Z")
VALID_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
STRICT_FLOAT_RE = re.compile(r"^[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?\Z")

FORBIDDEN_PAYLOAD_KEYS = frozenset({
    "reference",
    "oracle_patch",
    "negative_patch",
    "solution",
    "tests",
})

# Ratio of upstream calibrated ref_speedup required for performance tasks to pass
# binary resolution (accounts for minor cross-GPU/CPU noise when matching oracle,
# while exact upstream v2 oracle-zero reward is always recorded verbatim).
PERFORMANCE_PASS_RATIO = 0.90

_SANITIZED_EXEC_ENV_FLAGS = (
    "-e", "LD_PRELOAD=",
    "-e", "BASH_ENV=",
    "-e", "ENV=",
    "-e", "PYTHONPATH=",
    "-e", "PYTHONSTARTUP=",
    "-e", "PYTHONNOUSERSITE=1",
)

# For fresh `docker run` verification from the committed candidate image, do NOT
# wipe `PYTHONPATH`: PhiBench task Dockerfiles declare `ENV PYTHONPATH=/app/repo:/app/stubs`
# and some task test scripts (e.g. wro-lora-punica-fused, wro-ssm-ssd-chunkscan)
# rely on that image ENV without re-exporting it. An agent inside the container
# cannot alter image-level ENV directives.
_VERIFIER_RUN_ENV_FLAGS = (
    "-e", "LD_PRELOAD=",
    "-e", "BASH_ENV=",
    "-e", "ENV=",
    "-e", "PYTHONSTARTUP=",
    "-e", "PYTHONNOUSERSITE=1",
)

_PROBE_BINARIES_SH = """PY=""
for cand in /opt/kernelbench-venv/bin/python3 /opt/venv/bin/python3 /opt/conda/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then PY="$cand"; break; fi
done
if [ -z "$PY" ]; then echo "NO_PYTHON3"; exit 127; fi
"$PY" -I -S - "$PY" <<'PYEOF'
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

fixed = [
    "/bin/bash",
    "/bin/sh",
    "/usr/bin/timeout",
    "/bin/timeout",
    "/app/timer.sh",
    "/etc/ld.so.preload",
]
bin_dirs = [
    "/opt/kernelbench-venv/bin",
    "/opt/venv/bin",
    "/opt/conda/bin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
]
py_bins = set()
for bd in bin_dirs:
    if os.path.isdir(bd):
        for pat in ("python", "python3", "python3.*"):
            for p in glob.glob(os.path.join(bd, pat)):
                base = os.path.basename(p)
                if not base.endswith("-config") and os.path.lexists(p):
                    py_bins.add(p)

digests = {}
for p in sorted(set(fixed) | py_bins):
    digests[p] = digest_entry(p)

hook_dirs = set(p for p in sys.path if isinstance(p, str) and p and os.path.isdir(p))
lib_roots = [
    "/opt/kernelbench-venv/lib",
    "/opt/venv/lib",
    "/opt/conda/lib",
    "/usr/local/lib",
    "/usr/lib",
]
for lr in lib_roots:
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

_VERIFY_PREAMBLE = (
    "mkdir -p /app/.timer /logs/verifier /logs/artifacts /logs/agent 2>/dev/null; "
    "if [ -f /app/timer.sh ] && [ ! -L /app/timer.sh ] && [ -x /app/timer.sh ]; then "
    "export FRONTIER_TIMER_BOOTSTRAP=1; "
    "( /app/timer.sh >/tmp/fai-timer.log 2>&1 & echo $! > /app/.timer/timer.pid ) "
    "2>/dev/null; fi; "
)


def probes_match(expected: dict[str, Any] | None, current: dict[str, Any] | None) -> bool:
    """Fail-closed comparison of pre-Turn-1 and pre-grading container integrity probes."""
    if not isinstance(expected, dict) or not isinstance(current, dict):
        return False
    exp_digests = expected.get("digests")
    cur_digests = current.get("digests")
    exp_hooks = expected.get("hooks")
    cur_hooks = current.get("hooks")
    if not isinstance(exp_digests, dict) or not exp_digests:
        return False
    if not isinstance(cur_digests, dict) or not isinstance(exp_hooks, dict) or not isinstance(cur_hooks, dict):
        return False
    return exp_digests == cur_digests and exp_hooks == cur_hooks


def pin_dockerfile_froms(dockerfile_text: str, pins: dict[str, str]) -> tuple[str, list[str]]:
    """Rewrite external ``FROM`` images to exact ``@sha256:...`` digests.

    Returns ``(rewritten_text, pinned_base_images)``. Raises ``ValueError`` if any
    external ``FROM`` stage is not pinned in ``pins`` or already digest-pinned.
    """
    args: dict[str, str] = {}
    stages: set[str] = set()
    pinned_bases: list[str] = []
    out_lines: list[str] = []
    in_heredoc_delim: str | None = None

    for line in dockerfile_text.splitlines(keepends=True):
        stripped = line.strip()
        if in_heredoc_delim is not None:
            out_lines.append(line)
            if stripped == in_heredoc_delim:
                in_heredoc_delim = None
            continue

        # Detect BuildKit heredoc start (e.g. RUN <<'PY' or COPY <<EOF ...) so Python
        # "from pkg import ..." inside heredocs is never mistaken for Dockerfile FROM.
        m_hd = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\s*$", stripped)
        if m_hd and not stripped.startswith("#"):
            in_heredoc_delim = m_hd.group(1)

        m_arg = re.match(r"^ARG\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$", stripped)
        if m_arg:
            args[m_arg.group(1)] = m_arg.group(2).strip().strip('"').strip("'")
            out_lines.append(line)
            continue

        m_from = re.match(
            r"^(\s*FROM\s+(?:--platform=\S+\s+)?)(\S+)(\s+AS\s+(\S+))?(\s*(?:#.*)?)$",
            line.rstrip("\r\n"),
            re.IGNORECASE,
        )
        if m_from and not stripped.startswith("#"):
            prefix, raw_img, as_clause, stage_name, tail = m_from.groups()
            newline = "\n" if line.endswith("\n") else ""
            expanded = raw_img
            for k, v in args.items():
                expanded = expanded.replace(f"${{{k}}}", v).replace(f"${k}", v)

            if expanded.lower() in stages or expanded.lower() == "scratch":
                if stage_name:
                    stages.add(stage_name.lower())
                out_lines.append(line)
                continue

            if "@sha256:" in expanded:
                _, _, raw_digest = expanded.partition("@")
                if not VALID_DIGEST_RE.fullmatch(raw_digest):
                    raise ValueError(f"Dockerfile FROM image {expanded!r} has an invalid sha256 digest")
                pinned_ref = expanded
            else:
                digest = pins.get(expanded)
                if not digest or not VALID_DIGEST_RE.fullmatch(digest):
                    raise ValueError(f"Dockerfile FROM image {expanded!r} has no valid pinned sha256 digest")
                repo = expanded.rsplit(":", 1)[0] if ":" in expanded.rsplit("/", 1)[-1] else expanded
                pinned_ref = f"{repo}@{digest}"

            pinned_bases.append(pinned_ref)
            if stage_name:
                stages.add(stage_name.lower())
            out_lines.append(f"{prefix}{pinned_ref}{as_clause or ''}{tail}{newline}")
            continue

        out_lines.append(line)

    if not pinned_bases:
        raise ValueError("Dockerfile declares no external FROM base image")
    return "".join(out_lines), pinned_bases


def stage_zero_leak_build_context(task_dir: Path, dst_dir: Path, pins: dict[str, str]) -> list[str]:
    """Copy ONLY public build inputs into ``dst_dir`` and pin Dockerfile FROMs.

    Copies ``environment/``, ``.dockerignore``, ``instruction.md``, and (when present)
    public starter assets ``submission/``, ``scripts/run_dev_bench.py``, and the
    metadata-only ``tests/verifier-correctness-manifest.json``.
    Guarantees all hidden test scripts (``tests/test*``, ``tests/*.py``),
    ``solution/``, ``oracle.patch``, ``negative.patch``, and ``baseline2.patch``
    are physically absent from the Docker build context.
    """
    env_src = task_dir / "environment"
    if not env_src.is_dir():
        raise FileNotFoundError(f"missing environment/ directory under {task_dir}")
    shutil.copytree(env_src, dst_dir / "environment", symlinks=True)
    for rel_file in (".dockerignore", "instruction.md", "scripts/run_dev_bench.py", "tests/verifier-correctness-manifest.json"):
        src_file = task_dir / rel_file
        if src_file.is_file():
            out_file = dst_dir / rel_file
            out_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, out_file)
    sub_src = task_dir / "submission"
    if sub_src.is_dir():
        shutil.copytree(sub_src, dst_dir / "submission", symlinks=True)

    df = dst_dir / "environment" / "Dockerfile"
    if not df.is_file():
        raise FileNotFoundError(f"missing environment/Dockerfile under {task_dir}")
    rewritten, bases = pin_dockerfile_froms(df.read_text(encoding="utf-8"), pins)
    df.write_text(rewritten, encoding="utf-8")
    return bases


def evaluate_phibench_reward(
    reward_doc: dict[str, Any] | None,
    state_doc: dict[str, Any] | None,
    reward_txt: str | None,
    *,
    reward_class: str,
    ref_speedup_fallback: float | None = None,
    perf_pass_ratio: float = PERFORMANCE_PASS_RATIO,
) -> dict[str, Any]:
    """Evaluate Phi-Bench verifier artifacts into DynBench ``passed`` + upstream metrics.

    Deterministically returns ``passed: False`` on any missing/corrupt verifier
    artifact, non-empty ``hard_fail_reasons``, failed correctness case, or
    below-threshold speedup.
    """
    hard_fail: list[str] = []
    for doc in (reward_doc, state_doc):
        if isinstance(doc, dict):
            for r in doc.get("hard_fail_reasons") or []:
                rs = str(r)
                if rs and rs not in hard_fail:
                    hard_fail.append(rs)

    reward_val: float | None = None
    if isinstance(reward_doc, dict) and reward_doc.get("reward") is not None:
        try:
            rv = float(reward_doc["reward"])
            if math.isfinite(rv):
                reward_val = rv
        except (TypeError, ValueError):
            pass
    if reward_val is None and isinstance(reward_txt, str):
        stripped = reward_txt.strip()
        if stripped and STRICT_FLOAT_RE.fullmatch(stripped):
            try:
                rv = float(stripped)
                if math.isfinite(rv):
                    reward_val = rv
            except ValueError:
                pass

    if reward_val is None:
        return {
            "passed": False,
            "reward": 0.0,
            "reward_v1": 0.0,
            "speedup": None,
            "ref_speedup": ref_speedup_fallback,
            "hard_fail_reasons": hard_fail or ["missing_or_unparseable_reward"],
            "tests_passed": 0,
            "tests_total": 0,
            "reward_class": reward_class,
        }

    tests_passed, tests_total = -1, -1
    if isinstance(reward_doc, dict) and isinstance(reward_doc.get("tests"), dict):
        try:
            tests_passed = int(reward_doc["tests"].get("passed", -1))
            tests_total = int(reward_doc["tests"].get("total", -1))
        except (TypeError, ValueError):
            tests_passed, tests_total = -1, -1
    elif isinstance(state_doc, dict) and state_doc.get("expected_case_count") is not None:
        try:
            tests_passed = int(state_doc.get("actual_case_count", -1))
            tests_total = int(state_doc.get("expected_case_count", -1))
        except (TypeError, ValueError):
            tests_passed, tests_total = -1, -1

    cases_ok = True if tests_total < 0 else (tests_total > 0 and tests_passed >= tests_total)

    speedup: float | None = None
    ref_speedup: float | None = ref_speedup_fallback
    if isinstance(reward_doc, dict):
        if reward_doc.get("speedup") is not None:
            try:
                sp = float(reward_doc["speedup"])
                if math.isfinite(sp):
                    speedup = sp
            except (TypeError, ValueError):
                pass
        if reward_doc.get("ref_speedup") is not None:
            try:
                rs = float(reward_doc["ref_speedup"])
                if math.isfinite(rs):
                    ref_speedup = rs
            except (TypeError, ValueError):
                pass

    reward_v1 = 0.0
    if reward_class == "implementation":
        passed = (not hard_fail) and cases_ok and reward_val >= 1.0 - 1e-9
        reward_v1 = 1.0 if passed else 0.0
    else:
        if speedup is not None and ref_speedup is not None and speedup > 1.0 and ref_speedup > 1.0:
            reward_v1 = max(0.0, min(1.0, 0.5 * math.log(speedup) / math.log(ref_speedup)))
        meets_perf = (
            reward_val > 0.0
            or (
                speedup is not None
                and ref_speedup is not None
                and speedup > 1.0
                and ref_speedup > 1.0
                and speedup >= perf_pass_ratio * ref_speedup
            )
        )
        passed = (not hard_fail) and cases_ok and meets_perf

    return {
        "passed": bool(passed),
        "reward": round(reward_val, 6),
        "reward_v1": round(reward_v1, 6),
        "speedup": round(speedup, 6) if speedup is not None else None,
        "ref_speedup": round(ref_speedup, 6) if ref_speedup is not None else None,
        "hard_fail_reasons": hard_fail,
        "tests_passed": tests_passed,
        "tests_total": tests_total,
        "reward_class": reward_class,
    }


@register
class PhiBenchTask(TerminalTask):
    name = "phibench"
    grader_id = "docker/phibench-verifier/v1"
    environment = "docker-task"
    interactive = True
    harness = "terminal-loop"
    needs_actions = ("shell",)
    max_steps = 25
    command_timeout = 300
    limits = {"cpus": 8, "memory": "16g", "pids": 1024}
    image_platform = "linux/amd64"
    _active_gpu_tls = threading.local()

    # ---- catalog checks
    def check_entry(self, root: Path, entry: dict) -> None:
        if not entry.get("tasks"):
            raise ValueError(f"{entry['benchmark_id']}: tasks file required")
        spec = entry.get("phibench") or {}
        dataset = str(spec.get("dataset", ""))
        if not GIT.fullmatch(dataset) or not VALID_SHA1_RE.fullmatch(str(spec.get("revision", ""))):
            raise ValueError(
                f"{entry['benchmark_id']}: phibench needs dataset git+https://<repo> and a 40-hex revision"
            )
        pins_rel = spec.get("base_image_pins")
        if not pins_rel:
            raise ValueError(f"{entry['benchmark_id']}: phibench.base_image_pins path required")
        pins_path = (root / pins_rel).resolve()
        if not pins_path.is_relative_to(root.resolve()) or not pins_path.is_file():
            raise ValueError(f"{entry['benchmark_id']}: base_image_pins file missing: {pins_rel!r}")
        pins = json.loads(pins_path.read_text(encoding="utf-8"))
        if not isinstance(pins, dict) or not pins:
            raise ValueError(f"{entry['benchmark_id']}: base_image_pins must be a non-empty JSON object")
        for img, dig in pins.items():
            if not isinstance(dig, str) or not VALID_DIGEST_RE.fullmatch(dig):
                raise ValueError(f"{entry['benchmark_id']}: invalid digest pin for {img!r}: {dig!r}")

    def requirements(self, root: Path, entry: dict) -> dict:
        spec = entry["phibench"]
        return {
            "environment": self.environment,
            "dataset": f"{spec['dataset']}@{spec['revision']}",
            "network": "none",
            "gpu_capable": True,
        }

    def question(self, payload: dict) -> str:
        return str(payload.get("instruction") or "")

    def leaks(self, record, prompt: str) -> bool:
        if any(k in record.task.payload for k in FORBIDDEN_PAYLOAD_KEYS):
            return True
        return super().leaks(record, prompt)

    # ---- upstream checkout & task metadata
    def _pins(self, ctx, entry: dict) -> dict[str, str]:
        pins_path = ctx.root / entry["phibench"]["base_image_pins"]
        return ctx.cached(
            f"phibench-pins:{pins_path}",
            lambda: json.loads(pins_path.read_text(encoding="utf-8")),
        )

    def _task_dir(self, ctx, entry: dict, record) -> Path:
        spec = entry["phibench"]
        ref = record.reference
        pkg_rel = str(ref["package_root"])
        pinned_tree = str(ref["tree_sha1"])
        if not pkg_rel or Path(pkg_rel).is_absolute() or ".." in Path(pkg_rel).parts:
            raise ValueError(f"{record.task.task_id}: unsafe package_root {pkg_rel!r}")
        match = GIT.fullmatch(spec["dataset"])
        if not match:
            raise ValueError(f"invalid phibench dataset: {spec['dataset']!r}")

        def _resolve() -> Path:
            checkout = git_checkout(ctx.state_dir, match["url"], spec["revision"])
            tree = subprocess.run(
                ["git", "-C", str(checkout), "rev-parse", f"HEAD:{pkg_rel}"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            if tree != pinned_tree:
                raise ValueError(
                    f"{record.task.task_id}: git tree {tree[:12]} != pinned {pinned_tree[:12]}"
                )
            task_dir = (checkout / pkg_rel).resolve()
            if not task_dir.is_relative_to(checkout.resolve()):
                raise ValueError(f"{record.task.task_id}: package_root escapes checkout")
            return task_dir

        return ctx.cached(f"phibench-task:{pkg_rel}:{pinned_tree}", _resolve)

    def _task_config(self, ctx, entry: dict, record) -> dict:
        task_dir = self._task_dir(ctx, entry, record)
        return tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))

    def instruction(self, ctx, entry: dict, record) -> str:
        task_dir = self._task_dir(ctx, entry, record)
        text = (task_dir / "instruction.md").read_text(encoding="utf-8")
        if sha(text) != record.reference["instruction_sha256"]:
            raise ValueError(f"{record.task.task_id}: instruction.md sha256 mismatch")
        return text

    def _with_instruction(self, ctx, entry: dict, record):
        task = dataclasses.replace(
            record.task,
            payload={**record.task.payload, "instruction": self.instruction(ctx, entry, record)},
        )
        return dataclasses.replace(record, task=task)

    # ---- GPU probing & compute capability
    def _gpu_info(self, ctx) -> dict[str, Any]:
        def _probe() -> dict[str, Any]:
            docker = self._docker(ctx)
            info = docker("info", "--format", "{{json .Runtimes}}", check=False)
            has_nvidia_rt = info.returncode == 0 and b"nvidia" in (info.stdout or b"").lower()
            cap = None
            try:
                q = subprocess.run(
                    ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if q.returncode == 0 and q.stdout.strip():
                    cap = q.stdout.strip().splitlines()[0].strip()
            except OSError:
                cap = None
            return {
                "available": bool(has_nvidia_rt and cap),
                "compute_cap": cap,
            }

        return ctx.cached("phibench-gpu-info", _probe)

    def _gpu_allocator(self, ctx) -> GPUAllocator:
        opts = ctx.options if hasattr(ctx, "options") else {}
        return opts.get("gpu_allocator") or default_gpu_allocator()

    def _explicit_gpu_device(self, ctx) -> str | None:
        opts = ctx.options if hasattr(ctx, "options") else {}
        raw = opts.get("phibench_gpu_device") or os.environ.get("DYNBENCH_GPU_DEVICE")
        return str(raw).strip() if raw is not None and str(raw).strip() else None

    @contextlib.contextmanager
    def _acquire_gpu_slot(self, ctx, gpus: int):
        if gpus <= 0:
            yield None
            return
        explicit = self._explicit_gpu_device(ctx)
        if explicit is not None:
            prev = getattr(self._active_gpu_tls, "device", None)
            self._active_gpu_tls.device = explicit
            try:
                yield explicit
            finally:
                self._active_gpu_tls.device = prev
            return
        with self._gpu_allocator(ctx).acquire(count=gpus) as dev:
            prev = getattr(self._active_gpu_tls, "device", None)
            self._active_gpu_tls.device = dev
            try:
                yield dev
            finally:
                self._active_gpu_tls.device = prev

    def _gpu_flags(self, ctx, gpus: int, *, gpu_device: str | None = None) -> list[str]:
        if gpus <= 0:
            return []
        dev = gpu_device if gpu_device is not None else (
            getattr(self._active_gpu_tls, "device", None) or self._explicit_gpu_device(ctx)
        )
        return gpu_docker_flags(dev)

    def _cuda_arch_env_flags(self, ctx, gpus: int) -> list[str]:
        if gpus <= 0:
            return []
        opts = ctx.options if hasattr(ctx, "options") else {}
        arch = opts.get("cuda_arch_list") or detect_cuda_arch_list()
        return ["-e", f"TORCH_CUDA_ARCH_LIST={arch}"] if arch else []

    # ---- image build
    def task_limits(self, ctx, conf: dict) -> dict:
        def _host():
            raw = self._docker(ctx)("info", "--format", "{{.NCPU}} {{.MemTotal}}").stdout.decode().split()
            return int(raw[0]), int(raw[1]) // (1 << 20)

        cpus, memory = ctx.cached("docker-host-size", _host)
        env = conf.get("environment", {})
        return {
            "cpus": min(cpus, int(env.get("cpus", self.limits["cpus"]))),
            "memory": f"{min(max(2048, memory - 1024), int(env.get('memory_mb', 16384)))}m",
            "pids": self.limits["pids"],
        }

    def task_image(self, ctx, entry: dict, record) -> dict:
        def _build() -> dict:
            task_dir = self._task_dir(ctx, entry, record)
            conf = self._task_config(ctx, entry, record)
            env_cfg = conf.get("environment", {})
            pins = self._pins(ctx, entry)
            gpus = int(record.reference.get("gpus") or env_cfg.get("gpus") or 0)
            docker = self._docker(ctx)

            tmp_ctx = Path(tempfile.mkdtemp(prefix=".phibench-build-", dir=ctx.state_dir))
            try:
                bases = stage_zero_leak_build_context(task_dir, tmp_ctx, pins)
                arch_arg: list[str] = []
                arch_tag = "cpu"
                if gpus > 0:
                    cap = self._gpu_info(ctx).get("compute_cap") or "8.9"
                    arch_arg = ["--build-arg", f"TORCH_CUDA_ARCH_LIST={cap}"]
                    arch_tag = f"sm{cap.replace('.', '')}"
                digest = context_digest(tmp_ctx)
                slug = re.sub(r"[^a-z0-9._-]+", "-", record.task.task_id.split(":", 1)[-1].lower())[:48].strip("-")
                tag = f"dynbench-phibench/{slug}:{arch_tag}-{digest[:12]}"
                if docker("image", "inspect", tag, check=False).returncode != 0:
                    build_timeout = int(env_cfg.get("build_timeout_sec", 3600)) + 600
                    docker(
                        "build",
                        "-q",
                        "--network",
                        "host",
                        *build_proxy_args(),
                        *arch_arg,
                        "-f",
                        str(tmp_ctx / "environment" / "Dockerfile"),
                        "-t",
                        tag,
                        str(tmp_ctx),
                        timeout=build_timeout,
                    )
                image_id = docker("image", "inspect", "--format={{.Id}}", tag).stdout.decode().strip()
                ctx._cache["phibench-gpus:" + image_id] = gpus
                return {
                    "image": tag,
                    "image_id": image_id,
                    "context_sha256": digest,
                    "base_images": sorted(set(bases)),
                    "limits": self.task_limits(ctx, conf),
                    "gpus": gpus,
                }
            finally:
                shutil.rmtree(tmp_ctx, ignore_errors=True)

        info = ctx.cached(f"phibench-image:{entry['benchmark_id']}:{record.task.task_id}", _build)
        ctx._cache["phibench-gpus:" + info["image_id"]] = int(info.get("gpus") or 0)
        return info

    def prepare(self, ctx, entry: dict, records) -> dict:
        images, failed = {}, {}
        for r in records:
            try:
                images[r.task.task_id] = self.task_image(ctx, entry, r)
            except Exception as error:
                failed[r.task.task_id] = f"{type(error).__name__}: {str(error)[-600:]}"
        return {"benchmark_id": entry["benchmark_id"], "prepared": not failed, "images": images, "failed": failed}

    # ---- container lifecycle & zero-leak / tamper guards
    def _start(
        self,
        ctx,
        image_id: str,
        name: str,
        network: str = "none",
        platform: str | None = None,
        limits: dict | None = None,
        *,
        gpus: int | None = None,
        gpu_device: str | None = None,
    ) -> None:
        limits = limits or self.limits
        chosen = platform or self.image_platform
        ctx._cache["container-platform:" + name] = chosen
        eff_gpus = int(ctx._cache.get("phibench-gpus:" + image_id, 0)) if gpus is None else int(gpus)
        eff_dev = gpu_device if gpu_device is not None else (
            ctx._cache.get("phibench-gpu-slot:" + name) or getattr(self._active_gpu_tls, "device", None)
        )
        if eff_gpus > 0 and eff_dev is not None:
            ctx._cache["phibench-gpu-slot:" + name] = eff_dev
        plat_flags = ["--platform", chosen] if chosen else []
        gpu_flags = self._gpu_flags(ctx, eff_gpus, gpu_device=eff_dev)
        arch_flags = self._cuda_arch_env_flags(ctx, eff_gpus)
        self._docker(ctx)(
            "run",
            "-d",
            *plat_flags,
            *gpu_flags,
            *arch_flags,
            "--name",
            name,
            "--label",
            f"dynbench={self.name}",
            "--init",
            "--network",
            network,
            "--security-opt=no-new-privileges",
            "--cpus",
            str(limits["cpus"]),
            "--memory",
            limits["memory"],
            "--pids-limit",
            str(limits["pids"]),
            "--entrypoint",
            "/bin/bash",
            image_id,
            "-c",
            "sleep infinity",
            timeout=180,
        )

    def _stop(self, ctx, name: str) -> None:
        try:
            super()._stop(ctx, name)
        finally:
            if hasattr(ctx, "_cache"):
                ctx._cache.pop("phibench-gpu-slot:" + name, None)

    def _probe_binaries(self, ctx, name: str) -> dict[str, Any]:
        done = self._docker(ctx)(
            "exec",
            *_SANITIZED_EXEC_ENV_FLAGS,
            name,
            "/bin/bash",
            "--norc",
            "--noprofile",
            "-c",
            _PROBE_BINARIES_SH,
            timeout=60,
            check=False,
        )
        if done.returncode != 0:
            raise RuntimeError(f"failed to fingerprint grader binaries: {(done.stderr or done.stdout).decode('utf-8', 'replace')[:300]}")
        return json.loads((done.stdout or b"").decode("utf-8"))

    def _assert_zero_leak_and_fingerprint(self, ctx, name: str) -> dict[str, Any]:
        docker = self._docker(ctx)
        chk = docker(
            "exec",
            *_SANITIZED_EXEC_ENV_FLAGS,
            name,
            "/bin/bash",
            "--norc",
            "--noprofile",
            "-c",
            'if [ -e /tests ] || [ -e /solution ]; then echo "LEAK_FOUND"; exit 1; fi; echo "CLEAN"',
            timeout=30,
            check=False,
        )
        if chk.returncode != 0:
            raise RuntimeError("zero-leak pre-Turn-1 assertion failed: /tests or /solution present in container")
        probe = self._probe_binaries(ctx, name)
        ctx._cache["phibench-probe:" + name] = probe
        return probe

    def before_agent(self, ctx, entry: dict, record, name: str):
        """Run zero-leak & binary/hook integrity fingerprinting for injected harnesses too."""
        return self._assert_zero_leak_and_fingerprint(ctx, name)

    def injected_instruction(self, ctx, entry: dict, record) -> str:
        return self.instruction(ctx, entry, record)

    def _verify_binaries_unchanged(self, ctx, name: str) -> bool:
        expected = ctx._cache.get("phibench-probe:" + name)
        if not isinstance(expected, dict) or not expected.get("digests"):
            return False
        try:
            current = self._probe_binaries(ctx, name)
        except Exception:
            return False
        return probes_match(expected, current)

    # ---- fresh offline container grading
    def _grade_container(self, ctx, entry: dict, record, name: str) -> dict:
        docker = self._docker(ctx)
        task_dir = self._task_dir(ctx, entry, record)
        conf = self._task_config(ctx, entry, record)
        ref = record.reference
        gpus = int(ref.get("gpus") or 0)
        reward_class = str(ref.get("reward_class") or "performance")
        ref_speedup_fallback = ref.get("ref_speedup")
        verifier = conf.get("verifier", {})
        timeout = self.scaled(ctx, int(float(verifier.get("timeout_sec", 600))))
        limits = self.task_limits(ctx, conf)
        started = time.time()

        if not self._verify_binaries_unchanged(ctx, name):
            return {
                "grader_status": "tampered_grader_binary",
                "grader_executed_in_docker": True,
                "grader_exit_code": None,
                "grader_seconds": round(time.time() - started, 2),
                "grader_network": "none",
                "passed": False,
                "reward": 0.0,
                "reward_v1": 0.0,
                "hard_fail_reasons": ["tampered_grader_binary"],
            }

        cand_tag = f"dynbench-phibench-cand:{uuid.uuid4().hex[:16]}"
        verify_name = f"{name}-verify"
        logs_host = Path(tempfile.mkdtemp(prefix=".phibench-logs-", dir=ctx.state_dir))
        try:
            for sub in (logs_host, logs_host / "verifier", logs_host / "artifacts"):
                sub.mkdir(parents=True, exist_ok=True)
                os.chmod(sub, 0o777)

            # Commit agent's container state so grading runs in a fresh --network none container.
            docker("commit", name, cand_tag, timeout=300)

            verify_cmd = (
                f"{_VERIFY_PREAMBLE}"
                f"exec /usr/bin/timeout --signal=TERM --kill-after=30 {int(timeout)} "
                f"/bin/bash --norc --noprofile /tests/test.sh candidate"
            )
            slot_dev = ctx._cache.get("phibench-gpu-slot:" + name) if hasattr(ctx, "_cache") else None
            gpu_flags = self._gpu_flags(ctx, gpus, gpu_device=slot_dev)
            arch_flags = self._cuda_arch_env_flags(ctx, gpus)
            grade_limiter = ctx.options.get("grade_limiter") if hasattr(ctx, "options") else None
            try:
                with (grade_limiter.acquire() if grade_limiter is not None else contextlib.nullcontext()):
                    done = docker(
                        "run",
                        "--rm",
                        "--init",
                        "--name",
                        verify_name,
                        "--network",
                        "none",
                        "--security-opt=no-new-privileges",
                        "--cpus",
                        str(limits["cpus"]),
                        "--memory",
                        limits["memory"],
                        "--pids-limit",
                        str(limits["pids"]),
                        *gpu_flags,
                        *arch_flags,
                        "-v",
                        f"{(task_dir / 'tests').resolve()}:/tests:ro",
                        "-v",
                        f"{logs_host.resolve()}:/logs",
                        *_VERIFIER_RUN_ENV_FLAGS,
                        "-e",
                        "KERNELBENCH_VERIFY_MODE=candidate",
                        "-e",
                        "WRE_MODE=candidate",
                        "--entrypoint",
                        "/bin/bash",
                        cand_tag,
                        "--norc",
                        "--noprofile",
                        "-c",
                        verify_cmd,
                        timeout=timeout + 120,
                        check=False,
                    )
                output = ((done.stdout or b"") + (done.stderr or b"")).decode("utf-8", "replace")
                code: int | None = done.returncode
            except subprocess.TimeoutExpired:
                docker("rm", "-f", verify_name, timeout=60, check=False)
                output, code = "", None

            if code is None:
                return {
                    "grader_status": "grader_timeout",
                    "grader_executed_in_docker": False,
                    "grader_exit_code": None,
                    "grader_seconds": round(time.time() - started, 2),
                    "grader_output_sha256": sha(output),
                    "grader_network": "none",
                    "passed": None,
                    "reward": None,
                    "reward_v1": None,
                    "speedup": None,
                    "ref_speedup": ref_speedup_fallback,
                    "hard_fail_reasons": ["grader_timeout"],
                    "tests_passed": 0,
                    "tests_total": 0,
                    "reward_class": reward_class,
                }

            vdir = logs_host / "verifier"
            reward_doc = None
            state_doc = None
            reward_txt = None
            max_verifier_bytes = 2 * 1024 * 1024
            if not logs_host.is_symlink() and not vdir.is_symlink() and vdir.is_dir():
                for fname, target_attr in (("reward.json", "reward"), ("verifier_state.json", "state")):
                    p = vdir / fname
                    try:
                        found, raw = DockerRunner._read_regular_text(p, max_bytes=max_verifier_bytes)
                        if found and raw is not None:
                            parsed = json.loads(raw)
                            if isinstance(parsed, dict):
                                if target_attr == "reward":
                                    reward_doc = parsed
                                else:
                                    state_doc = parsed
                    except (OSError, UnicodeDecodeError, ValueError):
                        pass
                rtxt_path = vdir / "reward.txt"
                try:
                    found, raw = DockerRunner._read_regular_text(rtxt_path, max_bytes=max_verifier_bytes)
                    if found and raw is not None:
                        reward_txt = raw
                except (OSError, UnicodeDecodeError, ValueError):
                    pass

            evaluated = evaluate_phibench_reward(
                reward_doc,
                state_doc,
                reward_txt,
                reward_class=reward_class,
                ref_speedup_fallback=ref_speedup_fallback,
            )
            return {
                "grader_status": "completed",
                "grader_executed_in_docker": True,
                "grader_exit_code": code,
                "grader_seconds": round(time.time() - started, 2),
                "grader_output_sha256": sha(output),
                "grader_network": "none",
                **evaluated,
            }
        finally:
            docker("rm", "-f", verify_name, timeout=60, check=False)
            docker("rmi", "-f", cand_tag, timeout=120, check=False)
            shutil.rmtree(logs_host, ignore_errors=True)

    # ---- episode execution
    def run_task(self, ctx, entry: dict, record, model) -> dict:
        record = self._with_instruction(ctx, entry, record)
        gpus = int(record.reference.get("gpus") or 0)
        if gpus > 0 and not self._gpu_info(ctx)["available"]:
            spec = self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model))
            row = self.base_row(ctx, entry, record, model, spec, self.question(record.task.payload))
            row.update(
                status="gpu_unavailable",
                passed=None,
                grading={"grader_status": "gpu_unavailable", "grader_executed_in_docker": False, "passed": None},
            )
            return row

        if ctx.options.get("harness") is not None:
            with self._acquire_gpu_slot(ctx, gpus):
                return self.run_injected(ctx, entry, record, model)

        info = self.task_image(ctx, entry, record)
        steps = int(ctx.options.get("max_steps") or self.max_steps)
        spec = self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model))
        system = SYSTEM_PROMPT.format(timeout=self.command_timeout, steps=steps)
        instruction = self.question(record.task.payload)
        row = self.base_row(ctx, entry, record, model, spec, system + "\n" + instruction)
        row.update(environment=self._environment(info, ctx), max_steps=steps, agent_protocol="bash-block-per-turn/v1")
        messages = [{"role": "system", "content": system}, {"role": "user", "content": instruction}]

        name = "dynbench-phi-" + sha(run_id(ctx.stamp, model.endpoint.config_id, record.task.task_id, uuid.uuid4().hex[:8]))[:16]
        started = time.time()
        with self._acquire_gpu_slot(ctx, gpus) as gpu_dev:
            if gpu_dev is not None:
                ctx._cache["phibench-gpu-slot:" + name] = gpu_dev
            try:
                self._start(ctx, info["image_id"], name, limits=info.get("limits"), gpus=gpus, gpu_device=gpu_dev)
                try:
                    self._assert_zero_leak_and_fingerprint(ctx, name)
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
            finally:
                ctx._cache.pop("phibench-gpu-slot:" + name, None)
        passed = (
            grading["passed"]
            if grading.get("grader_executed_in_docker") and fields["status"] != "model_error"
            else None
        )
        if passed is None and grading.get("passed") is not None:
            grading = {**grading, "passed": None}
        row.update(
            fields,
            latency_s=round(time.time() - started, 2),
            grading=grading,
            passed=passed,
        )
        return row

    # ---- controls (oracle passes; noop and negative fail)
    def _apply_solve_variant(self, ctx, task_dir: Path, name: str, variant: str) -> None:
        docker = self._docker(ctx)
        stage = "/tmp/.dynbench-phi-stage"
        docker("exec", name, "rm", "-rf", stage, check=False)
        docker("exec", name, "mkdir", "-p", f"{stage}/pkg", check=True)
        for rel in ("solution", "oracle.patch", "negative.patch", "baseline2.patch", "solve.sh"):
            src = task_dir / rel
            if src.exists():
                docker("cp", str(src), f"{name}:{stage}/pkg/{rel}")
        # Some tasks store reviewer-only variant files under tests/ (e.g. oracle_advantage.py)
        # that solve.sh reads when applying oracle/negative variants. Stage them temporarily
        # ONLY for control execution and wipe the staging dir immediately after solve.sh finishes.
        if (task_dir / "tests").is_dir():
            docker("cp", str(task_dir / "tests"), f"{name}:{stage}/pkg/tests")
        flag = "" if variant == "oracle" else "--negative"
        try:
            done = docker(
                "exec",
                name,
                "bash",
                "-c",
                f"bash {stage}/pkg/solution/solve.sh {flag}",
                timeout=300,
                check=False,
            )
            if done.returncode != 0:
                out = ((done.stdout or b"") + (done.stderr or b"")).decode("utf-8", "replace")
                raise RuntimeError(f"solve.sh {flag} exited {done.returncode}: {out[-400:]}")
        finally:
            docker("exec", name, "rm", "-rf", stage, check=False)

    def controls(self, ctx, entry: dict, records) -> list[dict]:
        rows: list[dict] = []
        for record in records:
            gpus = int(record.reference.get("gpus") or 0)
            if gpus > 0 and not self._gpu_info(ctx)["available"]:
                continue
            info = self.task_image(ctx, entry, record)
            task_dir = self._task_dir(ctx, entry, record)
            variants: list[tuple[str, bool]] = [("oracle", True), ("noop", False)]
            if record.reference.get("has_negative_control"):
                variants.append(("negative", False))

            for variant, expected in variants:
                name = f"dynbench-phi-ctrl-{variant}-" + sha(run_id(ctx.stamp, record.task.task_id, variant, uuid.uuid4().hex[:8]))[:12]
                with self._acquire_gpu_slot(ctx, gpus) as gpu_dev:
                    if gpu_dev is not None:
                        ctx._cache["phibench-gpu-slot:" + name] = gpu_dev
                    try:
                        self._start(ctx, info["image_id"], name, limits=info.get("limits"), gpus=gpus, gpu_device=gpu_dev)
                        try:
                            self._assert_zero_leak_and_fingerprint(ctx, name)
                            if variant in ("oracle", "negative"):
                                self._apply_solve_variant(ctx, task_dir, name, variant)
                            graded = self._grade_container(ctx, entry, record, name)
                        finally:
                            self._stop(ctx, name)
                    finally:
                        ctx._cache.pop("phibench-gpu-slot:" + name, None)
                observed = graded["passed"]
                completed = bool(graded.get("grader_executed_in_docker")) and graded.get("grader_status") == "completed"
                rows.append({
                    "control": variant,
                    "task_id": record.task.task_id,
                    "expected_pass": expected,
                    "observed_pass": observed,
                    "ok": (observed is expected) and completed,
                    "grader_status": graded.get("grader_status"),
                    "reward": graded.get("reward"),
                    "speedup": graded.get("speedup"),
                    "ref_speedup": graded.get("ref_speedup"),
                })
        return rows
