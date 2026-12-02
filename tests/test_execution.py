import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from dynbench.adapters.benchmarks.container import ContainerBenchmarkAdapter
from dynbench.execution import BackendRegistry, DockerContextBackend, DockerRunner, DockerTask, HarnessSpec, RunEvidence, claude_code_harness, codex_harness, DeclaredPassGrader
from dynbench.core.contracts import DependencyUnavailable


def repo_digest(fake):
    """Answer RepoDigests like a classic-store daemon holding the pinned image."""
    def run(command, **kwargs):
        if "--format={{json .RepoDigests}}" in command:
            return subprocess.CompletedProcess(command, 0, json.dumps([command[-1]]), "")
        return fake(command, **kwargs)
    return run


class DockerRunnerTests(unittest.TestCase):
    def test_harness_requires_pinned_image_and_protocol_hash_changes(self):
        with self.assertRaises(ValueError):
            HarnessSpec("x", "python:3.12", ("run",))
        one = codex_harness("registry.example/codex@sha256:" + "a" * 64)
        two = claude_code_harness("registry.example/claude@sha256:" + "a" * 64)
        self.assertNotEqual(one.protocol_hash, two.protocol_hash)

    def test_runner_applies_limits_and_collects_result_and_trace(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            if command[1:4] == ["image", "inspect", "--format={{.Id}}"]:
                return subprocess.CompletedProcess(command, 0, "sha256:" + "b" * 64 + "\n", "")
            output_mount = next(x for x in command if x.endswith(":/output:rw"))
            output = Path(output_mount.rsplit(":", 2)[0])
            (output / "result.json").write_text(json.dumps({"answer": "ok"}))
            (output / "trace.jsonl").write_text('{"event":"finished"}\n')
            return subprocess.CompletedProcess(command, 0, "", "")

        spec = HarnessSpec("custom/v1", "registry.example/task@sha256:" + "c" * 64,
                           ("/bin/harness",), network="none", max_seconds=7, cpus=.5,
                           memory_mb=256, pids_limit=32)
        evidence = DockerRunner(run=repo_digest(fake_run)).run(spec, DockerTask("t1", {"x": 1}))
        self.assertEqual(evidence.status, "completed")
        self.assertEqual(evidence.result, {"answer": "ok"})
        self.assertEqual(evidence.trace, ({"event": "finished"},))
        command = calls[1][0]
        self.assertIn("--read-only", command)
        self.assertIn("--cap-drop=ALL", command)
        self.assertIn("--security-opt=no-new-privileges", command)
        self.assertIn("--network", command)
        self.assertIn("none", command)
        self.assertIn("--cpus", command)
        self.assertIn("0.5", command)
        self.assertEqual(calls[1][1]["timeout"], 7)

    def test_stdout_result_mode_supports_cli_harnesses(self):
        def fake_run(command, **kwargs):
            if command[1] == "image":
                return subprocess.CompletedProcess(command, 0, "sha256:" + "7" * 64, "")
            return subprocess.CompletedProcess(command, 0, "model output\n", "")

        spec = claude_code_harness("registry.example/claude@sha256:" + "8" * 64)
        evidence = DockerRunner(run=repo_digest(fake_run)).run(spec, DockerTask("t-stdout", {}))
        self.assertEqual(evidence.status, "completed")
        self.assertEqual(evidence.result, {"text": "model output\n"})

    def test_cli_output_redacts_passthrough_credentials(self):
        import os
        os.environ["DYNBENCH_TEST_SECRET"] = "secret-value"
        try:
            def fake_run(command, **kwargs):
                if command[1] == "image":
                    return subprocess.CompletedProcess(command, 0, "sha256:" + "9" * 64, "")
                return subprocess.CompletedProcess(command, 0, "secret-value\n", "secret-value")
            spec = claude_code_harness("registry.example/claude@sha256:" + "a" * 64,
                                       env_passthrough=("DYNBENCH_TEST_SECRET",))
            evidence = DockerRunner(run=repo_digest(fake_run)).run(spec, DockerTask("t-secret", {}))
            self.assertNotIn("secret-value", str(evidence))
            self.assertIn("[REDACTED]", evidence.result["text"])
            self.assertEqual(evidence.stderr, "[REDACTED]")
        finally:
            os.environ.pop("DYNBENCH_TEST_SECRET", None)

    def test_model_api_only_uses_dedicated_network_and_proxy(self):
        spec = HarnessSpec("api/v1", "registry.example/api@sha256:" + "b" * 64, ("run",),
                           network="model-api-only", network_proxy="http://host.docker.internal:18080",
                           network_allowlist=("api.deepseek.com", "api.openai.com"))
        command = DockerRunner().command(spec, Path("/input"), Path("/output"))
        self.assertIn("dynbench-egress", command)
        self.assertIn("host.docker.internal:host-gateway", command)
        self.assertIn("HTTP_PROXY=http://host.docker.internal:18080", command)
        with self.assertRaises(ValueError):
            HarnessSpec("bad/v1", "registry.example/api@sha256:" + "c" * 64, ("run",),
                        network="model-api-only", network_proxy="http://host.docker.internal:18080")

    def test_docker_context_is_explicit_for_desktop_runtimes(self):
        spec = HarnessSpec("desktop/v1", "registry.example/api@sha256:" + "9" * 64,
                           ("run",), docker_context="desktop-linux")
        command = DockerRunner().command(spec, Path("/input"), Path("/output"))
        self.assertEqual(command[:3], ["docker", "--context", "desktop-linux"])
        self.assertEqual(command[3], "run")
        with self.assertRaises(ValueError):
            HarnessSpec("bad-context/v1", "registry.example/api@sha256:" + "a" * 64,
                        ("run",), docker_context="bad context")

    def test_timeout_is_classified(self):
        def fake_run(command, **kwargs):
            if command[1] == "image":
                return subprocess.CompletedProcess(command, 0, "sha256:" + "d" * 64, "")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        spec = claude_code_harness("registry.example/claude@sha256:" + "e" * 64)
        evidence = DockerRunner(run=repo_digest(fake_run)).run(spec, DockerTask("t2", {}))
        self.assertEqual(evidence.status, "environment_timeout_error")

    def test_timeout_kills_and_removes_the_named_container(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if command[1] == "image":
                return subprocess.CompletedProcess(command, 0, "sha256:" + "d" * 64, "")
            if command[1] == "run":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return subprocess.CompletedProcess(command, 0, "", "")

        spec = HarnessSpec("custom/v1", "registry.example/task@sha256:" + "1" * 64, ("/bin/harness",))
        evidence = DockerRunner(run=repo_digest(fake_run)).run(spec, DockerTask("t2b", {}))
        self.assertEqual(evidence.status, "environment_timeout_error")
        run = next(c for c in calls if c[1] == "run")
        name = run[run.index("--name") + 1]
        self.assertTrue(name.startswith("dynbench-run-"))
        self.assertIn(["docker", "kill", name], calls)
        self.assertIn(["docker", "rm", "-f", "-v", name], calls)

    def test_oversized_result_is_protocol_error(self):
        def fake_run(command, **kwargs):
            if command[1] == "image":
                return subprocess.CompletedProcess(command, 0, "sha256:" + "f" * 64, "")
            output_mount = next(x for x in command if x.endswith(":/output:rw"))
            output = Path(output_mount.rsplit(":", 2)[0])
            (output / "result.json").write_text("{}" * 100)
            return subprocess.CompletedProcess(command, 0, "", "")

        spec = HarnessSpec("custom/v1", "registry.example/task@sha256:" + "1" * 64,
                           ("/bin/harness",), max_output_bytes=1024)
        evidence = DockerRunner(run=repo_digest(fake_run)).run(spec, DockerTask("t3", {}))
        self.assertEqual(evidence.status, "protocol_error")

    def test_daemon_unavailability_is_evidence_not_an_uncaught_error(self):
        def unavailable(command, **kwargs):
            raise PermissionError("permission denied")

        spec = codex_harness("registry.example/codex@sha256:" + "2" * 64)
        runner = DockerRunner(run=unavailable)
        self.assertFalse(runner.check()["ready"])
        evidence = runner.run(spec, DockerTask("t4", {}))
        self.assertEqual(evidence.status, "runtime_unavailable")

    def test_run_id_reuses_evidence_and_rejects_protocol_change(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if command[1] == "image":
                return subprocess.CompletedProcess(command, 0, "sha256:" + "a" * 64, "")
            output_mount = next(x for x in command if x.endswith(":/output:rw"))
            output = Path(output_mount.rsplit(":", 2)[0])
            (output / "result.json").write_text('{"ok":true}')
            return subprocess.CompletedProcess(command, 0, "", "")

        spec = HarnessSpec("custom/v1", "registry.example/task@sha256:" + "3" * 64, ("/bin/harness",))
        runner = DockerRunner(run=repo_digest(fake_run))
        with tempfile.TemporaryDirectory() as state:
            state_dir = Path(state)
            with self.subTest("first run"):
                first = runner.run(spec, DockerTask("t5", {}), run_id="resume-1", state_dir=state_dir)
                self.assertEqual(first.status, "completed")
            second = runner.run(spec, DockerTask("t5", {}), run_id="resume-1", state_dir=state_dir)
            self.assertEqual(first.status, "completed")
            self.assertEqual(second.status, "completed")
            self.assertEqual(len(calls), 2)  # inspect + one container invocation
            with self.assertRaises(ValueError):
                runner.run(spec, DockerTask("changed", {}), run_id="resume-1", state_dir=state_dir)

    def test_declared_pass_grader_keeps_missing_or_failed_runs_unscored(self):
        grader = DeclaredPassGrader()
        task = DockerTask("t6", {})
        failed = RunEvidence("harness_error", "t6", "custom/v1", "p", "img", None, 0, 0, 1)
        self.assertEqual(grader.score(task, failed).status, "unscored")
        completed = RunEvidence("completed", "t6", "custom/v1", "p", "img", "sha256:x", 0, 0, 0,
                                {"passed": True})
        self.assertEqual(grader.score(task, completed).passed, True)

    def test_backend_registry_keeps_cross_platform_backends_pluggable(self):
        registry = BackendRegistry()
        self.assertFalse(registry.check("windows-host")["ready"])
        docker = DockerRunner(run=lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "1", ""))
        registry.register("linux-container", docker)
        self.assertTrue(registry.check("linux-container")["ready"])
        with self.assertRaises(DependencyUnavailable):
            registry.run(HarnessSpec("x", "registry.example/x@sha256:" + "4" * 64, ("run",), environment="windows-host"), DockerTask("t7", {}))

    def test_docker_context_backend_routes_desktop_context(self):
        calls = []
        def fake_run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "1", "")
        runner = DockerRunner(run=repo_digest(fake_run))
        backend = DockerContextBackend("macos-host", "desktop-linux", runner)
        self.assertTrue(backend.check()["ready"])
        spec = HarnessSpec("x", "registry.example/x@sha256:" + "5" * 64, ("run",))
        backend.run(spec, DockerTask("t8", {}))
        self.assertEqual(calls[0][:3], ["docker", "--context", "desktop-linux"])

    def test_copy_transfer_avoids_client_bind_mounts_for_vm_daemons(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            verb = command[3]
            if verb == "image":
                return subprocess.CompletedProcess(command, 0, "sha256:" + "6" * 64, "")
            if verb == "create":
                return subprocess.CompletedProcess(command, 0, "cid123\n", "")
            if verb == "cp" and command[-1] != "cid123:/input":
                Path(command[-1], "result.json").write_text('{"passed": true}')
            return subprocess.CompletedProcess(command, 0, "", "")

        spec = HarnessSpec("x", "127.0.0.1:5055/dynbench/x@sha256:" + "6" * 64, ("--",), transfer="copy")
        evidence = DockerContextBackend("windows-host", "desktop-windows", DockerRunner(run=repo_digest(fake_run))).run(spec, DockerTask("t9", {}))
        self.assertEqual(evidence.status, "completed")
        self.assertEqual(evidence.result, {"passed": True})
        self.assertEqual(evidence.docker_context, "desktop-windows")
        create = next(c for c in calls if c[3] == "create")
        self.assertFalse(any(part.endswith(":/input:ro") for part in create))
        self.assertIn("--read-only", create)
        self.assertIn("none", create)
        self.assertEqual(calls[-1][3:6], ["rm", "-f", "-v"])

    def test_inspect_requires_requested_manifest_digest(self):
        wanted = "sha256:" + "1" * 64

        def fake_run(command, **kwargs):
            if "--format={{.Id}}" in command:
                return subprocess.CompletedProcess(command, 0, "sha256:" + "2" * 64, "")
            return subprocess.CompletedProcess(command, 0, '["x@sha256:' + "3" * 64 + '"]', "")

        spec = HarnessSpec("x", "registry.example/x@" + wanted, ("run",))
        evidence = DockerRunner(run=fake_run).run(spec, DockerTask("t10", {}))
        self.assertEqual(evidence.status, "runtime_unavailable")


class ContainerAdapterTests(unittest.TestCase):
    def test_loader_keeps_reference_out_of_model_task(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.jsonl"
            path.write_text(json.dumps({"task_id": "code-1", "benchmark_id": "humaneval-mini",
                                        "source_revision": "v1", "payload": {"prompt": "return 1"},
                                        "reference": {"tests": ["assert f()==1"]}}) + "\n")
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            records = ContainerBenchmarkAdapter().load(path, benchmark_id="humaneval-mini",
                                                       revision="v1", expected_sha256=sha)
            self.assertEqual(records[0].model_task().payload, {"prompt": "return 1"})
            self.assertEqual(records[0].reference["tests"], ["assert f()==1"])

    def test_loader_rejects_revision_and_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.jsonl"
            row = {"task_id": "x", "payload": {}}
            path.write_text(json.dumps(row) + "\n" + json.dumps(row) + "\n")
            with self.assertRaises(ValueError):
                ContainerBenchmarkAdapter().load(path, benchmark_id="b", revision="r")

    def test_checked_in_humaneval_snapshot_has_expected_coverage(self):
        path = Path(__file__).parents[1] / "registry/benchmarks/data/humaneval.jsonl"
        records = ContainerBenchmarkAdapter().load(path, benchmark_id="humaneval",
                                                    revision="openai-human-eval-master-data-v1", limit=164)
        self.assertEqual(len(records), 164)
        self.assertNotIn("canonical_solution", records[0].task.payload)
        self.assertIn("test", records[0].reference)


if __name__ == "__main__":
    unittest.main()
