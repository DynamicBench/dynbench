# Antigravity Injected Harness (`antigravity/v1`)

Runs the Antigravity CLI (`agy run`) non-interactively inside DynBench terminal / SWE task
containers using the `dynbench-injected-harness/v1` protocol with `"api_protocol": "dual"`
(exposing both OpenAI-compatible and Anthropic-compatible gateway variables plus
`DYNBENCH_MODEL_*`).

## How It Works

- `bin/healthcheck` verifies that `agy` is executable inside the task container and prints
  `{"name": "antigravity", "version": "<version>"}`.
- `bin/run` reads `/task/instruction.md`, isolates `HOME` to a fresh temporary directory (no host
  credentials or profile state), and invokes `agy run` using the injected gateway model and key.

## Building & Running

1. Bundle the Linux `agy` binary under `examples/harnesses/antigravity/bin/agy`.
2. Build the digest-pinned bundle image:

   ```bash
   docker build -t dynbench/antigravity-bundle:local examples/harnesses/antigravity
   docker image inspect --format='{{.Id}}' dynbench/antigravity-bundle:local
   ```

3. Copy `harness.example.json` to `.local/antigravity.harness.json`, replace
   `REPLACE_WITH_IMAGE_ID` with the 64-hex digest, and run:

   ```bash
   dynbench bench run --select terminal-bench-2-0-upstream --limit 2 \
     --config .local/models.toml --models <model_id> \
     --harness .local/antigravity.harness.json
   ```
