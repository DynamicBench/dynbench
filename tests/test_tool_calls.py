"""Tool calling through the model adapter: one internal shape, three wire protocols."""
import json
import os
import unittest
from unittest import mock

from dynbench.adapters.models import api
from dynbench.adapters.models.api import APIModelAdapter
from dynbench.core.config import ModelEndpoint
from dynbench.core.models import TaskSpec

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


def call(protocol):
    endpoint = ModelEndpoint("x", "m", protocol, url="https://example.invalid", key_env="DYNBENCH_TEST_KEY")
    sent = {}

    def fake_post(url, headers, body, **kwargs):
        sent.update(body=body)
        return json.loads(json.dumps(REPLIES[protocol]))

    with mock.patch.dict(os.environ, {"DYNBENCH_TEST_KEY": "sk-test-0123456789abcdef"}), mock.patch.object(api, "post_json", fake_post):
        response = APIModelAdapter(endpoint).chat(CONVO, TaskSpec(max_output_tokens=64), TOOLS)
    return sent["body"], response


class ToolCalls(unittest.TestCase):
    def test_openai_chat_completions(self):
        body, response = call("openai_compatible")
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
        body, response = call("openai_responses")
        types = [m.get("type") for m in body["input"]]
        self.assertEqual(types, [None, "function_call", "function_call", "function_call_output", "function_call_output"])
        self.assertEqual(body["tools"][0]["parameters"]["required"], ["city"])
        self.assertEqual([c["id"] for c in response.tool_calls], ["x1", "x2"])

    def test_anthropic_messages(self):
        body, response = call("anthropic_messages")
        self.assertIn("input_schema", body["tools"][0])
        assistant, results = body["messages"][1], body["messages"][2]
        self.assertEqual([b["type"] for b in assistant["content"]], ["tool_use", "tool_use"])
        # both tool results share one user turn, as the protocol requires
        self.assertEqual([b["tool_use_id"] for b in results["content"]], ["c1", "c2"])
        self.assertEqual(len(body["messages"]), 3)
        self.assertEqual((response.text, response.tool_calls[1]["arguments"]), ("Checking.", {"city": "Bergen"}))


if __name__ == "__main__":
    unittest.main()
