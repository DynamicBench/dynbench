import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from dynbench.benchmarks.base import ModelHandle, RunContext, get_kind
from dynbench.benchmarks.catalog import load_catalog
from dynbench.benchmarks.kinds.terminal import TerminalTask
from dynbench.core.config import ModelEndpoint
from dynbench.execution.injection import InjectedHarness

ROOT = Path(__file__).parents[1]
SECRET = "sk-host-secret-value-123"
IMAGE = "dynbench/mini-agent@sha256:" + "d" * 64


def entry(benchmark_id):
    return next(e for e in load_catalog(ROOT)["benchmarks"] if e["benchmark_id"] == benchmark_id)


def model():
    endpoint = ModelEndpoint("m", "gpt-x", "openai_compatible", url="https://api.example/v1", key_env="K",
                             family="x", revision="r")
    return ModelHandle.from_endpoint(endpoint)


class InjectionTests(unittest.TestCase):
    def _run(self, harness, health_out=b'{"name": "mini", "version": "0.1.0"}\n', health_code=0, gateway=None,
             trace=b'DYNBENCH_TRACE {"step": 0, "action": "command"}\n'):
        calls, envs = [], []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            envs.append(kwargs.get("env"))
            if "bin/healthcheck" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, health_code, health_out, b"")
            if "bin/run" in " ".join(cmd):
                out = trace + f"leaked {SECRET}\n".encode()
                return subprocess.CompletedProcess(cmd, 0, out, b"")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        options = {"docker_run": fake_run, "harness": harness}
        if gateway:
            options["harness_gateway"] = gateway
        ctx = RunContext(ROOT, Path("/nonexistent"), options=options)
        e = entry("terminal-bench-upstream")
        kind = get_kind("terminal")
        record = kind.load(ROOT, e, 1)[0]
        info = {"image": "tb/x:1", "image_id": "sha256:" + "a" * 64, "context_sha256": "c" * 64, "base_images": []}
        grading = {"grader_status": "completed", "grader_executed_in_docker": True, "passed": True}
        with mock.patch.object(TerminalTask, "task_image", return_value=info), \
                mock.patch.object(TerminalTask, "_grade_container", return_value=grading) as grade, \
                mock.patch.dict("os.environ", {"K": SECRET}):
            row = kind.run_task(ctx, e, record, model())
        return row, calls, envs, grade

    def test_healthy_harness_runs_in_the_task_container_and_is_graded(self):
        harness = InjectedHarness("mini/0.1", IMAGE, {"max_steps": 3}, credential="host-key")
        row, calls, envs, grade = self._run(harness)
        self.assertEqual((row["status"], row["passed"]), ("agent_episode", True))
        self.assertEqual(row["harness"]["harness_version"], "0.1.0")
        self.assertEqual(row["harness"]["harness_config_sha256"], harness.config_sha256)
        self.assertEqual(row["harness"]["credential"], "host-key")
        self.assertEqual(row["environment"]["network"], "bridge")
        self.assertEqual(row["trace"], [{"step": 0, "action": "command"}])
        grade.assert_called_once()
        # the secret goes by name only: never in argv, never in the row
        self.assertFalse(any(SECRET in " ".join(c) for c in calls))
        self.assertNotIn(SECRET, json.dumps(row))
        run_call = next(i for i, c in enumerate(calls) if "bin/run" in " ".join(c))
        self.assertIn("OPENAI_API_KEY", calls[run_call])
        self.assertEqual(envs[run_call]["OPENAI_API_KEY"], SECRET)
        # health check before the agent; network cut before grading; container removed
        health_call = next(i for i, c in enumerate(calls) if "bin/healthcheck" in " ".join(c))
        disconnect = next(i for i, c in enumerate(calls) if c[1:3] == ["network", "disconnect"])
        self.assertLess(health_call, run_call)
        self.assertLess(run_call, disconnect)
        self.assertEqual(calls[-1][1:3], ["rm", "-f"])

    def test_model_unreachable_before_any_action_is_unscored_not_a_failure(self):
        # 2026-11-19: the endpoint was unreachable from the task container; the episode had no action and the
        # grader (correctly) failed the untouched task. That says nothing about the model.
        harness = InjectedHarness("mini/0.1", IMAGE, credential="host-key")
        row, _, _, _ = self._run(harness, trace=b'DYNBENCH_TRACE {"step": 0, "status": "model_error", "error": "URLError"}\n')
        self.assertEqual((row["status"], row["passed"]), ("model_error", None))
        from dynbench.benchmarks import runner
        self.assertTrue(runner.retry_on_resume(row))

    def test_failed_health_check_is_a_harness_error_and_the_agent_never_runs(self):
        harness = InjectedHarness("mini/0.1", IMAGE, credential="host-key")
        row, calls, _, grade = self._run(harness, health_out=b'{"error":"python3 missing"}', health_code=1)
        self.assertEqual((row["status"], row["passed"]), ("harness_error", None))
        self.assertFalse(any("bin/run" in " ".join(c) for c in calls))
        grade.assert_not_called()

    def test_gateway_key_uses_the_gateway_network_not_the_host_key(self):
        harness = InjectedHarness("mini/0.1", IMAGE)
        gateway = {"network": "dynbench-gateway", "base_url": "http://magpie:3425/v1", "key": "sk-magpie-temporary-1"}
        row, calls, envs, _ = self._run(harness, gateway=gateway)
        start = next(c for c in calls if c[1:3] == ["run", "-d"])
        self.assertEqual(start[start.index("--network") + 1], "dynbench-gateway")
        run_call = next(i for i, c in enumerate(calls) if "bin/run" in " ".join(c))
        self.assertEqual(envs[run_call]["OPENAI_API_KEY"], "sk-magpie-temporary-1")
        # only the three OPENAI_* names cross into the container, never the host key's variable
        forwarded = [calls[run_call][i + 1] for i, a in enumerate(calls[run_call]) if a == "-e"]
        self.assertEqual(sorted(forwarded), ["OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"])
        self.assertNotIn("sk-magpie-temporary-1", json.dumps(row))

    def test_gateway_key_without_a_gateway_is_refused(self):
        with self.assertRaisesRegex(ValueError, "gateway"):
            self._run(InjectedHarness("mini/0.1", IMAGE))

    def test_harness_spec_validation(self):
        with self.assertRaisesRegex(ValueError, "digest"):
            InjectedHarness("mini/0.1", "dynbench/mini-agent:latest")
        with self.assertRaisesRegex(ValueError, "credential"):
            InjectedHarness("mini/0.1", IMAGE, credential="anything")


if __name__ == "__main__":
    unittest.main()


class PlatformTests(unittest.TestCase):
    def _ctx(self, arch: bytes):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            out = arch if cmd[1] == "info" else b""
            return subprocess.CompletedProcess(cmd, 0, out, b"")
        return RunContext(ROOT, Path("/nonexistent"), options={"docker_run": fake_run}), calls

    def test_amd64_images_run_emulated_on_arm64_with_stretched_limits(self):
        kind = get_kind("swe-patch")
        ctx, calls = self._ctx(b"aarch64\n")
        self.assertTrue(kind.emulated(ctx))
        self.assertEqual(kind.scaled(ctx, 120), 480)
        self.assertEqual(kind.platform_fields(ctx)["docker_arch"], "arm64")
        kind._start(ctx, "sha256:" + "a" * 64, "c1")
        start = next(c for c in calls if c[1] == "run")
        self.assertEqual(start[start.index("--platform") + 1], "linux/amd64")

    def test_native_hosts_are_not_scaled(self):
        kind = get_kind("swe-patch")
        ctx, _ = self._ctx(b"x86_64\n")
        self.assertFalse(kind.emulated(ctx))
        self.assertEqual(kind.scaled(ctx, 120), 120)
        self.assertEqual(get_kind("terminal").platform_fields(ctx), {})


class NativeImageTests(unittest.TestCase):
    def test_compare_flags_every_behavioural_difference(self):
        from dynbench.environments.swe_native import compare
        official = {"os": "22.04", "python": "3.9.20", "tree": "t1", "pip": ["attrs==23.1.0", "py==1.11.0"],
                    "conda": ["python=3.9.20=h1"]}
        same = dict(official, conda=["python=3.9.20=h2"])
        self.assertTrue(compare(official, same)["aligned"])  # build strings differ by arch: not a behaviour difference
        drift = dict(official, python="3.9.21", pip=["attrs==23.2.0", "py==1.11.0"])
        result = compare(official, drift)
        self.assertFalse(result["aligned"])
        self.assertEqual(result["pip_diff"], {"attrs": ["23.1.0", "23.2.0"]})
        self.assertFalse(result["checks"]["python"])
        modes = compare(dict(official, content="c", tree="t1"), dict(official, content="c", tree="t2"))
        self.assertTrue(modes["aligned"])
        self.assertEqual(modes["notes"], ["repository file modes differ (content identical)"])
        self.assertFalse(compare(dict(official, content="c1"), dict(official, content="c2"))["aligned"])

    def test_auto_uses_only_aligned_native_images_for_this_arch(self):
        import tempfile
        from dynbench.environments import swe_native
        kind = get_kind("swe-patch")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp) / "repo"
            bench = tmp_root / "benchmarks" / "swe-synth"
            bench.mkdir(parents=True)
            task = {"task_id": "swe-synth:acme__widget-1", "benchmark_id": "swe-synth-upstream",
                    "source_revision": "a" * 40,
                    "payload": {"instance_id": "acme__widget-1", "repo": "acme/widget",
                                "image": "swebench/sweb.eval.x86_64.acme_1776_widget-1@sha256:" + "c" * 64},
                    "reference": {"log_parser": "parse_log_pytest", "sha256": {}}}
            (bench / "tasks.jsonl").write_text(json.dumps(task) + "\n")
            (bench / "source.json").write_text(json.dumps({"dataset": "https://huggingface.co/datasets/acme/swe-synth",
                                                           "revision": "a" * 40, "file": "data/test.parquet",
                                                           "sha256": "b" * 64}))
            e = {"benchmark_id": "swe-synth-upstream", "task_kind": "swe-patch", "provenance": "upstream",
                 "tasks": "benchmarks/swe-synth/tasks.jsonl", "source": "benchmarks/swe-synth/source.json"}
            record = kind.load(tmp_root, e, 1)[0]
            state = Path(tmp) / "state"
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, b"aarch64\n" if cmd[1] == "info" else b"", b"")
            ctx = RunContext(tmp_root, state, options={"docker_run": fake_run})
            official = {"image": "o", "image_id": "sha256:" + "0" * 64, "platform": "linux/amd64", "source": "official"}
            with mock.patch.object(type(kind), "official_image", return_value=official):
                self.assertEqual(kind.task_image(ctx, e, record)["source"], "official")
                base = {"official_image": record.task.payload["image"], "arch": "arm64", "platform": "linux/arm64/v8",
                        "image_id": "sha256:" + "1" * 64, "tags": {"instance": "dynbench-swe/eval:x"}, "report_sha256": "r"}
                swe_native.save_entry(state, record.task.task_id, {**base, "aligned": False})
                self.assertEqual(kind.task_image(ctx, e, record)["source"], "official")
                swe_native.save_entry(state, record.task.task_id, {**base, "aligned": True})
                chosen = kind.task_image(ctx, e, record)
                self.assertEqual((chosen["source"], chosen["platform"]), ("native-aligned", "linux/arm64/v8"))
                self.assertFalse(kind.emulated(ctx, chosen["platform"]))
                ctx.options["swe_images"] = "official"
                self.assertEqual(kind.task_image(ctx, e, record)["source"], "official")


class DiskSpaceTests(unittest.TestCase):
    def test_low_docker_disk_is_reported_plainly(self):
        from dynbench.environments.swe_native import docker_free_gb, require_space
        out = b"Filesystem 1024-blocks Used Available Capacity Mounted on\noverlay 61865984 60817408 1048576 99% /\n"
        docker = lambda *a, **k: subprocess.CompletedProcess(a, 0, out, b"")  # noqa: E731
        self.assertAlmostEqual(docker_free_gb(docker, "img"), 1.0)
        with self.assertRaisesRegex(RuntimeError, "1.0 GB free"):
            require_space(docker, "img", 12)
        require_space(docker, "img", 0.5)
