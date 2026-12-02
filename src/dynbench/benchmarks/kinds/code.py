"""Python function synthesis graded by the privilege-separated Docker grader."""
from __future__ import annotations

from ...execution.code_eval import extract_code
from ...execution.docker import DockerTask
from ..base import TaskKind, register, run_id, sha
from ..images import DEFAULT_GRADER, NUMPY_GRADER, grader_spec, resolve_image


def grade_code(runner, image: str, record, code: str, rid: str, state_dir) -> dict:
    task = DockerTask(record.task.task_id, {"prompt": record.task.payload.get("prompt", ""),
                                            "reference": record.reference, "submission": {"code": code}},
                      record.task.benchmark_id, record.task.source_revision)
    evidence = runner.run(grader_spec(image), task, run_id=rid, state_dir=state_dir)
    result = evidence.result or {}
    if evidence.status == "completed" and isinstance(result.get("passed"), bool):
        passed = result["passed"]
    elif evidence.status in ("timeout", "environment_timeout_error"):
        passed = False
    else:
        passed = None
    return {"grader_status": evidence.status, "grader_executed_in_docker": evidence.exit_code is not None,
            "grader_image": evidence.image, "grader_image_digest": evidence.image_digest,
            "grader_image_id": evidence.image_id, "grader_exit_code": evidence.exit_code,
            "grader_network": "none", "tests_run": result.get("tests_run"), "failed_tests": result.get("failed_tests"),
            "passed": passed}


@register
class PythonFunction(TaskKind):
    name = "code"
    grader_id = "docker/python-code-grader/v1"
    environment = "docker-grader"
    prompt_template = "{question}\n\nReturn exactly one Python code block containing the complete function and no explanation."

    def question(self, payload: dict) -> str:
        return payload["prompt"]

    image = DEFAULT_GRADER

    def requirements(self, root, entry) -> dict:
        return {"environment": self.environment, "images": [self.image]}

    def grader_image(self, ctx):
        return ctx.cached(self.image, lambda: resolve_image(self.image, ctx.root, ctx.state_dir))

    def grade_submission(self, ctx, record, code: str, rid: str) -> dict:
        image, source = self.grader_image(ctx)
        try:
            return {**grade_code(ctx.runner, image, record, code, rid, ctx.state_dir), "grader_image_source": source}
        except (ValueError, OSError) as error:
            # Keep the paid model call; report the grading failure instead of aborting.
            return {"grader_status": "grader_error", "error": str(error)[:200], "grader_executed_in_docker": False,
                    "passed": None}

    def grade(self, ctx, entry, record, text, *, model=None) -> dict:
        try:
            code, status = extract_code(text), "ok"
        except ValueError:
            code, status = "", "code_extraction_failed"
        import uuid
        rid = run_id("real", ctx.stamp, model.endpoint.config_id if model else "none", entry["benchmark_id"],
                     record.task.task_id, uuid.uuid4().hex[:8])
        grading = self.grade_submission(ctx, record, code, rid)
        return {"extraction_status": status, "submission_sha256": sha(code), "grading": grading,
                "passed": grading["passed"]}

    def controls(self, ctx, entry, records) -> list[dict]:
        record = records[0]
        name = record.task.payload.get("entry_point") or record.reference.get("entry_point") or "solution"
        rows = []
        for control, code in (("empty", ""), ("wrong_logic", f"def {name}(*args, **kwargs):\n    return None\n")):
            g = self.grade_submission(ctx, record, code, run_id("neg", ctx.stamp, entry["benchmark_id"], control))
            rows.append({"control": control, "task_id": record.task.task_id, "expected_pass": False,
                         "observed_pass": g["passed"], "submission_sha256": sha(code),
                         "ok": g["passed"] is False and g.get("grader_executed_in_docker") is True, **g})
        return rows


@register
class PythonFunctionNumpy(PythonFunction):
    """Same protocol, graded in an image that also has numpy (HumanEval+ tests import it).

    The upstream canonical solution is a positive control: the official tests must accept it.
    """
    name = "code-numpy"
    grader_id = "docker/python-code-grader-numpy/v1"
    image = NUMPY_GRADER

    def controls(self, ctx, entry, records) -> list[dict]:
        rows = super().controls(ctx, entry, records)
        for record in records:
            code = record.task.payload["prompt"] + record.reference["canonical_solution"]
            g = self.grade_submission(ctx, record, code, run_id("pos", ctx.stamp, entry["benchmark_id"], record.task.task_id))
            rows.append({"control": "canonical_solution", "task_id": record.task.task_id, "expected_pass": True,
                         "observed_pass": g["passed"], "submission_sha256": sha(code), "ok": g["passed"] is True, **g})
        return rows
