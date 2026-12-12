"""magpie gateway: one provider/model per endpoint, served-model checks, temporary keys."""
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dynbench.adapters.models.api import APIModelAdapter, ModelError, http_error_status
from dynbench.core.config import ModelEndpoint, load_config, routing_policy
from dynbench.core.models import TaskSpec
from dynbench.execution import DockerRunner, DockerTask, HarnessSpec
from dynbench.execution.gateway import GatewayConfig, MagpieGateway, harness_env, ttl_minutes
from dynbench.platforms.agent import ModelClient

SECRET = "sk-magpie-" + "s" * 40


def write_models(folder: Path, name: str, gateway: str = "magpie") -> Path:
    path = folder / "models.toml"
    path.write_text(f'schema_version = 1\n[[models]]\nconfig_id = "m"\nmodel_name = "{name}"\n'
                    f'protocol = "openai_compatible"\nurl = "http://127.0.0.1:3425/v1"\n'
                    f'key_env = "MAGPIE_RUN_KEY"\ngateway = "{gateway}"\n')
    return path


class FakeGateway(BaseHTTPRequestHandler):
    """Answers chat completions the way magpie does; class attributes pick the behaviour."""
    status = 200
    served = "acme/gpt-x"
    headers_extra: dict = {}
    calls = 0

    def do_POST(self):
        type(self).calls += 1
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.dumps({"model": "gpt-x", "choices": [{"message": {"content": "FINAL: A"}, "finish_reason": "stop"}],
                           "usage": {"prompt_tokens": 3, "completion_tokens": 2}}).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        if self.served:
            self.send_header("X-Magpie-Provider", self.served.split("/")[0])
            self.send_header("X-Magpie-Model", self.served)
        for name, value in self.headers_extra.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ConfigTests(unittest.TestCase):
    def test_only_one_provider_model_is_accepted(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("acme/gpt-x", "openrouter/z-ai/glm-5.2:batch"):
                self.assertEqual(load_config(write_models(Path(folder), name))[0].model_name, name)
            for name in ("group/fast", "auto/gpt-x", "gpt-x"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    load_config(write_models(Path(folder), name))
            # The same bare name is fine where no gateway can fail over.
            self.assertEqual(load_config(write_models(Path(folder), "gpt-x", "direct"))[0].gateway, "direct")

    def test_routing_policy_names_each_gateway(self):
        direct = SimpleNamespace(gateway="direct")
        magpie = SimpleNamespace(gateway="magpie")
        router = SimpleNamespace(gateway="modelrouter")
        self.assertIsNone(routing_policy([direct]))
        self.assertEqual(routing_policy([magpie, direct]), "magpie/one-provider-model-reject-other-served-model/v1")
        self.assertEqual(routing_policy([router, magpie]).split("+"),
                         ["magpie/one-provider-model-reject-other-served-model/v1",
                          "modelrouter/disable-auto-fallback-and-reject-fallback/v1"])


class ServedModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGateway)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeGateway.status, FakeGateway.served, FakeGateway.headers_extra, FakeGateway.calls = 200, "acme/gpt-x", {}, 0
        patcher = mock.patch.dict(os.environ, {"MAGPIE_RUN_KEY": SECRET})
        patcher.start()
        self.addCleanup(patcher.stop)
        sleep = mock.patch("time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def chat(self, gateway="magpie", model="acme/gpt-x"):
        endpoint = ModelEndpoint("m", model, "openai_compatible", url=self.url, key_env="MAGPIE_RUN_KEY", gateway=gateway)
        return APIModelAdapter(endpoint).chat([{"role": "user", "content": "q"}], TaskSpec(max_output_tokens=8))

    def test_served_model_comes_from_the_gateway_header(self):
        response = self.chat()
        self.assertEqual(response.served_model, "acme/gpt-x")
        self.assertEqual(response.returned_model, "gpt-x")
        self.assertEqual(response.usage, {"input_tokens": 3, "output_tokens": 2})

    def test_direct_endpoint_records_the_returned_model(self):
        FakeGateway.served = None
        self.assertEqual(self.chat(gateway="direct", model="gpt-x").served_model, "gpt-x")

    def test_another_served_model_is_a_fallback(self):
        FakeGateway.served = "other/gpt-x"
        with self.assertRaisesRegex(ModelError, "^fallback_error$"):
            self.chat()
        self.assertEqual(FakeGateway.calls, 1)

    def test_missing_header_is_a_response_error(self):
        FakeGateway.served = None
        with self.assertRaisesRegex(ModelError, "^response_error$"):
            self.chat()

    def test_refusal_and_spent_budget_are_final(self):
        FakeGateway.served, FakeGateway.status = None, 403
        with self.assertRaisesRegex(ModelError, "^gateway_refused$"):
            self.chat()
        self.assertEqual(FakeGateway.calls, 1)
        FakeGateway.calls, FakeGateway.status = 0, 429
        FakeGateway.headers_extra = {"X-Should-Retry": "false", "Retry-After": "3600"}
        with self.assertRaisesRegex(ModelError, "^budget_exhausted$"):
            self.chat()
        self.assertEqual(FakeGateway.calls, 1)

    def test_error_mapping(self):
        self.assertEqual(http_error_status(403, {}), ("auth_error", False))
        self.assertEqual(http_error_status(403, {}, magpie=True), ("gateway_refused", False))
        self.assertEqual(http_error_status(429, {}), ("rate_limited", True))
        self.assertEqual(http_error_status(503, {"X-Should-Retry": "false"}), ("api_error", False))

    def test_desktop_client_checks_the_header(self):
        client = ModelClient("acme/gpt-x", self.url, SECRET, gateway="magpie")
        text, info = client.complete("s", "u", b"png")
        self.assertEqual((text, info["served_model"]), ("FINAL: A", "acme/gpt-x"))
        self.assertEqual(client.describe()["gateway"], "magpie")
        FakeGateway.served = "other/gpt-x"
        text, info = client.complete("s", "u", b"png")
        self.assertIsNone(text)
        self.assertEqual(info["error"], "fallback_error")


class FakeMagpie:
    """Stands in for ``magpie gateway-key``; records argv."""

    def __init__(self, models=None):
        self.calls, self.models = [], models

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        sub = argv[argv.index("gateway-key") + 1]
        if sub == "issue":
            asked = argv[argv.index("--models") + 1].split(",")
            out = json.dumps({"id": "k1", "name": "dynbench-run", "key": SECRET, "expires": "2026-11-02T10:00:00Z",
                              "models": self.models if self.models is not None else asked,
                              "limit": {"tokens": 1000}})
            return subprocess.CompletedProcess(argv, 0, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")


class TemporaryKeyTests(unittest.TestCase):
    def test_issue_and_revoke_argv(self):
        fake = FakeMagpie()
        gateway = MagpieGateway(("docker", "exec", "g", "/magpie"), run=fake)
        with gateway.temporary_key(["acme/gpt-x"], ttl="30m", tokens=1000) as key:
            self.assertEqual(key.models, ("acme/gpt-x",))
            self.assertNotIn(SECRET, repr(key))
            self.assertNotIn(SECRET, json.dumps(key.public()))
        self.assertEqual(fake.calls[0], ["docker", "exec", "g", "/magpie", "gateway-key", "issue", "--ttl", "30m",
                                         "--name", "dynbench-run", "--models", "acme/gpt-x", "--json", "--tokens", "1000"])
        self.assertEqual(fake.calls[-1][-2:], ["remove", "k1"])

    def test_key_wider_than_asked_is_revoked(self):
        fake = FakeMagpie(models=["acme/gpt-x", "acme/other"])
        with self.assertRaisesRegex(RuntimeError, "exactly the requested models"):
            MagpieGateway(run=fake).issue(["acme/gpt-x"])
        self.assertEqual(fake.calls[-1][-2:], ["remove", "k1"])

    def test_bad_requests_never_reach_magpie(self):
        fake = FakeMagpie()
        gateway = MagpieGateway(run=fake)
        for models in ([], ["group/fast"], ["acme/*"], ["gpt-x"], ["a/b", "a/b"]):
            with self.subTest(models=models), self.assertRaises(ValueError):
                gateway.issue(models)
        for ttl in ("10s", "0m", "31d", "999h"):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                ttl_minutes(ttl)
        self.assertEqual(fake.calls, [])

    def test_failed_command_does_not_echo_arguments(self):
        def fail(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", "bad key " + SECRET)
        with self.assertRaises(RuntimeError) as caught:
            MagpieGateway(run=fail).revoke("k1")
        self.assertNotIn(SECRET, str(caught.exception))

    def test_run_key_and_harness_env(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "gateway.json"
            path.write_text(json.dumps({"gateway": "magpie", "command": ["magpie"], "host_base_url": "http://127.0.0.1:1/v1",
                                        "container_base_url": "http://dynbench-magpie:3425/v1/", "models": ["acme/gpt-x"]}))
            config = GatewayConfig.load(path)
            fake = FakeMagpie()
            with config.run_key(run=fake) as key:
                env = harness_env(config.container_base_url, key)
            self.assertEqual(env, {"OPENAI_BASE_URL": "http://dynbench-magpie:3425/v1", "OPENAI_API_KEY": SECRET})
            self.assertEqual(harness_env("http://g:1/v1", key, "anthropic")["ANTHROPIC_BASE_URL"], "http://g:1")
            self.assertEqual(fake.calls[-1][-2:], ["remove", "k1"])
            path.write_text(json.dumps({"gateway": "direct", "command": ["magpie"], "host_base_url": "x"}))
            with self.assertRaises(ValueError):
                GatewayConfig.load(path)


class CredentialIsolationTests(unittest.TestCase):
    """A harness container gets only the temporary key, by name, and no record keeps it."""

    def spec(self, **extra):
        return HarnessSpec("gw/v1", "registry.example/agent@sha256:" + "d" * 64, ("agent",),
                           result_mode="stdout-text", **extra)

    def test_key_goes_by_env_name_and_is_scrubbed_everywhere(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            if "--format={{json .RepoDigests}}" in command:
                return subprocess.CompletedProcess(command, 0, json.dumps([command[-1]]), "")
            if command[1] == "image":
                return subprocess.CompletedProcess(command, 0, "sha256:" + "e" * 64, "")
            output = Path(next(x for x in command if x.endswith(":/output:rw")).rsplit(":", 2)[0])
            task = json.loads(Path(next(x for x in command if x.endswith(":/input:ro")).rsplit(":", 2)[0], "task.json").read_text())
            self.assertNotIn(SECRET, json.dumps(task))
            (output / "trace.jsonl").write_text(json.dumps({"event": "call", "auth": SECRET}) + "\n")
            return subprocess.CompletedProcess(command, 0, f"answer {SECRET}\n", f"debug {SECRET}")

        env = {"OPENAI_BASE_URL": "http://dynbench-magpie:3425/v1", "OPENAI_API_KEY": SECRET}
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            evidence = DockerRunner(run=fake_run).run(self.spec(), DockerTask("t", {"q": 1}), run_id="gw-1",
                                                       state_dir=state, env=env)
            run_command, kwargs = next(c for c in calls if "run" in c[0] and "--rm" in c[0])
            self.assertNotIn(SECRET, json.dumps(run_command))
            self.assertIn("OPENAI_API_KEY", run_command)
            self.assertEqual(kwargs["env"]["OPENAI_API_KEY"], SECRET)
            self.assertEqual(evidence.status, "completed")
            self.assertNotIn(SECRET, str(evidence))
            self.assertIn("[REDACTED]", evidence.result["text"])
            for path in state.rglob("*"):
                if path.is_file():
                    self.assertNotIn(SECRET, path.read_text())

    def test_gateway_env_and_host_credentials_do_not_mix(self):
        spec = self.spec(env_passthrough=("OPENAI_API_KEY",))
        with self.assertRaisesRegex(ValueError, "host credentials"):
            DockerRunner(run=lambda *a, **k: None).run(spec, DockerTask("t", {}), env={"OPENAI_API_KEY": SECRET})

    def test_gateway_only_network_needs_gateway_env(self):
        runner = DockerRunner(run=lambda *a, **k: None)
        spec = self.spec(network="gateway-only", network_name="dynbench-gateway")
        with self.assertRaisesRegex(ValueError, "gateway-only"):
            runner.run(spec, DockerTask("t", {}))
        command = runner.command(spec, Path("/input"), Path("/output"), env_names=["OPENAI_API_KEY"])
        self.assertEqual(command[command.index("--network") + 1], "dynbench-gateway")
        self.assertFalse(any("PROXY" in part for part in command))

    def test_fingerprint_keeps_names_not_values(self):
        command = DockerRunner().command(self.spec(), Path("/input"), Path("/output"), env_names=["OPENAI_API_KEY"])
        self.assertEqual(command[command.index("OPENAI_API_KEY") - 1], "-e")


class OpenAISSEStreamingTests(unittest.TestCase):
    def test_sse_parser_handles_keepalive_content_usage_and_tool_calls(self):
        from dynbench.adapters.models.api import _parse_openai_sse
        from dynbench.core.config import ModelEndpoint

        # stream is a transport flag and must not alter model_config_fingerprint
        ep_plain = ModelEndpoint("m", "codex/gpt-6-luna", "openai_compatible", url="https://example.invalid/v1", auth="none", stream=False)
        ep_stream = ModelEndpoint("m", "codex/gpt-6-luna", "openai_compatible", url="https://example.invalid/v1", auth="none", stream=True)
        self.assertEqual(ep_plain.local_fingerprint(), ep_stream.local_fingerprint())

        # Content + : keepalive + usage chunk
        sse_lines = [
            b": keepalive\n",
            b"\n",
            b'data: {"id":"c1","model":"codex/gpt-6-luna","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}\n',
            b'data: {"id":"c1","model":"codex/gpt-6-luna","choices":[{"index":0,"delta":{"content":"FINAL: "},"finish_reason":null}]}\n',
            b'data: {"id":"c1","model":"codex/gpt-6-luna","choices":[{"index":0,"delta":{"content":"42"},"finish_reason":null}]}\n',
            b'data: {"id":"c1","model":"codex/gpt-6-luna","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n',
            b'data: {"id":"c1","model":"codex/gpt-6-luna","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}\n',
            b"data: [DONE]\n",
        ]
        parsed = _parse_openai_sse(sse_lines)
        self.assertEqual(parsed["model"], "codex/gpt-6-luna")
        self.assertEqual(parsed["choices"][0]["message"]["content"], "FINAL: 42")
        self.assertEqual(parsed["choices"][0]["finish_reason"], "stop")
        self.assertEqual(parsed["usage"]["total_tokens"], 14)

        # Streamed tool_calls concatenation
        tc_lines = [
            b": keepalive\n",
            b'data: {"id":"c2","model":"codex/gpt-6-luna","choices":[{"index":0,"delta":{"role":"assistant","tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"run_sh","arguments":"{\\"cmd\\": "}}]},"finish_reason":null}]}\n',
            b'data: {"id":"c2","model":"codex/gpt-6-luna","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"ls\\"}"}}]},"finish_reason":null}]}\n',
            b'data: {"id":"c2","model":"codex/gpt-6-luna","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n',
            b"data: [DONE]\n",
        ]
        parsed_tc = _parse_openai_sse(tc_lines)
        self.assertEqual(parsed_tc["choices"][0]["finish_reason"], "tool_calls")
        tc = parsed_tc["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(tc["id"], "call_1")
        self.assertEqual(tc["function"]["name"], "run_sh")
        self.assertEqual(tc["function"]["arguments"], '{"cmd": "ls"}')

    def test_http200_warning_prefix_executor_errors_and_empty_stop_are_unscored(self):
        from unittest.mock import patch
        from dynbench.adapters.models.api import APIModelAdapter, ModelError
        from dynbench.core.config import ModelEndpoint
        from dynbench.core.models import TaskSpec

        ep = ModelEndpoint(
            config_id="test-agy",
            model_name="agy-cli/gemini-4-neon",
            protocol="openai_compatible",
            url="https://example.test/magpie/v1",
            key_env="DYNBENCH_TEST_KEY",
            gateway="magpie",
            auth="none",
        )
        adapter = APIModelAdapter(ep)

        hdrs = {"x-magpie-model": "agy-cli/gemini-4-neon"}

        # 1. Warning-prefixed executor construction error -> retryable api_error (unscored)
        err_resp = {
            "model": "agy-cli/gemini-4-neon",
            "_dynbench_headers": hdrs,
            "choices": [{"finish_reason": "stop", "message": {
                "content": "⚠ failed to construct executor: plan model not specified; you must specify a valid model",
            }}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 18},
        }
        with patch("dynbench.adapters.models.api.post_json", return_value=err_resp):
            with self.assertRaises(ModelError) as ctx:
                adapter.chat([{"role": "user", "content": "hi"}], TaskSpec())
        self.assertEqual(ctx.exception.status, "api_error")
        self.assertTrue(ctx.exception.retryable)

        # 2. Warning-prefixed safety filter block -> non-retryable upstream_policy_refusal (unscored)
        refusal_resp = {
            "model": "agy-cli/gemini-4-neon",
            "_dynbench_headers": hdrs,
            "choices": [{"finish_reason": "stop", "message": {
                "content": "⚠ agent executor error: generating and executing: A response attempt was blocked by content safety filter",
            }}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        }
        with patch("dynbench.adapters.models.api.post_json", return_value=refusal_resp):
            with self.assertRaises(ModelError) as ctx:
                adapter.chat([{"role": "user", "content": "hi"}], TaskSpec())
        self.assertEqual(ctx.exception.status, "upstream_policy_refusal")
        self.assertFalse(ctx.exception.retryable)

        # 3. Empty content + stop + 0 output tokens -> retryable response_error (unscored)
        empty_resp = {
            "model": "agy-cli/gemini-4-neon",
            "_dynbench_headers": hdrs,
            "choices": [{"finish_reason": "stop", "message": {"content": ""}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 0},
        }
        with patch("dynbench.adapters.models.api.post_json", return_value=empty_resp):
            with self.assertRaises(ModelError) as ctx:
                adapter.chat([{"role": "user", "content": "hi"}], TaskSpec())
        self.assertEqual(ctx.exception.status, "response_error")
        self.assertTrue(ctx.exception.retryable)

        # 4. Legitimate warning emoji in a real answer does NOT trigger false error
        ok_resp = {
            "model": "agy-cli/gemini-4-neon",
            "_dynbench_headers": hdrs,
            "choices": [{"finish_reason": "stop", "message": {"content": "⚠ Note: the final answer is 42."}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 8},
        }
        with patch("dynbench.adapters.models.api.post_json", return_value=ok_resp):
            out = adapter.chat([{"role": "user", "content": "hi"}], TaskSpec())
        self.assertIn("42", out.text)


if __name__ == "__main__":
    unittest.main()
