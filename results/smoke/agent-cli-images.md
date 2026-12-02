# Codex and Claude Code container harness smoke

The actual locally installed CLI binaries were packaged into separate local
images without copying any auth directory or credential.

- Codex image: `sha256:4c520f0aa46ef3f3a89d3da44a435b7c184f6b9346fcf360da9e27b7a76afd1d`
  - version output: `codex-cli 0.162.1`
- Claude Code image: `sha256:d1652588ab7dd4c06040f438ceb8274cced4c73f3294e0a9c990c075547bfba5`
  - version output: `2.1.310 (Claude Code)`

Both were launched through the same `benchforge harness run` CLI with network
 disabled, read-only root, dropped capabilities, no-new-privileges, resource
limits, and stdout result capture. These are CLI/version smoke runs; no model
request or credential was made from the containers.
