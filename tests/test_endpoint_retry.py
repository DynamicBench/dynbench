"""Unit tests for per-endpoint transport retry tuning, fast-fail rotation, and stop-on-pass resume."""
from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from dynbench.adapters.models.api import (
    APIModelAdapter,
    ModelError,
    _parse_openai_sse,
    http_error_status,
    post_json,
)
from dynbench.benchmarks import runner
from dynbench.benchmarks.base import ModelHandle, RunContext
from dynbench.benchmarks.catalog import load_catalog, select
from dynbench.core.config import ModelEndpoint, load_config
from dynbench.core.models import TaskSpec


class EndpointRetryConfigTests(unittest.TestCase):
    def test_transport_retry_fields_do_not_change_local_fingerprint(self):
        base = ModelEndpoint(
            "muse-spark",
            "muse-web/muse-spark",
            "openai_compatible",
            url="https://vps.example/magpie/v1",
            key_env="MAGPIE_API_KEY",
            requests_per_minute=45,
        )
        tuned = ModelEndpoint(
            "muse-spark",
            "muse-web/muse-spark",
            "openai_compatible",
            url="https://vps.example/magpie/v1",
            key_env="MAGPIE_API_KEY",
            requests_per_minute=45,
            timeout_s=45,
            max_retries=4,
            retry_base_delay_s=0.5,
            retry_max_delay_s=2.0,
            stream=False,
        )
        self.assertEqual(base.local_fingerprint(), tuned.local_fingerprint())
        self.assertEqual(
            ModelHandle.from_endpoint(base).fingerprint,
            ModelHandle.from_endpoint(tuned).fingerprint,
        )

    def test_load_config_parses_and_validates_retry_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = Path(folder) / "models.toml"
            cfg.write_text(
                'schema_version = 1\n'
                '[[models]]\n'
                'config_id = "muse-spark"\n'
                'model_name = "muse-web/muse-spark"\n'
                'protocol = "openai_compatible"\n'
                'url = "https://vps.example/magpie/v1"\n'
                'key_env = "MAGPIE_API_KEY"\n'
                'stream = false\n'
                'timeout_s = 45\n'
                'max_retries = 4\n'
                'retry_base_delay_s = 1\n'
                'retry_max_delay_s = 2.5\n',
                encoding="utf-8",
            )
            ep = load_config(cfg)[0]
            self.assertEqual(ep.timeout_s, 45)
            self.assertEqual(ep.max_retries, 4)
            self.assertEqual(ep.retry_base_delay_s, 1)
            self.assertEqual(ep.retry_max_delay_s, 2.5)

            for bad_line, pattern in (
                ("max_retries = -1", "max_retries"),
                ("max_retries = 11", "max_retries"),
                ("max_retries = true", "max_retries"),
                ("retry_base_delay_s = -0.5", "retry_base_delay_s"),
                ("retry_base_delay_s = 61.0", "retry_base_delay_s"),
                ("retry_base_delay_s = true", "retry_base_delay_s"),
                ("retry_max_delay_s = -1.0", "retry_max_delay_s"),
                ("retry_max_delay_s = 121.0", "retry_max_delay_s"),
                ("retry_max_delay_s = false", "retry_max_delay_s"),
            ):
                cfg.write_text(
                    'schema_version = 1\n[[models]]\nconfig_id = "m"\nmodel_name = "m"\n'
                    f'protocol = "mock"\n{bad_line}\n',
                    encoding="utf-8",
                )
                with self.subTest(bad_line=bad_line), self.assertRaisesRegex(ValueError, pattern):
                    load_config(cfg)


class FastRetryRotationTests(unittest.TestCase):
    def test_cloudflare_and_overload_statuses_are_retryable(self):
        for code in (408, 429, 500, 502, 503, 504, 520, 522, 523, 524, 529):
            status, retryable = http_error_status(code, {})
            self.assertTrue(retryable, f"expected HTTP {code} to be retryable")
            self.assertEqual(status, "rate_limited" if code == 429 else "api_error")
            _, final_retryable = http_error_status(code, {"X-Should-Retry": "false"})
            self.assertFalse(final_retryable)

    def test_post_json_rotates_on_timeout_524_and_empty_body_with_custom_backoff(self):
        ok_body = json.dumps({
            "model": "muse-spark",
            "choices": [{"message": {"content": "FINAL: 42"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }).encode()

        class FakeResp:
            def __init__(self, payload: bytes):
                self._payload = payload
                self.headers = {"Content-Type": "application/json"}

            def read(self, n=-1):
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        err_524 = urllib.error.HTTPError("https://vps.example", 524, "timeout", {}, io.BytesIO(b"error code: 524"))
        seq = [
            socket.timeout("timed out"),
            err_524,
            FakeResp(b"   "),
            FakeResp(ok_body),
        ]
        sleeps: list[float] = []

        with mock.patch("urllib.request.OpenerDirector.open", side_effect=seq) as open_mock, \
             mock.patch("time.sleep", side_effect=sleeps.append):
            result = post_json(
                "https://vps.example/v1/chat/completions",
                {},
                {"model": "muse-web/muse-spark", "stream": False},
                timeout=45,
                retries=4,
                retry_base_delay_s=0.5,
                retry_max_delay_s=1.5,
            )
        self.assertEqual(open_mock.call_count, 4)
        self.assertEqual(result["_dynbench_http_requests"], 4)
        # Exponential backoff capped at retry_max_delay_s: 0.5, 1.0, 1.5
        self.assertEqual(sleeps, [0.5, 1.0, 1.5])

    def test_post_json_does_not_retry_nonempty_invalid_json(self):
        class FakeResp:
            headers = {"Content-Type": "application/json"}

            def read(self, n=-1):
                return b"not-json-at-all"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("urllib.request.OpenerDirector.open", return_value=FakeResp()) as open_mock, \
             mock.patch("time.sleep") as sleep_mock:
            with self.assertRaisesRegex(ModelError, "^response_error$"):
                post_json("https://vps.example/v1/chat/completions", {}, {}, retries=4)
        self.assertEqual(open_mock.call_count, 1)
        sleep_mock.assert_not_called()

    def test_sse_keepalive_timeout_and_empty_stream_are_retryable(self):
        # Keepalive-only stream that closes cleanly raises retryable response_error.
        with self.assertRaises(ModelError) as caught:
            _parse_openai_sse([b": keepalive\n", b"\n"])
        self.assertEqual(caught.exception.status, "response_error")
        self.assertTrue(caught.exception.retryable)

        # Keepalive-only stream that exceeds first_data_timeout_s raises retryable transport_error.
        with mock.patch("time.monotonic", side_effect=[0.0, 10.0, 50.0]):
            with self.assertRaises(ModelError) as caught_to:
                _parse_openai_sse([b": keepalive\n", b": keepalive\n"], first_data_timeout_s=45.0)
        self.assertEqual(caught_to.exception.status, "transport_error")
        self.assertTrue(caught_to.exception.retryable)

        # Premature EOF mid-stream (no finish_reason and no [DONE]) raises retryable transport_error.
        truncated_lines = [
            b'data: {"id":"c1","model":"gpt-6.1-terra","choices":[{"index":0,"delta":{"content":"def foo():"},"finish_reason":null}]}\n',
        ]
        with self.assertRaises(ModelError) as caught_eof:
            _parse_openai_sse(truncated_lines)
        self.assertEqual(caught_eof.exception.status, "transport_error")
        self.assertTrue(caught_eof.exception.retryable)

        # A stream that delivers finish_reason without [DONE] still succeeds cleanly.
        no_done_lines = [
            b'data: {"id":"c1","model":"gpt-6.1-terra","choices":[{"index":0,"delta":{"content":"FINAL: A"},"finish_reason":"stop"}]}\n',
        ]
        parsed_ok = _parse_openai_sse(no_done_lines)
        self.assertEqual(parsed_ok["choices"][0]["message"]["content"], "FINAL: A")
        self.assertEqual(parsed_ok["choices"][0]["finish_reason"], "stop")

    def test_adapter_forwards_endpoint_retry_parameters(self):
        ep = ModelEndpoint(
            "muse-spark",
            "muse-web/muse-spark",
            "openai_compatible",
            url="https://vps.example/magpie/v1",
            key_env="MAGPIE_API_KEY",
            timeout_s=45,
            max_retries=4,
            retry_base_delay_s=0.5,
            retry_max_delay_s=2.0,
        )
        reply = {
            "model": "muse-spark",
            "choices": [{"message": {"content": "FINAL: A"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        with mock.patch.dict(os.environ, {"MAGPIE_API_KEY": "sk-test"}), \
             mock.patch("dynbench.adapters.models.api.post_json", return_value=reply) as post:
            APIModelAdapter(ep).chat([{"role": "user", "content": "hi"}], TaskSpec(max_output_tokens=64))
        self.assertEqual(post.call_args.kwargs["timeout"], 45)
        self.assertEqual(post.call_args.kwargs["retries"], 4)
        self.assertEqual(post.call_args.kwargs["retry_base_delay_s"], 0.5)
        self.assertEqual(post.call_args.kwargs["retry_max_delay_s"], 2.0)


class StopOnPassResumeTests(unittest.TestCase):
    def test_stop_on_pass_resume_skips_earlier_unscored_attempt_when_later_passed(self):
        root = Path(__file__).resolve().parents[1]
        catalog = load_catalog(root)
        entries = select(catalog, ["aime-2026-upstream"])[:1]
        if not entries:
            entries = [catalog["benchmarks"][0]]
        entry = entries[0]

        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            journal = state / "stage1.jsonl"
            ep = ModelEndpoint("stub", "stub-model", "mock")
            ctx = RunContext(root, state, options={"attempts": 3, "stop_on_pass": True, "jobs": 1})

            from dynbench.benchmarks.base import get_kind
            kind = get_kind(entry["task_kind"])
            records = runner.load_records(kind, root, entry, limit=1, state_dir=state)
            tid = records[0].task.task_id

            # Seed journal: attempt 0 had transient transport_error, attempt 1 already passed!
            prior_rows = [
                {"benchmark_id": entry["benchmark_id"], "task_id": tid, "model_config_id": "stub",
                 "attempt": 0, "passed": None, "status": "transport_error"},
                {"benchmark_id": entry["benchmark_id"], "task_id": tid, "model_config_id": "stub",
                 "attempt": 1, "passed": True, "status": "model_response"},
            ]
            journal.write_text("\n".join(json.dumps(r) for r in prior_rows) + "\n", encoding="utf-8")

            called = []
            orig = kind.run_task

            def spy_run_task(c, e, rec, handle):
                called.append(rec.task.task_id)
                return orig(c, e, rec, handle)

            kind.run_task = spy_run_task
            try:
                report = runner.run(ctx, catalog, [entry], [ep], limit=1, journal=journal, resume_from=journal, log=lambda *_: None)
            finally:
                kind.run_task = orig

            # Should NOT re-call the model because attempt 1 already passed.
            self.assertEqual(called, [])
            rows = report["models"][0]["results"]
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["passed"])
            self.assertTrue(rows[0]["resumed"])

    def test_at_suffix_in_model_name_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "models.toml"
            cfg.write_text(
                'schema_version = 1\n\n'
                '[[models]]\n'
                'config_id = "grok-4.7"\n'
                'model_name = "cursor/grok-4.7@256k"\n'
                'protocol = "openai_compatible"\n'
                'url = "https://example.invalid/v1"\n'
                'key_env = "DUMMY_KEY"\n',
                encoding="utf-8",
            )
            models = load_config(cfg)
            self.assertEqual(len(models), 1)
            self.assertEqual(models[0].model_name, "cursor/grok-4.7@256k")


if __name__ == "__main__":
    unittest.main()
