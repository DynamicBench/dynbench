# Secure Docker code grader smoke run

The grader image was rerun after enabling `--cap-drop=ALL` and
`--security-opt=no-new-privileges` in the runner. The output mount is the only
writable mount and is disposable.

- Image digest: `sha256:92b2a34cd824cbf0de18d90ef0b948132adb90e4e883802754753f79323a7706`
- Passing candidate: `humaneval-mini-code-secure-2`, `passed=true`.
- Failing candidate: `humaneval-mini-code-secure-bad-2`, `passed=false`.
- Network: disabled; root filesystem: read-only.
