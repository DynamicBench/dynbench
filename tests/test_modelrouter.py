from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from dynbench.adapters.models import api
from dynbench.adapters.models.api import APIModelAdapter, ModelError, post_json
from dynbench.cli.main import main
from dynbench.core.config import ModelEndpoint, load_config
from dynbench.core.env import load_env
from dynbench.core.models import TaskSpec
from dynbench.maintenance.runner import run_suite
from dynbench.publishing.report import public_summary
from test_pipeline import problem, suite_file


def router_result(**metadata):
    return {"model": "provider-revision", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "FINAL: A"}],
            "usage": {"input_tokens": 20, "output_tokens": 4},
            "routify_response": {"success": True, "status": 200, "model_name": "routed-revision",
                                 "ak_quota": {"api_key": "private-metadata-key"}, **metadata}}


def endpoint():
    return ModelEndpoint("router", "requested-model", "anthropic_messages", "https://router.example/v1",
                         key_env="TEST_ROUTER_KEY", gateway="modelrouter")


class EnvironmentTests(unittest.TestCase):
    def test_literal_values_and_shell_precedence(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"KEEP": "shell"}, clear=True):
            path = Path(folder) / ".env"
            path.write_text("# private\nexport KEEP=file\nLITERAL='$(touch /tmp/not-executed)${KEEP}\\n'\n"
                            'KEY="abc#def=ghi"\nPLAIN=abc # comment\nEMPTY=\n')
            load_env(path)
            self.assertEqual(os.environ["KEEP"], "shell")
            self.assertEqual(os.environ["LITERAL"], "$(touch /tmp/not-executed)${KEEP}\\n")
            self.assertEqual(os.environ["KEY"], "abc#def=ghi")
            self.assertEqual(os.environ["PLAIN"], "abc")
            self.assertEqual(os.environ["EMPTY"], "")

    def test_parse_errors_are_atomic_and_do_not_echo_values(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            path = Path(folder) / ".env"
            for invalid in ("private-secret-value", "BAD='private-secret-value", "GOOD=private-secret-value"):
                path.write_text("GOOD=first\n" + invalid)
                with self.assertRaises(ValueError) as caught:
                    load_env(path)
                self.assertNotIn("private-secret-value", str(caught.exception))
                self.assertNotIn("GOOD", os.environ)

    def test_doctor_loads_env_without_printing_secret_or_calling_api(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            root = Path(folder)
            env = root / ".env"
            env.write_text("TEST_ROUTER_KEY=private-key\n")
            config = root / "models.toml"
            config.write_text('schema_version=1\n[[models]]\nconfig_id="router"\nmodel_name="model"\n'
                              'protocol="anthropic_messages"\nurl="https://router.example/v1"\n'
                              'key_env="TEST_ROUTER_KEY"\ngateway="modelrouter"\n')
            with patch("sys.stdout", new_callable=io.StringIO) as output, patch(
                "dynbench.adapters.models.api.post_json"
            ) as post:
                result = main(["--env-file", str(env), "doctor", "--config", str(config)])
            self.assertEqual(result, 0)
            self.assertTrue(json.loads(output.getvalue())["ready"])
            self.assertNotIn("private-key", output.getvalue())
            post.assert_not_called()


class ModelRouterTests(unittest.TestCase):
    def test_native_claude_auth_fallback_and_metadata_allowlist(self):
        data = router_result()
        data["stop_reason"] = "end_turn private-key"
        data["routify_response"]["model_name"] = "revision private-key"
        with patch.dict(os.environ, {"TEST_ROUTER_KEY": "private-key"}), patch(
            "dynbench.adapters.models.api.post_json", return_value=data
        ) as post:
            response = APIModelAdapter(endpoint()).generate(problem().model_input(), TaskSpec(), 0)
        url, headers, body = post.call_args.args
        self.assertTrue(url.endswith("/messages"))
        self.assertEqual(headers["Authorization"], "Bearer private-key")
        self.assertNotIn("x-api-key", headers)
        self.assertEqual(body["routifyConfig"], {"disableAutoFallback": True})
        self.assertTrue(post.call_args.kwargs["modelrouter"])
        self.assertNotIn("private-key", str(response))
        self.assertNotIn("private-metadata-key", str(response))
        self.assertEqual(response.returned_model, "provider-revision")
        self.assertEqual(response.routed_model, "revision [REDACTED]")

    def test_chat_and_responses_router_protocols(self):
        cases = [
            ("openai_compatible", {"choices": [{"message": {"content": "FINAL: A"}}]}, "/chat/completions"),
            ("openai_responses", {"status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "FINAL: A"}]}]}, "/responses"),
        ]
        for protocol, payload, route in cases:
            data = {**router_result(), **payload}
            with self.subTest(protocol=protocol), patch(
                "dynbench.adapters.models.api.post_json", return_value=data
            ) as post:
                APIModelAdapter(replace(endpoint(), protocol=protocol)).generate(problem().model_input(), TaskSpec(), 0)
                self.assertTrue(post.call_args.args[0].endswith(route))
                self.assertTrue(post.call_args.args[2]["routifyConfig"]["disableAutoFallback"])

    def test_gateway_failures_and_fallback_are_not_scored_answers(self):
        cases = [(router_result(success=False, status=401), "auth_error"),
                 (router_result(success=False, status=429), "rate_limited"),
                 (router_result(success=False, status=400), "api_error"),
                 (router_result(is_fall_back_triggered=True), "fallback_error"),
                 (router_result(is_fall_back_triggered={}), "fallback_error"),
                 (router_result(status="200"), "response_error"),
                 ({"content": []}, "response_error")]
        for data, status in cases:
            with self.subTest(status=status), patch("dynbench.adapters.models.api.post_json", return_value=data):
                with self.assertRaisesRegex(ModelError, f"^{status}$"):
                    APIModelAdapter(endpoint()).generate(problem().model_input(), TaskSpec(), 0)

    def test_http_200_rate_limit_retries_are_paced_and_bounded(self):
        payload = json.dumps(router_result(success=False, status=429)).encode()
        def response(*args, **kwargs):
            return io.BytesIO(payload)
        with patch("urllib.request.OpenerDirector.open", side_effect=response) as request, patch("time.sleep"), patch(
            "dynbench.adapters.models.api.APIModelAdapter._pace"
        ) as pace:
            with self.assertRaisesRegex(ModelError, "^rate_limited$"):
                post_json("https://router.example", {}, {}, modelrouter=True, before_request=pace)
            self.assertEqual(request.call_count, 3)
            self.assertEqual(pace.call_count, 3)

    def test_http_200_auth_error_is_not_retried_or_echoed(self):
        payload = json.dumps(router_result(success=False, status=401, error_detail="private-key")).encode()
        with patch("urllib.request.OpenerDirector.open", return_value=io.BytesIO(payload)) as request:
            with self.assertRaisesRegex(ModelError, "^auth_error$"):
                post_json("https://router.example", {}, {}, modelrouter=True)
            self.assertEqual(request.call_count, 1)

    def test_five_rpm_pacing(self):
        adapter = APIModelAdapter(endpoint())
        with patch("time.monotonic", side_effect=[0, 1, 12]), patch("time.sleep") as sleep:
            adapter._pace()
            adapter._pace()
        sleep.assert_called_once_with(11)

    def test_invalid_rate_limit_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "models.toml"
            for value in ("0", "-1", "true", '"5"'):
                config.write_text('schema_version=1\n[[models]]\nconfig_id="x"\nmodel_name="x"\n'
                                  'protocol="mock"\nrequests_per_minute=' + value)
                with self.assertRaisesRegex(ValueError, "requests_per_minute"):
                    load_config(config)

    def test_fallback_stops_endpoint_without_admitting_failure_candidate(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"TEST_ROUTER_KEY": "private-key"}):
            root = Path(folder)
            suite = suite_file(root)
            with patch("dynbench.adapters.models.api.post_json", return_value=router_result(is_fall_back_triggered=True)) as post:
                run_suite(root, suite, [endpoint()], TaskSpec(), 1, "router-fallback", max_calls=2)
            self.assertEqual(post.call_count, 1)
            summary = public_summary(root, "router-fallback")
            self.assertEqual(summary["failure_candidates"], [])
            self.assertEqual(summary["models"]["router"]["errors"], 1)
            self.assertEqual(summary["models"]["router"]["not_run"], 1)
            self.assertIn("routing_policy", summary["protocol"])
            self.assertNotEqual(summary["protocol_hash"], TaskSpec().protocol_hash)

    def test_successful_router_run_resume_rescore_and_public_export(self):
        from dynbench.maintenance.runner import rescore
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"TEST_ROUTER_KEY": "private-key"}):
            root = Path(folder)
            suite = suite_file(root)
            with patch("dynbench.adapters.models.api.post_json", return_value=router_result()) as post:
                run_suite(root, suite, [endpoint()], TaskSpec(), 1, "router-ok", max_calls=2)
                resumed = run_suite(root, suite, [endpoint()], TaskSpec(), 1, "router-ok", max_calls=2)
            self.assertEqual(post.call_count, 2)
            self.assertEqual(resumed["model_calls_this_invocation"], 0)
            self.assertEqual(rescore(root, "router-ok")["new_score_records"], 2)
            summary = public_summary(root, "router-ok")
            self.assertEqual(summary["models"]["router"]["valid_attempts"], 2)
            self.assertIn("routed-revision", summary["tasks"][0]["models"]["router"]["returned_models"])
            for secret in ("private-key", "private-metadata-key", "router.example", "ak_quota", "TEST_ROUTER_KEY"):
                self.assertNotIn(secret, json.dumps(summary))


TOOLS = [{"name": "get_weather", "description": "Weather for a city",
          "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}]
CONVO = [{"role": "user", "content": "Weather in Paris and Rome?"},
         {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "get_weather", "arguments": {"city": "Paris"}},
                                                             {"id": "c2", "name": "get_weather", "arguments": {"city": "Rome"}}]},
         {"role": "tool", "tool_call_id": "c1", "name": "get_weather", "content": "sunny"},
         {"role": "tool", "tool_call_id": "c2", "name": "get_weather", "content": "rain"}]
REPLIES = {
    "openai_compatible": {"model": "m", "usage": {}, "choices": [{"finish_reason": "tool_calls", "message": {
        "content": None, "tool_calls": [{"id": "x1", "type": "function",
                                         "function": {"name": "get_weather", "arguments": '{"city": "Oslo"}'}},
                                        {"id": "x2", "type": "function",
                                         "function": {"name": "get_weather", "arguments": '{"city": '}}]}}]},
    "openai_responses": {"model": "m", "status": "completed", "usage": {}, "output": [
        {"type": "function_call", "call_id": "x1", "name": "get_weather", "arguments": '{"city": "Oslo"}'},
        {"type": "function_call", "call_id": "x2", "name": "get_weather", "arguments": '{"city": '}]},
    "anthropic_messages": {"model": "m", "stop_reason": "tool_use", "usage": {}, "content": [
        {"type": "text", "text": "Checking."},
        {"type": "tool_use", "id": "x1", "name": "get_weather", "input": {"city": "Oslo"}},
        {"type": "tool_use", "id": "x2", "name": "get_weather", "input": {"city": "Bergen"}}]},
}


def _tool_call(protocol):
    ep = ModelEndpoint("x", "m", protocol, url="https://example.invalid", key_env="DYNBENCH_TEST_KEY")
    sent = {}

    def fake_post(url, headers, body, **kwargs):
        sent.update(body=body)
        return json.loads(json.dumps(REPLIES[protocol]))

    with mock.patch.dict(os.environ, {"DYNBENCH_TEST_KEY": "sk-test-0123456789abcdef"}), mock.patch.object(api, "post_json", fake_post):
        response = APIModelAdapter(ep).chat(CONVO, TaskSpec(max_output_tokens=64), TOOLS)
    return sent["body"], response


class ToolCalls(unittest.TestCase):
    def test_openai_chat_completions(self):
        body, response = _tool_call("openai_compatible")
        self.assertEqual(body["tools"][0]["function"]["name"], "get_weather")
        assistant, tool = body["messages"][1], body["messages"][2]
        self.assertEqual(json.loads(assistant["tool_calls"][1]["function"]["arguments"]), {"city": "Rome"})
        self.assertEqual((tool["role"], tool["tool_call_id"], tool["content"]), ("tool", "c1", "sunny"))
        first, broken = response.tool_calls
        self.assertEqual((first["name"], first["arguments"]), ("get_weather", {"city": "Oslo"}))
        # malformed argument JSON is reported as such, never repaired
        self.assertEqual((broken["arguments"], broken["raw_arguments"]), (None, '{"city": '))
        self.assertEqual(response.text, "")

    def test_openai_responses(self):
        body, response = _tool_call("openai_responses")
        types = [m.get("type") for m in body["input"]]
        self.assertEqual(types, [None, "function_call", "function_call", "function_call_output", "function_call_output"])
        self.assertEqual(body["tools"][0]["parameters"]["required"], ["city"])
        self.assertEqual([c["id"] for c in response.tool_calls], ["x1", "x2"])

    def test_anthropic_messages(self):
        body, response = _tool_call("anthropic_messages")
        self.assertIn("input_schema", body["tools"][0])
        assistant, results = body["messages"][1], body["messages"][2]
        self.assertEqual([b["type"] for b in assistant["content"]], ["tool_use", "tool_use"])
        # both tool results share one user turn, as the protocol requires
        self.assertEqual([b["tool_use_id"] for b in results["content"]], ["c1", "c2"])
        self.assertEqual(len(body["messages"]), 3)
        self.assertEqual((response.text, response.tool_calls[1]["arguments"]), ("Checking.", {"city": "Bergen"}))


if __name__ == "__main__":
    unittest.main()
