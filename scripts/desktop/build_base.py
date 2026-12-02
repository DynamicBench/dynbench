#!/usr/bin/env python3
"""Build helpers for the unified desktop platform layers.

Subcommands:
  finalise <layer> --source ... : freeze a built layer (hash disk + aux, chmod 444, write layer.json)
  verify   <layer> [--full-hash] : check the layer chain is present, read-only and pinned
  build    <adapter-layer> --secret-file F --out R : boot the adapter layer writable on its
           parent, apply its recipe (platforms/recipes.py), power off, finalise, write evidence R
  boot-check <env> [--layer L] --out R : boot a task overlay, wait for the desktop, save evidence
           and a screenshot hash/PNG, tear down
  windows-plan                  : print the documented tiny11 base build (dockur + OEM install.bat)

The Windows base layer is built with the dockur runtime from the tiny11 ISO plus
``platforms/windows/oem`` (offline Python + guest server). macOS is installed
with Docker-OSX; Linux reuses the official OSWorld Ubuntu.qcow2. All three are
then frozen with ``finalise`` so every task runs on an overlay of identical bytes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.core.env import load_env  # noqa: E402
from dynbench.platforms.environments import environment_from_config, load_layers  # noqa: E402
from dynbench.platforms.layers import DiskChain, finalise_layer  # noqa: E402
from dynbench.platforms.recipes import RECIPES  # noqa: E402

WINDOWS_PLAN = """docker run -d --name dynbench-winbase-build --network dynbench-egress \\
  --device /dev/kvm --device /dev/net/tun --cap-add NET_ADMIN \\
  -e DISK_FMT=qcow2 -e DISK_SIZE=48G -e RAM_SIZE=6G -e CPU_CORES=4 \\
  -e ARGUMENTS='-qmp unix:/ctl/qmp.sock,server=on,wait=off' \\
  -v <tiny11-2311-x64.iso>:/custom.iso:ro -v <repo>/platforms/windows/oem:/oem:ro \\
  -v <build>/storage:/storage -v <build>/ctl:/ctl <dockur-windows image@digest>
# install.bat (run by dockur at first logon) installs Python 3.10.11 + pinned wheels offline,
# copies the guest server to C:\\dynbench\\server, registers the DynBenchServer logon task,
# disables sleep/lock/Windows Update, writes base-ready.txt and shuts down.
# Then: mv <build>/storage/data.qcow2 layers/win-base/disk.qcow2; copy windows.{rom,vars,base,mac,ver} to aux/;
# python3 scripts/desktop/build_base.py finalise win-base --source tiny11=<sha256> ..."""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(ROOT / "configs/platforms/desktop.json"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    fin = sub.add_parser("finalise")
    fin.add_argument("layer")
    fin.add_argument("--source", action="append", default=[], help="key=value provenance entries")
    ver = sub.add_parser("verify")
    ver.add_argument("layer")
    ver.add_argument("--full-hash", action="store_true")
    sub.add_parser("windows-plan")
    bld = sub.add_parser("build")
    bld.add_argument("layer")
    bld.add_argument("--secret-file", help="file holding the guest sudo password (never recorded)")
    bld.add_argument("--out", required=True)
    chk = sub.add_parser("boot-check")
    chk.add_argument("env")
    chk.add_argument("--layer")
    chk.add_argument("--out", required=True)
    args = parser.parse_args()
    if (ROOT / ".env").is_file():
        load_env(ROOT / ".env")   # DYNBENCH_IMAGES / DYNBENCH_NATIVE
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    layers = load_layers(config)
    if args.cmd == "windows-plan":
        print(WINDOWS_PLAN)
        return 0
    if args.cmd == "build":
        return build_layer(config, layers, args)
    if args.cmd == "boot-check":
        return boot_check(config, args)
    if args.cmd == "finalise":
        provenance = dict(item.split("=", 1) for item in args.source)
        manifest = finalise_layer(layers[args.layer], provenance)
        print(json.dumps(manifest, indent=2, sort_keys=True))
        return 0
    report = DiskChain(layers).verify(args.layer, full_hash=args.full_hash)
    print(json.dumps(report, indent=2))
    return 0


def _write(path: str, record: dict) -> None:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def build_layer(config: dict, layers: dict, args) -> int:
    recipe = RECIPES[args.layer]()
    secret = Path(args.secret_file).expanduser().read_text(encoding="utf-8").strip() if args.secret_file else None
    env = environment_from_config(config, recipe.env, top_layer=args.layer, build_layer=True)
    record = {"schema": "dynbench-layer-build/v1", "layer": args.layer, "parent": layers[args.layer].parent,
              "recipe": type(recipe).__name__, "recipe_description": recipe.description,
              "started_at": datetime.now(timezone.utc).isoformat(), "status": "error"}
    try:
        record["environment"] = env.start("build-" + args.layer + time.strftime("-%Y%m%dT%H%M%S"))
        record["steps"] = recipe.apply(env.guest, secret)
        # Wait for the guest to power off so the layer disk is clean.
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            if env.docker(["docker", "inspect", "-f", "{{.State.Running}}", env.container]).stdout.strip() != "true":
                break
            time.sleep(5)
        else:
            raise RuntimeError("guest did not power off")
        record["powered_off"] = True
        # Files the recipe changed in per-run storage become this layer's aux files.
        aux_files = []
        for name in recipe.capture_aux:
            src = env.run_dir / "storage" / name
            if not src.is_file():
                raise RuntimeError(f"recipe aux file {name} missing after build")
            staged = env.run_dir / name
            shutil.copyfile(src, staged)
            aux_files.append(staged)
    except Exception as exc:  # keep the real failure in the record
        record.setdefault("steps", getattr(recipe, "evidence", []))
        record["error"] = f"{type(exc).__name__}: {exc}"[:500]
        record["teardown"] = env.stop()
        _write(args.out, record)
        print(json.dumps(record, indent=2, sort_keys=True))
        return 1
    manifest = finalise_layer(layers[args.layer], {"recipe": type(recipe).__name__,
                                                   "steps_sha256": hashlib.sha256(json.dumps(
                                                       record["steps"], sort_keys=True).encode()).hexdigest()},
                              aux_files=aux_files)
    record["teardown"] = env.stop()
    record.update(status="finalised", manifest=manifest, finished_at=datetime.now(timezone.utc).isoformat())
    _write(args.out, record)
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0


def boot_check(config: dict, args) -> int:
    env = environment_from_config(config, args.env, top_layer=args.layer)
    record = {"schema": "dynbench-boot-check/v1", "env": args.env, "layer": env.top_layer, "status": "error"}
    try:
        record["environment"] = env.start("bootcheck-" + args.env + time.strftime("-%Y%m%dT%H%M%S"))
        if env.os_name == "macos":
            # A clean layer boots to an empty desktop: no restored app windows, no user files.
            apps = env.guest.run("pgrep -x TextEdit >/dev/null && echo restored || echo none", timeout=30)
            docs = env.guest.run("ls ~/Documents | wc -l | tr -d ' '", timeout=30)
            record["clean_desktop"] = {"textedit_running": apps.stdout.strip() == "restored",
                                       "documents_entries": docs.stdout.strip()}
        if env.os_name == "windows":
            # A clean layer has no visible console/server window: list processes owning a window.
            ps = env.guest.run('powershell -NoProfile -Command "Get-Process | Where-Object '
                               '{$_.MainWindowHandle -ne 0} | ForEach-Object {$_.ProcessName}"', timeout=60)
            windows = sorted({w.strip().lower() for w in ps.stdout.splitlines() if w.strip()})
            # /a-d-h-s: user files only (desktop.ini is a hidden system file of every profile)
            docs = env.guest.run("dir /b /a-d-h-s C:\\Users\\Docker\\Documents 2>nul", timeout=30)
            record["clean_desktop"] = {"windowed_processes": windows,
                                       "console_visible": any(w in {"cmd", "conhost", "python", "windowsterminal"}
                                                              for w in windows),
                                       "documents_entries": str(len([l for l in docs.stdout.splitlines() if l.strip()]))}
        png, native, shown = env.observe(1280)
        shot = Path(args.out).with_suffix(".png")
        shot.parent.mkdir(parents=True, exist_ok=True)
        shot.write_bytes(png)
        clean = record.get("clean_desktop")
        dirty = bool(clean) and (clean.get("textedit_running") or clean.get("console_visible")
                                 or clean["documents_entries"] != "0")
        record.update(status="dirty-desktop" if dirty else "desktop-ready",
                      screenshot={"path": shot.name, "sha256": hashlib.sha256(png).hexdigest(),
                                  "native": list(native), "shown": list(shown)})
    except Exception as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"[:500]
    record["teardown"] = env.stop()
    _write(args.out, record)
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0 if record["status"] == "desktop-ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
