#!/bin/zsh
# Daily benchmark intake pass. Run from a scheduler (launchd / cron); see docs/arch/intake.md.
# Needs: .env with the agent model's key, a models TOML naming the agent model.
set -u
cd "${DYNBENCH_HOME:-$(dirname "$0")/../..}"
STATE="${DYNBENCH_INTAKE_STATE:-.local/intake-state}"
CONFIG="${DYNBENCH_INTAKE_CONFIG:-.local/configs/models.local.toml}"
AGENT="${DYNBENCH_INTAKE_AGENT:-fast-model}"
mkdir -p "$STATE/intake/logs"
LOG="$STATE/intake/logs/$(date -u +%F).log"
{
  echo "== intake daily $(date -u +%FT%TZ) agent=$AGENT"
  .venv/bin/dynbench --state-dir "$STATE" intake daily --config "$CONFIG" --agent "$AGENT" --top 10 --max-candidates 10
  echo "== exit $?"
  # Upstream tracking of benchmarks already in the catalog (no model calls).
  .venv/bin/dynbench maintain daily --registry configs/sources.json
  echo "== maintain exit $?"
} >> "$LOG" 2>&1
