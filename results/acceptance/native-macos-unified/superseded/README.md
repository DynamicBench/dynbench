# Superseded macOS records (kept as real harness failures, not counted)

20261029T063839-*: all 12 episodes failed before boot. docker-osx attaches BaseSystem.img
read-write, but the harness mounted the layer aux file read-only, so QEMU exited with
"Permission denied" and the QMP connection was refused. Fixed by giving each run its own
writable copy of BaseSystem.img (the layer stays read-only) and rerun.

20261029T070327-* and 20261029T073930-*: controls behaved (negative failed, oracle passed) but all
6 agent episodes are invalid. SSH (the verifier channel) answers while macOS is still on the boot
splash, and mac-base has no auto-login, so the guest stays at the login window (loginwindow and
WindowServer run, no Dock/Finder). The models were shown the boot/login screen, not a desktop.
The 070327 finder files are finder-move-folder only: a run-id collision (both Finder tasks shared
the prefix "macos-finder") overwrote the new-folder records; 073930 is the new-folder rerun.
Fixes: run ids now include a task-path hash; the harness waits for Dock+Finder+WindowServer;
the new adapter layer mac-desktop (MacDesktopRecipe) adds auto-login. Rerun on mac-desktop.
