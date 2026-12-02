# HumanEval-style container task fixture

This is a two-task, answer-blind fixture using the same task shape as a code
benchmark: the prompt and entry point go to the harness, while tests remain in
the private `reference` field for a grader. Load it with
`ContainerBenchmarkAdapter`; do not pass the complete JSONL row to an Agent.

The fixture is for protocol and container integration tests. It is not a claim
about HumanEval's official data or score.
