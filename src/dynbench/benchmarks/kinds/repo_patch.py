"""``repo-patch``: prebuilt-image repository bug-repair tasks (SWE-rebench V2, HWE-bench, ...).

Each task specifies its own prebuilt Docker image and repository working directory in ``payload``
(never containing gold patches or hidden tests), while ``reference`` holds the gold patch and
hidden test specification (``swe-rebench-v2`` test_patch + test_cmd + log_parser, or
``hwe-bench`` tb_script + HWE_BENCH_RESULTS markers).

Isolation & grading guarantees:
* Agent runs in the task's official Docker image with ``--network none``, ``--init``,
  ``--security-opt=no-new-privileges``, and bounded CPU/memory/PID limits. Gold patches and
  hidden tests are never copied into the agent container.
* Submission is the working-tree git diff against the container's recorded baseline commit.
* Grading runs in a *fresh* container from the same image with ``--network none`` and bounded
  timeouts. Oversized, empty, or malformed/unapplicable patches deterministically return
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
from pathlib import Path

from ..base import register, run_id, sha
from ._swe_rebench_parsers import NAME_TO_PARSER, normalize_test_name
from .terminal import TerminalTask

START_MARKER = ">>>>> DYN_START_TEST_OUTPUT <<<<<"
END_MARKER = ">>>>> DYN_END_TEST_OUTPUT <<<<<"
HWE_RESULTS_START = "HWE_BENCH_RESULTS_START"
HWE_RESULTS_END = "HWE_BENCH_RESULTS_END"

MAX_PATCH_BYTES = 5 * 1024 * 1024
FORBIDDEN_PAYLOAD_KEYS = frozenset({
    "reference",
    "patch",
    "fix_patch",
    "test_patch",
    "tb_script",
    "FAIL_TO_PASS",
    "PASS_TO_PASS",
    "f2p_tests",
    "p2p_tests",
    "fixed_tests",
})
VALID_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{1,255}\Z")
VALID_SHA40_RE = re.compile(r"^[0-9a-f]{40}\Z")
VALID_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")

SWE_REBENCH_APPLY = (
    "git apply --verbose --whitespace=nowarn",
    "git apply -v --3way --recount --ignore-space-change --whitespace=nowarn",
)
HWE_BENCH_APPLY = (
    "git apply --whitespace=nowarn",
    "git apply -v --3way --recount --ignore-space-change --whitespace=nowarn",
)

MALFORMED_CONTROL_PATCH = (
    b"diff --git a/__dynbench_nonexistent_sentinel__ b/__dynbench_nonexistent_sentinel__\n"
    b"--- a/__dynbench_nonexistent_sentinel__\n"
    b"+++ b/__dynbench_nonexistent_sentinel__\n"
    b"@@ -1,2 +1,2 @@\n"
    b"-sentinel_line_that_does_not_exist\n"
    b"+corrupted_replacement_line\n"
)

SYSTEM_PROMPT = """You are fixing a bug in the git repository at {workdir} inside a container.
There is no Internet access. Use only the files and tools already present in the container.
Each turn, reply with exactly one fenced ```bash code block containing the next command(s) to run.
Commands run non-interactively with bash in {workdir} and a {timeout}s time limit;
do not start editors, pagers, or other interactive programs. You will see the exit code and the last part of the output.
Edit the source files so the issue is resolved; hidden tests will verify your fix in a fresh container.
Your submission is the git diff of {workdir} against its starting commit when you stop, so leave only the changes you mean to submit.
When you are finished, reply with the single word DONE and no code block.
You have at most {steps} turns."""


def extract_diff_paths(diff_text: str) -> list[str]:
    """Extract safe relative repository paths (both old ``a/`` and new ``b/``) touched by a unified diff."""
    paths: list[str] = []
    seen: set[str] = set()
    for line in diff_text.splitlines():
        cands: list[str] = []
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                if parts[2].startswith("a/"):
                    cands.append(parts[2][2:])
                if parts[3].startswith("b/"):
                    cands.append(parts[3][2:])
        elif line.startswith("--- a/"):
            cands.append(line[6:].split("\t", 1)[0].strip())
        elif line.startswith("+++ b/"):
            cands.append(line[6:].split("\t", 1)[0].strip())
        for cand in cands:
            if not cand or cand == "/dev/null":
                continue
            p = Path(cand)
            if p.is_absolute() or ".." in p.parts:
                continue
            norm = p.as_posix()
            if norm not in seen:
                seen.add(norm)
                paths.append(norm)
    return paths


def build_test_restore_commands(test_files: list[str]) -> list[str]:
    """Build bash commands restoring ``test_files`` strictly from HEAD (ignoring any staged index edits)."""
    cmds: list[str] = []
    for tf in test_files:
        q = shlex.quote(tf)
        head_ref = shlex.quote(f"HEAD:{tf}")
        cmds.append(
            f"if git cat-file -e {head_ref} 2>/dev/null; then "
            f"rm -rf -- {q} && git checkout HEAD -- {q}; "
            f"else git rm -f --ignore-unmatch -- {q} >/dev/null 2>&1 || true; rm -rf -- {q}; fi"
        )
    return cmds


def parse_hwe_test_markers(test_log: str) -> dict[str, str]:
    """Port of ``pku-liang/hwe-bench`` ``hwe_bench/harness/repos/common.py:parse_test_markers``.

    Extracts ``TEST: <name> ... PASS|FAIL|SKIP`` lines between
    ``HWE_BENCH_RESULTS_START`` and ``HWE_BENCH_RESULTS_END`` (or full log if markers are absent).
    """
    section = test_log
    if HWE_RESULTS_START in test_log and HWE_RESULTS_END in test_log:
        section = test_log.split(HWE_RESULTS_START, 1)[1].rsplit(HWE_RESULTS_END, 1)[0]
    results: dict[str, str] = {}
    for raw_line in section.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("TEST:"):
            continue
        parts = line.split("...")
        if len(parts) != 2:
            continue
        test_name = parts[0].replace("TEST:", "", 1).strip()
        status = parts[1].strip()
        if test_name and status in ("PASS", "FAIL", "SKIP"):
            results[test_name] = status
    return results


def evaluate_hwe_markers(
    markers: dict[str, str],
    expected_tests: list[str],
) -> dict:
    """Apply official HWE-bench all-tests-must-PASS semantics (reporting.py Report.check)."""
    if not markers:
        return {
            "tests_run": 0,
            "expected_passed": [0, len(expected_tests)],
            "markers": {},
            "resolved": False,
        }
    exp_ok = sum(1 for t in expected_tests if markers.get(t) == "PASS")
    all_emitted_pass = all(v == "PASS" for v in markers.values())
    resolved = bool(markers) and all_emitted_pass and (exp_ok == len(expected_tests))
    return {
        "tests_run": len(markers),
        "expected_passed": [exp_ok, len(expected_tests)],
        "markers": markers,
        "resolved": resolved,
    }


def evaluate_swe_rebench_log(
    output: str,
    parser_name: str,
    fail_to_pass: list[str],
    pass_to_pass: list[str],
) -> dict:
    """Parse SWE-rebench V2 test output and evaluate FAIL_TO_PASS + PASS_TO_PASS resolution."""
    parser = NAME_TO_PARSER.get(parser_name)
    if parser is None:
        raise ValueError(f"unknown SWE-rebench V2 log_parser: {parser_name!r}")
    norm_f2p = [normalize_test_name(t) for t in fail_to_pass]
    norm_p2p = [normalize_test_name(t) for t in pass_to_pass]
    if START_MARKER not in output:
        return {
            "tests_run": 0,
            "fail_to_pass": [0, len(norm_f2p)],
            "pass_to_pass": [0, len(norm_p2p)],
            "resolved": False,
        }
    after = output.split(START_MARKER, 1)[1]
    section = after.split(END_MARKER, 1)[0] if END_MARKER in after else after
    parser_error: str | None = None
    try:
        raw_parsed = parser(section) or {}
    except Exception as exc:
        raw_parsed = {}
        parser_error = f"{type(exc).__name__}: {exc}"
    parsed = {normalize_test_name(k): str(v) for k, v in raw_parsed.items()}
    ok = lambda t: parsed.get(t) in ("PASSED", "XFAIL")  # noqa: E731
    f2p_ok = sum(1 for t in norm_f2p if ok(t))
    p2p_ok = sum(1 for t in norm_p2p if ok(t))
    resolved = bool(norm_f2p) and f2p_ok == len(norm_f2p) and p2p_ok == len(norm_p2p)
    result = {
        "tests_run": len(parsed),
        "fail_to_pass": [f2p_ok, len(norm_f2p)],
        "pass_to_pass": [p2p_ok, len(norm_p2p)],
        "resolved": resolved,
    }
    if parser_error is not None:
        result["parser_error"] = parser_error
    return result


def _pull_ref(image: str, image_digest: str | None) -> str:
    if not isinstance(image, str) or not VALID_IMAGE_RE.fullmatch(image):
        raise ValueError(f"invalid Docker image reference: {image!r}")
    if "@sha256:" in image:
        return image
    if image_digest:
        if not isinstance(image_digest, str) or not VALID_DIGEST_RE.fullmatch(image_digest):
            raise ValueError(f"invalid image_digest for {image!r}: {image_digest!r}")
        repo = image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image
        return f"{repo}@{image_digest}"
    return image


def host_capped_limits(docker, ctx, record, default_limits: dict) -> dict:
    """Cap requested container CPU/memory limits to the host Docker daemon's capacity."""
    def host():
        raw = docker("info", "--format", "{{.NCPU}} {{.MemTotal}}", check=False).stdout.decode().split()
        if len(raw) >= 2 and raw[0].isdigit() and raw[1].isdigit():
            return max(1, int(raw[0])), max(1024, int(raw[1]) // (1 << 20))
        return 4, 8192

    cpus, mem_mb = ctx.cached("docker-host-size", host)
    req_cpus = int(record.task.payload.get("cpus") or default_limits["cpus"])
    req_mem_mb = int(record.task.payload.get("memory_mb") or 8192)
    return {
        "cpus": max(1, min(cpus, req_cpus)),
        "memory": f"{max(1024, min(max(1024, mem_mb - 512), req_mem_mb))}m",
        "pids": int(record.task.payload.get("pids") or default_limits["pids"]),
    }


@register
class RepoPatchTask(TerminalTask):
    name = "repo-patch"
    grader_id = "docker/repo-patch-resolved/v1"
    max_steps = 30
    command_timeout = 180
    test_timeout = 900
    image_platform = "linux/amd64"
    limits = {"cpus": 4, "memory": "8g", "pids": 1024}

    # ---- catalog
    def check_entry(self, root, entry) -> None:
        if not entry.get("tasks") or not entry.get("source"):
            raise ValueError(f"{entry['benchmark_id']}: tasks and source required for repo-patch")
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
            "images": "official per-instance Docker images, pulled on demand",
            "network": "none",
            "isolation": "fresh-container-per-grade",
        }

    def question(self, payload: dict) -> str:
        return str(payload.get("problem_statement") or "")

    def agent_workdir(self, record) -> str:
        return str(record.task.payload.get("workdir") or "/testbed")

    def leaks(self, record, prompt: str) -> bool:
        if FORBIDDEN_PAYLOAD_KEYS & set(record.task.payload):
            return True
        ref = record.reference or {}
        for key in ("patch", "test_patch", "tb_script"):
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
            # Reuse locally cached image by digest or matching RepoDigests tag before pulling (single inspect).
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
            docker("tag", image_id, f"dynbench-repo-patch/{slug}:{sha(chosen_ref)[:12]}", check=False)
            return {
                "image": target_ref,
                "image_id": image_id,
                "platform": self.image_platform,
                "source": "official",
                "limits": self.host_capped_limits(ctx, record),
            }

        return ctx.cached(f"repo-patch-image:{entry['benchmark_id']}:{record.task.task_id}", pull)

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

    # ---- container lifecycle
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
        workdir = ctx._cache.get("container-workdir:" + name)
        env_prefix = ctx._cache.get("container-env-prefix:" + name, "")
        w_args = ["-w", workdir] if workdir else []
        started = time.time()
        try:
            done = self._docker(ctx)(
                "exec", *w_args, name,
                "timeout", "-k", "5", str(timeout),
                "bash", "-c", env_prefix + command,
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
        with tempfile.NamedTemporaryFile(prefix="dynbench-rp-") as handle:
            handle.write(data)
            handle.flush()
            self._docker(ctx)("cp", handle.name, f"{name}:{target}")

    def _resolve_base_sha(self, ctx, name: str, record) -> str:
        docker = self._docker(ctx)
        workdir = self.agent_workdir(record)
        for path in record.task.payload.get("base_commit_files") or ():
            done = docker("exec", name, "cat", str(path), check=False, timeout=30)
            if done.returncode == 0:
                val = (done.stdout or b"").decode("utf-8", "replace").strip()
                if VALID_SHA40_RE.fullmatch(val):
                    return val
        done = docker("exec", "-w", workdir, name, "git", "rev-parse", "HEAD", timeout=60)
        return (done.stdout or b"").decode("utf-8", "replace").strip()

    def collect_patch(self, ctx, name: str, record, start_sha: str) -> bytes:
        docker = self._docker(ctx)
        workdir = self.agent_workdir(record)
        excludes = record.task.payload.get("diff_excludes") or []
        if excludes:
            excl_bytes = ("\n" + "\n".join(str(x) for x in excludes) + "\n").encode("utf-8")
            self._copy_in(ctx, name, excl_bytes, "/tmp/dynbench_exclude")
            docker(
                "exec", "-w", workdir, name, "bash", "-c",
                "mkdir -p .git/info && cat /tmp/dynbench_exclude >> .git/info/exclude && rm -f /tmp/dynbench_exclude",
                timeout=60, check=False,
            )
        done = docker(
            "exec", "-w", workdir, name, "bash", "-c",
            f"git -c core.fileMode=false add -A >/dev/null 2>&1; "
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
        mode = str(ref.get("grader_mode") or "swe-rebench-v2")
        workdir = self.agent_workdir(record)
        started = time.time()
        if not patch.strip() and not run_tests_on_empty:
            return {
                "grader_status": "empty_patch",
                "grader_executed_in_docker": False,
                "grader_exit_code": None,
                "grader_seconds": round(time.time() - started, 2),
                "grader_output_sha256": sha(""),
                "grader_network": "none",
                "grader_mode": mode,
                "patch_sha256": sha(patch),
                "patch_bytes": len(patch),
                "patch_applied_with": None,
                "image_source": info.get("source", "official"),
                "resolved": False,
                "passed": False,
            }
        too_large = len(patch) > MAX_PATCH_BYTES
        if too_large:
            return {
                "grader_status": "patch_too_large",
                "grader_executed_in_docker": False,
                "grader_exit_code": None,
                "grader_seconds": round(time.time() - started, 2),
                "grader_output_sha256": sha(""),
                "grader_network": "none",
                "grader_mode": mode,
                "patch_sha256": sha(patch),
                "patch_bytes": len(patch),
                "patch_applied_with": None,
                "image_source": info.get("source", "official"),
                "resolved": False,
                "passed": False,
            }

        name = "dynbench-rp-grade-" + sha(run_id(ctx.stamp, record.task.task_id, sha(patch), uuid.uuid4().hex[:8]))[:16]
        docker = self._docker(ctx)
        applied: str | None = None
        output = ""
        code: int | None = None
        self._start(ctx, info["image_id"], name, network="none", platform=info.get("platform"), limits=info.get("limits"))
        try:
            if mode == "hwe-bench":
                base_sha = self._resolve_base_sha(ctx, name, record)
                reset_cmd = f"git reset --hard && git clean -fdx && git checkout -q {shlex.quote(base_sha)}"
            else:
                # Preserve gitignored pre-installed toolchains/deps (node_modules, target, .venv) in fresh images.
                reset_cmd = "git reset --hard HEAD"
            docker("exec", "-w", workdir, name, "bash", "-c", reset_cmd, timeout=300, check=False)
            if patch.strip():
                self._copy_in(ctx, name, patch, "/tmp/candidate_patch.diff")
                apply_cmds = HWE_BENCH_APPLY if mode == "hwe-bench" else SWE_REBENCH_APPLY
                for idx, cmd in enumerate(apply_cmds):
                    if idx > 0:
                        # Clean any partial conflict markers or index entries left by an earlier failed apply.
                        docker("exec", "-w", workdir, name, "bash", "-c", reset_cmd, timeout=300, check=False)
                    done = docker(
                        "exec", "-w", workdir, name, "bash", "-c",
                        f"{cmd} /tmp/candidate_patch.diff",
                        timeout=300, check=False,
                    )
                    if done.returncode == 0:
                        applied = cmd
                        break
                if applied is None:
                    return {
                        "grader_status": "patch_apply_failed",
                        "grader_executed_in_docker": True,
                        "grader_exit_code": 1,
                        "grader_seconds": round(time.time() - started, 2),
                        "grader_output_sha256": sha(""),
                        "grader_network": "none",
                        "grader_mode": mode,
                        "patch_sha256": sha(patch),
                        "patch_bytes": len(patch),
                        "patch_applied_with": None,
                        "image_source": info.get("source", "official"),
                        "resolved": False,
                        "passed": False,
                    }

            base_timeout = int(ref.get("timeout_sec") or self.test_timeout)
            limit = self.scaled(ctx, base_timeout, info.get("platform"))
            if mode == "hwe-bench":
                tb_script = str(ref["tb_script"])
                self._copy_in(ctx, name, tb_script.encode("utf-8"), "/home/tb_script.sh")
                try:
                    done = docker(
                        "exec", "-w", workdir, name,
                        "timeout", "-k", "10", str(limit),
                        "/bin/bash", "/home/tb_script.sh",
                        timeout=limit + 60, check=False,
                    )
                    output = ((done.stdout or b"") + (done.stderr or b"")).decode("utf-8", "replace")
                    code = done.returncode
                except subprocess.TimeoutExpired:
                    code = None
            elif mode == "swe-rebench-v2":
                test_patch = str(ref["test_patch"])
                test_cmd = str(ref["test_cmd"])
                test_files = extract_diff_paths(test_patch)
                self._copy_in(ctx, name, test_patch.encode("utf-8"), "/tmp/test_patch.diff")
                restore_lines = build_test_restore_commands(test_files)
                eval_script = "\n".join([
                    "#!/bin/bash",
                    "set -uo pipefail",
                    f"cd {shlex.quote(workdir)}",
                    *restore_lines,
                    "if ! git apply --verbose --whitespace=nowarn /tmp/test_patch.diff; then",
                    "  git apply -v --3way --recount --ignore-space-change --whitespace=nowarn /tmp/test_patch.diff || exit 97",
                    "fi",
                    f"echo {shlex.quote(START_MARKER)}",
                    "set +e",
                    "(",
                    test_cmd,
                    ") 2>&1",
                    "RC=$?",
                    f"echo {shlex.quote(END_MARKER)}",
                    "exit $RC",
                ]) + "\n"
                self._copy_in(ctx, name, eval_script.encode("utf-8"), "/tmp/dynbench_eval.sh")
                try:
                    done = docker(
                        "exec", "-w", workdir, name,
                        "timeout", "-k", "10", str(limit),
                        "/bin/bash", "/tmp/dynbench_eval.sh",
                        timeout=limit + 60, check=False,
                    )
                    output = ((done.stdout or b"") + (done.stderr or b"")).decode("utf-8", "replace")
                    code = done.returncode
                except subprocess.TimeoutExpired:
                    code = None
            else:
                raise ValueError(f"unsupported repo-patch grader_mode: {mode!r}")
        finally:
            self._stop(ctx, name)

        infra_timeout = code is None
        test_patch_failed = mode == "swe-rebench-v2" and code == 97 and START_MARKER not in output
        test_timed_out = code in (124, 137)
        if infra_timeout or test_patch_failed:
            return {
                "grader_status": "grader_timeout" if infra_timeout else "test_patch_apply_failed",
                "grader_executed_in_docker": False,
                "grader_exit_code": None if infra_timeout else code,
                "grader_seconds": round(time.time() - started, 2),
                "grader_output_sha256": sha(output),
                "grader_network": "none",
                "grader_mode": mode,
                "patch_sha256": sha(patch),
                "patch_bytes": len(patch),
                "patch_applied_with": applied,
                "image_source": info.get("source", "official"),
                "passed": None,
            }

        if mode == "hwe-bench":
            markers = parse_hwe_test_markers(output)
            expected = sorted(
                set(ref.get("f2p_tests") or [])
                | set(ref.get("p2p_tests") or [])
                | set(ref.get("fixed_tests") or [])
            )
            detail = evaluate_hwe_markers(markers, expected)
            resolved = detail["resolved"] and not test_timed_out
            extra = {
                "tests_run": detail["tests_run"],
                "expected_passed": detail["expected_passed"],
                "markers": detail["markers"],
            }
        else:
            detail = evaluate_swe_rebench_log(
                output,
                str(ref["log_parser"]),
                list(ref.get("FAIL_TO_PASS") or []),
                list(ref.get("PASS_TO_PASS") or []),
            )
            resolved = detail["resolved"] and not test_timed_out
            extra = {
                "tests_run": detail["tests_run"],
                "fail_to_pass": detail["fail_to_pass"],
                "pass_to_pass": detail["pass_to_pass"],
                "log_parser": ref["log_parser"],
                **({"parser_error": detail["parser_error"]} if "parser_error" in detail else {}),
            }

        passed = bool(patch.strip()) and applied is not None and resolved
        status = "test_timeout" if test_timed_out else "completed"
        return {
            "grader_status": status,
            "grader_executed_in_docker": True,
            "grader_exit_code": code,
            "grader_seconds": round(time.time() - started, 2),
            "grader_output_sha256": sha(output),
            "grader_network": "none",
            "grader_mode": mode,
            "patch_sha256": sha(patch),
            "patch_bytes": len(patch),
            "patch_files": len(re.findall(rb"(?m)^diff --git ", patch)),
            "patch_applied_with": applied,
            "image_source": info.get("source", "official"),
            **extra,
            "resolved": resolved,
            "passed": passed,
        }

    # ---- model episode
    def _env_prefix(self, record) -> str:
        env_file = record.task.payload.get("env_script")
        if isinstance(env_file, str) and env_file.startswith("/etc/") and re.fullmatch(r"/etc/[A-Za-z0-9._-]+", env_file):
            return f"[ -f {env_file} ] && source {env_file} >/dev/null 2>&1; "
        return ""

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
        name = "dynbench-rp-" + sha(run_id(ctx.stamp, model.endpoint.config_id, record.task.task_id, uuid.uuid4().hex[:8]))[:16]
        started = time.time()
        self._start(ctx, info["image_id"], name, network="none", platform=info.get("platform"), limits=info.get("limits"))
        ctx._cache["container-workdir:" + name] = workdir
        ctx._cache["container-env-prefix:" + name] = self._env_prefix(record)
        try:
            start_sha = self._resolve_base_sha(ctx, name, record)
            episode = self.episode(ctx, model, spec, messages, name, steps)
            fields = self.episode_fields(episode)
            patch = "" if fields["status"] == "model_error" else self.collect_patch(ctx, name, record, start_sha)
        finally:
            ctx._cache.pop("container-workdir:" + name, None)
            ctx._cache.pop("container-env-prefix:" + name, None)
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
        return self._resolve_base_sha(ctx, name, record)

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

    # ---- controls: non-tautological empty_patch (tests fail) + malformed_patch + gold_patch (tests pass)
    def controls(self, ctx, entry, records) -> list[dict]:
        rows = []
        for record in records:
            info = self.task_image(ctx, entry, record)
            gold = str((record.reference or {}).get("patch") or "").encode("utf-8")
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
                    # Baseline must genuinely fail the hidden tests, not only the empty-patch check.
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
                    ok = grading["grader_executed_in_docker"] and grading["passed"] is True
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
