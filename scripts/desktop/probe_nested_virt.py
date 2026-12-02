"""Probe whether a guest VM on this host can itself run Docker Desktop.

Docker Desktop on Windows (WSL2/Hyper-V) and on macOS (Hypervisor.framework)
starts its own Linux VM, so it needs hardware virtualization *inside* the guest
(nested virtualization). This boots the guest from a throw-away overlay, reads
what the guest OS reports, and shuts it down. Nothing is installed.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dynbench.core.env import load_env  # noqa: E402
from dynbench.platforms.environments import environment_from_config  # noqa: E402

HOST_FILES = {
    "kvm_intel_nested": "/sys/module/kvm_intel/parameters/nested",
    "kvm_amd_nested": "/sys/module/kvm_amd/parameters/nested",
}

WINDOWS_PROBES = {
    "os": 'powershell -NoProfile -Command "(Get-CimInstance Win32_OperatingSystem).Caption + \' \' + '
          '(Get-CimInstance Win32_OperatingSystem).BuildNumber"',
    "cpu_virtualization_firmware_enabled": 'powershell -NoProfile -Command '
          '"(Get-CimInstance Win32_Processor).VirtualizationFirmwareEnabled"',
    "cpu_vm_monitor_mode_extensions": 'powershell -NoProfile -Command '
          '"(Get-CimInstance Win32_Processor).VMMonitorModeExtensions"',
    "hypervisor_present": 'powershell -NoProfile -Command '
          '"(Get-CimInstance Win32_ComputerSystem).HypervisorPresent"',
    "optional_features": 'powershell -NoProfile -Command "Get-WindowsOptionalFeature -Online | Where-Object '
          '{$_.FeatureName -match \'Hyper-V|VirtualMachinePlatform|Linux\'} | ForEach-Object '
          '{$_.FeatureName + \'=\' + $_.State}"',
    "wsl": "wsl --status",
    "systeminfo_hyperv": 'powershell -NoProfile -Command "systeminfo | Select-String -Pattern '
          '\'Hyper-V|Virtualization|hypervisor\'"',
}

MACOS_PROBES = {
    "os": "sw_vers -productVersion; uname -m",
    "kern_hv_support": "sysctl -n kern.hv_support 2>&1",
    "cpu_vmx_feature": "sysctl -n machdep.cpu.features | tr ' ' '\\n' | grep -x VMX || echo absent",
    "cpu_brand": "sysctl -n machdep.cpu.brand_string",
}


def host_facts() -> dict:
    facts = {}
    for key, path in HOST_FILES.items():
        p = Path(path)
        facts[key] = p.read_text().strip() if p.exists() else None
    cpuinfo = Path("/proc/cpuinfo").read_text()
    facts["host_vmx"] = " vmx" in cpuinfo
    facts["dev_kvm"] = Path("/dev/kvm").exists()
    return facts


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("env", choices=["windows", "macos"])
    parser.add_argument("--config", default=str(ROOT / "configs/platforms/desktop.json"))
    parser.add_argument("--layer")
    parser.add_argument("--out", required=True)
    parser.add_argument("--runtime-env", action="append", default=[], help="KEY=VALUE passed to the runtime image")
    args = parser.parse_args()
    if (ROOT / ".env").is_file():
        load_env(ROOT / ".env")   # DYNBENCH_IMAGES / DYNBENCH_NATIVE
    config = json.loads(Path(args.config).read_text())
    spec = config["environments"][args.env]
    extra = dict(item.split("=", 1) for item in args.runtime_env)
    options = {**spec.get("options", {}), "runtime_env_extra": extra}
    env = environment_from_config(config, args.env, top_layer=args.layer, options=options)
    record = {"schema": "dynbench-nested-virt-probe/v1", "env": args.env, "layer": env.top_layer,
              "host": host_facts(), "runtime_env_extra": extra, "status": "error", "probes": {}}
    try:
        record["environment"] = env.start("nestedprobe-" + args.env + time.strftime("-%Y%m%dT%H%M%S"))
        for key, command in (WINDOWS_PROBES if args.env == "windows" else MACOS_PROBES).items():
            result = env.guest.run(command, timeout=120)
            text = (result.stdout or "").replace("\x00", "").strip()
            record["probes"][key] = {"returncode": result.returncode, "output": text[:1500]}
        record["status"] = "probed"
    except Exception as exc:  # keep the failure as evidence
        record["error"] = f"{type(exc).__name__}: {exc}"[:500]
    record["teardown"] = env.stop()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({k: record[k] for k in ("env", "status", "host", "probes")}, ensure_ascii=False)[:4000])
    return 0 if record["status"] == "probed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
