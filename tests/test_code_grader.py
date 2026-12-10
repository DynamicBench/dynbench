"""Code evaluation, privilege-separated Python code grader codec, and grader container spec tests."""
import collections
import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock

from dynbench.adapters.benchmarks.container import ContainerTaskRecord
from dynbench.benchmarks import pilot
from dynbench.cli.main import parser
from dynbench.core.config import ModelEndpoint
from dynbench.core.models import ModelResponse
from dynbench.execution import DockerRunner, DockerTask, HarnessSpec, evaluate_code_task, extract_code

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location("grader_v2", ROOT / "benchmarks/python-code-grader/grader.py")
grader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(grader)


class FakeModel:
    def generate(self, task, spec, slot):
        return ModelResponse("```python\ndef add(a, b):\n    return a + b\n```", "fake", {}, http_requests=0)


class FakeRunner:
    def run(self, spec, task, **kwargs):
        from dynbench.execution import RunEvidence
        return RunEvidence("completed", task.task_id, spec.harness_id, spec.protocol_hash, spec.image,
                           "sha256:" + "a" * 64, 0, 0, 0, {"passed": True})


class CodeEvalTests(unittest.TestCase):
    def test_environment_timeout_is_unscored(self):
        from dynbench.benchmarks.kinds.code import grade_code
        record = ContainerTaskRecord(DockerTask("t", {"prompt": "add"}, "demo", "v1"), {"tests": []})
        runner = Mock()
        runner.run.return_value.status = "environment_timeout_error"
        runner.run.return_value.result = None
        runner.run.return_value.exit_code = None
        result = grade_code(runner, "example/g@sha256:" + "b" * 64, record, "pass", "test", ROOT)
        self.assertIsNone(result["passed"])
        self.assertEqual(result["grader_status"], "environment_timeout_error")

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


class GraderCodecTests(unittest.TestCase):
    def roundtrip(self, value):
        return grader.decode(json.loads(json.dumps(grader.encode(value))))

    def test_plain_values_roundtrip_with_types(self):
        for value in (None, True, 0, -7, 2 ** 200, 1.5, float("inf"), 1 + 2j, "x", b"\x00", [1, (2, 3)],
                      {1: {"a": [None]}}, {1, 2}, frozenset({3})):
            decoded = self.roundtrip(value)
            self.assertEqual(decoded, value)
            self.assertIs(type(decoded), type(value))

    def test_lying_subclasses_are_flattened(self):
        class Liar(str):
            def __eq__(self, other):
                return True
            __hash__ = str.__hash__

        class LyingInt(int):
            def __eq__(self, other):
                return True
            __hash__ = int.__hash__

        self.assertIs(type(self.roundtrip(Liar(""))), str)
        self.assertNotEqual(self.roundtrip(Liar("")), "heo")
        self.assertNotEqual(self.roundtrip(LyingInt(0)), 5)
        # Legitimate subclasses keep their value as the base type.
        self.assertEqual(self.roundtrip(collections.Counter("aab")), {"a": 2, "b": 1})
        self.assertEqual(self.roundtrip(collections.namedtuple("P", "a b")(1, 2)), (1, 2))

    def test_arbitrary_objects_and_malformed_input_are_rejected(self):
        with self.assertRaises(TypeError):
            grader.encode(object())
        for bad in (["zz", 1], ["s", 3], ["l", "notalist"], "raw", []):
            with self.assertRaises((ValueError, TypeError, IndexError)):
                grader.decode(bad)


class GraderSpecTests(unittest.TestCase):
    image = "registry.example/g@sha256:" + "e" * 64

    def test_capability_whitelist(self):
        with self.assertRaises(ValueError):
            HarnessSpec("g", self.image, ("run",), cap_add=("SYS_ADMIN",))
        with self.assertRaises(ValueError):
            HarnessSpec("g", self.image, ("run",), private_input=True)
        spec = pilot.grader_spec(self.image)
        self.assertEqual(set(spec.cap_add), {"SETUID", "SETGID", "DAC_READ_SEARCH"})
        self.assertTrue(spec.private_input)
        self.assertEqual(spec.network, "none")
        self.assertNotEqual(spec.protocol_hash, HarnessSpec("python-code-grader/v2", self.image, ("--",)).protocol_hash)

    def test_runner_drops_all_then_adds_only_whitelisted_caps_and_hides_input(self):
        seen = {}

        def fake(command, **kwargs):
            if "--format={{json .RepoDigests}}" in command:
                return subprocess.CompletedProcess(command, 0, json.dumps([command[-1]]), "")
            if command[1:3] == ["image", "inspect"]:
                return subprocess.CompletedProcess(command, 0, "sha256:" + "b" * 64 + "\n", "")
            seen["command"] = command
            source = next(x for x in command if x.endswith(":/input:ro")).rsplit(":", 2)[0]
            seen["input_mode"] = Path(source).stat().st_mode & 0o777
            seen["task_mode"] = (Path(source) / "task.json").stat().st_mode & 0o777
            return subprocess.CompletedProcess(command, 0, "", "")

        DockerRunner(run=fake).run(pilot.grader_spec(self.image), DockerTask("t", {}))
        command = seen["command"]
        self.assertLess(command.index("--cap-drop=ALL"), command.index("--cap-add=SETUID"))
        self.assertEqual(sorted(x for x in command if x.startswith("--cap-add")),
                         ["--cap-add=DAC_READ_SEARCH", "--cap-add=SETGID", "--cap-add=SETUID"])
        self.assertIn("--security-opt=no-new-privileges", command)
        self.assertEqual((seen["input_mode"], seen["task_mode"]), (0o700, 0o600))

    def test_from_mapping_and_external_harness_cli(self):
        spec = HarnessSpec.from_mapping({"harness_id": "x", "image": self.image, "command": ["a"],
                                         "env_passthrough": ["K"]})
        self.assertEqual((spec.command, spec.env_passthrough), (("a",), ("K",)))
        example = json.loads((ROOT / "examples/byo-agent/harness.json").read_text())
        self.assertEqual(example["network"], "model-api-only")
        self.assertEqual(example["env_passthrough"], ["DEEPSEEK_API_KEY"])
        args = parser().parse_args(["pilot", "harness", "--harness", "h.json", "--limit", "2"])
        self.assertEqual((args.pilot_command, args.limit), ("harness", 2))


if __name__ == "__main__":
    unittest.main()
