"""Adapter-layer recipes: what a layer adds on top of its parent disk.

A recipe is an ordered list of guest commands run over the verifier channel
while the layer disk is booted writable (``QemuDockerVM(build_layer=True)``).
Evidence keeps only step names, command hashes and return codes; secrets such
as the guest sudo password are piped on stdin and never recorded.
"""
from __future__ import annotations

import hashlib
import shlex
from dataclasses import dataclass

from dynbench.platforms.guest import CommandResult, GuestChannel


@dataclass(frozen=True)
class RecipeStep:
    name: str
    command: str
    sudo: bool = False
    secret_lines: int = 0          # extra copies of the secret passed to the command's stdin
    expect: str | None = None      # substring required in stdout
    final: bool = False            # the guest powers off; a lost connection is expected


class RecipeError(RuntimeError):
    pass


class LayerRecipe:
    """Base class: subclasses declare ``layer``, ``env`` and ``steps()``."""

    layer = ""
    env = ""
    description = ""
    # Per-run storage files the recipe modifies that must become the layer's aux files.
    capture_aux: tuple[str, ...] = ()

    def steps(self) -> list[RecipeStep]:
        raise NotImplementedError

    def wrap(self, step: RecipeStep) -> str:
        if not step.sudo:
            return step.command
        return f"sudo -S -p '' sh -c {shlex.quote(step.command)}"

    def apply(self, guest: GuestChannel, secret: str | None = None, timeout: int = 120) -> list[dict]:
        evidence = self.evidence = []     # kept on the instance so a failed build still records progress
        for step in self.steps():
            stdin = None
            if step.sudo or step.secret_lines:
                if secret is None:
                    raise RecipeError(f"step {step.name} needs the guest secret")
                stdin = (secret + "\n") * ((1 if step.sudo else 0) + step.secret_lines)
            command = self.wrap(step)
            try:
                result = guest.run(command, timeout=timeout, stdin=stdin) if stdin is not None \
                    else guest.run(command, timeout=timeout)
            except Exception as exc:
                if not step.final:
                    evidence.append({"step": step.name, "command_sha256": hashlib.sha256(step.command.encode()).hexdigest(),
                                     "sudo": step.sudo, "returncode": None, "ok": False, "error": type(exc).__name__})
                    raise RecipeError(f"step {step.name} raised {type(exc).__name__}") from exc
                result = CommandResult(-1, "")     # the guest powered off mid-request
            ok = result.returncode == 0 and (step.expect is None or step.expect in result.stdout)
            if step.final and not ok:
                ok = True   # sshd goes away while the guest shuts down
            evidence.append({"step": step.name, "command_sha256": hashlib.sha256(step.command.encode()).hexdigest(),
                             "sudo": step.sudo, "returncode": result.returncode, "ok": ok})
            if not ok:
                raise RecipeError(f"step {step.name} failed (rc={result.returncode})")
        return evidence


# macOS loginwindow auto-login: /etc/kcpassword is the password XOR'd with this
# fixed key and zero-padded to a multiple of 12 bytes.
_KC_PERL = ("chomp($p=<STDIN>); @k=(0x7d,0x89,0x52,0x23,0xd2,0xbc,0xdd,0xea,0xa3,0xb9,0x1f); "
            "$p.=chr(0) x (12-length($p)%12); $o=''; "
            "for $i (0..length($p)-1){$o.=chr(ord(substr($p,$i,1))^$k[$i%11])} "
            "open(F,'>','/etc/kcpassword') or die; binmode F; print F $o; close F; chmod 0600,'/etc/kcpassword'")


class MacDesktopRecipe(LayerRecipe):
    """mac-desktop: mac-base + auto-login into a clean, unlocked Aqua session."""

    layer = "mac-desktop"
    env = "macos"
    description = ("auto-login for the benchmark user, no sleep/screensaver lock, no window restoration, "
                   "docker-osx BaseSystem stub formatted FAT32 'DYNAUX' and kept unmounted (no unreadable-disk dialog)")
    # docker-osx always attaches BaseSystem.img; the formatted copy replaces the parent's stub.
    capture_aux = ("BaseSystem.img",)

    def __init__(self, user: str = "dynbench"):
        self.user = user

    def steps(self) -> list[RecipeStep]:
        user = shlex.quote(self.user)
        # The 64 MiB BaseSystem stub is the only disk of exactly 67108864 bytes.
        fmt_aux = ("for d in $(diskutil list physical | awk '/^\\/dev\\/disk/{print $1}'); do "
                   "if diskutil info $d | grep -q '(67108864 Bytes)'; then "
                   "diskutil eraseDisk FAT32 DYNAUX MBR $d >/dev/null && diskutil unmountDisk force $d >/dev/null; "
                   "echo formatted; exit 0; fi; done; exit 1")
        return [
            RecipeStep("filevault-off", "fdesetup status", expect="FileVault is Off"),
            RecipeStep("format-aux-disk", fmt_aux, sudo=True, expect="formatted"),
            RecipeStep("aux-disk-noauto", "grep -q DYNAUX /etc/fstab 2>/dev/null || "
                       "echo 'LABEL=DYNAUX none msdos rw,noauto' >> /etc/fstab", sudo=True),
            RecipeStep("kcpassword", f"/usr/bin/perl -e {shlex.quote(_KC_PERL)}", sudo=True, secret_lines=1),
            RecipeStep("auto-login-user",
                       f"defaults write /Library/Preferences/com.apple.loginwindow autoLoginUser {user}", sudo=True),
            RecipeStep("no-sleep", "pmset -a sleep 0 displaysleep 0 disksleep 0", sudo=True),
            RecipeStep("no-screensaver", "defaults -currentHost write com.apple.screensaver idleTime -int 0"),
            RecipeStep("no-window-restore",
                       "killall TextEdit 2>/dev/null; "
                       "defaults write NSGlobalDomain NSQuitAlwaysKeepsWindows -bool false && "
                       "defaults write com.apple.loginwindow TALLogoutSavesState -bool false && "
                       "defaults write com.apple.loginwindow LoginwindowLaunchesRelaunchApps -bool false && "
                       # cfprefsd rewrites deleted plists, so clear the relaunch list through defaults.
                       "defaults -currentHost write com.apple.loginwindow TALAppsToRelaunchAtLogin -array && "
                       "find ~/Library/Saved\\ Application\\ State ~/Library/Containers/com.apple.TextEdit/Data/"
                       "Library/Saved\\ Application\\ State -mindepth 1 -delete 2>/dev/null; true"),
            # Leftovers from the mac-base install session (e.g. a finished draft.txt) must not
            # exist in the layer every task starts from.
            # Glob-free: the guest login shell is zsh, where an unmatched glob aborts the command.
            RecipeStep("clean-user-files", "find ~/Documents ~/Desktop -maxdepth 1 -type f ! -name '.*' -delete; "
                       "echo docs=$(find ~/Documents -maxdepth 1 -type f ! -name '.*' | wc -l | tr -d ' ')",
                       expect="docs=0"),
            RecipeStep("verify", "test -s /etc/kcpassword && "
                       "defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser",
                       sudo=True, expect=self.user),
            RecipeStep("shutdown", "shutdown -h now", sudo=True, final=True),
        ]


# Hidden launcher for the guest server: WScript.Shell.Run with window style 0 gives the
# server (and every verifier subprocess it spawns) an invisible console.
_WIN_VBS = r'CreateObject("WScript.Shell").Run "cmd /c C:\dynbench\start-server.cmd", 0, False'


class WinDesktopRecipe(LayerRecipe):
    """win-desktop: win-base + a clean interactive desktop for screenshot agents.

    In win-base the DynBenchServer logon task started the verifier server in a visible
    console window that held keyboard focus at the start of every task (models typed
    into it), and the console's QuickEdit mode could freeze the server when clicked.
    """

    layer = "win-desktop"
    env = "windows"
    description = ("guest server launched through a hidden wscript launcher (no console window on the desktop), "
                   "console QuickEdit off, Documents cleared, then shut down")

    def steps(self) -> list[RecipeStep]:
        # schtasks /change prompts for the run-as password and hangs; Set-ScheduledTask swaps only
        # the action and keeps the existing principal and logon trigger.
        task = ('powershell -NoProfile -Command "Set-ScheduledTask -TaskName DynBenchServer -Action '
                '(New-ScheduledTaskAction -Execute wscript.exe -Argument '
                "'//B //Nologo C:\\dynbench\\start-server-hidden.vbs') | Out-Null; echo updated\"")
        return [
            RecipeStep("hidden-launcher", f"echo {_WIN_VBS}> C:\\dynbench\\start-server-hidden.vbs && "
                       "type C:\\dynbench\\start-server-hidden.vbs", expect="WScript.Shell"),
            RecipeStep("logon-task-hidden", task, expect="updated"),
            RecipeStep("verify-task", "schtasks /query /tn DynBenchServer /v /fo LIST",
                       expect="start-server-hidden.vbs"),
            RecipeStep("console-quickedit-off", "reg add HKCU\\Console /v QuickEdit /t REG_DWORD /d 0 /f"),
            RecipeStep("clean-user-files", "del /q C:\\Users\\Docker\\Documents\\*.* 2>nul & echo cleaned",
                       expect="cleaned"),
            # The command returns before the guest powers off; the build waits for the container to exit.
            RecipeStep("shutdown", "shutdown /s /t 5", final=True),
        ]


RECIPES: dict[str, type[LayerRecipe]] = {MacDesktopRecipe.layer: MacDesktopRecipe,
                                         WinDesktopRecipe.layer: WinDesktopRecipe}

