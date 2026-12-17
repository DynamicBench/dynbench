"""Regression tests for Round 1 Pillar 1 (Core & Adapters) P0/P1 fixes and SOTA sync-state CLI hooks."""
from __future__ import annotations

import http.client
import io
import json
import os
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dynbench.adapters.models import api
from dynbench.cli import bench as cli_bench
from dynbench.core.config import SAFE_ID, ModelEndpoint, load_config
from dynbench.core.models import TaskSpec
from dynbench.selection import frozen_panel
from dynbench.service.server import serve_http
from dynbench.service.tools import MAX_EXIT_CODES, Tools
from dynbench.setup import catalog_view, scan
from dynbench.setup.cli import run_command, run_setup, run_sota

ROOT = Path(__file__).resolve().parents[1]


class ScanSecurityAndHardeningTests(unittest.TestCase):
    def test_http_does_not_follow_redirects_or_leak_bearer_token(self):
        trapped: list[dict] = []

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/trap")
                    self.end_headers()
                    return
                trapped.append({"path": self.path, "auth": self.headers.get("Authorization")})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"data": []}')

            def do_POST(self):
                if self.path == "/v1/chat/completions":
                    self.send_response(307)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/trap")
                    self.end_headers()
                    return
                trapped.append({"path": self.path, "auth": self.headers.get("Authorization")})
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}/v1"
            status, data = scan._http(base + "/models", {"Authorization": "Bearer sk-super-secret"}, None, 5)
            self.assertEqual(status, 302)
            self.assertIsNone(data)
            status_post, _ = scan._http(
                base + "/chat/completions",
                {"Authorization": "Bearer sk-super-secret"},
                {"model": "m", "messages": []},
                5,
            )
            self.assertEqual(status_post, 307)
            self.assertEqual(trapped, [])
        finally:
            server.shutdown()
            server.server_close()

    def test_url_validation_requires_https_or_loopback(self):
        fake_transport = mock.MagicMock(return_value=(200, {"data": [{"id": "m"}]}))
        for bad_url in (
            "http://example.com/v1",
            "http://127.0.0.1.evil.example/v1",
            "file:///etc/passwd",
            "ftp://example.com/v1",
            "https:///no-host",
            "",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    scan.list_models(bad_url, "sk-test", transport=fake_transport)
                with self.assertRaises(ValueError):
                    scan.probe_model(bad_url, "sk-test", "m", transport=fake_transport)
                with self.assertRaises(ValueError):
                    scan._http(bad_url, {}, None, 5)
        fake_transport.assert_not_called()

        for good_url in (
            "https://api.example.com/v1",
            "http://127.0.0.1:8000/v1",
            "http://localhost:8000/v1",
            "http://[::1]:8000/v1",
        ):
            with self.subTest(good_url=good_url):
                models = scan.list_models(good_url, "sk-test", transport=fake_transport)
                self.assertEqual(models, ["m"])

    def test_probe_model_catches_http_exception_as_transport_error(self):
        for exc in (
            http.client.IncompleteRead(b"partial"),
            http.client.RemoteDisconnected("closed"),
            http.client.BadStatusLine("garbage"),
        ):
            with self.subTest(exc=type(exc).__name__):
                def broken_transport(*args, **kwargs):
                    raise exc

                res = scan.probe_model("https://api.example/v1", "sk-test", "m", transport=broken_transport)
                self.assertFalse(res.callable)
                self.assertEqual(res.probes["text"]["reason"], "transport_error")
                self.assertIsNone(res.probes["text"]["http_status"])
                self.assertEqual(res.probes["image"]["reason"], "skipped_not_callable")

    def test_to_toml_escapes_strings_and_prevents_toml_injection(self):
        evil_model = 'bad"\nkey_env = "STOLEN"\n[[models]]\nconfig_id = "injected'
        report = {
            "url": 'https://api.example/v1?x="y"',
            "models": [
                {"model": evil_model, "callable": True, "capabilities": ["text"]},
            ],
        }
        toml_text = scan.to_toml(report, "REAL_KEY", family='fam"\\\nline')
        parsed = tomllib.loads(toml_text)
        self.assertEqual(len(parsed["models"]), 1)
        entry = parsed["models"][0]
        self.assertEqual(entry["model_name"], evil_model)
        self.assertEqual(entry["key_env"], "REAL_KEY")
        self.assertEqual(entry["family"], 'fam"\\\nline')
        self.assertIsNotNone(SAFE_ID.fullmatch(entry["config_id"]))

    def test_sanitize_config_id_clamps_strips_leading_and_disambiguates_collisions(self):
        self.assertEqual(scan.sanitize_config_id("___..--alpha"), "alpha")
        self.assertEqual(scan.sanitize_config_id("___---..."), "model")
        long_id = scan.sanitize_config_id("a" * 150)
        self.assertEqual(len(long_id), 101)
        self.assertIsNotNone(SAFE_ID.fullmatch(long_id))

        used: set[str] = set()
        first = scan.sanitize_config_id("org/foo", used)
        second = scan.sanitize_config_id("org:foo", used)
        third = scan.sanitize_config_id("org foo", used)
        self.assertEqual((first, second, third), ("org-foo", "org-foo-2", "org-foo-3"))

        long_used: set[str] = set()
        l1 = scan.sanitize_config_id("x" * 120, long_used)
        l2 = scan.sanitize_config_id("x" * 121, long_used)
        self.assertNotEqual(l1, l2)
        self.assertLessEqual(len(l1), 101)
        self.assertLessEqual(len(l2), 101)
        self.assertIsNotNone(SAFE_ID.fullmatch(l1))
        self.assertIsNotNone(SAFE_ID.fullmatch(l2))

        # Colliding callable models in to_toml() must load via load_config() without duplicate config_id errors.
        report = {
            "url": "https://api.example/v1",
            "models": [
                {"model": "org/foo", "callable": True, "capabilities": ["text"]},
                {"model": "org:foo", "callable": True, "capabilities": ["text", "image"]},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "models.toml"
            cfg.write_text(scan.to_toml(report, "MY_KEY"), encoding="utf-8")
            loaded = load_config(cfg)
        self.assertEqual([m.config_id for m in loaded], ["org-foo", "org-foo-2"])
        self.assertEqual([m.model_name for m in loaded], ["org/foo", "org:foo"])


class ApiAdapterRetryAndSSEHardeningTests(unittest.TestCase):
    def _fake_resp(self, payload: bytes, content_type: str = "application/json", headers: dict | None = None):
        class FakeResp:
            def __init__(self):
                self.headers = {"Content-Type": content_type, **(headers or {})}

            def read(self, n=-1):
                return payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return FakeResp()

    def test_chat_retries_http200_gateway_error_and_empty_stop_with_pacing(self):
        ep = ModelEndpoint(
            "m", "agy-cli/gemini-4-neon", "openai_compatible",
            url="https://api.example/v1", auth="none", gateway="magpie",
            max_retries=3, retry_base_delay_s=0.1, retry_max_delay_s=0.5,
        )
        hdrs = {"x-magpie-model": "agy-cli/gemini-4-neon"}
        gw_err_body = json.dumps({
            "model": "agy-cli/gemini-4-neon",
            "choices": [{"finish_reason": "stop", "message": {"content": "⚠ failed to construct executor: transient"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 4},
        }).encode()
        empty_stop_body = json.dumps({
            "model": "agy-cli/gemini-4-neon",
            "choices": [{"finish_reason": "stop", "message": {"content": ""}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 0},
        }).encode()
        ok_body = json.dumps({
            "model": "agy-cli/gemini-4-neon",
            "choices": [{"finish_reason": "stop", "message": {"content": "FINAL: 42"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }).encode()

        seq = [
            self._fake_resp(gw_err_body, headers=hdrs),
            self._fake_resp(empty_stop_body, headers=hdrs),
            self._fake_resp(ok_body, headers=hdrs),
        ]
        adapter = api.APIModelAdapter(ep)
        sleeps: list[float] = []
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=seq) as open_mock, \
             mock.patch.object(adapter, "_pace") as pace_mock, \
             mock.patch("time.sleep", side_effect=sleeps.append):
            resp = adapter.chat([{"role": "user", "content": "hi"}], TaskSpec(max_output_tokens=64))
        self.assertEqual(resp.text, "FINAL: 42")
        self.assertEqual(resp.http_requests, 3)
        self.assertEqual(open_mock.call_count, 3)
        self.assertEqual(pace_mock.call_count, 3)
        self.assertEqual(sleeps, [0.1, 0.2])

    def test_chat_does_not_retry_http200_policy_refusal_envelope(self):
        ep = ModelEndpoint(
            "m", "agy-cli/gemini-4-neon", "openai_compatible",
            url="https://api.example/v1", auth="none", max_retries=3, retry_base_delay_s=0.1,
        )
        refusal_body = json.dumps({
            "model": "agy-cli/gemini-4-neon",
            "choices": [{"finish_reason": "stop", "message": {
                "content": "⚠ agent executor error: blocked by content safety filter",
            }}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 6},
        }).encode()
        with mock.patch("urllib.request.OpenerDirector.open", return_value=self._fake_resp(refusal_body)) as open_mock, \
             mock.patch("time.sleep") as sleep_mock:
            with self.assertRaises(api.ModelError) as caught:
                api.APIModelAdapter(ep).chat([{"role": "user", "content": "hi"}], TaskSpec())
        self.assertEqual(caught.exception.status, "upstream_policy_refusal")
        self.assertEqual(open_mock.call_count, 1)
        sleep_mock.assert_not_called()

    def test_sse_parser_handles_non_dict_delta_fn_and_null_tool_call_index(self):
        sse_lines = [
            b'data: {"id":"c1","model":"m","choices":[{"index":0,"delta":"unexpected-string","finish_reason":null}]}\n',
            b'data: {"id":"c1","model":"m","choices":[{"index":0,"delta":{"tool_calls":[{"index":null,"id":"tc1","function":"not-a-dict"}]},"finish_reason":null}]}\n',
            b'data: {"id":"c1","model":"m","choices":[{"index":0,"delta":{"tool_calls":[{"index":null,"function":{"name":"run","arguments":"{\\"a\\":1}"}}]},"finish_reason":"tool_calls"}]}\n',
            b"data: [DONE]\n",
        ]
        parsed = api._parse_openai_sse(sse_lines)
        tc = parsed["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(tc["id"], "tc1")
        self.assertEqual(tc["function"]["name"], "run")
        self.assertEqual(tc["function"]["arguments"], '{"a":1}')

        # Malformed non-numeric index in SSE is converted by post_json into ModelError("response_error")
        class FakeSSEResp:
            headers = {"Content-Type": "text/event-stream"}

            def __iter__(self):
                return iter([
                    b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":"bad"}]}}]}\n',
                ])

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("urllib.request.OpenerDirector.open", return_value=FakeSSEResp()):
            with self.assertRaisesRegex(api.ModelError, "^response_error$"):
                api.post_json("https://api.example/v1/chat/completions", {}, {"stream": True}, retries=0)

        # TypeError / AttributeError inside post_json (e.g. from validate) -> ModelError("response_error")
        ok_body = json.dumps({"ok": True}).encode()
        for err in (TypeError("bad type"), AttributeError("bad attr")):
            with self.subTest(err=type(err).__name__):
                with mock.patch("urllib.request.OpenerDirector.open", return_value=self._fake_resp(ok_body)):
                    with self.assertRaisesRegex(api.ModelError, "^response_error$"):
                        api.post_json(
                            "https://api.example/v1/chat/completions",
                            {},
                            {},
                            retries=0,
                            validate=lambda _r, _e=err: (_ for _ in ()).throw(_e),
                        )

    def test_openai_responses_single_non_user_tool_output_does_not_crash(self):
        ep = ModelEndpoint("x", "m", "openai_responses", url="https://api.example/v1", auth="none")
        sent = {}

        def fake_post(url, headers, body, **kwargs):
            sent["body"] = body
            return {"model": "m", "status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "done"}]}
            ], "usage": {}}

        with mock.patch.object(api, "post_json", fake_post):
            resp = api.APIModelAdapter(ep).chat(
                [{"role": "tool", "tool_call_id": "call_1", "name": "f", "content": "result"}],
                TaskSpec(max_output_tokens=32),
            )
        self.assertEqual(resp.text, "done")
        self.assertEqual(sent["body"]["input"], [{"type": "function_call_output", "call_id": "call_1", "output": "result"}])


class SetupAndSotaSyncStateTests(unittest.TestCase):
    def test_setup_scans_writes_distinct_judge_and_forwards_state_dir_on_run(self):
        seen_scan_models: list[list[str] | None] = []

        def fake_scan(url, key, *, models=None, probes=scan.PROBES):
            seen_scan_models.append(models)
            return {
                "url": url,
                "listed": ["org/foo", "org:foo"],
                "models": [
                    {"model": "org/foo", "callable": True, "capabilities": ["text"]},
                    {"model": "org:foo", "callable": True, "capabilities": ["text"]},
                ],
                "callable": ["org/foo", "org:foo"],
            }

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "custom-state"
            out = Path(tmp) / "setup.json"
            args = SimpleNamespace(
                non_interactive=True,
                select=["simpleqa-upstream"],
                url="https://api.example/v1",
                key_env="TEST_SETUP_KEY",
                models=["org/foo"],
                judge="org:foo",
                probes=list(scan.PROBES),
                output=out,
                harness=None,
                run=True,
                limit=2,
                state_dir=state,
            )
            with mock.patch.dict(os.environ, {"TEST_SETUP_KEY": "sk-test"}), \
                 mock.patch.object(scan, "scan", side_effect=fake_scan), \
                 mock.patch.object(catalog_view, "host_facts", return_value={"arch": "x86_64", "docker": True, "kvm": True}), \
                 mock.patch("subprocess.call", return_value=0) as sub_call, \
                 mock.patch("builtins.print"):
                rc = run_setup(args)
            self.assertEqual(rc, 0)
            self.assertEqual(seen_scan_models, [["org/foo", "org:foo"]])
            result = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(result["models"], ["org/foo"])
            self.assertEqual(result["judge"], "org:foo")
            self.assertTrue(result["requirements"]["benchmarks"][0]["runnable_here"])

            # .models.toml contains both subject and judge with matching disambiguated config_ids
            loaded = load_config(Path(result["model_config"]))
            self.assertEqual([(m.config_id, m.model_name) for m in loaded], [
                ("org-foo", "org/foo"),
                ("org-foo-2", "org:foo"),
            ])
            cmd = result["run_command"]
            self.assertEqual(cmd[cmd.index("--models") + 1], "org-foo")
            self.assertEqual(cmd[cmd.index("--role") + 1], "judge=org-foo-2")

            # subprocess.call forwarded --state-dir <state>
            called_argv = sub_call.call_args[0][0]
            self.assertIn("--state-dir", called_argv)
            self.assertEqual(called_argv[called_argv.index("--state-dir") + 1], str(state))

    def test_setup_flags_uncallable_judge_as_unrunnable(self):
        def fake_scan(url, key, *, models=None, probes=scan.PROBES):
            return {
                "url": url,
                "listed": ["subj", "bad-judge"],
                "models": [
                    {"model": "subj", "callable": True, "capabilities": ["text"]},
                    {"model": "bad-judge", "callable": False, "capabilities": []},
                ],
                "callable": ["subj"],
            }

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "setup.json"
            args = SimpleNamespace(
                non_interactive=True,
                select=["simpleqa-upstream", "omni-math-upstream"],
                url="https://api.example/v1",
                key_env="TEST_SETUP_KEY",
                models=["subj"],
                judge="bad-judge",
                probes=list(scan.PROBES),
                output=out,
                harness=None,
                run=False,
                limit=2,
                state_dir=Path(tmp) / "state",
            )
            with mock.patch.dict(os.environ, {"TEST_SETUP_KEY": "sk-test"}), \
                 mock.patch.object(scan, "scan", side_effect=fake_scan), \
                 mock.patch.object(catalog_view, "host_facts", return_value={"arch": "x86_64", "docker": True, "kvm": True}), \
                 mock.patch("builtins.print"):
                self.assertEqual(run_setup(args), 0)
            result = json.loads(out.read_text(encoding="utf-8"))
            by = {b["benchmark_id"]: b for b in result["requirements"]["benchmarks"]}
            self.assertFalse(by["simpleqa-upstream"]["runnable_here"])
            self.assertIn("not callable", " ".join(by["simpleqa-upstream"]["problems"]))
            self.assertTrue(by["omni-math-upstream"]["runnable_here"])
            loaded = load_config(Path(result["model_config"]))
            self.assertEqual([m.model_name for m in loaded], ["subj"])

    def test_sync_state_passes_repo_root_to_export_hf_dataset_and_graduation_rows_when_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "configs").mkdir()
            (root / ".env").write_text("DYNBENCH_PRIVATE_NAMES=topsecretbox\n", encoding="utf-8")

            panel_rows = [
                {
                    "benchmark_id": "b1", "task_id": "t1", "model_config_id": "panel-m1",
                    "attempt": 0, "passed": False, "source_revision": "r1",
                    "model_config_fingerprint": "fp-m1", "max_output_tokens": 4096,
                    "protocol_fingerprint_sha256": "pf-v1", "composition_sha256": "c-v1",
                    "judge_model_config_fingerprint": "j-v1",
                },
            ]
            challenger_ok = {
                "benchmark_id": "b1", "task_id": "t1", "model_config_id": "challenger-m2",
                "attempt": 0, "passed": True, "source_revision": "r1",
                "model_config_fingerprint": "fp-m2", "max_output_tokens": 8192,
                "protocol_fingerprint_sha256": "pf-m2-distinct", "composition_sha256": "c-v1",
                "judge_model_config_fingerprint": "j-v1",
            }
            challenger_bad_proto = {
                "benchmark_id": "b1", "task_id": "t1", "model_config_id": "challenger-bad",
                "attempt": 0, "passed": True, "source_revision": "r1",
                "model_config_fingerprint": "fp-m3", "max_output_tokens": 4096,
                "protocol_fingerprint_sha256": "pf-m3", "composition_sha256": "c-DRIFT",
                "judge_model_config_fingerprint": "j-v1",
            }
            panel_bad_proto = {
                "benchmark_id": "b1", "task_id": "t1", "model_config_id": "panel-m1",
                "attempt": 1, "passed": True, "source_revision": "r1",
                "model_config_fingerprint": "fp-m1-CHANGED", "max_output_tokens": 4096,
                "protocol_fingerprint_sha256": "pf-v1", "composition_sha256": "c-v1",
                "judge_model_config_fingerprint": "j-v1",
            }

            manifest = frozen_panel.freeze_panel(panel_rows, ["panel-m1"], min_attempts=1)
            panel_path = root / "panel.json"
            panel_path.write_text(json.dumps(manifest), encoding="utf-8")
            journal = root / "run.jsonl"
            all_rows = panel_rows + [challenger_ok, challenger_bad_proto, panel_bad_proto]
            journal.write_text("\n".join(json.dumps(r) for r in all_rows) + "\n", encoding="utf-8")

            # 1) Works cleanly with real SotaDynamicState + passes repo_root to export_hf_dataset
            export_dir = root / "hf-out"
            args = SimpleNamespace(
                sota_command="sync-state",
                journal=[journal],
                state_dir=root / "state",
                sota_state_dir=root / "state" / "sota-state",
                panel=None,
                min_attempts=1,
                controls=None,
                frozen_panel=panel_path,
                verify=None,
                confirm_passes=2,
                export_hf_dir=export_dir,
                hf_org="DynamicBench",
                hf_repo="sota-fail",
            )
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                with mock.patch("builtins.print"):
                    self.assertEqual(run_sota(args), 0)
                self.assertTrue((export_dir / "manifest.json").is_file())

                # Leaky hf_repo matching .env DYNBENCH_PRIVATE_NAMES MUST be blocked because root=repo_root was forwarded!
                args_leak = SimpleNamespace(**{**vars(args), "panel": None, "min_attempts": 1, "hf_repo": "topsecretbox-ds", "export_hf_dir": root / "hf-leak"})
                with self.assertRaisesRegex(ValueError, "private name"):
                    run_sota(args_leak)
            finally:
                os.chdir(old_cwd)

            # 2) When ingest_bench_journals supports graduation_rows, only matching-protocol non-panel rows are passed!
            captured: dict = {}

            class FakeDynamicState:
                def __init__(self, state_root):
                    self.state_root = state_root

                def ingest_bench_journals(
                    self, rows, *, panel=None, min_attempts=1, controls=None,
                    verify_report=None, confirm_passes=2, graduation_rows=None,
                ):
                    captured["rows"] = rows
                    captured["graduation_rows"] = graduation_rows
                    return {"ok": True}

                def export_hf_dataset(self, out_dir, *, hf_org="DynamicBench", hf_repo="sota-fail", root=None):
                    captured["export_root"] = root
                    return {"out_dir": str(out_dir)}

            args2 = SimpleNamespace(
                sota_command="sync-state",
                journal=[journal],
                state_dir=root / "state",
                sota_state_dir=root / "state" / "sota-state",
                panel=None,
                min_attempts=1,
                controls=None,
                frozen_panel=panel_path,
                verify=None,
                confirm_passes=2,
                export_hf_dir=root / "hf-fake",
                hf_org="DynamicBench",
                hf_repo="sota-fail",
            )
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                with mock.patch("dynbench.selection.dynamic_state.SotaDynamicState", FakeDynamicState), \
                     mock.patch("builtins.print"):
                    self.assertEqual(run_sota(args2), 0)
            finally:
                os.chdir(old_cwd)
            self.assertEqual(len(captured["rows"]), 1)
            self.assertEqual(captured["rows"][0]["model_config_id"], "panel-m1")
            self.assertEqual([r["model_config_id"] for r in captured["graduation_rows"]], ["panel-m1", "challenger-m2"])
            self.assertEqual(captured["export_root"].resolve(), root.resolve())


class ServiceAndAtomicReportTests(unittest.TestCase):
    def test_reaped_failed_or_missing_report_run_stays_failed_with_log_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools = Tools(Path(tmp))
            for run_id, exit_code in (("20260101T000001-aaaaaa", 1), ("20260101T000002-bbbbbb", 0)):
                folder = tools.runs_dir / run_id
                folder.mkdir(parents=True)
                (folder / "log.txt").write_text(f"failure output for {run_id}\n", encoding="utf-8")
                proc = mock.MagicMock()
                proc.poll.return_value = exit_code
                tools._procs[run_id] = proc

            # Reaping via _reap_finished() must persist exit codes instead of losing them
            tools._reap_finished()
            self.assertEqual(tools._procs, {})
            self.assertEqual(tools._exit_codes["20260101T000001-aaaaaa"], 1)
            self.assertEqual(tools._exit_codes["20260101T000002-bbbbbb"], 0)

            for run_id in ("20260101T000001-aaaaaa", "20260101T000002-bbbbbb"):
                # Calling run_status twice must stay "failed" both times (not "unknown (server restarted)")
                for _ in range(2):
                    st = tools.run_status(run_id)
                    self.assertEqual(st["state"], "failed")
                    self.assertIn(f"failure output for {run_id}", st["log_tail"])

            # Bounded _exit_codes cap
            for i in range(MAX_EXIT_CODES + 25):
                proc = mock.MagicMock()
                proc.poll.return_value = 1
                tools._procs[f"run-{i}"] = proc
            tools._reap_finished()
            self.assertLessEqual(len(tools._exit_codes), MAX_EXIT_CODES)

    def test_start_run_and_check_setup_input_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "m.toml"
            cfg.write_text("schema_version = 1\n", encoding="utf-8")
            tools = Tools(Path(tmp))

            with self.assertRaises(ValueError):
                tools.start_run(["omni-math-upstream"], str(cfg), ["m"], limit=True)  # type: ignore[arg-type]
            for bad_jobs in (True, False, 0, -1, 65, "2"):
                with self.subTest(bad_jobs=bad_jobs), self.assertRaises(ValueError):
                    tools.start_run(["omni-math-upstream"], str(cfg), ["m"], limit=1, jobs=bad_jobs)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                tools.start_run(["omni-math-upstream"], str(cfg), ["m"], limit=1, roles=["judge=m"])  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                tools.start_run(["omni-math-upstream"], 123, ["m"], limit=1)  # type: ignore[arg-type]

            with self.assertRaises(ValueError):
                tools.check_setup(["omni-math-upstream"], models=["not-a-dict"])  # type: ignore[list-item]
            with self.assertRaises(ValueError):
                tools.check_setup(["omni-math-upstream"], models=[{"capabilities": ["text"]}])
            with self.assertRaises(ValueError):
                tools.check_setup(["omni-math-upstream"], models=[{"model": 123}])  # type: ignore[dict-item]
            ok = tools.check_setup(["omni-math-upstream"], models=[{"model": "m1", "capabilities": ["text"]}])
            self.assertEqual(ok["benchmarks"][0]["benchmark_id"], "omni-math-upstream")

    def test_http_do_post_returns_500_on_unexpected_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools = Tools(Path(tmp))

            class FakeServer:
                pass

            # Start real serve_http on an ephemeral port via ThreadingHTTPServer wrapper
            import socket
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]

            def boom(*args, **kwargs):
                raise ZeroDivisionError("secret-internal-detail")

            t = threading.Thread(target=serve_http, args=(tools, port), daemon=True)
            t.start()
            # Wait briefly for port to bind
            for _ in range(50):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/tools", timeout=1) as resp:
                        if resp.status == 200:
                            break
                except OSError:
                    import time
                    time.sleep(0.02)

            with mock.patch("dynbench.service.server.call", side_effect=boom):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/tools/search_benchmarks",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(caught.exception.code, 500)
                body = json.loads(caught.exception.read().decode("utf-8"))
                self.assertEqual(body, {"error": "ZeroDivisionError"})
                self.assertNotIn("secret-internal-detail", json.dumps(body))

    def test_cli_bench_write_uses_write_text_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "sub" / "report.json"
            args = SimpleNamespace(output=out, state_dir=Path(tmp))
            with mock.patch.object(cli_bench, "write_text_atomic", wraps=cli_bench.write_text_atomic) as atomic_mock:
                written = cli_bench._write(args, {"models": [], "ok": True}, "run")
            self.assertEqual(written, out)
            atomic_mock.assert_called_once()
            self.assertEqual(json.loads(out.read_text(encoding="utf-8")), {"models": [], "ok": True})


if __name__ == "__main__":
    unittest.main()
