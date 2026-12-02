import io
import json
import tempfile
import unittest
from pathlib import Path

from dynbench.service.server import handle, serve_mcp
from dynbench.service.tools import SPECS, Tools


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tools = Tools(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_mcp_lists_every_tool_and_answers_only_requests(self):
        out = io.StringIO()
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                 {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                 {"jsonrpc": "2.0", "id": 3, "method": "nope"}]
        serve_mcp(self.tools, io.StringIO("\n".join(json.dumps(x) for x in lines) + "\nnot json\n"), out)
        replies = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, None])
        self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]}, set(SPECS))
        self.assertEqual(replies[2]["error"]["code"], -32601)
        self.assertEqual(replies[3]["error"]["code"], -32700)

    def test_tool_errors_are_results_not_protocol_errors(self):
        reply = handle(self.tools, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": "scan_models", "arguments": {"url": "https://x/v1", "key_env": "NOT_SET_ANYWHERE"}}})
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("NOT_SET_ANYWHERE", reply["result"]["content"][0]["text"])

    def test_start_run_bounds_size_and_arguments(self):
        with self.assertRaisesRegex(ValueError, "between 1 and"):
            self.tools.start_run(["omni-math-upstream"], "x.toml", ["m"], limit=500)
        with self.assertRaisesRegex(ValueError, "invalid"):
            self.tools.start_run(["omni-math; rm -rf /"], "x.toml", ["m"])
        with self.assertRaisesRegex(ValueError, "not found"):
            self.tools.start_run(["omni-math-upstream"], "/no/such.toml", ["m"])
        with self.assertRaisesRegex(ValueError, "unknown run"):
            self.tools.run_status("20260101T000000-abcdef")

    def test_search_via_call(self):
        reply = handle(self.tools, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": "search_benchmarks", "arguments": {"query": "simpleqa"}}})
        self.assertFalse(reply["result"]["isError"])
        self.assertEqual(reply["result"]["structuredContent"]["items"][0]["benchmark_id"], "simpleqa-upstream")


if __name__ == "__main__":
    unittest.main()


class ManagedEndpointTests(unittest.TestCase):
    def test_container_endpoint_gets_a_loopback_url_and_is_removed(self):
        import subprocess
        from dynbench.core.config import load_config
        from dynbench.execution.managed import managed_endpoints
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "m.toml"
            config.write_text('schema_version = 1\n[[models]]\nconfig_id = "rm"\nmodel_name = "local-rm"\n'
                              'protocol = "openai_compatible"\nauth = "none"\n'
                              f'container_image = "dynbench/rm@sha256:{"a" * 64}"\ncontainer_port = 8000\n'
                              '[[models]]\nconfig_id = "remote"\nmodel_name = "m"\nprotocol = "openai_compatible"\n'
                              'url = "https://api.example/v1"\nkey_env = "K"\n')
            endpoints = load_config(config)
        calls = []

        def docker(argv):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "0.0.0.0:49200\n" if argv[0] == "port" else "cid\n", "")
        with managed_endpoints(endpoints, docker=docker, ready=lambda url: True) as live:
            self.assertEqual(live["rm"].url, "http://127.0.0.1:49200/v1")
            self.assertIs(live["remote"], endpoints[1])
            run = calls[0]
            self.assertEqual(run[run.index("-p") + 1], "127.0.0.1::8000")
        self.assertEqual(calls[-1][:3], ["rm", "-f", "-v"])
        # the pinned image, not the per-run port, identifies the endpoint
        self.assertEqual(endpoints[0].local_fingerprint()["url"], None)

    def test_unpinned_container_image_is_refused(self):
        from dynbench.core.config import load_config
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "m.toml"
            config.write_text('schema_version = 1\n[[models]]\nconfig_id = "rm"\nmodel_name = "x"\n'
                              'protocol = "openai_compatible"\nauth = "none"\ncontainer_image = "ollama/ollama:latest"\n')
            with self.assertRaisesRegex(ValueError, "digest"):
                load_config(config)
