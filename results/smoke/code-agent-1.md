# Real model to Docker code-evaluation smoke runs

The model receives only the task prompt. Its generated code is passed to a
pinned grader image, where private tests execute with network disabled.

- DeepSeek `deepseek-flash`: 1 task, `scored`, `passed=true`.
- OpenLux `openlux-sonnet46`: 1 task, `scored`, `passed=true`.
- Grader image digest: `sha256:92b2a34cd824cbf0de18d90ef0b948132adb90e4e883802754753f79323a7706`.
- No model output, credentials, endpoint data, or private tests are included.

This is a one-task integration smoke run, not an official HumanEval score.
