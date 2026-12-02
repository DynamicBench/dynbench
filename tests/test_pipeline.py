from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from dynbench.adapters.benchmarks.mmlu_pro import MMLUProAdapter, load_suite
from dynbench.adapters.models.api import APIModelAdapter, ModelError, post_json
from dynbench.core.config import ModelEndpoint, doctor, load_config
from dynbench.core.io import digest, file_digest, write_json
from dynbench.core.models import ModelResponse, ProblemRevision, TaskSpec
from dynbench.graders.rule import MultipleChoiceGrader
from dynbench.maintenance.runner import rescore, run_suite
from dynbench.maintenance.state import Ledger
from dynbench.publishing.report import export_summary, public_summary


def problem(index=1, answer="B", category="math"):
    return ProblemRevision(f"fixture:test:{index}", str(index), "fixture", "a" * 40,
                           f"Fixture question {index}?", ("first", "second", "third"), answer, category, "authored test fixture")


def suite_file(root: Path, tasks=None) -> Path:
    tasks = tasks or [problem(), problem(2)]
    body = {"schema_version": 1,
            "source": {"benchmark_id": "fixture", "dataset": "https://example.org/fixture", "revision": "a" * 40,
                       "file": "test.json", "sha256": "b" * 64, "license": "fixture", "split": "test"},
            "extractor_version": "fixture/v1",
            "selection": {"actual_size": len(tasks), "category_counts": {"math": len(tasks)}},
            "tasks": [asdict(task) for task in tasks]}
    path = root / "fixture_suite.json"
    write_json(path, {"snapshot_id": "fixture-" + digest(body)[:16], "content_hash": digest(body), **body})
    return path


class CoreTests(unittest.TestCase):
    def test_concurrent_immutable_writers_preserve_one_complete_artifact(self):
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "concurrent.json"
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda _: write_json(path, {"same": list(range(100))}, immutable=True), range(12)))
            self.assertEqual(json.loads(path.read_text()), {"same": list(range(100))})

    def test_immutable_json_roundtrip_accepts_tuples_but_rejects_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "manifest.json"
            write_json(path, {"options": ("A", "B")}, immutable=True)
            write_json(path, {"options": ("A", "B")}, immutable=True)
            with self.assertRaisesRegex(ValueError, "immutable"):
                write_json(path, {"options": ("A", "C")}, immutable=True)

    def test_protocol_changes_but_not_with_target_identity(self):
        first = TaskSpec()
        self.assertNotEqual(first.protocol_hash, replace(first, max_output_tokens=4096).protocol_hash)
        self.assertNotEqual(first.protocol_hash, replace(first, grader="rule/multiple_choice/v2").protocol_hash)
        self.assertNotIn("model", asdict(first))

    def test_task_revision_and_conservative_content_hash(self):
        task = problem()
        self.assertEqual(task.content_hash, replace(task, answer="A").content_hash)
        self.assertNotEqual(task.revision_hash, replace(task, answer="A").revision_hash)
        self.assertNotEqual(task.content_hash, replace(task, question=task.question + " ").content_hash)

    def test_reference_never_reaches_target_contract(self):
        task = problem()
        target = task.model_input()
        self.assertFalse(hasattr(target, "answer"))
        self.assertFalse(hasattr(target, "original_source"))
        prompt = TaskSpec().render(target)
        self.assertNotIn("reference", prompt.lower())

    def test_rule_parser_handles_ambiguous_and_out_of_range_outputs(self):
        grader = MultipleChoiceGrader()
        for text, passed in [("Reasoning\nFINAL: B", True), ("FINAL: A", False),
                             ("I considered A and B", None), ("FINAL: Z", None),
                             ("FINAL: A\nFINAL: B", None)]:
            self.assertIs(grader.score(problem(), ModelResponse(text, "test", {})).passed, passed)

    def test_changed_manifest_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = suite_file(Path(folder))
            data = json.loads(path.read_text())
            data["tasks"][0]["answer"] = "A"
            write_json(path, data)
            with self.assertRaisesRegex(ValueError, "modified"):
                load_suite(path)

    def test_only_selected_credentials_are_required(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            path.write_text('schema_version=1\n[[models]]\nconfig_id="a"\nmodel_name="test"\n'
                            'protocol="openai_compatible"\nurl="https://example.org/v1"\nkey_env="MISSING_DYNBENCH_KEY"\n'
                            '[[models]]\nconfig_id="local"\nmodel_name="local"\nprotocol="openai_compatible"\n'
                            'url="http://127.0.0.1:8000/v1"\nauth="none"\n')
            with patch.dict(os.environ, {}, clear=True):
                self.assertTrue(doctor(load_config(path, ["local"]))["ready"])
                self.assertFalse(doctor(load_config(path))["ready"])

    def test_url_embedded_credentials_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            path.write_text('schema_version=1\n[[models]]\nconfig_id="a"\nmodel_name="a"\n'
                            'protocol="openai_compatible"\nurl="https://user:secret@example.org/v1"\nkey_env="TEST"\n')
            with self.assertRaisesRegex(ValueError, "Credentials"):
                load_config(path)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.suite = suite_file(self.root)
        self.models = [ModelEndpoint("target", "test-model", "openai_compatible", "https://private.example/v1", auth="none")]

    def tearDown(self):
        self.temp.cleanup()

    def run_panel(self, **kwargs):
        return run_suite(self.root, self.suite, self.models, kwargs.pop("spec", TaskSpec()), 2, "test", **kwargs)

    def test_failure_candidates_require_complete_valid_panel(self):
        with patch.object(APIModelAdapter, "generate", return_value=ModelResponse("FINAL: A", "reported-test", {})):
            self.run_panel(max_calls=1)
            partial = public_summary(self.root, "test")
            self.assertEqual(partial["failure_candidates"], [])
            self.assertEqual(partial["models"]["target"]["not_run"], 3)
            self.run_panel(max_calls=10)
        result = public_summary(self.root, "test")
        self.assertEqual(len(result["failure_candidates"]), 2)
        self.assertEqual(result["official_sota_fail"]["actual_size"], 0)

    def test_resume_skips_completed_calls_and_rescore_is_append_only(self):
        with patch.object(APIModelAdapter, "generate", return_value=ModelResponse("FINAL: B", "reported-test", {})) as generate:
            self.run_panel()
            count = generate.call_count
            self.assertEqual(self.run_panel()["model_calls_this_invocation"], 0)
            self.assertEqual(generate.call_count, count)
        result = rescore(self.root, "test")
        self.assertEqual(result["model_calls"], 0)
        ledger = Ledger(self.root / "state.sqlite")
        try:
            self.assertEqual(ledger.db.execute("SELECT count(*) FROM attempts").fetchone()[0], 4)
            self.assertEqual(ledger.db.execute("SELECT count(*) FROM scores").fetchone()[0], 8)
        finally:
            ledger.close()

    def test_errors_and_unscored_are_never_model_failures(self):
        outcomes = [ModelError("transport_error"), ModelResponse("no final", "test", {}),
                    ModelResponse("FINAL: A", "test", {}), ModelResponse("FINAL: A", "test", {})]
        with patch.object(APIModelAdapter, "generate", side_effect=outcomes):
            self.run_panel()
        summary = public_summary(self.root, "test")
        self.assertEqual(len(summary["failure_candidates"]), 1)
        metrics = summary["models"]["target"]
        self.assertEqual((metrics["expected_attempts"], metrics["valid_attempts"], metrics["errors"], metrics["unscored"]), (4, 2, 1, 1))
        self.assertEqual(metrics["scored_coverage"], 0.5)

    def test_retry_keeps_error_audit_and_only_retries_errors(self):
        with patch.object(APIModelAdapter, "generate", side_effect=ModelError("transport_error")):
            self.run_panel()
        with patch.object(APIModelAdapter, "generate", return_value=ModelResponse("FINAL: A", "test", {})):
            self.assertEqual(self.run_panel()["model_calls_this_invocation"], 0)
            self.assertEqual(self.run_panel(retry_errors=True)["model_calls_this_invocation"], 4)
        ledger = Ledger(self.root / "state.sqlite")
        try:
            self.assertEqual(ledger.db.execute("SELECT count(*) FROM attempts").fetchone()[0], 8)
        finally:
            ledger.close()

    def test_auth_failure_stops_further_calls_to_that_endpoint(self):
        with patch.object(APIModelAdapter, "generate", side_effect=ModelError("auth_error")) as generate:
            self.run_panel()
            self.assertEqual(generate.call_count, 1)
        self.assertEqual(public_summary(self.root, "test")["models"]["target"]["not_run"], 3)

    def test_changed_protocol_requires_new_run_id(self):
        with patch.object(APIModelAdapter, "generate", return_value=ModelResponse("FINAL: B", "test", {})):
            self.run_panel()
            with self.assertRaisesRegex(ValueError, "different"):
                self.run_panel(spec=TaskSpec(max_output_tokens=4096))

    def test_demo_cannot_produce_real_failure_candidates(self):
        self.models = [ModelEndpoint("demo", "demo", "mock")]
        with patch.object(APIModelAdapter, "generate", return_value=ModelResponse("FINAL: A", "demo", {})):
            self.run_panel()
        summary = public_summary(self.root, "test")
        self.assertTrue(summary["synthetic"])
        self.assertEqual(summary["failure_candidates"], [])
        self.assertEqual(len(summary["demo_all_failed"]), 2)

    def test_export_excludes_endpoint_output_reference_and_secret(self):
        secret = "test-secret-never-export"
        self.models = [replace(self.models[0], auth="bearer", key_env="DYNBENCH_TEST_KEY")]
        with patch.dict(os.environ, {"DYNBENCH_TEST_KEY": secret}), patch.object(
            APIModelAdapter, "generate", return_value=ModelResponse("private answer text\nFINAL: B", "reported-test", {})
        ):
            self.run_panel()
        output = self.root / "public.json"
        export_summary(self.root, "test", output)
        text = output.read_text()
        for private in (secret, "private.example", "private answer text", "DYNBENCH_TEST_KEY", "Fixture question", '"parsed_answer"'):
            self.assertNotIn(private, text)


class TransportTests(unittest.TestCase):
    def endpoint(self, protocol):
        return ModelEndpoint("target", "test-model", protocol, "https://example.org/v1", key_env="DYNBENCH_TEST_KEY")

    def test_chat_request_is_answer_blind_and_uses_configured_token_field(self):
        endpoint = replace(self.endpoint("openai_compatible"), token_parameter="max_completion_tokens")
        with patch.dict(os.environ, {"DYNBENCH_TEST_KEY": "secret-value"}), patch(
            "dynbench.adapters.models.api.post_json",
            return_value={"model": "actual-test-revision", "choices": [{"message": {"content": "FINAL: B secret-value"}}],
                          "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
        ) as post:
            response = APIModelAdapter(endpoint).generate(problem().model_input(), TaskSpec(), 0)
        body = post.call_args.args[2]
        self.assertEqual(body["max_completion_tokens"], 2048)
        self.assertNotIn("answer", body)
        self.assertNotIn("secret-value", response.text)
        self.assertEqual(response.returned_model, "actual-test-revision")

    def test_deepseek_thinking_switch_and_reasoning_usage(self):
        endpoint = replace(self.endpoint("openai_compatible"), thinking="disabled")
        data = {"model": "deepseek-flash", "choices": [{"finish_reason": "length", "message": {
                    "content": "", "reasoning_content": "private chain"}}],
                "usage": {"prompt_tokens": 43, "completion_tokens": 20, "prompt_cache_hit_tokens": 7,
                          "completion_tokens_details": {"reasoning_tokens": 19}}}
        with patch("dynbench.adapters.models.api.post_json", return_value=data) as post:
            response = APIModelAdapter(endpoint).generate(problem().model_input(), TaskSpec(), 0)
        self.assertEqual(post.call_args.args[2]["thinking"], {"type": "disabled"})
        self.assertEqual(response.usage, {"input_tokens": 43, "output_tokens": 20,
                                          "reasoning_tokens": 19, "cached_input_tokens": 7})
        self.assertEqual(response.finish_reason, "length")
        self.assertNotIn("private chain", response.text)
        with patch("dynbench.adapters.models.api.post_json", return_value=data) as post:
            APIModelAdapter(self.endpoint("openai_compatible")).generate(problem().model_input(), TaskSpec(), 0)
        self.assertNotIn("thinking", post.call_args.args[2])
        self.assertIn("thinking", replace(endpoint).local_fingerprint())
        self.assertEqual(post.call_args.kwargs["timeout"], 120)

    def test_timeout_reaches_the_request_and_is_validated(self):
        endpoint = replace(self.endpoint("openai_compatible"), timeout_s=900)
        data = {"model": "m", "choices": [{"finish_reason": "stop", "message": {"content": "FINAL: B"}}]}
        with patch("dynbench.adapters.models.api.post_json", return_value=data) as post:
            APIModelAdapter(endpoint).generate(problem().model_input(), TaskSpec(), 0)
        self.assertEqual(post.call_args.kwargs["timeout"], 900)
        self.assertEqual(endpoint.local_fingerprint(), self.endpoint("openai_compatible").local_fingerprint())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.toml"
            for value in ("0", "7200", '"600"'):
                path.write_text('schema_version = 1\n[[models]]\nconfig_id = "a"\nmodel_name = "m"\n'
                                'protocol = "openai_compatible"\nurl = "https://example.org"\nkey_env = "K"\n'
                                'timeout_s = ' + value + '\n')
                with self.assertRaisesRegex(ValueError, "timeout_s"):
                    load_config(path)

    def test_thinking_config_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.toml"
            path.write_text('schema_version = 1\n[[models]]\nconfig_id = "a"\nmodel_name = "m"\n'
                            'protocol = "openai_compatible"\nurl = "https://example.org"\nkey_env = "K"\nthinking = "maybe"\n')
            with self.assertRaisesRegex(ValueError, "thinking"):
                load_config(path)
        self.assertEqual(len(load_config(Path(__file__).parents[1] / "configs/examples/models.example.toml",
                                         ["deepseek-flash", "deepseek-flash-nothink", "deepseek-pro"])), 3)

    def test_responses_payload_and_text_extraction(self):
        data = {"model": "actual", "status": "completed", "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "content": [{"type": "output_text", "text": "FINAL: B"}]}]}
        with patch("dynbench.adapters.models.api.post_json", return_value=data) as post:
            response = APIModelAdapter(self.endpoint("openai_responses")).generate(
                problem().model_input(), TaskSpec(reasoning_effort="low"), 0)
        self.assertTrue(post.call_args.args[0].endswith("/responses"))
        self.assertEqual(post.call_args.args[2]["reasoning"], {"effort": "low"})
        self.assertEqual(response.text, "FINAL: B")

    def test_anthropic_request_and_non_text_blocks(self):
        data = {"model": "actual", "content": [{"type": "thinking", "thinking": "private"},
                                                  {"type": "text", "text": "FINAL: B"}]}
        with patch.dict(os.environ, {"DYNBENCH_TEST_KEY": "secret"}), patch(
            "dynbench.adapters.models.api.post_json", return_value=data
        ) as post:
            response = APIModelAdapter(self.endpoint("anthropic_messages")).generate(problem().model_input(), TaskSpec(), 0)
        self.assertIn("x-api-key", post.call_args.args[1])
        self.assertNotIn("Authorization", post.call_args.args[1])
        self.assertEqual(response.text, "FINAL: B")

    def test_malformed_provider_response_is_classified(self):
        with patch("dynbench.adapters.models.api.post_json", return_value={"choices": []}):
            with self.assertRaisesRegex(ModelError, "response_error"):
                APIModelAdapter(self.endpoint("openai_compatible")).generate(problem().model_input(), TaskSpec(), 0)

    def test_auth_errors_do_not_leak_provider_body(self):
        error = urllib.error.HTTPError("https://secret.example", 401, "secret body", {}, io.BytesIO(b"key-secret"))
        with patch("urllib.request.OpenerDirector.open", side_effect=error) as request:
            with self.assertRaisesRegex(ModelError, "^auth_error$"):
                post_json("https://example.org", {}, {})
            self.assertEqual(request.call_count, 1)

    def test_rate_limit_retries_are_bounded(self):
        error = urllib.error.HTTPError("https://example.org", 429, "private provider body", {}, io.BytesIO())
        with patch("urllib.request.OpenerDirector.open", side_effect=error) as request, patch("time.sleep"):
            with self.assertRaisesRegex(ModelError, "^rate_limited$"):
                post_json("https://example.org", {}, {}, retries=2)
            self.assertEqual(request.call_count, 3)


class SourceTests(unittest.TestCase):
    def test_wrong_parquet_hash_is_rejected_before_parsing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            registry = root / "source.json"
            path = root / "test.parquet"
            path.write_bytes(b"modified upstream data")
            write_json(registry, {"benchmark_id": "mmlu_pro", "revision": "a" * 40, "sha256": "b" * 64})
            with self.assertRaisesRegex(ValueError, "SHA256"):
                MMLUProAdapter(registry).fetch(root, path)

    def test_extract_is_stable_balanced_and_preserves_upstream_ids(self):
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            self.skipTest("pyarrow data extra not installed")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "test.parquet"
            rows = [{"question_id": 100 + i, "question": f"Question {i}", "options": ["a", "b"], "answer": "A",
                     "answer_index": 0, "category": "math" if i % 2 else "law", "src": "test"} for i in range(10)]
            pq.write_table(pa.Table.from_pylist(rows), path)
            registry = root / "registry.json"
            write_json(registry, {"benchmark_id": "mmlu_pro", "revision": "a" * 40, "sha256": file_digest(path)})
            adapter = MMLUProAdapter(registry)
            tasks, selection = adapter.extract(path, 4, 42)
            self.assertEqual(selection["category_counts"], {"law": 2, "math": 2})
            self.assertTrue(all(int(task.upstream_id) >= 100 for task in tasks))
            pq.write_table(pa.Table.from_pylist(list(reversed(rows))), path)
            reordered, _ = adapter.extract(path, 4, 42)
            self.assertEqual([task.problem_id for task in tasks], [task.problem_id for task in reordered])


if __name__ == "__main__":
    unittest.main()
