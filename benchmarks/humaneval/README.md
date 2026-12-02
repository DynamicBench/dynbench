# OpenAI HumanEval adapter fixture

This repository stores a transformed, answer-blind JSONL snapshot of the 164
OpenAI HumanEval tasks. Prompts and entry points are sent to the harness;
canonical solutions are omitted; the official `test` function is retained only
in the private reference field for the Docker grader.

Source: `https://github.com/openai/human-eval`, `master` data file
`HumanEval.jsonl.gz`, SHA256
`b796127e635a67f93fb35c04f4cb03cf06f38c8072ee7cee8833d7bee06979ef`.
