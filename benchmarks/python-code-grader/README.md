# Python code grader image

This image is a small HumanEval-style grader fixture. It receives a task whose
payload contains a candidate `submission.code` and private `reference.tests`,
executes both inside the container, and writes a boolean `passed` result. The
host never executes candidate code. Production benchmark graders should pin a
reviewed image digest and use a stricter language-specific sandbox.

`Dockerfile.numpy` builds `dynbench/python-code-grader-numpy` from the same
context: the same grader plus a hash-pinned numpy wheel, for official tests
that import numpy (HumanEval+). Building it downloads that wheel, so
`dynbench pilot images` passes the host's proxy variables to the build.
