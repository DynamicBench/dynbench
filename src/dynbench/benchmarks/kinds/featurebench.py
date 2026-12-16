"""``featurebench``: end-to-end feature-development tasks (LiberCoders/FeatureBench, MIT).

Implements the official FeatureBench Level-1 masked-repository workflow with strict
zero-leak isolation and fresh offline container grading:

1. **Zero-leak agent initialization** (before Turn 1):
   - Restores ``/testbed`` from ``/root/my_repo`` and immediately deletes ``/root/my_repo``
     so the unmasked repository is completely unreachable by the agent.
   - Applies the task's ``mask_patch`` to remove the target feature and immediately deletes
     ``/tmp/mask.patch``.
   - Deletes all ``FAIL_TO_PASS`` test files, removes unmasked parallel sources
     (e.g. MLflow ``libs/{skinny,tracing}/mlflow``), and purges all stale Python bytecode
     (``__pycache__``, ``*.pyc``, ``*.pyo``).
   - Deletes ``.git`` and initializes a fresh single-commit git repository so git history
     never leaks the unmasked implementation or hidden tests.
   - Asserts zero-leak postconditions before Turn 1 begins.
2. **Fresh offline grading** (``--network none``):
   - Starts a brand-new container from the exact pinned OCI image digest, reproduces the
     exact Turn-0 masked baseline, applies the candidate unified diff, deletes any
     candidate-created F2P test files, restores all P2P test files strictly from ``HEAD``,
     reverse-applies ``test_patch`` to restore the hidden official F2P tests, and runs the
     official FeatureBench pytest commands under conda env ``testbed``.
   - Malformed, empty, oversized, or unapplicable patches deterministically return
     ``passed: False`` (never ``passed: None`` / ``grader_error``).
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import tempfile
import time
import uuid
from pathlib import PurePosixPath

from ..base import register, run_id, sha
from .repo_patch import (
    VALID_DIGEST_RE,
    VALID_IMAGE_RE,
    _pull_ref,
    build_test_restore_commands,
    extract_diff_paths,
    host_capped_limits,
)
from .terminal import TerminalTask

START_MARKER = ">>>>> DYN_FB_START_TEST_OUTPUT <<<<<"
END_MARKER = ">>>>> DYN_FB_END_TEST_OUTPUT <<<<<"

MAX_PATCH_BYTES = 5 * 1024 * 1024

FORBIDDEN_PAYLOAD_KEYS = frozenset({
    "reference",
    "patch",
    "mask_patch",
    "gold_patch",
    "test_patch",
    "FAIL_TO_PASS",
    "PASS_TO_PASS",
})

FEATUREBENCH_APPLY = (
    "git apply --whitespace=fix --verbose",
    "git apply -v --3way --recount --ignore-space-change --whitespace=nowarn",
)

MALFORMED_CONTROL_PATCH = (
    b"diff --git a/__dynbench_fb_nonexistent__ b/__dynbench_fb_nonexistent__\n"
    b"--- a/__dynbench_fb_nonexistent__\n"
    b"+++ b/__dynbench_fb_nonexistent__\n"
    b"@@ -1,2 +1,2 @@\n"
    b"-sentinel_line_that_does_not_exist\n"
    b"+corrupted_replacement_line\n"
)

SYSTEM_PROMPT = """You are implementing a requested feature in the Python repository at {workdir} inside an offline container.
There is no Internet access. Use only the files, conda environment (`testbed`), and tools already present in the container.
Each turn, reply with exactly one fenced ```bash code block containing the next command(s) to run.
Commands run non-interactively with bash in {workdir} (conda env `testbed` activated) and a {timeout}s time limit;
do not start editors, pagers, or other interactive programs. You will see the exit code and the last part of the output.
Implement the complete feature cleanly so both new hidden feature tests and existing regression tests pass in a fresh container.
Your submission is the git diff of {workdir} against its starting commit when you stop, so leave only the changes you mean to submit.
When you are finished, reply with the single word DONE and no code block.
You have at most {steps} turns."""


# ---- Official FeatureBench identifier validation & patch reversal utilities ----


def normalize_test_id(value: object, *, field: str = "test ID") -> str:
    """Port of ``featurebench/utils/identifiers.py:normalize_test_id``."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    normalized = value.strip()
    if "\\" in normalized or any(ord(ch) < 32 or ord(ch) == 127 for ch in normalized):
        raise ValueError(f"{field} contains an invalid character")
    file_part, sep, selector = normalized.partition("::")
    if sep and not selector:
        raise ValueError(f"{field} has an empty test selector")
    if file_part.startswith("/testbed/"):
        file_part = file_part[len("/testbed/"):]
    elif file_part.startswith("/"):
        raise ValueError(f"{field} must resolve inside /testbed")
    while file_part.startswith("./"):
        file_part = file_part[2:]
    p = PurePosixPath(file_part)
    if not file_part or p.is_absolute() or ".." in p.parts:
        raise ValueError(f"{field} must not traverse outside /testbed")
    canonical = p.as_posix()
    if canonical in {"", "."}:
        raise ValueError(f"{field} must name a test file")
    return canonical + (f"::{selector}" if sep else "")


def test_file_rel(test_id: str) -> str:
    """Return the repository-relative file path portion of a normalized test ID."""
    return normalize_test_id(test_id).split("::", 1)[0]


def normalize_patch_content(patch_content: str) -> str:
    if patch_content and not patch_content.endswith("\n"):
        return patch_content + "\n"
    return patch_content


def reverse_unified_patch(patch_text: str) -> str:
    """Port of ``featurebench/harness/utils.py:reverse_unified_patch``."""
    if not patch_text:
        return patch_text
    hunk_re = re.compile(r"^@@ -(\d+(?:,\d+)?) \+(\d+(?:,\d+)?) @@(.*)$")
    out: list[str] = []
    for line in patch_text.splitlines():
        if line.startswith("--- "):
            out.append("+++ " + line[4:])
        elif line.startswith("+++ "):
            out.append("--- " + line[4:])
        elif (m := hunk_re.match(line)) is not None:
            old_r, new_r, tail = m.groups()
            out.append(f"@@ -{new_r} +{old_r} @@{tail}")
        elif line.startswith("new file mode "):
            out.append(line.replace("new file mode ", "deleted file mode ", 1))
        elif line.startswith("deleted file mode "):
            out.append(line.replace("deleted file mode ", "new file mode ", 1))
        elif line.startswith("old mode "):
            out.append(line.replace("old mode ", "new mode ", 1))
        elif line.startswith("new mode "):
            out.append(line.replace("new mode ", "old mode ", 1))
        elif line.startswith("rename from "):
            out.append(line.replace("rename from ", "rename to ", 1))
        elif line.startswith("rename to "):
            out.append(line.replace("rename to ", "rename from ", 1))
        elif line.startswith("copy from "):
            out.append(line.replace("copy from ", "copy to ", 1))
        elif line.startswith("copy to "):
            out.append(line.replace("copy to ", "copy from ", 1))
        elif line.startswith("+") and not line.startswith("+++ "):
            out.append("-" + line[1:])
        elif line.startswith("-") and not line.startswith("--- "):
            out.append("+" + line[1:])
        else:
            out.append(line)
    return "\n".join(out) + ("\n" if patch_text.endswith("\n") else "")


def _norm_patch_path(path: str) -> str:
    p = str(path).strip()
    if p.startswith("a/") or p.startswith("b/"):
        p = p[2:]
    if p.startswith("./"):
        p = p[2:]
    return p


def preprocess_hf_patch(patch_text: str, fail_to_pass: list[str] | None) -> str:
    """Port of ``featurebench/harness/utils.py:preprocess_hf_patch`` (mask -> gold fix patch)."""
    reversed_patch = reverse_unified_patch(patch_text)
    excluded = {_norm_patch_path(p).split("::", 1)[0] for p in (fail_to_pass or []) if isinstance(p, str) and p.strip()}
    if not reversed_patch or not excluded:
        return reversed_patch
    lines = reversed_patch.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        if not lines[i].startswith("diff --git "):
            out.append(lines[i])
            i += 1
            continue
        start = i
        i += 1
        while i < len(lines) and not lines[i].startswith("diff --git "):
            i += 1
        block = lines[start:i]
        parts = block[0].strip().split()
        drop = False
        if len(parts) >= 4:
            drop = _norm_patch_path(parts[2]) in excluded or _norm_patch_path(parts[3]) in excluded
        if not drop:
            out.extend(block)
    return "".join(out)


# ---- Official FeatureBench pytest log parsers (LiberCoders/FeatureBench) ----


def parse_log_pytest(log: str) -> dict[str, str]:
    """Port of ``featurebench/harness/test_parsers.py:parse_log_pytest``."""
    status_map: dict[str, str] = {}
    if not log or not log.strip():
        return status_map
    lines = log.split("\n")
    start = -1
    for i, line in enumerate(lines):
        if "short test summary info" in line.lower():
            start = i + 1
            break
    if start == -1:
        return status_map
    for raw in lines[start:]:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("===") and ("passed" in line or "failed" in line or "error" in line):
            break
        test_name: str | None = None
        status: str | None = None
        if line.startswith("PASSED "):
            m = re.match(r"PASSED\s+(.+?)(?:\s+-\s+.*)?$", line)
            if m:
                test_name, status = m.group(1).strip(), "PASSED"
        elif line.startswith("FAILED "):
            m = re.match(r"FAILED\s+(.+?)(?:\s+-\s+.*)?$", line)
            if m:
                test_name, status = m.group(1).strip(), "FAILED"
        elif line.startswith("ERROR "):
            m = re.match(r"ERROR\s+(.+?)(?:\s+-\s+.*)?$", line)
            if m:
                test_name, status = m.group(1).strip(), "ERROR"
        elif line.startswith("XFAIL "):
            m = re.match(r"XFAIL\s+(.+?)(?:\s+-\s+.*)?$", line)
            if m:
                test_name, status = m.group(1).strip(), "XFAIL"
        elif line.startswith("SKIPPED "):
            m = re.match(r"SKIPPED\s+\[\d+\]\s+(.+?)(?::\d+)?:\s+.*$", line)
            if m:
                test_name, status = m.group(1).strip(), "SKIPPED"
        if test_name and status:
            status_map[test_name] = status
    return status_map


def parse_log_pytest_with_subfailed(log: str) -> dict[str, str]:
    """Port of ``featurebench/harness/test_parsers.py:parse_log_pytest_with_subfailed`` (meson)."""
    status_map: dict[str, str] = {}
    if not log or not log.strip():
        return status_map
    lines = log.split("\n")
    start = -1
    for i, line in enumerate(lines):
        if "short test summary info" in line.lower():
            start = i + 1
            break
    if start == -1:
        return status_map
    subfailed_counts: dict[str, int] = {}
    for raw in lines[start:]:
        line = raw.strip()
        if not line:
            continue
        if line.startswith("===") and ("passed" in line or "failed" in line or "error" in line):
            break
        test_name: str | None = None
        status: str | None = None
        is_subfailed = False
        if line.startswith("SUBFAILED"):
            m = re.match(r"SUBFAILED(?:\([^)]*\))?\s+(.+?)(?:\s+-\s+.*)?$", line)
            if m:
                test_name, status, is_subfailed = m.group(1).strip(), "FAILED", True
        elif line.startswith("PASSED "):
            m = re.match(r"PASSED\s+(.+?)(?:\s+-\s+.*)?$", line)
            if m:
                test_name, status = m.group(1).strip(), "PASSED"
        elif line.startswith("FAILED "):
            m = re.match(r"FAILED\s+(.+?)(?:\s+-\s+.*)?$", line)
            if m:
                test_name, status = m.group(1).strip(), "FAILED"
        elif line.startswith("ERROR "):
            m = re.match(r"ERROR\s+(.+?)(?:\s+-\s+.*)?$", line)
            if m:
                test_name, status = m.group(1).strip(), "ERROR"
        elif line.startswith("XFAIL "):
            m = re.match(r"XFAIL\s+(.+?)(?:\s+-\s+.*)?$", line)
            if m:
                test_name, status = m.group(1).strip(), "XFAIL"
        elif line.startswith("SKIPPED "):
            m = re.match(r"SKIPPED\s+\[\d+\]\s+(.+?)(?::\d+)?:\s+.*$", line)
            if m:
                test_name, status = m.group(1).strip(), "SKIPPED"
        if test_name and status:
            if is_subfailed:
                subfailed_counts[test_name] = subfailed_counts.get(test_name, 0) + 1
                status_map[f"{test_name}[{subfailed_counts[test_name]}]"] = status
            else:
                status_map[test_name] = status
    return status_map


def parse_log_pytest_verbose(log: str) -> dict[str, str]:
    """Port of ``featurebench/harness/test_parsers.py:parse_log_pytest_verbose`` (pydantic)."""
    status_map: dict[str, str] = {}
    if not log or not log.strip():
        return status_map
    statuses = ("PASSED", "FAILED", "ERROR", "XFAIL", "SKIPPED")
    for raw in log.split("\n"):
        line = raw.strip()
        if line.startswith("===") and ("test session starts" not in line):
            break
        if not line:
            continue
        for st in statuses:
            if f" {st} " in line or f" {st}\t" in line or line.endswith(f" {st}"):
                test_name = line.split(st, 1)[0].strip()
                if "::" in test_name:
                    status_map[test_name] = st
                    break
    return status_map


PARSERS = {
    "pytest": parse_log_pytest,
    "pytest_subfailed": parse_log_pytest_with_subfailed,
    "pytest_verbose": parse_log_pytest_verbose,
}


def extract_framed_section(output: str) -> str:
    if START_MARKER not in output:
        return output
    after = output.split(START_MARKER, 1)[1]
    return after.split(END_MARKER, 1)[0] if END_MARKER in after else after


def grade_status_map(status_map: dict[str, str]) -> tuple[list[str], list[str]]:
    """Port of ``featurebench/harness/grading.py`` PASS_AND_FAIL mode."""
    success: list[str] = []
    failure: list[str] = []
    for name, st in status_map.items():
        if st in ("PASSED", "XFAIL"):
            success.append(name)
        elif st in ("FAILED", "ERROR"):
            failure.append(name)
    return success, failure


def build_p2p_restore_commands(p2p_tests: list[str]) -> list[str]:
    """Build bash commands restoring every P2P test file strictly from HEAD."""
    return build_test_restore_commands(sorted({test_file_rel(t) for t in p2p_tests}))


@register
class FeatureBenchTask(TerminalTask):
    name = "featurebench"
    grader_id = "docker/featurebench-resolved/v1"
    max_steps = 80
    command_timeout = 180
    test_timeout = 600
    image_platform = "linux/amd64"
    limits = {"cpus": 4, "memory": "8g", "pids": 1024}

    # ---- catalog
    def check_entry(self, root, entry) -> None:
        if not entry.get("tasks") or not entry.get("source"):
            raise ValueError(f"{entry['benchmark_id']}: tasks and source required for featurebench")
        source_path = root / entry["source"]
        if not source_path.is_file():
            raise ValueError(f"{entry['benchmark_id']}: source file missing: {entry['source']}")
        source = json.loads(source_path.read_text(encoding="utf-8"))
        for key in ("revision", "license"):
            if not source.get(key):
                raise ValueError(f"{entry['benchmark_id']}: source.json needs {key}")

    def requirements(self, root, entry) -> dict:
        source = json.loads((root / entry["source"]).read_text(encoding="utf-8"))
        return {
            "environment": self.environment,
            "dataset": f"{source.get('location', entry['benchmark_id'])}@{source['revision']}",
            "images": "official per-repo FeatureBench Docker images (digest-pinned), pulled on demand",
            "network": "none",
            "isolation": "masked-turn0-zero-leak-and-fresh-container-per-grade",
        }

    def question(self, payload: dict) -> str:
        return str(payload.get("problem_statement") or "")

    def agent_workdir(self, record) -> str:
        return str(record.task.payload.get("workdir") or "/testbed")

    def leaks(self, record, prompt: str) -> bool:
        if FORBIDDEN_PAYLOAD_KEYS & set(record.task.payload):
            return True
        ref = record.reference or {}
        for key in ("mask_patch", "gold_patch", "test_patch"):
            val = ref.get(key)
            if isinstance(val, str) and len(val.strip()) >= 16 and val.strip() in prompt:
                return True
        return False

    # ---- image & limits
    def host_capped_limits(self, ctx, record) -> dict:
        return host_capped_limits(self._docker(ctx), ctx, record, self.limits)

    def task_image(self, ctx, entry, record) -> dict:
        def pull():
            docker = self._docker(ctx)
            raw_image = record.task.payload["image"]
            digest = record.task.payload.get("image_digest")
            target_ref = _pull_ref(raw_image, digest)
            chosen_ref = None
            image_id = ""
            insp = docker("image", "inspect", "--format={{.Id}}", target_ref, check=False)
            if insp.returncode == 0 and (insp.stdout or b"").strip():
                chosen_ref = target_ref
                image_id = insp.stdout.decode().strip()
            elif raw_image != target_ref:
                rd = docker("image", "inspect", "--format={{.Id}}\t{{json .RepoDigests}}", raw_image, check=False)
                if rd.returncode == 0:
                    raw_out = (rd.stdout or b"").decode("utf-8", "replace").strip()
                    id_part, _, digests_part = raw_out.partition("\t")
                    try:
                        repo_digests = json.loads(digests_part or "[]") or []
                    except ValueError:
                        repo_digests = []
                    if id_part.strip() and any(d.endswith("@" + digest) for d in repo_digests if isinstance(d, str)):
                        chosen_ref = raw_image
                        image_id = id_part.strip()
            if chosen_ref is None:
                docker("pull", "-q", "--platform", self.image_platform, target_ref, timeout=3600)
                chosen_ref = target_ref
                image_id = docker("image", "inspect", "--format={{.Id}}", chosen_ref).stdout.decode().strip()
            slug = re.sub(r"[^a-z0-9._-]+", "-", record.task.task_id.lower()).strip("-")[:80] or "task"
            docker("tag", image_id, f"dynbench-featurebench/{slug}:{sha(chosen_ref)[:12]}", check=False)
            return {
                "image": target_ref,
                "image_id": image_id,
                "platform": self.image_platform,
                "source": "official",
                "limits": self.host_capped_limits(ctx, record),
            }

        return ctx.cached(f"fb-image:{entry['benchmark_id']}:{record.task.payload['image']}", pull)

    def prepare(self, ctx, entry, records) -> dict:
        from ...execution.locality import parallel_prepare_records, resolve_prepare_jobs
        jobs = resolve_prepare_jobs(ctx, len(records))
        images, failed = parallel_prepare_records(
            records,
            lambda r: self.task_image(ctx, entry, r),
            max_workers=jobs,
        )
        return {"benchmark_id": entry["benchmark_id"], "prepared": not failed, "images": images, "failed": failed}

    def _environment(self, info: dict, ctx=None) -> dict:
        return {
            **(self.platform_fields(ctx, info.get("platform")) if ctx is not None else {}),
            "task_image": info["image"],
            "task_image_id": info["image_id"],
            "image_source": info.get("source", "official"),
            "network": "none",
            "limits": info.get("limits") or self.limits,
        }

    # ---- container lifecycle & zero-leak Level-1 masking
    def _start(self, ctx, image_id: str, name: str, network: str = "none", platform: str | None = None,
               limits: dict | None = None) -> None:
        limits = limits or self.limits
        chosen = platform or self.image_platform
        ctx._cache["container-platform:" + name] = chosen
        plat_args = ["--platform", chosen] if chosen else []
        self._docker(ctx)(
            "run", "-d", *plat_args,
            "--name", name,
            "--label", f"dynbench={self.name}",
            "--init",
            "--network", network,
            "--security-opt=no-new-privileges",
            "--cpus", str(limits["cpus"]),
            "--memory", str(limits["memory"]),
            "--pids-limit", str(limits["pids"]),
            "--entrypoint", "sleep",
            image_id, "infinity",
            timeout=120,
        )

    def _exec(self, ctx, name: str, command: str, timeout: int) -> dict:
        workdir = ctx._cache.get("container-workdir:" + name) or "/testbed"
        conda_prefix = (
            "source /opt/miniconda3/etc/profile.d/conda.sh >/dev/null 2>&1 && "
            "conda activate testbed >/dev/null 2>&1; "
        )
        started = time.time()
        try:
            done = self._docker(ctx)(
                "exec", "-w", workdir, name,
                "timeout", "-k", "5", str(timeout),
                "bash", "-c", conda_prefix + command,
                timeout=timeout + 30,
                check=False,
            )
            code, out = done.returncode, (done.stdout or b"") + (done.stderr or b"")
        except subprocess.TimeoutExpired:
            code, out = None, b""
        return {
            "exit_code": code,
            "timed_out": code in (None, 124, 137),
            "output": out.decode("utf-8", "replace"),
            "seconds": round(time.time() - started, 2),
        }

    def _copy_in(self, ctx, name: str, data: bytes, target: str) -> None:
        with tempfile.NamedTemporaryFile(prefix="dynbench-fb-") as handle:
            handle.write(data)
            handle.flush()
            self._docker(ctx)("cp", handle.name, f"{name}:{target}")

    def _prepare_masked_repo(self, ctx, name: str, record, *, delete_my_repo: bool = True) -> str:
        """Prepare the exact official FeatureBench Level-1 masked repository baseline.

        When ``delete_my_repo`` is True (ALWAYS True for the agent container), ``/root/my_repo``,
        ``/tmp/mask.patch``, F2P tests, MLflow parallel sources, stale ``.pyc`` caches, and all
        prior ``.git`` history are destroyed and verified absent before Turn 1.
        """
        docker = self._docker(ctx)
        ref = record.reference or {}
        repo = str(record.task.payload.get("repo") or "")
        mask_patch = normalize_patch_content(str(ref.get("mask_patch") or ""))
        f2p_files = sorted({test_file_rel(t) for t in (ref.get("FAIL_TO_PASS") or [])})

        if mask_patch.strip():
            self._copy_in(ctx, name, mask_patch.encode("utf-8"), "/tmp/mask.patch")

        lines = [
            "set -euo pipefail",
            "source /opt/miniconda3/etc/profile.d/conda.sh",
            "conda activate testbed",
            "rm -rf /testbed/* /testbed/.[!.]* /testbed/..?* 2>/dev/null || true",
            "cp -a /root/my_repo/. /testbed/",
        ]
        if delete_my_repo:
            lines.append("rm -rf /root/my_repo")
        lines.append("cd /testbed")
        if mask_patch.strip():
            lines.append("git apply --whitespace=fix /tmp/mask.patch")
            lines.append("rm -f /tmp/mask.patch")
        for f2p in f2p_files:
            lines.append(f"rm -f -- {shlex.quote('/testbed/' + f2p)}")
        if repo == "mlflow/mlflow":
            # Official FeatureBench MlflowParallelSourcesFix (featurebench/environment_fixes/mlflow.py)
            lines.append("rm -rf -- /testbed/libs/skinny/mlflow /testbed/libs/tracing/mlflow")
        # Clear stale Python bytecode copied from pristine image
        lines.append("find /testbed -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true")
        lines.append("find /testbed -type f \\( -name '*.pyc' -o -name '*.pyo' \\) -delete 2>/dev/null || true")
        # Re-initialize fresh single-commit git repo (zero git-history leak)
        lines.extend([
            "rm -rf /testbed/.git",
            "git init -q",
            'git config user.email "fb@bench.com"',
            'git config user.name "FeatureBench"',
            "git add -A",
            'git commit -q -m "Initial commit for FeatureBench" --allow-empty',
        ])
        # Strict zero-leak assertions
        if delete_my_repo:
            lines.append("test ! -e /root/my_repo")
        lines.append("test ! -e /tmp/mask.patch")
        for f2p in f2p_files:
            lines.append(f"test ! -e {shlex.quote('/testbed/' + f2p)}")
        lines.append("test \"$(git rev-list --count HEAD)\" -eq 1")
        lines.append("git rev-parse HEAD")

        script = "\n".join(lines) + "\n"
        self._copy_in(ctx, name, script.encode("utf-8"), "/tmp/dynbench_fb_init.sh")
        done = docker(
            "exec", name, "bash", "-c",
            "bash /tmp/dynbench_fb_init.sh && rm -f /tmp/dynbench_fb_init.sh",
            timeout=600,
        )
        start_sha = (done.stdout or b"").decode("utf-8", "replace").strip().splitlines()[-1].strip()
        return start_sha

    def collect_patch(self, ctx, name: str, record, start_sha: str) -> bytes:
        docker = self._docker(ctx)
        workdir = self.agent_workdir(record)
        done = docker(
            "exec", "-w", workdir, name, "bash", "-c",
            "git -c core.fileMode=false add -A >/dev/null 2>&1; "
            f"git -c core.fileMode=false diff --cached --no-ext-diff --no-color {shlex.quote(start_sha)}",
            timeout=300, check=False,
        )
        return done.stdout or b""

    # ---- grading in a fresh offline container
    def grade_patch(
        self,
        ctx,
        entry,
        record,
        patch: bytes,
        info: dict | None = None,
        *,
        run_tests_on_empty: bool = False,
    ) -> dict:
        info = info or self.task_image(ctx, entry, record)
        ref = record.reference or {}
        started = time.time()
        if not patch.strip() and not run_tests_on_empty:
            return {
                "grader_status": "empty_patch",
                "grader_executed_in_docker": False,
                "grader_exit_code": None,
                "grader_seconds": round(time.time() - started, 2),
                "grader_output_sha256": sha(""),
                "grader_network": "none",
                "patch_sha256": sha(patch),
                "patch_bytes": len(patch),
                "patch_applied_with": None,
                "image_source": info.get("source", "official"),
                "resolved": False,
                "passed": False,
            }
        if len(patch) > MAX_PATCH_BYTES:
            return {
                "grader_status": "patch_too_large",
                "grader_executed_in_docker": False,
                "grader_exit_code": None,
                "grader_seconds": round(time.time() - started, 2),
                "grader_output_sha256": sha(""),
                "grader_network": "none",
                "patch_sha256": sha(patch),
                "patch_bytes": len(patch),
                "patch_applied_with": None,
                "image_source": info.get("source", "official"),
                "resolved": False,
                "passed": False,
            }

        name = "dynbench-fb-grade-" + sha(run_id(ctx.stamp, record.task.task_id, sha(patch), uuid.uuid4().hex[:8]))[:16]
        docker = self._docker(ctx)
        applied: str | None = None
        f2p_output = ""
        f2p_code: int | None = None
        p2p_outputs: list[tuple[str, int | None, str]] = []
        self._start(ctx, info["image_id"], name, network="none", platform=info.get("platform"), limits=info.get("limits"))
        try:
            self._prepare_masked_repo(ctx, name, record, delete_my_repo=True)
            if patch.strip():
                norm_patch = normalize_patch_content(patch.decode("utf-8", "replace")).encode("utf-8")
                self._copy_in(ctx, name, norm_patch, "/tmp/candidate_patch.diff")
                for idx, cmd in enumerate(FEATUREBENCH_APPLY):
                    if idx > 0:
                        docker("exec", "-w", "/testbed", name, "bash", "-c", "git reset --hard HEAD && git clean -fd",
                               timeout=120, check=False)
                    done = docker(
                        "exec", "-w", "/testbed", name, "bash", "-c",
                        f"{cmd} /tmp/candidate_patch.diff",
                        timeout=180, check=False,
                    )
                    if done.returncode == 0:
                        applied = cmd
                        break
                docker("exec", name, "rm", "-f", "/tmp/candidate_patch.diff", check=False, timeout=30)
                if applied is None:
                    return {
                        "grader_status": "patch_apply_failed",
                        "grader_executed_in_docker": True,
                        "grader_exit_code": 1,
                        "grader_seconds": round(time.time() - started, 2),
                        "grader_output_sha256": sha(""),
                        "grader_network": "none",
                        "patch_sha256": sha(patch),
                        "patch_bytes": len(patch),
                        "patch_applied_with": None,
                        "image_source": info.get("source", "official"),
                        "resolved": False,
                        "passed": False,
                    }

            # Anti-cheat test restoration: purge candidate F2P files, restore P2P and all
            # test_patch paths strictly from HEAD, then reverse-apply official test_patch.
            f2p_tests = [normalize_test_id(t) for t in (ref.get("FAIL_TO_PASS") or [])]
            p2p_tests = [normalize_test_id(t) for t in (ref.get("PASS_TO_PASS") or [])]
            f2p_files = sorted({test_file_rel(t) for t in f2p_tests})
            test_patch = normalize_patch_content(str(ref.get("test_patch") or ""))
            test_patch_files = extract_diff_paths(test_patch) if test_patch.strip() else []
            if test_patch.strip():
                self._copy_in(ctx, name, test_patch.encode("utf-8"), "/tmp/test_patch.diff")

            restore_targets = sorted(
                {test_file_rel(t) for t in p2p_tests} | set(test_patch_files) | set(f2p_files)
            )
            restore_cmds = [
                "set -euo pipefail",
                "cd /testbed",
                *build_test_restore_commands(restore_targets),
                *[f"rm -rf -- {shlex.quote(f)}" for f in f2p_files],
            ]
            if test_patch.strip():
                restore_cmds.extend([
                    "if ! git apply --reverse --whitespace=fix /tmp/test_patch.diff; then",
                    "  git apply --reverse --3way --recount --ignore-space-change --whitespace=nowarn /tmp/test_patch.diff",
                    "fi",
                    "rm -f /tmp/test_patch.diff",
                ])
            self._copy_in(ctx, name, ("\n".join(restore_cmds) + "\n").encode("utf-8"), "/tmp/dynbench_fb_restore.sh")
            restore_done = docker(
                "exec", "-w", "/testbed", name, "bash", "-c",
                "bash /tmp/dynbench_fb_restore.sh && rm -f /tmp/dynbench_fb_restore.sh",
                timeout=180, check=False,
            )
            if restore_done.returncode != 0:
                restore_out = ((restore_done.stdout or b"") + (restore_done.stderr or b"")).decode("utf-8", "replace")
                return {
                    "grader_status": "test_patch_apply_failed",
                    "grader_executed_in_docker": False,
                    "grader_exit_code": restore_done.returncode,
                    "grader_seconds": round(time.time() - started, 2),
                    "grader_output_sha256": sha(restore_out),
                    "grader_network": "none",
                    "patch_sha256": sha(patch),
                    "patch_bytes": len(patch),
                    "patch_applied_with": applied,
                    "image_source": info.get("source", "official"),
                    "passed": None,
                }

            test_cmd = str(ref.get("test_cmd") or "pytest -rA --tb=short --color=no --timeout=10")
            base_timeout = int(ref.get("timeout_run") or self.test_timeout)
            limit = self.scaled(ctx, base_timeout, info.get("platform"))

            def _run_pytest(args_list: list[str], tag: str) -> tuple[int | None, str]:
                quoted = " ".join(shlex.quote("/testbed/" + a) for a in args_list)
                run_script = "\n".join([
                    "#!/bin/bash",
                    "set -uo pipefail",
                    "source /opt/miniconda3/etc/profile.d/conda.sh",
                    "conda activate testbed",
                    "cd /testbed",
                    f"echo {shlex.quote(START_MARKER)}",
                    "set +e",
                    f"{test_cmd} {quoted} 2>&1",
                    "RC=$?",
                    f"echo {shlex.quote(END_MARKER)}",
                    "exit $RC",
                ]) + "\n"
                script_path = f"/tmp/dynbench_fb_run_{tag}.sh"
                self._copy_in(ctx, name, run_script.encode("utf-8"), script_path)
                try:
                    done = docker(
                        "exec", "-w", "/testbed", name,
                        "timeout", "-k", "10", str(limit),
                        "/bin/bash", script_path,
                        timeout=limit + 60, check=False,
                    )
                    out_txt = ((done.stdout or b"") + (done.stderr or b"")).decode("utf-8", "replace")
                    return done.returncode, out_txt
                except subprocess.TimeoutExpired:
                    return None, ""

            f2p_code, f2p_output = _run_pytest(f2p_tests, "f2p")
            # Run P2P regression tests only if F2P passed (saves container time on broken/empty patches)
            if f2p_code == 0 and p2p_tests:
                for idx, p2p in enumerate(p2p_tests, start=1):
                    rc, out_txt = _run_pytest([p2p], f"p2p_{idx}")
                    p2p_outputs.append((p2p, rc, out_txt))
                    if rc != 0:
                        break
        finally:
            self._stop(ctx, name)

        combined_output = f2p_output + "\n" + "\n".join(o for _, _, o in p2p_outputs)
        infra_timeout = (f2p_code is None) or any(rc is None for _, rc, _ in p2p_outputs)
        test_timed_out = (f2p_code in (124, 137)) or any(rc in (124, 137) for _, rc, _ in p2p_outputs)
        if infra_timeout:
            return {
                "grader_status": "grader_timeout",
                "grader_executed_in_docker": False,
                "grader_exit_code": None,
                "grader_seconds": round(time.time() - started, 2),
                "grader_output_sha256": sha(combined_output),
                "grader_network": "none",
                "patch_sha256": sha(patch),
                "patch_bytes": len(patch),
                "patch_applied_with": applied,
                "image_source": info.get("source", "official"),
                "passed": None,
            }

        parser_name = str(ref.get("parser_name") or "pytest")
        parser_fn = PARSERS.get(parser_name, parse_log_pytest)
        f2p_map = parser_fn(extract_framed_section(f2p_output))
        f2p_ok_list, f2p_fail_list = grade_status_map(f2p_map)

        p2p_ok_total = 0
        p2p_fail_total = 0
        p2p_all_zero = True
        for _, rc, out_txt in p2p_outputs:
            if rc != 0:
                p2p_all_zero = False
            pm = parser_fn(extract_framed_section(out_txt))
            ok_l, fl_l = grade_status_map(pm)
            p2p_ok_total += len(ok_l)
            p2p_fail_total += len(fl_l)

        f2p_total = len(f2p_ok_list) + len(f2p_fail_list)
        f2p_pass_rate = round(len(f2p_ok_list) / f2p_total, 4) if f2p_total > 0 else 0.0
        f2p_success = (f2p_code == 0) and (len(f2p_ok_list) > 0) and (len(f2p_fail_list) == 0)
        p2p_success = p2p_all_zero and (p2p_fail_total == 0)
        resolved = bool(f2p_success and p2p_success and not test_timed_out)
        passed = bool(patch.strip()) and applied is not None and resolved

        return {
            "grader_status": "test_timeout" if test_timed_out else "completed",
            "grader_executed_in_docker": True,
            "grader_exit_code": f2p_code,
            "grader_seconds": round(time.time() - started, 2),
            "grader_output_sha256": sha(combined_output),
            "grader_network": "none",
            "patch_sha256": sha(patch),
            "patch_bytes": len(patch),
            "patch_files": len(re.findall(rb"(?m)^diff --git ", patch)),
            "patch_applied_with": applied,
            "image_source": info.get("source", "official"),
            "f2p_passed": len(f2p_ok_list),
            "f2p_failed": len(f2p_fail_list),
            "f2p_pass_rate": f2p_pass_rate,
            "p2p_passed": p2p_ok_total,
            "p2p_failed": p2p_fail_total,
            "parser_name": parser_name,
            "resolved": resolved,
            "passed": passed,
        }

    # ---- model episode
    def run_task(self, ctx, entry, record, model) -> dict:
        if ctx.options.get("harness") is not None:
            return self.run_injected(ctx, entry, record, model)
        info = self.task_image(ctx, entry, record)
        workdir = self.agent_workdir(record)
        steps = self.resolve_max_steps(ctx, entry)
        spec = self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model))
        system = SYSTEM_PROMPT.format(workdir=workdir, timeout=self.command_timeout, steps=steps)
        instruction = self.question(record.task.payload)
        row = self.base_row(ctx, entry, record, model, spec, system + "\n" + instruction)
        row["reference_in_model_input"] = self.leaks(record, system + "\n" + instruction)
        row.update(environment=self._environment(info, ctx), max_steps=steps, agent_protocol="bash-block-per-turn/v1")
        messages = [{"role": "system", "content": system}, {"role": "user", "content": instruction}]
        name = "dynbench-fb-" + sha(run_id(ctx.stamp, model.endpoint.config_id, record.task.task_id, uuid.uuid4().hex[:8]))[:16]
        started = time.time()
        self._start(ctx, info["image_id"], name, network="none", platform=info.get("platform"), limits=info.get("limits"))
        ctx._cache["container-workdir:" + name] = workdir
        try:
            start_sha = self._prepare_masked_repo(ctx, name, record, delete_my_repo=True)
            episode = self.episode(ctx, model, spec, messages, name, steps)
            fields = self.episode_fields(episode)
            patch = b"" if fields["status"] == "model_error" else self.collect_patch(ctx, name, record, start_sha)
        finally:
            ctx._cache.pop("container-workdir:" + name, None)
            self._stop(ctx, name)
        if fields["status"] == "model_error":
            grading = {
                "grader_status": "abstained",
                "grader_executed_in_docker": False,
                "grader_exit_code": None,
                "grader_seconds": 0.0,
                "grader_network": "none",
                "passed": None,
            }
            passed = None
        else:
            grading = self.grade_patch(ctx, entry, record, patch, info=info)
            model_failed = grading["grader_status"] in ("patch_apply_failed", "patch_too_large")
            scored = grading["grader_executed_in_docker"] or not patch.strip() or model_failed
            passed = grading["passed"] if scored else None
            if passed is None and grading.get("passed") is not None:
                grading = {**grading, "passed": None}
        row.update(
            fields,
            latency_s=round(time.time() - started, 2),
            grading=grading,
            passed=passed,
        )
        return row

    # ---- injected harness support (harness/v1)
    def injected_instruction(self, ctx, entry, record) -> str:
        return self.question(record.task.payload)

    def before_agent(self, ctx, entry, record, name: str) -> str:
        return self._prepare_masked_repo(ctx, name, record, delete_my_repo=True)

    def collect_submission(self, ctx, entry, record, name: str, state) -> bytes:
        return self.collect_patch(ctx, name, record, state)

    def grade_injected(self, ctx, entry, record, name: str, submission) -> dict:
        return self.grade_patch(ctx, entry, record, submission or b"")

    def injected_scored(self, grading: dict, submission) -> bool:
        return (
            bool(grading["grader_executed_in_docker"])
            or not (submission or b"").strip()
            or grading["grader_status"] in ("patch_apply_failed", "patch_too_large")
        )

    # ---- controls: non-tautological empty_patch (F2P fails) + malformed_patch + gold_patch (F2P+P2P pass)
    def controls(self, ctx, entry, records) -> list[dict]:
        rows = []
        for record in records:
            info = self.task_image(ctx, entry, record)
            gold = str((record.reference or {}).get("gold_patch") or "").encode("utf-8")
            cases = (
                ("empty_patch", b"", False),
                ("malformed_patch", MALFORMED_CONTROL_PATCH, False),
                ("gold_patch", gold, True),
            )
            for control, patch, expected in cases:
                grading = self.grade_patch(
                    ctx, entry, record, patch, info=info,
                    run_tests_on_empty=(control == "empty_patch"),
                )
                if control == "empty_patch":
                    ok = (
                        grading["grader_executed_in_docker"]
                        and grading["passed"] is False
                        and grading.get("resolved") is False
                    )
                elif control == "malformed_patch":
                    ok = (
                        grading["grader_executed_in_docker"]
                        and grading["passed"] is False
                        and grading.get("grader_status") == "patch_apply_failed"
                    )
                else:
                    ok = (
                        grading["grader_executed_in_docker"]
                        and grading["passed"] is True
                        and grading.get("resolved") is True
                    )
                rows.append({
                    "control": control,
                    "task_id": record.task.task_id,
                    "expected_pass": expected,
                    "observed_pass": grading["passed"],
                    "ok": ok,
                    "environment": self._environment(info, ctx),
                    **{k: v for k, v in grading.items() if k != "passed"},
                })
        return rows
