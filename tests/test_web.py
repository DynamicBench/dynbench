from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.compose.web import WebHost, _host_allowed
from dynbench.core.models import ModelResponse


def _serve(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv


class _ScriptedModel:
    def __init__(self, replies):
        self.replies = list(replies)

    def chat(self, messages, spec, tools=None):
        reply = self.replies.pop(0)
        if isinstance(reply, str):
            return ModelResponse(reply, "fake", {"input_tokens": 1, "output_tokens": 1}, "stop")
        calls = tuple(
            {"id": f"c{i}", "name": n, "arguments": a, "raw_arguments": json.dumps(a)}
            for i, (n, a) in enumerate(reply)
        )
        return ModelResponse("", "fake", {"input_tokens": 1, "output_tokens": 1}, "tool_calls", tool_calls=calls)


class TestWebHostAndComposedWeb(unittest.TestCase):
    def test_allowlist_matching_is_not_regex(self):
        self.assertTrue(_host_allowed("https://example.com/a", "example.com", ["example.com"]))
        self.assertFalse(_host_allowed("https://exampleXcom/a", "exampleXcom", ["example.com"]))
        self.assertTrue(_host_allowed("https://en.wikipedia.org/wiki/X", "en.wikipedia.org", ["*.wikipedia.org"]))
        self.assertFalse(_host_allowed("https://wikipedia.org/", "wikipedia.org", ["*.wikipedia.org"]))
        self.assertTrue(_host_allowed("https://api.test/v1/q", "api.test", ["https://api.test/v1/"]))
        self.assertFalse(_host_allowed("https://api.test/v2/q", "api.test", ["https://api.test/v1/"]))

    def test_record_replay_body_collision_and_private_denial(self):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html><script>bad()</script><b>gold</b></html>")

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            srv = _serve(H)
            try:
                u1 = f"http://127.0.0.1:{srv.server_port}/a"
                u2 = f"http://127.0.0.1:{srv.server_port}/b"
                host = WebHost({"allowlist": ["127.0.0.1"], "mode": "record", "allow_private_for_tests": True}, tmp_path)
                r1 = host.request({"op": "call", "name": "web_fetch", "arguments": {"url": u1}})
                r2 = host.request({"op": "call", "name": "web_fetch", "arguments": {"url": u2}})
                self.assertTrue(r1["ok"] and r1["result"] == "gold")
                self.assertTrue(r2["ok"] and r2["result"] == "gold")
                self.assertEqual(r1["evidence"]["body_sha256"], r2["evidence"]["body_sha256"])
                self.assertEqual(len(list((tmp_path / "web-evidence" / "records").glob("*.json"))), 2)
                self.assertEqual(len(list((tmp_path / "web-evidence" / "bodies").iterdir())), 1)
            finally:
                srv.shutdown()
                srv.server_close()

            # Replay works completely offline after server shutdown
            replay = WebHost({"allowlist": ["127.0.0.1"], "mode": "replay", "allow_private_for_tests": True}, tmp_path)
            self.assertTrue(replay.request({"op": "call", "name": "web_fetch", "arguments": {"url": u1}})["ok"])
            self.assertTrue(replay.request({"op": "call", "name": "web_fetch", "arguments": {"url": u2}})["ok"])
            miss = replay.request({"op": "call", "name": "web_fetch", "arguments": {"url": f"http://127.0.0.1:{srv.server_port}/c"}})
            self.assertFalse(miss["ok"])
            self.assertIn("no recorded response", miss["error"])

            # Private/loopback IP is denied without allow_private_for_tests
            strict = WebHost({"allowlist": ["127.0.0.1", "example.com"], "mode": "record"}, tmp_path)
            denied = strict.request({"op": "call", "name": "web_fetch", "arguments": {"url": u1}})
            self.assertFalse(denied["ok"])
            self.assertIn("private", denied["error"])

            # DNS resolving to loopback is denied
            with mock.patch("dynbench.compose.web.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 80))]):
                dns_denied = strict.request({"op": "call", "name": "web_fetch", "arguments": {"url": "http://example.com/"}})
            self.assertFalse(dns_denied["ok"])
            self.assertIn("private", dns_denied["error"])

    def test_redirect_to_disallowed_host_never_hits_target(self):
        target_hits = []

        class Target(BaseHTTPRequestHandler):
            def do_GET(self):
                target_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"secret")

            def log_message(self, *args):
                pass

        target = _serve(Target)

        class Redirector(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/secret")
                self.end_headers()

            def log_message(self, *args):
                pass

        redirector = _serve(Redirector)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                allowed_prefix = f"http://127.0.0.1:{redirector.server_port}/"
                host = WebHost({"allowlist": [allowed_prefix], "mode": "record", "allow_private_for_tests": True}, Path(tmp))
                res = host.request({"op": "call", "name": "web_fetch", "arguments": {"url": allowed_prefix + "go"}})
                self.assertFalse(res["ok"])
                self.assertEqual(target_hits, [])
        finally:
            redirector.shutdown()
            redirector.server_close()
            target.shutdown()
            target.server_close()

    def test_web_search_encoding_and_missing_backend(self):
        seen_paths = []

        class Search(BaseHTTPRequestHandler):
            def do_GET(self):
                seen_paths.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<p>hit: 42</p>")

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            host_missing = WebHost({"allowlist": ["example.com"], "mode": "record"}, tmp_path)
            out = host_missing.request({"op": "call", "name": "web_search", "arguments": {"query": "hello world"}})
            self.assertFalse(out["ok"])
            self.assertIn("backend", out["error"])

            srv = _serve(Search)
            try:
                with mock.patch.dict(os.environ, {"TEST_SEARCH_BACKEND": f"http://127.0.0.1:{srv.server_port}/search?lang=en"}):
                    host = WebHost(
                        {"allowlist": ["127.0.0.1"], "mode": "record", "search_backend_env": "TEST_SEARCH_BACKEND",
                         "allow_private_for_tests": True},
                        tmp_path,
                    )
                    res = host.request({"op": "call", "name": "web_search", "arguments": {"query": "a b&c"}})
                self.assertTrue(res["ok"])
                self.assertEqual(res["result"], "hit: 42")
                self.assertEqual(seen_paths, ["/search?lang=en&q=a+b%26c"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_composed_web_episode_record_replay_and_controls(self):
        class Page(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<html><body>The capital is <b>Paris</b>.</body></html>")

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            srv = _serve(Page)
            url = f"http://127.0.0.1:{srv.server_port}/fact"
            kind = get_kind("composed")
            (tmp_path / "tasks.jsonl").write_text("{}\n", encoding="utf-8")

            def make_entry(mode):
                return {
                    "benchmark_id": "web-fixture",
                    "provenance": "test",
                    "task_kind": "composed",
                    "tasks": "tasks.jsonl",
                    "composition": {
                        "inputs": {"template": "{question}"},
                        "interaction": {
                            "type": "tools",
                            "max_turns": 4,
                            "web": {"mode": mode, "allowlist": ["127.0.0.1"], "allow_private_for_tests": True},
                        },
                        "answer": {"extract": "whole"},
                        "grader": {"type": "exact"},
                    },
                }

            rec = SimpleNamespace(
                task=SimpleNamespace(task_id="w1", benchmark_id="web-fixture", source_revision="r1",
                                     payload={"question": f"Read {url} and name the capital."}),
                reference={
                    "answer": "Paris",
                    "solution_calls": [{"name": "web_fetch", "arguments": {"url": url}, "final_text": "Paris"}],
                },
            )
            ctx = RunContext(tmp_path, tmp_path / "state")
            ctx.state_dir.mkdir()
            handle_cls = lambda m: SimpleNamespace(
                adapter=m,
                endpoint=SimpleNamespace(config_id="fake", model_name="fake"),
                fingerprint="fp",
            )

            try:
                entry_rec = make_entry("record")
                kind.check_entry(tmp_path, entry_rec)
                model = _ScriptedModel([[("web_fetch", {"url": url})], "Paris"])
                row = kind.run_task(ctx, entry_rec, rec, handle_cls(model))
                self.assertIs(row["passed"], True)
                self.assertEqual(row["episode_status"], "answered")
                self.assertEqual(row["tool_calls_made"], 1)
            finally:
                srv.shutdown()
                srv.server_close()

            # Now replay offline with server stopped
            entry_rep = make_entry("replay")
            kind.check_entry(tmp_path, entry_rep)
            model2 = _ScriptedModel([[("web_fetch", {"url": url})], "Paris"])
            row2 = kind.run_task(ctx, entry_rep, rec, handle_cls(model2))
            self.assertIs(row2["passed"], True)
            self.assertEqual(row2["tool_calls_made"], 1)

            # Controls work on web-composed entries
            controls = kind.controls(ctx, entry_rep, [rec])
            self.assertTrue(controls and all(c["ok"] for c in controls))

    def test_composite_tool_host_merges_web_and_local_tools(self):
        from dynbench.compose.tools import CompositeToolHost

        closed = []

        class FakeLocalHost:
            def request(self, msg):
                if msg["op"] == "tools":
                    return {"tools": [{"name": "crop_image", "description": "crop", "parameters": {"type": "object"}}]}
                if msg["op"] == "call":
                    return {"ok": True, "result": f"cropped:{msg['arguments'].get('box')}"}
                if msg["op"] == "state":
                    return {"state": {"crops": 1}}
                return {"ok": False, "error": "unknown"}

            def close(self):
                closed.append("local")

        with tempfile.TemporaryDirectory() as tmp:
            web = WebHost({"allowlist": ["example.com"], "mode": "replay"}, Path(tmp))
            orig_close = web.close
            web.close = lambda: (closed.append("web"), orig_close())
            host = CompositeToolHost([("web", web), ("environment", FakeLocalHost())])
            names = [t["name"] for t in host.request({"op": "tools"})["tools"]]
            self.assertEqual(names, ["web_fetch", "web_search", "crop_image"])
            r_local = host.request({"op": "call", "name": "crop_image", "arguments": {"box": [0, 0, 10, 10]}})
            self.assertTrue(r_local["ok"])
            self.assertIn("cropped:", r_local["result"])
            r_unknown = host.request({"op": "call", "name": "missing", "arguments": {}})
            self.assertFalse(r_unknown["ok"])
            st = host.request({"op": "state"})["state"]
            self.assertIn("web", st)
            self.assertEqual(st["environment"], {"crops": 1})
            host.close()
            self.assertEqual(closed, ["local", "web"])


if __name__ == "__main__":
    unittest.main()
