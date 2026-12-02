import re

from ..core.models import ModelResponse, ProblemRevision, ScoreRecord


class MultipleChoiceGrader:
    evaluator_id = "rule/multiple_choice/v1"

    def score(self, task: ProblemRevision, response: ModelResponse, context: dict | None = None) -> ScoreRecord:
        # Deliberately no fallback to a random letter in reasoning or option text.
        matches = re.findall(r"^\s*FINAL:\s*([A-Z])\s*[.!]?\s*$", response.text, re.MULTILINE)
        valid = len(matches) == 1 and matches[0] in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[:len(task.options)]
        passed = matches[0] == task.answer if valid else None
        return ScoreRecord(
            status="scored" if valid else "unscored", passed=passed,
            native_metrics={"exact_match": int(passed)} if valid else {},
            evaluator_id=self.evaluator_id,
            pass_rule="one valid FINAL option equals the reference answer; parse failure is unscored",
            evidence={"parsed_answer": matches[0] if valid else None,
                      "reason": "exact_match" if valid else "missing_or_ambiguous_final_answer"},
        )

