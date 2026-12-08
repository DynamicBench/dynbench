"""Unit and equivalence tests for QMP snapshot fast-restore and WarmVMPool."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from dynbench.platforms.environments import (
    DesktopEnvironment,
    EnvironmentError_,
    LinuxVM,
    WarmVMPool,
    _parse_qmp_snapshot_tags,
)
from dynbench.platforms.guest import CommandResult
from dynbench.platforms.layers import DiskChain, LayerSpec, QemuImg
from dynbench.platforms.qmp import QMPError

DIGEST = "sha256:" + "a" * 64


def _make_base_chain(tmp_path: Path, *, use_real_qemu_img: bool = False) -> tuple[DiskChain, Path]:
    layer_dir = tmp_path / "layers" / "linux-base"
    layer_dir.mkdir(parents=True)
    disk = layer_dir / "disk.qcow2"
    if use_real_qemu_img and shutil.which("qemu-img"):
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(disk), "16M"], check=True)
        qimg = QemuImg()
    else:
        disk.write_bytes(b"fake-qcow2-bytes")

        def fake_qemu_img(cmd):
            if "info" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"virtual-size": 16 * 1024 * 1024, "snapshots": []}), stderr=""
                )
            if "create" in cmd:
                Path(cmd[-2]).write_bytes(b"overlay")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(f"unexpected qemu-img cmd: {cmd}")

        qimg = QemuImg(runner=fake_qemu_img)

    sha = "b" * 64
    manifest = {"schema": "dynbench-disk-layer/v1", "name": "linux-base", "os": "linux", "kind": "base",
                "sha256": sha, "bytes": disk.stat().st_size}
    (layer_dir / "layer.json").write_text(json.dumps(manifest), encoding="utf-8")
    os.chmod(disk, 0o444)
    layer = LayerSpec(name="linux-base", os="linux", kind="base", directory=str(layer_dir), sha256=sha)
    return DiskChain({"linux-base": layer}, qemu_img=qimg), tmp_path / "runs"


class _FakeQMP:
    def __init__(self, *, snapshots_output: str = "", load_error: str | None = None, save_error: str | None = None):
        self.snapshots_output = snapshots_output
        self.load_error = load_error
        self.save_error = save_error
        self.calls: list[tuple[str, str]] = []
        self.closed = False

    def list_snapshots(self) -> str:
        self.calls.append(("list", ""))
        return self.snapshots_output

    def save_snapshot(self, tag: str) -> str:
        self.calls.append(("save", tag))
        if self.save_error:
            raise QMPError(self.save_error)
        self.snapshots_output += f"\n1 {tag} 128 MiB 2026-12-08 00:00:00 00:00:10.000\n"
        return ""

    def load_snapshot(self, tag: str) -> str:
        self.calls.append(("load", tag))
        if self.load_error:
            raise QMPError(self.load_error)
        return ""

    def close(self) -> None:
        self.closed = True


class _FakeGuest:
    def __init__(self, *, ready_after: int = 0, desktop_ok: bool = True):
        self.ready_calls = 0
        self.ready_after = ready_after
        self.desktop_ok = desktop_ok
        self.commands: list[str] = []

    def ready(self) -> bool:
        self.ready_calls += 1
        return self.ready_calls > self.ready_after

    def run(self, command: str, timeout: int = 60) -> CommandResult:
        self.commands.append(command)
        if "pgrep" in command and not self.desktop_ok:
            return CommandResult(1, "", "not ready")
        return CommandResult(0, "Linux 6.8\n", "")

    def describe(self) -> dict:
        return {"kind": "http", "endpoint": "127.0.0.1:15000"}


def _make_docker_mock(run_root: Path):
    def fake_docker(cmd):
        if cmd[:2] == ["docker", "run"]:
            # Create qmp.sock in the bind-mounted ctl dir.
            for idx, arg in enumerate(cmd):
                if arg == "-v" and cmd[idx + 1].endswith(":/dynbench"):
                    ctl_host = Path(cmd[idx + 1].split(":", 1)[0])
                    (ctl_host / "qmp.sock").write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="cid-12345\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="sha256:imgid\n", stderr="")
        if cmd[:2] == ["docker", "version"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"Version": "27.0"}), stderr="")
        if cmd[:2] == ["docker", "context"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="default\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return fake_docker


def test_parse_qmp_snapshot_tags_exact_tokens():
    output = """
    List of snapshots present on all disks:
    ID        TAG               VM SIZE                DATE     VM CLOCK     ICOUNT
    --        desktop-ready     1.2 GiB 2026-12-08 14:30:01  00:00:42.123
    1         base_snap         900 MiB 2026-12-08 14:25:00  00:00:12.000
    """
    tags = _parse_qmp_snapshot_tags(output)
    assert tags == {"desktop-ready", "base_snap"}
    assert "ready" not in tags
    assert _parse_qmp_snapshot_tags("There is no snapshot available.\n") == set()


def test_qemu_vm_fast_restore_succeeds_and_skips_cold_boot(tmp_path: Path):
    chain, run_root = _make_base_chain(tmp_path, use_real_qemu_img=True)
    snap_table = "ID TAG VM SIZE DATE VM CLOCK\n-- desktop-ready 512 MiB 2026-12-08 14:00:00 00:00:20\n"
    fake_qmp = _FakeQMP(snapshots_output=snap_table)
    fake_guest = _FakeGuest(ready_after=0)

    vm = LinuxVM(
        name="linux-fast",
        image=f"happysixd/osworld-docker@{DIGEST}",
        top_layer="linux-base",
        chain=chain,
        run_root=str(run_root),
        docker=_make_docker_mock(run_root),
        sleep=lambda _: None,
        qmp_factory=lambda _: fake_qmp,
        options={"fast_restore_snapshot": "desktop-ready"},
    )
    vm.make_guest = lambda: fake_guest  # type: ignore[method-assign]
    ev = vm.start("fast1")
    try:
        assert ev["snapshot_restore"]["attempted"] is True
        assert ev["snapshot_restore"]["restored"] is True
        assert ev["snapshot_restore"]["tag"] == "desktop-ready"
        assert ev["snapshot_restore"]["fallback"] is None
        assert ("load", "desktop-ready") in fake_qmp.calls
        assert vm.has_snapshot("desktop-ready") is True
        # ensure_ready_snapshot is a no-op when snapshot already exists.
        ensured = vm.ensure_ready_snapshot("desktop-ready")
        assert ensured["created"] is False
    finally:
        vm.stop()


def test_qemu_vm_fast_restore_falls_back_transparently_on_missing_or_corrupt_snapshot(tmp_path: Path):
    chain, run_root = _make_base_chain(tmp_path)

    # Case 1: snapshot missing -> fallback to cold boot + optional save_ready_snapshot.
    qmp_missing = _FakeQMP(snapshots_output="There is no snapshot available.\n")
    guest1 = _FakeGuest(ready_after=1)
    vm1 = LinuxVM(
        name="linux-missing",
        image=f"happysixd/osworld-docker@{DIGEST}",
        top_layer="linux-base",
        chain=chain,
        run_root=str(run_root),
        docker=_make_docker_mock(run_root),
        sleep=lambda _: None,
        qmp_factory=lambda _: qmp_missing,
        options={"fast_restore_snapshot": True, "save_ready_snapshot": True},
    )
    vm1.make_guest = lambda: guest1  # type: ignore[method-assign]
    ev1 = vm1.start("miss1")
    try:
        assert ev1["snapshot_restore"]["restored"] is False
        assert ev1["snapshot_restore"]["fallback"] == "cold_boot"
        assert ev1["snapshot_restore"]["reason"] == "snapshot_not_found"
        assert ev1["snapshot_saved"]["saved"] is True
        assert ev1["snapshot_saved"]["tag"] == "desktop-ready"
        assert guest1.ready_calls == 2
    finally:
        vm1.stop()

    # Case 2: snapshot listed, but loadvm raises QMPError (corrupt) -> fallback to cold boot cleanly.
    qmp_corrupt = _FakeQMP(
        snapshots_output="ID TAG VM SIZE\n1 desktop-ready 512 MiB\n",
        load_error="Error while loading VM state: corrupt stream",
    )
    guest2 = _FakeGuest(ready_after=0)
    vm2 = LinuxVM(
        name="linux-corrupt",
        image=f"happysixd/osworld-docker@{DIGEST}",
        top_layer="linux-base",
        chain=chain,
        run_root=str(run_root),
        docker=_make_docker_mock(run_root),
        sleep=lambda _: None,
        qmp_factory=lambda _: qmp_corrupt,
        options={"fast_restore_snapshot": "desktop-ready"},
    )
    vm2.make_guest = lambda: guest2  # type: ignore[method-assign]
    ev2 = vm2.start("corrupt1")
    try:
        assert ev2["snapshot_restore"]["restored"] is False
        assert ev2["snapshot_restore"]["fallback"] == "cold_boot"
        assert "corrupt" in ev2["snapshot_restore"]["reason"]
    finally:
        vm2.stop()


class _MockDesktopVM(DesktopEnvironment):
    os_name = "linux"

    def __init__(self, boot_s: float = 0.05, *, fail_boot: bool = False, die_after_boot: bool = False,
                 boot_gate: threading.Event | None = None):
        self.boot_s = boot_s
        self.fail_boot = fail_boot
        self.die_after_boot = die_after_boot
        self.boot_gate = boot_gate
        self.run_id: str | None = None
        self.container: str | None = None
        self.stopped = False
        self.stop_count = 0
        self.episode_dirty = False
        self._guest = _FakeGuest()

    def start(self, run_id: str) -> dict:
        self.run_id = run_id
        self.container = f"mock-vm-{run_id}"
        if self.boot_gate is not None:
            self.boot_gate.wait(timeout=5.0)
        elif self.boot_s > 0:
            time.sleep(self.boot_s)
        if self.fail_boot:
            raise EnvironmentError_("simulated boot failure")
        return {"container_id": self.container, "boot_to_ready_s": self.boot_s}

    def _assert_running(self) -> None:
        if self.die_after_boot:
            raise EnvironmentError_("vm died while idle")

    def stop(self) -> dict:
        self.stopped = True
        self.stop_count += 1
        self.container = None
        return {"container_removed": True, "run_dir_removed": True}


def test_warm_vm_pool_preboots_fresh_cow_per_task_and_zero_leaks():
    created: list[_MockDesktopVM] = []
    lock = threading.Lock()

    def factory():
        vm = _MockDesktopVM(boot_s=0.06)
        with lock:
            created.append(vm)
        return vm

    seen_run_ids: list[str] = []
    with WarmVMPool(factory, max_warm=1, run_id_prefix="ep", max_total_starts=3) as pool:
        pool.warmup(1)
        # Task 1: waits for initial warmup, triggers background pre-boot of VM 2.
        with pool.checkout(timeout=5.0) as (vm1, ev1):
            assert vm1.episode_dirty is False
            vm1.episode_dirty = True
            seen_run_ids.append(ev1["warm_run_id"])
            # Simulate episode duration longer than VM 2 boot time.
            time.sleep(0.12)
        assert vm1.stopped is True

        # Task 2: instant warm hit (VM 2 already booted while Task 1 ran!), triggers VM 3.
        with pool.checkout(timeout=5.0) as (vm2, ev2):
            assert vm2 is not vm1
            assert vm2.episode_dirty is False
            assert ev2["warm_pool_hit"] is True
            assert ev2["warm_wait_s"] < 0.05
            seen_run_ids.append(ev2["warm_run_id"])
            time.sleep(0.12)
        assert vm2.stopped is True

        # Task 3: instant warm hit (VM 3); max_total_starts=3 prevents wasted 4th pre-boot!
        with pool.checkout(timeout=5.0) as (vm3, ev3):
            assert ev3["warm_pool_hit"] is True
            seen_run_ids.append(ev3["warm_run_id"])
        assert vm3.stopped is True

        stats = pool.stats()
        assert stats["started"] == 3
        assert stats["hits"] == 2
        assert stats["checked_out"] == 0

    assert len(created) == 3
    assert len(set(seen_run_ids)) == 3
    # Zero leftover containers: every created VM was stopped cleanly.
    assert all(vm.stopped and vm.container is None for vm in created)


def test_warm_vm_pool_evicts_unhealthy_and_stops_inflight_on_close():
    # Part A: unhealthy ready VM is evicted & stopped, replaced with healthy VM.
    seq = {"i": 0}
    created: list[_MockDesktopVM] = []

    def factory_unhealthy_first():
        seq["i"] += 1
        vm = _MockDesktopVM(boot_s=0.01, die_after_boot=(seq["i"] == 1))
        created.append(vm)
        return vm

    with WarmVMPool(factory_unhealthy_first, max_warm=1, max_total_starts=2) as pool:
        pool.warmup(1)
        time.sleep(0.05)
        with pool.checkout(timeout=5.0) as (vm, _ev):
            assert vm is created[1]
            assert created[0].stopped is True
        assert pool.stats()["evicted_unhealthy"] == 1
    assert all(vm.stopped for vm in created)

    # Part B: close() stops ready, checked-out, AND in-flight VMs with zero leftovers.
    gate = threading.Event()
    inflight_vms: list[_MockDesktopVM] = []

    def factory_gated():
        idx = len(inflight_vms)
        vm = _MockDesktopVM(boot_s=0.01, boot_gate=(gate if idx >= 1 else None))
        inflight_vms.append(vm)
        return vm

    pool = WarmVMPool(factory_gated, max_warm=1)
    vm_checked_out, _ = pool.acquire(timeout=5.0)  # triggers VM #2 blocked on gate
    time.sleep(0.04)  # let VM #2 enter start()
    # Unblock gate right after close starts so in-flight worker completes while closed=True.
    closer = threading.Thread(target=lambda: (time.sleep(0.03), gate.set()))
    closer.start()
    summary = pool.close(join_timeout=5.0)
    closer.join(timeout=2.0)

    assert summary["stopped_checked_out"] == 1
    assert summary["stopped_inflight"] == 1
    assert len(inflight_vms) == 2
    assert all(vm.stopped and vm.container is None for vm in inflight_vms)


def test_warm_vm_pool_aborts_inflight_qemu_vm_promptly(tmp_path: Path):
    """Closing WarmVMPool while a QemuDockerVM is mid-boot aborts via _abort_event and leaves zero leftovers."""
    chain, run_root = _make_base_chain(tmp_path)
    created: list[LinuxVM] = []
    removed_containers: list[str] = []
    lock = threading.Lock()
    entered_guest_poll = threading.Event()

    base_docker = _make_docker_mock(run_root)

    def tracking_docker(cmd):
        if cmd[:2] == ["docker", "rm"]:
            with lock:
                removed_containers.append(cmd[-1])
        return base_docker(cmd)

    class _SlowGuest(_FakeGuest):
        def ready(self) -> bool:
            entered_guest_poll.set()
            return False

    def vm_factory():
        vm = LinuxVM(
            name="linux-abort",
            image=f"happysixd/osworld-docker@{DIGEST}",
            top_layer="linux-base",
            chain=chain,
            run_root=str(run_root),
            docker=tracking_docker,
            boot_timeout=60,
            qmp_factory=lambda _: _FakeQMP(),
        )
        vm.make_guest = lambda: _SlowGuest()  # type: ignore[method-assign]
        with lock:
            created.append(vm)
        return vm

    pool = WarmVMPool(vm_factory, max_warm=1, run_id_prefix="w-ab")
    pool.warmup(1)
    assert entered_guest_poll.wait(timeout=3.0), "VM did not reach guest polling loop"

    t0 = time.monotonic()
    summary = pool.close(join_timeout=5.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 2.0, f"expected prompt abort on close(), took {elapsed:.2f}s"
    assert summary["stopped_inflight"] == 1
    assert len(created) == 1
    assert created[0].container is None
    assert removed_containers == ["cid-12345"]
    assert not any(run_root.iterdir()) if run_root.exists() else True


def test_desktop_kind_warm_pool_wiring_and_keying(tmp_path: Path, monkeypatch):
    """End-to-end DesktopTask wiring: env/opt config, pool keying, warm hit on ep 2, zero leftovers."""
    from dynbench.benchmarks.base import RunContext
    from dynbench.benchmarks.kinds.desktop import DesktopTask
    from dynbench.platforms.environments import WarmVMPoolRegistry, warm_vm_pool_key

    chain, run_root = _make_base_chain(tmp_path)
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    for tid in ("t1", "t2"):
        (tasks_dir / f"{tid}.json").write_text(
            json.dumps({
                "id": tid,
                "instruction": f"complete {tid}",
                "source": "synthetic",
                "setup": ["echo setup"],
                "check": {"command": "cat /tmp/flag", "expect_stdout": "DONE"},
            }),
            encoding="utf-8",
        )

    desktop_cfg = {
        "schema": "dynbench-desktop-platform/v1",
        "run_root": str(run_root),
        "runtimes": {"osworld-qemu": {"image": f"happysixd/osworld-docker@{DIGEST}"}},
        "layers": {
            "linux-base": {
                "os": "linux",
                "kind": "base",
                "directory": str(tmp_path / "layers" / "linux-base"),
            }
        },
        "environments": {
            "linux": {
                "os": "linux",
                "backends": ["vm"],
                "runtime": "osworld-qemu",
                "default_layer": "linux-base",
                "resources": {"cpus": 2, "ram_gb": 4, "disk_gb": 16},
                "boot_timeout": 60,
                "options": {"runtime_env_extra": {"USER_PORTS": "5000,9222"}},
            }
        },
        "adapters": {
            "ported-linux": {
                "kind": "ported",
                "os": "linux",
                "required_layer": "linux-base",
                "task_root": str(tasks_dir),
                "tasks": ["t1.json", "t2.json"],
                "oracle": {
                    "t1.json": ["echo DONE > /tmp/flag"],
                    "t2.json": ["echo DONE > /tmp/flag"],
                },
            }
        },
    }
    cfg_path = tmp_path / "desktop.json"
    cfg_path.write_text(json.dumps(desktop_cfg), encoding="utf-8")

    entry = {
        "benchmark_id": "synthetic-desktop-warm",
        "task_kind": "desktop",
        "provenance": "synthetic",
        "desktop_config": "desktop.json",
        "adapter": "ported-linux",
        "environment": "linux",
    }

    # Verify warm_vm_pool_key distinguishes runtime_env_extra and top_layer.
    vm_a = LinuxVM(
        name="a",
        image=f"happysixd/osworld-docker@{DIGEST}",
        top_layer="linux-base",
        chain=chain,
        run_root=str(run_root),
        options={"runtime_env_extra": {"B": "2", "A": "1"}},
    )
    vm_b = LinuxVM(
        name="b",
        image=f"happysixd/osworld-docker@{DIGEST}",
        top_layer="linux-base",
        chain=chain,
        run_root=str(run_root),
        options={"runtime_env_extra": {"A": "1", "B": "2"}},
    )
    vm_c = LinuxVM(
        name="c",
        image=f"happysixd/osworld-docker@{DIGEST}",
        top_layer="linux-base",
        chain=chain,
        run_root=str(run_root),
        options={"runtime_env_extra": {"A": "9"}},
    )
    assert warm_vm_pool_key(vm_a) == warm_vm_pool_key(vm_b)
    assert warm_vm_pool_key(vm_a) != warm_vm_pool_key(vm_c)

    # Verify _warm_pool_config env var parsing and safe max_warm capping.
    monkeypatch.setenv("DYNBENCH_KVM_WARM_POOL", "1")
    monkeypatch.delenv("DYNBENCH_KVM_MAX_WARM", raising=False)
    ctx_cfg = RunContext(tmp_path, tmp_path / ".local")
    enabled, max_warm, ext = DesktopTask._warm_pool_config(ctx_cfg)
    assert (enabled, max_warm, ext) == (True, 1, None)

    monkeypatch.setenv("DYNBENCH_KVM_MAX_WARM", "99")
    assert DesktopTask._warm_pool_config(ctx_cfg)[1] == 4
    monkeypatch.setenv("DYNBENCH_KVM_MAX_WARM", "1")
    ctx_cfg.options["kvm_max_warm"] = 3
    assert DesktopTask._warm_pool_config(ctx_cfg)[1] == 1

    # End-to-end controls() run with mocked LinuxVM behind environment_from_config.
    created_vms: list[LinuxVM] = []
    cid_seq = {"n": 0}
    lock = threading.Lock()
    active_containers: set[str] = set()

    def fake_docker(cmd):
        if cmd[:2] == ["docker", "run"]:
            for idx, arg in enumerate(cmd):
                if arg == "-v" and cmd[idx + 1].endswith(":/dynbench"):
                    ctl_host = Path(cmd[idx + 1].split(":", 1)[0])
                    (ctl_host / "qmp.sock").write_text("", encoding="utf-8")
            with lock:
                cid_seq["n"] += 1
                cid = f"cid-warm-{cid_seq['n']}"
                active_containers.add(cid)
            return subprocess.CompletedProcess(cmd, 0, stdout=cid + "\n", stderr="")
        if cmd[:2] == ["docker", "rm"]:
            with lock:
                active_containers.discard(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            cid = cmd[-1]
            running = "true" if cid in active_containers else "false"
            return subprocess.CompletedProcess(cmd, 0, stdout=running + "\n", stderr="")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="sha256:imgid\n", stderr="")
        if cmd[:2] == ["docker", "version"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"Version": "27.0"}), stderr="")
        if cmd[:2] == ["docker", "context"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="default\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    class _StatefulGuest(_FakeGuest):
        """Per-VM state: proves oracle writes on VM 1 never leak to VM 2."""
        def __init__(self):
            super().__init__()
            self.flag = "EMPTY"

        def run(self, command: str, timeout: int = 60) -> CommandResult:
            if "echo DONE > /tmp/flag" in command:
                self.flag = "DONE"
                return CommandResult(0, "", "")
            if "cat /tmp/flag" in command:
                return CommandResult(0, self.flag + "\n", "")
            return CommandResult(0, "Linux 6.8\n", "")

    def fake_env_from_config(config, env_name, **overrides):
        vm = LinuxVM(
            name=env_name,
            image=f"happysixd/osworld-docker@{DIGEST}",
            top_layer="linux-base",
            chain=chain,
            run_root=str(run_root),
            docker=fake_docker,
            sleep=lambda _: None,
            qmp_factory=lambda _: _FakeQMP(),
            options=config["environments"][env_name].get("options", {}),
        )
        guest = _StatefulGuest()
        vm.make_guest = lambda g=guest: g  # type: ignore[method-assign]
        with lock:
            created_vms.append(vm)
        return vm

    monkeypatch.setattr("dynbench.platforms.environments.environment_from_config", fake_env_from_config)
    monkeypatch.setenv("DYNBENCH_KVM_WARM_POOL", "1")
    monkeypatch.setenv("DYNBENCH_KVM_MAX_WARM", "1")

    kind = DesktopTask()
    ctx = RunContext(tmp_path, tmp_path / ".local")
    records = kind.load(tmp_path, entry, limit=2)
    rows = kind.controls(ctx, entry, records)

    # 2 tasks x (negative_control + oracle) = 4 control rows, all passing!
    assert len(rows) == 4
    assert all(r["ok"] is True for r in rows), rows
    # Negative controls must fail (clean CoW VM), oracles must pass.
    assert [r["observed_pass"] for r in rows] == [False, True, False, True]
    # Every episode ran on a distinct fresh CoW VM container & warm_run_id.
    cids = [r["environment"]["container_id"] for r in rows]
    warm_ids = [r["environment"]["warm_run_id"] for r in rows]
    assert len(set(cids)) == 4
    assert len(set(warm_ids)) == 4
    # At least one subsequent episode was a warm pool hit (VM pre-booted during previous episode).
    assert any(r["environment"].get("warm_pool_hit") for r in rows[1:])
    # Zero leftover containers and zero leftover run dirs after controls() closes the pool!
    assert active_containers == set()
    assert not list(run_root.iterdir()) if run_root.exists() else True
    # Run-scoped pool registry was cleaned up from ctx._cache.
    assert "_desktop_warm_vm_pools" not in ctx._cache
    assert isinstance(WarmVMPoolRegistry(), WarmVMPoolRegistry)


def test_multi_kvm_concurrent_grade_jobs_2_no_port_or_dir_collisions(tmp_path: Path):
    """Two concurrent KVM episodes (--grade-jobs 2) allocate distinct container names, ports, and run dirs."""
    from concurrent.futures import ThreadPoolExecutor
    from dynbench.benchmarks.base import RunContext
    from dynbench.benchmarks.kinds.desktop import DesktopTask

    chain, run_root = _make_base_chain(tmp_path)
    lock = threading.Lock()
    started_containers: list[tuple[str, str]] = []  # (name, cid)
    active_containers: set[str] = set()
    published_ports: list[int] = []
    start_barrier = threading.Barrier(2, timeout=5.0)

    def concurrent_docker(cmd):
        if cmd[:2] == ["docker", "run"]:
            cname = cmd[cmd.index("--name") + 1]
            ports_in_cmd = []
            for idx, arg in enumerate(cmd):
                if arg == "-p":
                    host_port = int(cmd[idx + 1].split(":")[1])
                    ports_in_cmd.append(host_port)
                if arg == "-v" and cmd[idx + 1].endswith(":/dynbench"):
                    ctl_host = Path(cmd[idx + 1].split(":", 1)[0])
                    (ctl_host / "qmp.sock").write_text("", encoding="utf-8")
            with lock:
                cid = f"cid-{len(started_containers) + 1}"
                started_containers.append((cname, cid))
                active_containers.add(cid)
                published_ports.extend(ports_in_cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=cid + "\n", stderr="")
        if cmd[:2] == ["docker", "rm"]:
            with lock:
                active_containers.discard(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="sha256:imgid\n", stderr="")
        if cmd[:2] == ["docker", "version"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"Version": "27.0"}), stderr="")
        if cmd[:2] == ["docker", "context"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="default\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def make_vm():
        vm = LinuxVM(
            name="linux-multi",
            image=f"happysixd/osworld-docker@{DIGEST}",
            top_layer="linux-base",
            chain=chain,
            run_root=str(run_root),
            docker=concurrent_docker,
            sleep=lambda _: None,
            qmp_factory=lambda _: _FakeQMP(),
        )
        vm.make_guest = lambda: _FakeGuest()  # type: ignore[method-assign]
        return vm

    # Verify DesktopTask.episode_id stays unique and <= 50 chars even for identical task+model calls.
    ctx = RunContext(tmp_path, tmp_path / ".local")
    dummy_rec = type("R", (), {"relative_path": "os/task1.json"})()
    ep_ids = [DesktopTask.episode_id(ctx, {"benchmark_id": "osworld-linux"}, dummy_rec, "model-a") for _ in range(4)]
    assert len(set(ep_ids)) == 4
    assert all(len(eid) <= 50 for eid in ep_ids)

    # Test concurrent acquire() on WarmVMPool(max_warm=1) with 2 parallel worker threads (--grade-jobs 2)!
    with WarmVMPool(make_vm, max_warm=1, run_id_prefix="w-par") as pool:
        def worker():
            with pool.checkout(timeout=5.0) as (vm, ev):
                # Synchronize both threads while BOTH VMs are simultaneously active!
                start_barrier.wait()
                return (
                    ev["container_id"],
                    ev["warm_run_id"],
                    str(vm.run_dir),
                    dict(vm.ports),
                )

        with ThreadPoolExecutor(max_workers=2) as ex:
            f1 = ex.submit(worker)
            f2 = ex.submit(worker)
            res1 = f1.result(timeout=10.0)
            res2 = f2.result(timeout=10.0)

    assert res1[0] != res2[0]  # distinct container IDs
    assert res1[1] != res2[1]  # distinct warm_run_ids
    assert res1[2] != res2[2]  # distinct run_dirs
    # All host ports across both concurrently active VMs (2 ports each = 4 total) must be strictly distinct!
    active_ports = list(res1[3].values()) + list(res2[3].values())
    assert len(active_ports) == 4
    assert len(set(active_ports)) == 4
    # Distinct container names across all started VMs.
    cnames = [name for name, _ in started_containers]
    assert len(set(cnames)) == len(cnames)
    # Zero leftover containers and run dirs after pool closes.
    assert active_containers == set()
    assert not list(run_root.iterdir()) if run_root.exists() else True
