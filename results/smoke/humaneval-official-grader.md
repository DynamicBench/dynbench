# OpenAI HumanEval source smoke

A fixed 164-task, answer-blind snapshot from the OpenAI HumanEval repository is
checked into `registry/benchmarks/data/humaneval.jsonl` with its source and
SHA256 recorded in `registry/benchmarks/humaneval.json`.

- Task: `HumanEval/0`
- Grader image digest: `sha256:99b03d144a4d40a9832479570fbaa997c2b6d015847afb89a90890bdf79c9b54`
- Candidate: the source task's canonical solution, used only to validate grader wiring
- Result: `passed=true`, `tests_run=1`

This confirms source loading and official test-function execution inside Docker;
it is not a model score.
