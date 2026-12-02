# Superseded Windows records (kept, not counted)

- 20261029T053509-9504989a-*: settings time-zone task. The win-base golden image already uses
  "Pacific Standard Time", so the negative control passed (score 1). The verifier could not tell
  success from no action, so these runs (including two agent passes) are not valid evidence.
  Fixed by an adapter-level pre-setup reset (tzutil /s "China Standard Time") and rerun.
- 20261029T053303-1876fe7f-6fd-negative.json: first smoke negative control, before the full round;
  it is replaced by the full-round negative control.
