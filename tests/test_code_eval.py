import unittest
from pathlib import Path

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.core.config import ModelEndpoint
from dynbench.core.models import ModelResponse
from dynbench.execution import DockerTask, HarnessSpec, extract_code, evaluate_code_task


class FakeModel:
    def generate(self, task, spec, slot):
        return ModelResponse("```python\ndef add(a, b):\n    return a + b\n```", "fake", {}, http_requests=0)


class FakeRunner:
    def run(self, spec, task, **kwargs):
        from dynbench.execution import RunEvidence
        return RunEvidence("completed", task.task_id, spec.harness_id, spec.protocol_hash, spec.image,
                           "sha256:" + "a" * 64, 0, 0, 0, {"passed": True})


class CodeEvalTests(unittest.TestCase):
    def test_extract_code_rejects_ambiguous_blocks(self):
        self.assertIn("return 1", extract_code("```python\nreturn 1\n```"))
        with self.assertRaises(ValueError):
            extract_code("```python\na\n```\n```python\nb\n```")

    def test_code_eval_keeps_reference_out_of_model_and_grades_result(self):
        model = ModelEndpoint("fake", "fake", "mock", family="test")
        record = ContainerTaskRecord(DockerTask("t", {"prompt": "write add"}, "humaneval-mini", "v1"),
                                     {"tests": ["assert add(1, 2) == 3"]})
        spec = HarnessSpec("grader/v1", "registry.example/g@sha256:" + "b" * 64, ("run",))
        result = evaluate_code_task(model, record, spec, runner=FakeRunner(), adapter=FakeModel())
        self.assertEqual(result.status, "completed")
        self.assertTrue(result.score.passed)
        self.assertNotIn("assert add", result.response.text)


if __name__ == "__main__":
    unittest.main()
