# Claude Code Injected Harness (`claude-code/v1`)

Runs Anthropic's Claude Code CLI (`claude -p`) non-interactively inside DynBench terminal / SWE
task containers using the `dynbench-injected-harness/v1` protocol with `"api_protocol": "anthropic"`.

## How It Works

- `bin/healthcheck` verifies that `claude` is executable inside the task container and prints
  `{"name": "claude-code", "version": "<version>"}`.
- `bin/run` reads `/task/instruction.md`, isolates `HOME` to a fresh temporary directory (no host
  login state), and invokes `claude -p` against the injected `ANTHROPIC_BASE_URL`,
  `ANTHROPIC_API_KEY`, and `ANTHROPIC_MODEL` environment variables.

## Building & Running

1. Place a Linux static/bundled `claude` binary (for the task container's architecture) in
   `examples/harnesses/claude-code/bin/claude` (or ensure `claude` is installed in the bundle image).
2. Build the digest-pinned bundle image:

   ```bash
   docker build -t dynbench/claude-code-bundle:local examples/harnesses/claude-code
   docker image inspect --format='{{.Id}}' dynbench/claude-code-bundle:local
   ```

3. Copy `harness.example.json` to `.local/claude-code.harness.json`, replace
   `REPLACE_WITH_IMAGE_ID` with the 64-hex digest, and run:

   ```bash
   dynbench bench run --select terminal-bench-2-0-upstream --limit 2 \
     --config .local/models.toml --models <anthropic_model_id> \
     --harness .local/claude-code.harness.json
   ```
