# OSWorld Ubuntu guest as a container

Container backend for the `osworld-linux` benchmark: no VM and no KVM, built for the host's own
architecture, so it runs on any Docker host (Linux x86/ARM, Apple Silicon, Windows with WSL2).
The recipe follows OSWorld's own guest setup (`desktop_env/server/README.md` at the pinned commit),
section by section; the same `main.py` guest server answers the same HTTP API on port 5000, so the
OSWorld evaluators run unchanged.

Known differences from the official VM image, all to be confirmed by the controls:

| Official VM | Container | Why |
|---|---|---|
| GDM autologin | a systemd unit starts `gnome-session` for `user` on `:0` | no display manager / seat in a container |
| Xorg dummy driver via GDM | Xorg dummy driver started directly, same 1920x1080 mode | same |
| colord device prompt | allowed by a polkit rule for local sessions | a headless display has no colour profile; the VM's GDM session does not prompt |
| `ubuntu-desktop` metapackage | GNOME shell, session, settings, Nautilus, Terminal and the recipe's tools only | the metapackage is ~1.5 GB of apps the `os` slice does not use |
| Chrome (x86) / Chromium snap (ARM) | not installed yet | the `os` task slice does not open a browser |
| LibreOffice 7.3.7.2, GIMP, VLC, VS Code | not installed yet | added with the task domains that use them |
| `pywinauto`, pynput PR branch | omitted | Windows-only / Apple-Silicon host fix, not used on Linux |

The backend may be used for scores only after `dynbench bench controls --select osworld-linux` passes on
it (every negative control fails, every oracle control passes), the same bar as the VM backend.
Rows record `vm_backend: container`.

The container runs systemd as PID 1, which needs `--privileged` (or an equivalent cgroup setup); it has
no network except what the task's setup needs.
