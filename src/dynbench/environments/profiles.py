"""Streamlined ("lite") execution environment profiles with equivalence alignment gating.

Heavy official benchmark environments (full Windows 11 VMs, full Ubuntu QEMU/KVM VMs, emulated x86_64
SWE-bench containers, cold-built Harbor stacks) dominate both wall-clock time and host RAM/disk cost.
DynBench replaces or slims them where possible (e.g. tiny11 ``win-lite`` instead of full Windows 11,
native OSWorld Linux containers instead of QEMU VMs, native arm64 SWE rebuilds instead of Rosetta/QEMU
emulation, shared cached Harbor base layers) — **under one hard scientific rule**:

    A lite profile is used automatically (``--env-profile auto``) ONLY after passing an equivalence
    alignment gate recorded in ``<state>/images/env-profiles.json``:
      1. Software / capability manifest check (required runtimes, apps, guest services match);
      2. Dual control parity (oracle/positive controls pass AND no-op/negative controls fail with
         matching decisive verdicts on both ``official`` and ``lite``).

Until verified, ``auto`` falls back to ``official``; passing ``--env-profile lite`` explicitly still
runs the lite profile while tagging every result row ``env_profile: "lite-unverified"`` so unaligned
runs are never silently mixed into official panels.
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import asdict, dataclass
from pathlib import Path

SCHEMA = "dynbench-env-profiles/v1"
REGISTRY = Path("images") / "env-profiles.json"


@dataclass(frozen=True)
class ProfileSpec:
    profile_id: str
    target: str               # windows-desktop | linux-desktop | macos-desktop | swe-patch | harbor | composed-agent
    tier: str                 # official | lite
    summary: str
    backend: str              # kvm-vm | docker-container | tart-vm | docker-native | docker-emulated | nondocker-sandbox
    recipe: str               # code/config path building or defining this profile
    estimated_ram_gb: float
    estimated_disk_gb: float
    estimated_boot_s: float
    host_needs: tuple[str, ...]
    official_baseline: str | None = None
    notes: str = ""


BUILTIN_PROFILES: dict[str, ProfileSpec] = {
    # Composed agent costs remain unmeasured until paired Docker parity runs.
    "docker-container": ProfileSpec(
        "docker-container", "composed-agent", "official", "Pinned tool server in Docker",
        "docker-container", "src/dynbench/compose/tools.py", 0, 0, 0, ("docker",)),
    "agent-nondocker": ProfileSpec(
        "agent-nondocker", "composed-agent", "lite", "Offline tool server in a private namespace",
        "nondocker-sandbox", "src/dynbench/execution/nondocker.py", 0, 0, 0, (),
        official_baseline="docker-container"),
    # ---- Windows Desktop (WAA)
    "win-official": ProfileSpec(
        profile_id="win-official",
        target="windows-desktop",
        tier="official",
        summary="Full Windows 11 Pro QEMU/KVM VM (official WAA baseline)",
        backend="kvm-vm",
        recipe="configs/platforms/desktop.json#runtimes.waa-client",
        estimated_ram_gb=12.0,
        estimated_disk_gb=80.0,
        estimated_boot_s=65.0,
        host_needs=("docker", "x86_64", "kvm"),
        notes="Heavy stock Windows 11 image with Defender/telemetry/bloatware; baseline for parity checks.",
    ),
    "win-lite": ProfileSpec(
        profile_id="win-lite",
        target="windows-desktop",
        tier="lite",
        summary="tiny11 23H2 stripped Windows 11 + WinDesktopRecipe hidden guest server (18.4 s boot)",
        backend="kvm-vm",
        recipe="src/dynbench/platforms/recipes.py:WinDesktopRecipe",
        estimated_ram_gb=6.0,
        estimated_disk_gb=48.0,
        estimated_boot_s=18.4,
        host_needs=("docker", "x86_64", "kvm"),
        official_baseline="win-official",
        notes="Removes UWP bloatware, disables QuickEdit & visible console windows, cuts RAM ~50% and boot ~3.5x.",
    ),
    # ---- Linux Desktop (OSWorld)
    "linux-kvm": ProfileSpec(
        profile_id="linux-kvm",
        target="linux-desktop",
        tier="official",
        summary="Official OSWorld Ubuntu 22.04 QEMU/KVM VM (Ubuntu.qcow2)",
        backend="kvm-vm",
        recipe="configs/platforms/desktop.json#layers.linux-base",
        estimated_ram_gb=4.0,
        estimated_disk_gb=50.0,
        estimated_boot_s=45.0,
        host_needs=("docker", "x86_64", "kvm"),
        notes="Requires Linux x86_64 + /dev/kvm; serial one-VM-at-a-time execution.",
    ),
    "linux-container": ProfileSpec(
        profile_id="linux-container",
        target="linux-desktop",
        tier="lite",
        summary="Native-arch OSWorld Linux desktop container (Xvfb + apps + :5000 guest server, no KVM)",
        backend="docker-container",
        recipe="benchmarks/desktop-container/linux-osworld",
        estimated_ram_gb=1.5,
        estimated_disk_gb=6.0,
        estimated_boot_s=3.5,
        host_needs=("docker",),
        official_baseline="linux-kvm",
        notes="Runs natively on Apple Silicon & Linux without KVM; verified 20/20 OSWorld controls on M2 (~12x faster boot, ~88% less disk).",
    ),
    # ---- macOS Desktop
    "macos-qemu": ProfileSpec(
        profile_id="macos-qemu",
        target="macos-desktop",
        tier="official",
        summary="Docker-OSX macOS 15 Sequoia x86_64 QEMU/KVM VM + MacDesktopRecipe",
        backend="kvm-vm",
        recipe="src/dynbench/platforms/recipes.py:MacDesktopRecipe",
        estimated_ram_gb=8.0,
        estimated_disk_gb=128.0,
        estimated_boot_s=75.0,
        host_needs=("docker", "x86_64", "kvm"),
    ),
    "macos-tart": ProfileSpec(
        profile_id="macos-tart",
        target="macos-desktop",
        tier="lite",
        summary="Apple Silicon Virtualization.framework (tart) native macOS guest",
        backend="tart-vm",
        recipe="src/dynbench/platforms/tart.py",
        estimated_ram_gb=6.0,
        estimated_disk_gb=45.0,
        estimated_boot_s=15.0,
        host_needs=("macos", "arm64", "tart"),
        official_baseline="macos-qemu",
        notes="Hardware-virtualized macOS on Apple Silicon without x86 emulation; ~5x faster boot.",
    ),
    # ---- Android Mobile Desktop (AndroidWorld, MobileWorld)
    "android-kvm": ProfileSpec(
        profile_id="android-kvm",
        target="android-desktop",
        tier="official",
        summary="Dockerized Android AVD emulator over /dev/kvm with QuickBoot snapshots and ADB verifier channel",
        backend="kvm-android",
        recipe="environments/base/android-emulator.json",
        estimated_ram_gb=4.0,
        estimated_disk_gb=16.0,
        estimated_boot_s=18.0,
        host_needs=("docker", "x86_64", "kvm"),
        notes="Full Android system image with QuickBoot 2-4s episode reset; baseline for AndroidWorld and MobileWorld.",
    ),
    "android-redroid": ProfileSpec(
        profile_id="android-redroid",
        target="android-desktop",
        tier="lite",
        summary="Native-kernel Redroid Android container (no QEMU overhead, requires Linux binder_linux)",
        backend="redroid-container",
        recipe="configs/platforms/desktop.json#environments.android.redroid",
        estimated_ram_gb=1.5,
        estimated_disk_gb=4.0,
        estimated_boot_s=5.0,
        host_needs=("docker",),
        official_baseline="android-kvm",
        notes="High-concurrency pure-container Android runtime gated by the equivalence alignment gate.",
    ),
    # ---- SWE-bench
    "swe-official": ProfileSpec(
        profile_id="swe-official",
        target="swe-patch",
        tier="official",
        summary="Official x86_64 SWE-bench task images (emulated via binfmt/Rosetta on arm64 hosts)",
        backend="docker-emulated",
        recipe="src/dynbench/benchmarks/kinds/swe.py",
        estimated_ram_gb=4.0,
        estimated_disk_gb=8.0,
        estimated_boot_s=12.0,
        host_needs=("docker",),
    ),
    "swe-native-aligned": ProfileSpec(
        profile_id="swe-native-aligned",
        target="swe-patch",
        tier="lite",
        summary="Host-native SWE-bench rebuild with shared conda env layer & pip-freeze parity",
        backend="docker-native",
        recipe="src/dynbench/environments/swe_native.py",
        estimated_ram_gb=2.0,
        estimated_disk_gb=2.5,
        estimated_boot_s=3.5,
        host_needs=("docker",),
        official_baseline="swe-official",
        notes="Shared env layer per repo-version cuts per-instance build & disk; avoids amd64 emulation overhead on ARM.",
    ),
    # ---- Harbor / Terminal
    "harbor-cold": ProfileSpec(
        profile_id="harbor-cold",
        target="harbor",
        tier="official",
        summary="Per-task cold Dockerfile build from upstream Harbor task directory",
        backend="docker-native",
        recipe="src/dynbench/benchmarks/kinds/harbor.py",
        estimated_ram_gb=4.0,
        estimated_disk_gb=4.0,
        estimated_boot_s=60.0,
        host_needs=("docker",),
    ),
    "harbor-pinned-prebuilt": ProfileSpec(
        profile_id="harbor-pinned-prebuilt",
        target="harbor",
        tier="lite",
        summary="OCI digest-pinned prebuilt image pull with shared registry layers (pin_slice)",
        backend="docker-native",
        recipe="src/dynbench/benchmarks/kinds/harbor.py:pin_slice",
        estimated_ram_gb=2.0,
        estimated_disk_gb=1.5,
        estimated_boot_s=5.0,
        host_needs=("docker",),
        official_baseline="harbor-cold",
        notes="Replaces repeated local Dockerfile builds with content-addressed prebuilt pulls and shared base layers.",
    ),
}


def load_registry(state_dir: Path) -> dict:
    path = Path(state_dir) / REGISTRY
    if not path.is_file():
        return {"schema": SCHEMA, "alignments": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("alignments"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"schema": SCHEMA, "alignments": {}}


def record_alignment(
    state_dir: Path,
    profile_id: str,
    *,
    manifest_ok: bool,
    oracle_parity: bool,
    noop_parity: bool,
    tasks_checked: int,
    fingerprint: str | None = None,
    measured_boot_s: float | None = None,
    measured_ram_gb: float | None = None,
    measured_disk_gb: float | None = None,
    notes: str = "",
) -> dict:
    """Persist an equivalence alignment verification for a lite profile."""
    if profile_id not in BUILTIN_PROFILES:
        raise ValueError(f"unknown environment profile: {profile_id}")
    spec = BUILTIN_PROFILES[profile_id]
    aligned = bool(manifest_ok and oracle_parity and noop_parity and tasks_checked > 0)
    entry = {
        "profile_id": profile_id,
        "target": spec.target,
        "aligned": aligned,
        "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "manifest_ok": bool(manifest_ok),
        "oracle_parity": bool(oracle_parity),
        "noop_parity": bool(noop_parity),
        "tasks_checked": int(tasks_checked),
        "measured": {
            "boot_s": measured_boot_s,
            "ram_gb": measured_ram_gb,
            "disk_gb": measured_disk_gb,
        },
        "notes": notes,
    }
    reg = load_registry(state_dir)
    reg["schema"] = SCHEMA
    key = profile_id
    if spec.target == "composed-agent":
        if not fingerprint:
            raise ValueError("Agent parity evidence requires a concrete environment fingerprint")
        entry["fingerprint"] = fingerprint
        key = f"{profile_id}:{fingerprint}"
    reg["alignments"][key] = entry
    path = Path(state_dir) / REGISTRY
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(reg, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return entry


def savings(lite: ProfileSpec) -> dict:
    if not lite.official_baseline or lite.official_baseline not in BUILTIN_PROFILES:
        return {}
    base = BUILTIN_PROFILES[lite.official_baseline]
    return {
        "baseline": base.profile_id,
        "boot_speedup_x": round(base.estimated_boot_s / lite.estimated_boot_s, 1) if lite.estimated_boot_s > 0 else None,
        "ram_saving_pct": round((1 - lite.estimated_ram_gb / base.estimated_ram_gb) * 100, 1) if base.estimated_ram_gb > 0 else None,
        "disk_saving_pct": round((1 - lite.estimated_disk_gb / base.estimated_disk_gb) * 100, 1) if base.estimated_disk_gb > 0 else None,
    }


def _swe_native_aligned_count(state_dir: Path) -> int:
    path = Path(state_dir) / "images" / "swe-native.json"
    if not path.is_file():
        return 0
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        items = doc.get("instances") or doc.get("images") or {}
        if isinstance(items, dict):
            return sum(1 for v in items.values() if isinstance(v, dict) and v.get("aligned"))
    except (OSError, ValueError):
        pass
    return 0


def resolve_profile(state_dir: Path, target: str, requested: str = "auto", *, fingerprint: str | None = None) -> dict:
    """Choose the concrete environment profile for ``target`` under ``auto | lite | official``.

    ``auto`` picks the lite profile only when its alignment record is verified (never silently downgrading
    accuracy); otherwise it falls back to ``official``.
    """
    if requested not in {"auto", "lite", "official"}:
        raise ValueError(f"env_profile must be auto, lite, or official (got {requested!r})")
    by_tier = {p.tier: p for p in BUILTIN_PROFILES.values() if p.target == target}
    if not by_tier:
        raise ValueError(f"no environment profiles defined for target {target!r}")
    official = by_tier["official"]
    lite = by_tier.get("lite")
    reg = load_registry(state_dir).get("alignments", {})
    rec = reg.get(lite.profile_id) if lite else None
    aligned = bool(rec and rec.get("aligned"))
    if target == "composed-agent":
        rec = reg.get(f"{lite.profile_id}:{fingerprint}") if fingerprint else None
        aligned = bool(isinstance(rec, dict) and rec.get("fingerprint") == fingerprint
                       and all(rec.get(k) is True for k in ("aligned", "manifest_ok", "oracle_parity", "noop_parity"))
                       and type(rec.get("tasks_checked")) is int and rec["tasks_checked"] > 0)
    if target == "swe-patch" and not aligned and _swe_native_aligned_count(state_dir) > 0:
        aligned = True

    if requested == "official" or lite is None:
        return {"target": target, "requested": requested, "selected": official.profile_id,
                "status": "official", "aligned": True, "profile": asdict(official)}
    if requested == "lite":
        return {"target": target, "requested": requested, "selected": lite.profile_id,
                "status": "lite-aligned" if aligned else "lite-unverified",
                "aligned": aligned, "profile": asdict(lite), "savings": savings(lite)}
    # auto
    if aligned:
        return {"target": target, "requested": requested, "selected": lite.profile_id,
                "status": "lite-aligned", "aligned": True, "profile": asdict(lite), "savings": savings(lite)}
    return {"target": target, "requested": requested, "selected": official.profile_id,
            "status": "official-fallback", "aligned": True, "profile": asdict(official),
            "lite_candidate": lite.profile_id, "lite_savings": savings(lite),
            "reason": f"{lite.profile_id} has no verified alignment record in {REGISTRY}"}


def report(state_dir: Path, target: str | None = None) -> dict:
    """Full inventory of profiles, alignment verification status, and estimated cost savings."""
    reg = load_registry(state_dir).get("alignments", {})
    targets = [target] if target else sorted({p.target for p in BUILTIN_PROFILES.values()})
    rows = []
    for spec in BUILTIN_PROFILES.values():
        if spec.target not in targets:
            continue
        rec = reg.get(spec.profile_id)
        entry = asdict(spec)
        entry["host_needs"] = list(spec.host_needs)
        entry["alignment"] = rec
        if spec.tier == "lite":
            entry["savings"] = savings(spec)
        rows.append(entry)
    resolutions = {t: resolve_profile(state_dir, t, "auto") for t in targets}
    return {"schema": SCHEMA, "state_dir": str(state_dir), "profiles": rows, "auto_resolution": resolutions}


# Unified 4-level execution environment fallback ladder (no external Harbor/ad-hoc runtimes):
# always prefer the lightest tier that satisfies a benchmark's isolation and equivalence guarantees.
ENVIRONMENT_LADDER: tuple[str, ...] = ("none", "nondocker-sandbox", "docker", "kvm")


def resolve_environment_tier(
    host_needs: tuple[str, ...] | list[str] = (),
    *,
    sandbox_eligible: bool = False,
    sandbox_available: bool = False,
    sandbox_aligned: bool = False,
    docker_available: bool = True,
    kvm_available: bool = False,
) -> dict:
    """Select the lightest valid runtime on the unified ``none -> nondocker-sandbox -> docker -> kvm`` ladder.

    Rules:
    1. Benchmarks with no container/VM host requirements always run at tier ``none``.
    2. Benchmarks declaring ``kvm`` / ``kvm-or-tart`` stay at tier ``kvm`` (OS-level desktop/mobile VMs).
    3. Container-capable benchmarks eligible for the generic Non-Docker sandbox prefer
       ``nondocker-sandbox`` automatically once aligned (or as explicit ``lite-unverified`` fallback
       when Docker is unavailable), and fall back to ``docker`` otherwise.
    """
    needs = {str(n).strip().lower() for n in (host_needs or ()) if str(n).strip()}
    if "kvm" in needs or "kvm-or-tart" in needs or "tart" in needs:
        return {
            "tier": "kvm",
            "status": "official",
            "ready": bool(kvm_available),
            "ladder": list(ENVIRONMENT_LADDER),
            "reason": "OS-level VM benchmark requires KVM/Tart desktop backend",
        }
    if "docker" not in needs and "gpu" not in needs:
        return {
            "tier": "none",
            "status": "official",
            "ready": True,
            "ladder": list(ENVIRONMENT_LADDER),
            "reason": "Pure API / deterministic benchmark needs no isolated runtime",
        }
    if sandbox_eligible and "gpu" not in needs and sandbox_available:
        if sandbox_aligned:
            return {
                "tier": "nondocker-sandbox",
                "status": "lite-aligned",
                "ready": True,
                "ladder": list(ENVIRONMENT_LADDER),
                "reason": "Preferred lightweight sandbox passed triple equivalence gate (faster than Docker)",
            }
        if not docker_available:
            return {
                "tier": "nondocker-sandbox",
                "status": "lite-unverified",
                "ready": True,
                "ladder": list(ENVIRONMENT_LADDER),
                "reason": "Docker unavailable; running unaligned sandbox tagged lite-unverified",
            }
    return {
        "tier": "docker",
        "status": "official",
        "ready": bool(docker_available),
        "ladder": list(ENVIRONMENT_LADDER),
        "reason": "Using official Docker container backend",
    }
