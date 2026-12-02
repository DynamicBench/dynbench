# HumanEval-style code grader smoke run

This is a real Docker execution of a pinned Python grader image. Candidate code
is executed only inside the grader container, with network disabled and a
read-only root filesystem.

- Image digest: `sha256:92b2a34cd824cbf0de18d90ef0b948132adb90e4e883802754753f79323a7706`
- Passing candidate: `humaneval-mini-code-1`, `passed=true`, 2 tests run.
- Failing candidate: `humaneval-mini-code-bad-1`, `passed=false`, `test_0_failed`.
- Grader trace: `grader_complete`.

This validates the code-task grading path and is a fixture-level smoke test, not
the official HumanEval benchmark or a public leaderboard score.
