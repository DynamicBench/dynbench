# Universal `dynbench-harness/v2` Stdio Reference Adapter

Reference line-delimited JSON (NDJSON) stdio bridge implementing DynBench's
`dynbench-harness/v2` protocol (`src/dynbench/execution/harness_v2.py`). It lets external
coding agents (`codex`, `claude-code`, `cursor`, `antigravity`, plus a deterministic `mock`
mode for offline end-to-end testing) drive `composed` (tools / MCP / web) and `desktop`
episodes over a uniform stdin/stdout contract.

## Wire Protocol (`dynbench-harness/v2`)

1. **Host → Harness** (`init`):
   ```json
   {"op": "init", "schema": "dynbench-harness/v2", "benchmark_id": "...", "task_id": "...", "prompt": "...", "tools": [...], "max_turns": 30}
   ```
2. **Harness → Host** (`call`, 0..N times):
   ```json
   {"op": "call", "name": "<tool_name>", "arguments": {...}}
   ```
3. **Host → Harness** (`tool_result`):
   ```json
   {"op": "tool_result", "name": "<tool_name>", "ok": true, "result": ..., "error": null}
   ```
4. **Harness → Host** (`final`):
   ```json
   {"op": "final", "text": "...", "usage": {"input_tokens": 12, "output_tokens": 8}}
   ```

## Usage

### Deterministic Mock Mode (Offline Tests)

```bash
python3 examples/harnesses/stdio-v2/adapter.py --agent mock
```

### With `dynbench bench run --harness`

Copy `harness.example.json` and choose `--agent codex | claude-code | cursor | antigravity`:

```bash
dynbench bench run --select <composed_benchmark_id> --limit 2 \
  --config .local/models.toml --models <model_id> \
  --harness examples/harnesses/stdio-v2/harness.example.json
```
