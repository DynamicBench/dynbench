"""SWE-bench tasks: a model edits a real repository, upstream tests decide.

Shape follows the SWE-bench harness (SWE-bench/SWE-bench, ``swebench`` 4.1.0,
``harness/run_evaluation.py`` and ``harness/grading.py``); nothing from it is
vendored, the rules below are re-implemented and cited:

* the environment is the official per-instance image
  (``swebench/sweb.eval.x86_64.<id>``), pulled by the digest the slice pins;
* the agent works in ``/testbed`` with ``--network none``; its submission is
  the working-tree diff against the image's starting commit;
* grading runs in a *fresh* container from the same image: the patch is applied
  with ``git apply``, then ``git apply --reject``, then ``patch --fuzz=5``
  (upstream ``GIT_APPLY_CMDS``), then the dataset's own ``eval_script`` resets
  the test files, applies ``test_patch`` and runs the tests between the
  ``>>>>> Start/End Test Output`` markers;
* the log is parsed with the instance's ``log_parser`` (ported below) and the
  task is resolved when every FAIL_TO_PASS and PASS_TO_PASS test is PASSED or
  XFAIL; a missing test counts as failed (upstream ``ResolvedStatus.FULL``).

Differences from upstream, recorded in each row: the eval script's
``pip install -e .`` runs offline (``--no-index --no-deps
--no-build-isolation``) because the grader has no network; the agent protocol
is ours (one bash block per turn, ``DONE`` to stop).

The dataset card declares no license, so the tasks file holds instance ids,
image digests and sha256 hashes only. ``bench prepare`` downloads the pinned
parquet, checks every field against those hashes and writes the problem
statements and references to ``<state>/swe-bench/``; nothing upstream wrote
is committed here.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from ...compose import assets as asset_store
from ...core.io import file_digest
from ..base import register, run_id, sha
from .terminal import TerminalTask
from .vision import _download

START, END = ">>>>> Start Test Output", ">>>>> End Test Output"
APPLY = ("git apply --verbose", "git apply --verbose --reject", "patch --batch --fuzz=5 -p1 -i")
UPSTREAM_INSTALL = "python -m pip install -e ."
OFFLINE_INSTALL = "python -m pip install --no-index --no-deps --no-build-isolation -e ."
STATUSES = ("FAILED", "PASSED", "SKIPPED", "ERROR", "XFAIL")
FIELDS = ("problem_statement", "patch", "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS", "eval_script")
MAX_PATCH = 5 * 1024 * 1024
SYSTEM_PROMPT = """You are fixing an issue in the git repository at /testbed inside a container.
The Python environment the project's tests use is already active. There is no Internet access.
Each turn, reply with exactly one fenced ```bash code block containing the next command(s) to run.
Commands run non-interactively with bash in /testbed and a {timeout}s time limit;
do not start editors, pagers or other interactive programs. You will see the exit code and the last part of the output.
Edit the source so the issue is resolved; hidden tests will check it. Your submission is the diff of /testbed
against its starting commit when you stop, so leave only the changes you mean to submit.
When you are finished, reply with the single word DONE and no code block.
You have at most {steps} turns."""


def parse_log_pytest(log: str) -> dict:
    """Upstream ``parse_log_pytest``: ``STATUS name`` lines; FAILED lines drop the `` - `` separator."""
    status = {}
    for line in log.split("\n"):
        if line.startswith(STATUSES):
            if line.startswith("FAILED"):
                line = line.replace(" - ", " ")
            fields = line.split()
            if len(fields) > 1:
                status[fields[1]] = fields[0]
    return status


def parse_log_pytest_options(log: str) -> dict:
    """Upstream ``parse_log_pytest_options``: absolute-path parameters keep only their last component."""
    status = {}
    for name, value in parse_log_pytest(log).items():
        match = re.search(r"(.*?)\[(.*)\]", name)
        if match:
            main, option = match.groups()
            if option.startswith("/") and not option.startswith("//") and "*" not in option:
                option = "/" + option.split("/")[-1]
            name = f"{main}[{option}]"
        status[name] = value
    return status


# Upstream MAP_REPO_TO_PARSER names; only parsers ported here may appear in a slice.
PARSERS = {"parse_log_pytest": parse_log_pytest, "parse_log_flask": parse_log_pytest,
           "parse_log_pytest_options": parse_log_pytest_options, "parse_log_requests": parse_log_pytest_options}


def official_parser(repo: str, instance_id: str):
    """The official log parser of ``repo`` from the pinned swebench package (SWE-bench Multilingual and Multimodal:
    Cargo, Go, Maven / Gradle, Jest / Mocha / Vitest, PHPUnit, RSpec, CTest, ...). A log parser name
    ``swebench:<owner>/<repo>`` selects it; the two parsers that read their TestSpec use only ``instance_id``."""
    from types import SimpleNamespace
    try:
        from swebench.harness.log_parsers import MAP_REPO_TO_PARSER
    except ImportError as error:  # optional dependency
        raise RuntimeError("official SWE-bench log parsers need swebench==4.1.0 (pip install 'dynbench[swe]')") from error
    parse = MAP_REPO_TO_PARSER[repo]
    return lambda log: parse(log, SimpleNamespace(instance_id=instance_id))


def status_map(output: str, parser: str, instance_id: str = "") -> dict | None:
    """Upstream ``get_logs_eval``: None when the markers are missing, else the parsed section (whole log as fallback)."""
    if START not in output or END not in output:
        return None
    parse = official_parser(parser.removeprefix("swebench:"), instance_id) if parser.startswith("swebench:") else PARSERS[parser]
    return parse(output.split(START, 1)[1].split(END, 1)[0]) or parse(output)


def resolution(status: dict | None, fail_to_pass: list, pass_to_pass: list) -> dict:
    ok = lambda t: (status or {}).get(t) in ("PASSED", "XFAIL")  # noqa: E731
    f2p, p2p = sum(map(ok, fail_to_pass)), sum(map(ok, pass_to_pass))
    return {"fail_to_pass": [f2p, len(fail_to_pass)], "pass_to_pass": [p2p, len(pass_to_pass)],
            "resolved": status is not None and f2p == len(fail_to_pass) and p2p == len(pass_to_pass)}


def offline_eval_script(script: str) -> tuple[str, list[str]]:
    changes = []
    if UPSTREAM_INSTALL in script:
        script = script.replace(UPSTREAM_INSTALL, OFFLINE_INSTALL)
        changes.append("pip install -e . runs with --no-index --no-deps --no-build-isolation")
    return script, changes


@register
class SWEPatchTask(TerminalTask):
    name = "swe-patch"
    grader_id = "docker/swe-bench-resolved/v1"
    max_steps = 30
    command_timeout = 120
    test_timeout = 1200
    # The official per-instance images are published for x86_64 only; other hosts run them emulated.
    image_platform = "linux/amd64"
    limits = {"cpus": 2, "memory": "4g", "pids": 512}
    exec_prefix = "source /opt/miniconda3/bin/activate >/dev/null 2>&1; conda activate testbed >/dev/null 2>&1; cd /testbed; "

    # ---- catalog / preparation
    def check_entry(self, root, entry) -> None:
        if not entry.get("tasks") or not entry.get("source"):
            raise ValueError(f"{entry['benchmark_id']}: tasks and source required for swe-patch")
        source = self._source(root, entry)
        for key in ("dataset", "revision", "file", "sha256"):
            if not source.get(key):
                raise ValueError(f"{entry['benchmark_id']}: source.json needs {key}")

    @staticmethod
    def _source(root, entry) -> dict:
        return json.loads((root / entry["source"]).read_text(encoding="utf-8"))

    def requirements(self, root, entry) -> dict:
        source = self._source(root, entry)
        return {"environment": self.environment, "dataset": f"{source['dataset']}@{source['revision']}",
                "images": "official per-instance images, pulled by pinned digest", "network": "none",
                "materialized": "bench prepare writes <state>/swe-bench"}

    def question(self, payload: dict) -> str:
        # The problem statement is not in the repository; run_task reads it from the prepared cache.
        return payload.get("problem_statement", "")

    def leaks(self, record, prompt: str) -> bool:
        # The committed reference holds hashes only; run_task also checks the prepared patches against the prompt.
        return bool({"reference", "patch", "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS"} & set(record.task.payload))

    def _cache_dir(self, ctx, entry) -> Path:
        return ctx.state_dir / "swe-bench" / entry["benchmark_id"]

    def _parquet(self, ctx, entry) -> Path:
        source = self._source(ctx.root, entry)
        path = ctx.state_dir / "cache" / "hf" / f"{source['sha256']}.parquet"
        if not path.exists():
            _download(f"{source['dataset']}/resolve/{source['revision']}/{quote(source['file'])}", path, source["sha256"])
        elif file_digest(path) != source["sha256"]:
            raise ValueError(f"{path} does not match the pinned sha256")
        return path

    @staticmethod
    def _field(row: dict, key: str) -> str:
        value = row[key]
        return value if isinstance(value, str) else json.dumps(list(value))

    def _materialize(self, ctx, entry, records) -> int:
        import pyarrow as pa
        import pyarrow.compute as pc
        import pyarrow.parquet as pq
        wanted = {r.task.payload["instance_id"]: r for r in records}
        table = pq.read_table(self._parquet(ctx, entry), columns=["instance_id", *FIELDS])
        out = self._cache_dir(ctx, entry)
        out.mkdir(parents=True, exist_ok=True)
        written = 0
        for row in table.filter(pc.is_in(table["instance_id"], value_set=pa.array(sorted(wanted)))).to_pylist():
            record = wanted[row["instance_id"]]
            data = {key: self._field(row, key) for key in FIELDS}
            self._verify(record, data)
            (out / f"{row['instance_id']}.json").write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
            written += 1
        return written

    @staticmethod
    def _verify(record, data: dict) -> None:
        hashes = record.reference["sha256"]
        bad = sorted(k for k in FIELDS if sha(data[k]) != hashes[k])
        if bad:
            raise ValueError(f"{record.task.task_id}: upstream fields do not match their pinned sha256: {bad}")

    def materialized(self, ctx, entry, record) -> dict:
        def load():
            path = self._cache_dir(ctx, entry) / f"{record.task.payload['instance_id']}.json"
            if not path.exists():
                raise ValueError(f"{record.task.task_id}: not prepared; run `dynbench bench prepare` first")
            data = json.loads(path.read_text(encoding="utf-8"))
            self._verify(record, data)
            return {**data, "FAIL_TO_PASS": json.loads(data["FAIL_TO_PASS"]),
                    "PASS_TO_PASS": json.loads(data["PASS_TO_PASS"])}
        return ctx.cached(f"swe:{entry['benchmark_id']}:{record.task.task_id}", load)

    def _profile_resolution(self, ctx) -> dict:
        from ...environments.profiles import resolve_profile
        requested = ctx.options.get("env_profile") or "auto"
        return resolve_profile(ctx.state_dir, "swe-patch", requested)

    def task_image(self, ctx, entry, record) -> dict:
        """The image a task runs in: an aligned native rebuild when ``--env-profile`` and ``--swe-images`` allow it,
        else the official image (emulated on non-x86 hosts)."""
        mode = ctx.options.get("swe_images") or "auto"
        if mode not in ("auto", "official", "native"):
            raise ValueError("swe_images must be auto, official or native")
        prof = self._profile_resolution(ctx)
        # Explicit --env-profile official overrides default --swe-images auto to guarantee official parity.
        if prof["requested"] == "official" and mode == "auto":
            mode = "official"
        if mode != "official":
            native = self.native_image(ctx, record)
            if native:
                return {**native, "env_profile_selected": prof["selected"], "env_profile_status": prof["status"]}
            if mode == "native":
                raise ValueError(f"{record.task.task_id}: no aligned native image; run `dynbench image internalize`")
        info = self.official_image(ctx, entry, record)
        return {**info, "env_profile_selected": prof["selected"], "env_profile_status": prof["status"]}

    def native_image(self, ctx, record) -> dict | None:
        from ...environments import swe_native
        entry = swe_native.load_registry(ctx.state_dir).get(record.task.task_id)
        if not entry or not entry.get("aligned") or entry.get("official_image") != record.task.payload["image"]:
            return None
        arch = {"arm64": "arm64", "x86_64": "amd64"}.get(entry["arch"], entry["arch"])
        if arch != self.docker_arch(ctx):
            return None
        docker = self._docker(ctx)
        if docker("image", "inspect", entry["image_id"], check=False).returncode != 0:
            return None
        return {"image": entry["tags"]["instance"], "image_id": entry["image_id"], "platform": entry["platform"],
                "source": "native-aligned", "alignment_ref": entry["report_sha256"]}

    def official_image(self, ctx, entry, record) -> dict:
        def pull():
            docker, image = self._docker(ctx), record.task.payload["image"]
            if "@sha256:" not in image:
                raise ValueError(f"{record.task.task_id}: image {image} is not pinned by digest")
            if docker("image", "inspect", image, check=False).returncode != 0:
                docker("pull", "-q", "--platform", self.image_platform, image, timeout=3600)
            image_id = docker("image", "inspect", "--format={{.Id}}", image).stdout.decode().strip()
            # Pulled by digest the image has no tag, so `docker image prune` would treat it as dangling and delete it.
            name = image.split("@", 1)[0].rsplit("/", 1)[-1][:100]
            docker("tag", image_id, f"dynbench-official/{name}:{image.rsplit(':', 1)[1][:12]}", check=False)
            return {"image": image, "image_id": image_id, "platform": self.image_platform, "source": "official"}
        return ctx.cached(f"swe-image:{entry['benchmark_id']}:{record.task.task_id}", pull)

    def prepare(self, ctx, entry, records) -> dict:
        written = self._materialize(ctx, entry, records)
        if written != len(records):
            raise ValueError(f"{entry['benchmark_id']}: {len(records) - written} pinned instances not found upstream")
        images = {r.task.task_id: self.task_image(ctx, entry, r) for r in records}
        return {"benchmark_id": entry["benchmark_id"], "prepared": True, "materialized": written, "images": images}

    def _environment(self, info: dict, ctx=None) -> dict:
        return {
            **(self.platform_fields(ctx, info.get("platform")) if ctx is not None else {}),
            "task_image": info["image"], "task_image_id": info["image_id"],
            "image_source": info.get("source", "official"), "network": "none", "limits": self.limits,
            **({"env_profile_selected": info["env_profile_selected"], "env_profile_status": info["env_profile_status"]}
               if info.get("env_profile_selected") else {}),
        }

    # ---- grading
    def _copy_in(self, ctx, name: str, data: bytes, target: str) -> None:
        with tempfile.NamedTemporaryFile(prefix="swe-") as handle:
            handle.write(data)
            handle.flush()
            self._docker(ctx)("cp", handle.name, f"{name}:{target}")

    def collect_patch(self, ctx, name: str, start: str) -> bytes:
        """Everything the agent changed since ``start`` (new files included, mode-only changes ignored)."""
        done = self._docker(ctx)("exec", "-w", "/testbed", name, "bash", "-c",
                                 f"git -c core.fileMode=false add -A >/dev/null 2>&1; "
                                 f"git -c core.fileMode=false diff --cached --binary {start}", timeout=300, check=False)
        return done.stdout or b""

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
        """Apply ``patch`` in a fresh container from the task image (or ``info``) and run the upstream eval script."""
        info = info or self.task_image(ctx, entry, record)
        data = self.materialized(ctx, entry, record)
        script, changes = offline_eval_script(data["eval_script"])
        if not patch.strip() and not run_tests_on_empty:
            return {
                "grader_status": "empty_patch",
                "grader_executed_in_docker": False,
                "grader_exit_code": None,
                "grader_seconds": 0.0,
                "grader_output_sha256": sha(""),
                "grader_network": "none",
                "patch_sha256": sha(patch),
                "patch_bytes": len(patch),
                "patch_files": 0,
                "patch_applied_with": None,
                "eval_script_sha256": sha(data["eval_script"]),
                "eval_script_changes": changes,
                "tests_run": 0,
                "fail_to_pass": [0, len(data["FAIL_TO_PASS"])],
                "pass_to_pass": [0, len(data["PASS_TO_PASS"])],
                "test_status": {t: "MISSING" for t in data["FAIL_TO_PASS"] + data["PASS_TO_PASS"]},
                "image_source": info.get("source", "official"),
                "passed": False,
            }
        import uuid
        name = "dynbench-swe-grade-" + sha(run_id(ctx.stamp, record.task.task_id, sha(patch), uuid.uuid4().hex[:8]))[:16]
        docker, applied, output, code, started = self._docker(ctx), None, "", None, time.time()
        too_large = len(patch) > MAX_PATCH
        self._start(ctx, info["image_id"], name, platform=info.get("platform"))
        try:
            if patch.strip() and not too_large:
                self._copy_in(ctx, name, patch, "/tmp/patch.diff")
                for command in APPLY:
                    if docker("exec", "-w", "/testbed", name, "bash", "-c", f"{command} /tmp/patch.diff",
                              timeout=300, check=False).returncode == 0:
                        applied = command
                        break
            if applied or not patch.strip():
                self._copy_in(ctx, name, script.encode(), "/eval.sh")
                try:
                    limit = self.scaled(ctx, self.test_timeout, info.get("platform"))
                    done = docker("exec", name, "timeout", "-k", "10", str(limit), "bash", "-c",
                                  "/bin/bash /eval.sh 2>&1", timeout=limit + 60, check=False)
                    output, code = (done.stdout or b"").decode("utf-8", "replace"), done.returncode
                except subprocess.TimeoutExpired:
                    code = None
        finally:
            self._stop(ctx, name)
        timed_out = code is None or code == 124
        status = None if timed_out else status_map(output, record.reference["log_parser"], record.task.payload["instance_id"])
        result = resolution(status, data["FAIL_TO_PASS"], data["PASS_TO_PASS"])
        ran = bool(output) and not timed_out
        grader_status = (
            "patch_too_large" if too_large
            else "patch_apply_failed" if patch.strip() and not applied
            else "grader_timeout" if timed_out
            else "completed" if status is not None
            else "no_test_output"
        )
        # Upstream: an empty, oversized, or unapplied patch is never resolved (False);
        # any grader timeout or missing output (even when run_tests_on_empty=True) is unscored (None).
        if grader_status in ("patch_too_large", "patch_apply_failed"):
            passed: bool | None = False
        elif timed_out or not ran:
            passed = None
        else:
            passed = bool(patch.strip()) and applied is not None and result["resolved"]
        return {"grader_status": grader_status,
                "grader_executed_in_docker": ran, "grader_exit_code": code,
                "grader_seconds": round(time.time() - started, 2), "grader_output_sha256": sha(output),
                "grader_network": "none", "patch_sha256": sha(patch), "patch_bytes": len(patch),
                "patch_files": len(re.findall(rb"(?m)^diff --git ", patch)), "patch_applied_with": applied,
                "eval_script_sha256": sha(data["eval_script"]), "eval_script_changes": changes,
                "tests_run": len(status or {}), **{k: result[k] for k in ("fail_to_pass", "pass_to_pass")},
                # Per-test status of the tests that decide the task (for image parity checks).
                "test_status": {t: (status or {}).get(t, "MISSING") for t in data["FAIL_TO_PASS"] + data["PASS_TO_PASS"]},
                "image_source": info.get("source", "official"),
                "passed": passed}

    # ---- model episode
    def run_task(self, ctx, entry, record, model) -> dict:
        if ctx.options.get("harness") is not None:
            return self.run_injected(ctx, entry, record, model)
        info, data = self.task_image(ctx, entry, record), self.materialized(ctx, entry, record)
        steps = int(ctx.options.get("max_steps") or self.max_steps)
        spec = self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model))
        system = SYSTEM_PROMPT.format(timeout=self.command_timeout, steps=steps)
        instruction = data["problem_statement"]
        row = self.base_row(ctx, entry, record, model, spec, system + "\n" + instruction)
        row["reference_in_model_input"] = self.leaks(record, system + "\n" + instruction) or any(
            len(data[k]) > 12 and data[k] in instruction for k in ("patch", "test_patch"))
        row.update(environment=self._environment(info, ctx), max_steps=steps, agent_protocol="bash-block-per-turn/v1")
        images = self.images(ctx, record)
        if images:
            row["input_image_sha256"] = [sha(b) for b in images]
        messages = [{"role": "system", "content": system}, {"role": "user", "content": asset_store.content(instruction, images)}]
        import uuid
        name = "dynbench-swe-" + sha(run_id(ctx.stamp, model.endpoint.config_id, record.task.task_id, uuid.uuid4().hex[:8]))[:16]
        started = time.time()
        self._start(ctx, info["image_id"], name, platform=info.get("platform"))
        patch = b""
        try:
            start = self._docker(ctx)("exec", "-w", "/testbed", name, "git", "rev-parse", "HEAD").stdout.decode().strip()
            episode = self.episode(ctx, model, spec, messages, name, steps)
            fields = self.episode_fields(episode)
            if fields["status"] != "model_error":
                patch = self.collect_patch(ctx, name, start)
        finally:
            self._stop(ctx, name)
        if fields["status"] == "model_error":
            grading = {
                "grader_status": "abstained",
                "grader_executed_in_docker": False,
                "grader_exit_code": None,
                "grader_seconds": 0.0,
                "grader_output_sha256": sha(""),
                "grader_network": "none",
                "patch_sha256": sha(b""),
                "patch_bytes": 0,
                "patch_files": 0,
                "patch_applied_with": None,
                "eval_script_sha256": sha(data["eval_script"]),
                "eval_script_changes": [],
                "tests_run": 0,
                "fail_to_pass": [0, len(data["FAIL_TO_PASS"])],
                "pass_to_pass": [0, len(data["PASS_TO_PASS"])],
                "test_status": {},
                "image_source": info.get("source", "official"),
                "passed": None,
            }
            passed = None
        else:
            grading = self.grade_patch(ctx, entry, record, patch)
            # An empty, unappliable or oversized patch is the model's failure, as upstream counts it unresolved.
            model_failed = grading["grader_status"] in ("empty_patch", "patch_apply_failed", "patch_too_large")
            scored = grading["grader_status"] != "grader_timeout" and (
                grading["grader_executed_in_docker"] or model_failed
            )
            passed = grading["passed"] if scored else None
            if passed is None and grading.get("passed") is not None:
                grading = {**grading, "passed": None}
        row.update(fields, latency_s=round(time.time() - started, 2), grading=grading, passed=passed)
        return row

    # ---- injected harness: same container, diff and fresh-container grading as the built-in loop
    def agent_workdir(self, record) -> str:
        return "/testbed"

    def images(self, ctx, record) -> list[bytes]:
        """Screenshots of the issue (SWE-bench Multimodal): ``payload.images``, asset pins fetched on first use."""
        return [asset_store.fetch(ctx.root, ctx.state_dir, f"{record.task.task_id} image {i}", spec).read_bytes()
                for i, spec in enumerate(record.task.payload.get("images", []))]

    def injected_instruction(self, ctx, entry, record) -> str:
        if record.task.payload.get("images"):
            raise ValueError(f"{record.task.task_id}: an injected harness takes a text instruction; this task's "
                             "issue has images, so it runs on the built-in loop")
        return self.materialized(ctx, entry, record)["problem_statement"]

    def before_agent(self, ctx, entry, record, name: str) -> str:
        return self._docker(ctx)("exec", "-w", "/testbed", name, "git", "rev-parse", "HEAD").stdout.decode().strip()

    def collect_submission(self, ctx, entry, record, name: str, state) -> bytes:
        return self.collect_patch(ctx, name, state)

    def grade_injected(self, ctx, entry, record, name: str, submission) -> dict:
        return self.grade_patch(ctx, entry, record, submission or b"")

    def injected_scored(self, grading: dict, submission) -> bool:
        # Same rule as run_task: an empty, unappliable or oversized patch is the agent's failure;
        # a grader timeout is never scored.
        return grading["grader_status"] != "grader_timeout" and (
            grading["grader_executed_in_docker"]
            or grading["grader_status"] in ("empty_patch", "patch_apply_failed", "patch_too_large")
        )

    # ---- controls
    def controls(self, ctx, entry, records) -> list[dict]:
        rows = []
        for record in records:
            gold = self.materialized(ctx, entry, record)["patch"].encode()
            for control, patch, expected in (("empty_patch", b"", False), ("gold_patch", gold, True)):
                grading = self.grade_patch(ctx, entry, record, patch, run_tests_on_empty=(control == "empty_patch"))
                # The empty patch must also fail the tests themselves, not only the empty-patch rule.
                tests_fail = grading["fail_to_pass"][0] < grading["fail_to_pass"][1]
                ok = grading["grader_executed_in_docker"] and grading["passed"] is expected and (expected or tests_fail)
                rows.append({"control": control, "task_id": record.task.task_id, "expected_pass": expected,
                             "observed_pass": grading["passed"], "ok": ok,
                             "environment": self._environment(self.task_image(ctx, entry, record), ctx),
                             **{k: v for k, v in grading.items() if k != "passed"}})
        return rows


    # ---- native image parity
    def parity(self, ctx, entry, record, native_info: dict) -> dict:
        """Grade the gold and the empty patch on the official and the native image; every deciding test must agree."""
        gold = self.materialized(ctx, entry, record)["patch"].encode()
        official = self.official_image(ctx, entry, record)
        rows = {}
        for control, patch in (("gold_patch", gold), ("empty_patch", b"")):
            a = self.grade_patch(ctx, entry, record, patch, official, run_tests_on_empty=(control == "empty_patch"))
            b = self.grade_patch(ctx, entry, record, patch, native_info, run_tests_on_empty=(control == "empty_patch"))
            diff = {t: [a["test_status"][t], b["test_status"][t]] for t in a["test_status"] if a["test_status"][t] != b["test_status"][t]}
            rows[control] = {"official": {k: a[k] for k in ("passed", "fail_to_pass", "pass_to_pass", "grader_seconds")},
                             "native": {k: b[k] for k in ("passed", "fail_to_pass", "pass_to_pass", "grader_seconds")},
                             "test_differences": diff,
                             "agree": not diff and a["passed"] == b["passed"] and a["grader_executed_in_docker"] and b["grader_executed_in_docker"]}
        return {"controls": rows, "aligned": all(r["agree"] for r in rows.values())}
