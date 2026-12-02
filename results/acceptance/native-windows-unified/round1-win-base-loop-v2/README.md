# Windows round 1 (kept, superseded; real failures, not counted in the current score)

Layer chain win-base only, agent loop v2 (fixed 1.5 s settle, history = actions only).
Result: 0/6 model passes; negative controls failed and oracle controls passed as expected.

Root cause found by a debug rerun (screenshots kept outside the repo, not stored):
the DynBenchServer logon task in win-base started the verifier server in a visible
cmd.exe console that held keyboard focus at the start of every task. Models typed
"notepad" into that console in a loop; clicking it could also freeze the server
(console QuickEdit), which explains one 141 s verifier call.

Fix: adapter layer win-desktop (WinDesktopRecipe: hidden wscript launcher, QuickEdit off)
and agent loop v3 (wait until the screen is stable; history carries the model's own
thoughts and whether each action changed the screen). Current records are in the parent directory.
