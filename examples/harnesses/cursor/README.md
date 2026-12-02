# Cursor Agent Injected Harness (`cursor/v1`)

Runs Cursor's headless CLI (`cursor-agent -p`) inside DynBench terminal / SWE task containers
using the `dynbench-injected-harness/v1` protocol with `"api_protocol": "dual"` (exposing both
OpenAI-compatible and Anthropic-compatible gateway variables plus `DYNBENCH_MODEL_*`).

## How It Works

- `bin/healthcheck` verifies that `cursor-agent` is executable inside the task container and prints
  `{"name": "cursor", "version": "<version>"}`.
- `bin/run` reads `/task/instruction.md`, isolates `HOME` to a fresh temporary directory, and
  invokes `cursor-agent -p` using the injected gateway model and credentials.

## Building & Running

1. Bundle the Linux `cursor-agent` binary under `examples/harnesses/cursor/bin/cursor-agent`.
2. Build the digest-pinned bundle image:

   ```bash
   docker build -t dynbench/cursor-bundle:local examples/harnesses/cursor
   docker image inspect --format='{{.Id}}' dynbench/cursor-bundle:local
   ```

3. Copy `harness.example.json` to `.local/cursor.harness.json`, replace `REPLACE_WITH_IMAGE_ID`
   with the 64-hex digest, and run:

   ```bash
   dynbench bench run --select terminal-bench-2-0-upstream --limit 2 \
     --config .local/models.toml --models <model_id> \
     --harness .local/cursor.harness.json
   ```
