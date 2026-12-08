"""Unit tests for the unified desktop platform (no VM, no network, no API)."""
import io
import json
import os
import stat
import subprocess
import tempfile
import sys
import unittest
from unittest import mock
import zlib
from pathlib import Path

from dynbench.platforms import actions as A
from dynbench.platforms.adapters import (OSWorldAdapter, PortedTaskAdapter, WAAAdapter, adapter_from_config,
                                           LoadedTask)
from dynbench.platforms.agent import ModelClient, run_episode
from dynbench.platforms.environments import (DesktopEnvironment, LinuxVM, MacOSVM, NetworkPolicy, Resources,
                                               WindowsVM, environment_from_config, load_layers)
from dynbench.platforms.guest import CommandResult, HttpGuest, SshGuest
from dynbench.platforms.layers import DiskChain, LayerError, LayerSpec, QemuImg, finalise_layer
from dynbench.platforms.paths import expand_path, public_path
from dynbench.platforms.qmp import QMPClient, QMPDriver, encode_png, parse_ppm, resize_nearest

ROOT = Path(__file__).resolve().parents[1]
DIGEST = "sha256:" + "a" * 64


class ActionTests(unittest.TestCase):
    def test_parse_click_uses_last_json(self):
        act = A.parse_action('thinking {"x":1} then {"action":"click","x":10,"y":20}', 100, 100)
        self.assertEqual((act.kind, act.x, act.y), ("click", 10, 20))

    def test_parses_nested_and_braced_text(self):
        act = A.parse_action('```json\n{"action":"type","text":"a {b} c","meta":{"k":1}}\n```', 10, 10)
        self.assertEqual((act.kind, act.text), ("type", "a {b} c"))
        with self.assertRaises(A.ActionError):
            A.parse_action('{"action": "click", "x": ', 10, 10)

    def test_triple_click_is_a_pointer_action(self):
        act = A.parse_action('{"action":"triple_click","x":3,"y":4}', 100, 100)
        self.assertEqual((act.kind, act.x, act.y), ("triple_click", 3, 4))
        self.assertIn("triple_click", A.system_prompt("macos", 100, 100))

    def test_rejects_out_of_bounds_and_unknown(self):
        with self.assertRaises(A.ActionError):
            A.parse_action('{"action":"click","x":100,"y":5}', 100, 100)
        with self.assertRaises(A.ActionError):
            A.parse_action('{"action":"shell","cmd":"rm"}', 100, 100)
        with self.assertRaises(A.ActionError):
            A.parse_action("no json", 100, 100)

    def test_raw_qcode_key_names_accepted(self):
        self.assertEqual(A.key_to_qcodes("meta_l+n"), ("meta_l", "n"))
        self.assertEqual(A.key_to_qcodes("shift+meta_l+n"), ("shift", "meta_l", "n"))
        self.assertEqual(A.key_to_qcodes("pgdn"), ("pgdn",))

    def test_keys_are_os_neutral(self):
        self.assertEqual(A.key_to_qcodes("cmd-s"), ("meta_l", "s"))
        self.assertEqual(A.key_to_qcodes("win+r"), ("meta_l", "r"))
        self.assertEqual(A.key_to_qcodes("ctrl-shift-esc"), ("ctrl", "shift", "esc"))
        with self.assertRaises(A.ActionError):
            A.key_to_qcodes("hyper-q")

    def test_typing_us_layout(self):
        self.assertEqual(A.text_to_keystrokes("Hi!"), [("shift", "h"), ("i",), ("shift", "1")])
        with self.assertRaises(A.ActionError):
            A.parse_action('{"action":"type","text":"caf\u00e9"}', 10, 10)

    def test_scroll_amount_clamped(self):
        act = A.parse_action('{"action":"scroll","x":1,"y":1,"amount":99}', 10, 10)
        self.assertEqual(act.amount, 15)

    def test_prompt_mentions_os_shortcut(self):
        self.assertIn("cmd-s", A.system_prompt("macos", 10, 10))
        self.assertIn("ctrl-s", A.system_prompt("windows", 10, 10))


class UnixSocketPathTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "needs /proc/self/fd")
    def test_connects_to_socket_with_overlong_path(self):
        import socket, tempfile, threading
        from dynbench.platforms.qmp import connect_unix
        with tempfile.TemporaryDirectory() as tmp:
            deep = Path(tmp) / ("d" * 60) / ("e" * 60)
            deep.mkdir(parents=True)
            path = str(deep / "qmp.sock")
            self.assertGreater(len(path), 107)
            fd = os.open(str(deep), os.O_RDONLY)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(f"/proc/self/fd/{fd}/qmp.sock")
            os.close(fd)
            server.listen(1)
            threading.Thread(target=lambda: server.accept()[0].close(), daemon=True).start()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connect_unix(client, path)
            client.close()
            server.close()


class ImageTests(unittest.TestCase):
    def test_ppm_resize_png_roundtrip(self):
        pixels = bytes([255, 0, 0] * 4 + [0, 0, 255] * 4)
        w, h, px = parse_ppm(b"P6\n# c\n4 2\n255\n" + pixels)
        self.assertEqual((w, h, px), (4, 2, pixels))
        small = resize_nearest(px, 4, 2, 2, 1)
        self.assertEqual(small, bytes([255, 0, 0] * 2))
        png = encode_png(small, 2, 1)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        idat = png[png.index(b"IDAT") + 4:]
        raw = zlib.decompressobj().decompress(idat)
        self.assertEqual(raw[:7], b"\x00" + bytes([255, 0, 0] * 2))


class FakeQMPFile(io.StringIO):
    def __init__(self):
        super().__init__()
        self.sent = []
        self.replies = [json.dumps({"QMP": {}})]

    def write(self, s):
        self.sent.append(json.loads(s))
        self.replies.append(json.dumps({"return": {}}))
        return len(s)

    def flush(self):
        pass

    def readline(self):
        return self.replies.pop(0) + "\n"


class QMPTests(unittest.TestCase):
    def setUp(self):
        self.f = FakeQMPFile()
        self.client = QMPClient("/x", connector=lambda p: self.f).connect()
        self.driver = QMPDriver(self.client, "/tmp", "/dynbench", sleep=lambda s: None)
        self.driver.screen = (2000, 1000)

    def test_click_scales_to_guest_coordinates(self):
        self.driver.perform(A.Action("click", x=500, y=250), (1000, 500))
        move = [m for m in self.f.sent if m["execute"] == "input-send-event"][0]
        ax = move["arguments"]["events"][0]["data"]["value"]
        self.assertEqual(ax, int(1000 * 32767 / 1999))
        buttons = [m for m in self.f.sent if m["execute"] == "input-send-event"][1:]
        self.assertEqual([b["arguments"]["events"][0]["data"]["down"] for b in buttons], [True, False])

    def test_type_sends_keystrokes(self):
        self.driver.perform(A.Action("type", text="aB"), (10, 10))
        keys = [m["arguments"]["keys"] for m in self.f.sent if m["execute"] == "send-key"]
        self.assertEqual(keys, [[{"type": "qcode", "data": "a"}],
                                [{"type": "qcode", "data": "shift"}, {"type": "qcode", "data": "b"}]])


class FakeQemuImg(QemuImg):
    def __init__(self):
        super().__init__(runner=self._run)
        self.calls = []

    def _run(self, cmd):
        self.calls.append(list(cmd))
        if cmd[1] == "info":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"virtual-size": 1 << 30}), "")
        Path(cmd[-2]).write_bytes(b"overlay")
        return subprocess.CompletedProcess(cmd, 0, "", "")


def make_layers(tmp: Path, finalise=True):
    base = LayerSpec("win-base", "windows", "base", str(tmp / "win-base"))
    adapter = LayerSpec("win-waa", "windows", "adapter", str(tmp / "win-waa"), parent="win-base")
    for layer in (base, adapter):
        layer.disk.parent.mkdir(parents=True)
        layer.disk.write_bytes(layer.name.encode())
        (layer.disk.parent / "aux").mkdir()
        (layer.disk.parent / "aux" / "windows.vars").write_bytes(b"vars")
        if finalise:
            finalise_layer(layer, {"test": True})
    return {"win-base": base, "win-waa": adapter}


class LayerTests(unittest.TestCase):
    def test_spec_validation(self):
        with self.assertRaises(ValueError):
            LayerSpec("Bad Name", "windows", "base", "/x")
        with self.assertRaises(ValueError):
            LayerSpec("a", "windows", "adapter", "/x")
        with self.assertRaises(ValueError):
            LayerSpec("a", "beos", "base", "/x")

    def test_finalise_verify_and_overlay(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            layers = make_layers(tmp)
            manifest = json.loads((tmp / "win-base" / "layer.json").read_text())
            self.assertEqual(manifest["schema"], "dynbench-disk-layer/v1")
            self.assertIn("windows.vars", manifest["aux_sha256"])
            self.assertFalse(layers["win-base"].disk.stat().st_mode & stat.S_IWUSR)
            qi = FakeQemuImg()
            chain = DiskChain(layers, qemu_img=qi)
            self.assertEqual([l.name for l in chain.chain("win-waa")], ["win-base", "win-waa"])
            report = chain.verify("win-waa", full_hash=True)
            self.assertTrue(all(r["hash_verified"] for r in report))
            ov = chain.create_task_overlay("win-waa", tmp / "run", "data.qcow2")
            self.assertEqual(ov["backing"], "/layers/win-waa/disk.qcow2")
            create = qi.calls[-1]
            self.assertIn("-u", create)
            self.assertEqual(create[create.index("-b") + 1], "/layers/win-waa/disk.qcow2")
            with self.assertRaises(LayerError):
                chain.create_task_overlay("win-waa", tmp / "run", "data.qcow2")
            self.assertEqual(chain.mounts("win-waa")[0], (str(tmp / "win-base"), "/layers/win-base", "ro"))

    def test_verify_rejects_writable_unpinned_or_tampered(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            layers = make_layers(tmp, finalise=False)
            chain = DiskChain(layers, qemu_img=FakeQemuImg())
            with self.assertRaises(LayerError):
                chain.verify("win-base")              # not finalised
            finalise_layer(layers["win-base"], {})
            os.chmod(layers["win-base"].disk, 0o644)
            with self.assertRaises(LayerError):
                chain.verify("win-base")              # writable
            layers["win-base"].disk.write_bytes(b"tampered")
            os.chmod(layers["win-base"].disk, 0o444)
            with self.assertRaises(LayerError):
                chain.verify("win-base", full_hash=True)

    def test_cross_os_chain_rejected(self):
        layers = {"b": LayerSpec("b", "linux", "base", "/x"),
                  "a": LayerSpec("a", "windows", "adapter", "/y", parent="b")}
        with self.assertRaises(LayerError):
            DiskChain(layers).chain("a")


class GuestTests(unittest.TestCase):
    def test_http_guest_execute(self):
        seen = {}

        def opener(req, timeout):
            seen["url"], seen["body"] = req.full_url, json.loads(req.data)
            return json.dumps({"status": "success", "output": "ok\n", "error": "", "returncode": 0}).encode()
        res = HttpGuest("10.0.0.2", 5000, opener=opener).run("ver")
        self.assertEqual((res.returncode, res.stdout), (0, "ok\n"))
        self.assertEqual(seen["url"], "http://10.0.0.2:5000/execute")
        self.assertEqual(seen["body"], {"command": "ver", "shell": True})

    def test_ssh_guest_argv_is_key_only(self):
        g = SshGuest("127.0.0.1", 2222, "dynbench", "/k",
                     runner=lambda cmd, t: subprocess.CompletedProcess(cmd, 0, "dynbench-ready\n", ""))
        argv = g.argv("echo hi")
        self.assertIn("BatchMode=yes", argv)
        self.assertEqual(argv[-2:], ["dynbench@127.0.0.1", "echo hi"])
        self.assertTrue(g.ready())


def platform_config(tmp: Path) -> dict:
    return {
        "run_root": str(tmp / "runs"),
        "runtimes": {"w": {"image": "dockurr/windows@" + DIGEST}, "m": {"image": "sickcodes/docker-osx@" + DIGEST},
                     "l": {"image": "happysixd/osworld-docker@" + DIGEST}, "c": {"image": "windowsarena/winarena@" + DIGEST}},
        "layers": {"win-base": {"os": "windows", "kind": "base", "directory": str(tmp / "win-base")},
                   "win-waa": {"os": "windows", "kind": "adapter", "parent": "win-base",
                               "directory": str(tmp / "win-waa")},
                   "mac-base": {"os": "macos", "kind": "base", "directory": str(tmp / "mac-base")}},
        "environments": {"windows": {"os": "windows", "runtime": "w", "default_layer": "win-base",
                                     "resources": {"cpus": 4, "ram_gb": 6, "disk_gb": 48}},
                         "macos": {"os": "macos", "runtime": "m", "default_layer": "mac-base",
                                   "options": {"ssh_key": "/k"}}},
        "adapters": {"waa": {"kind": "waa", "os": "windows", "required_layer": "win-waa", "package_root": "/client",
                             "task_root": str(tmp / "tasks"), "cache_dir": str(tmp / "cache"), "bridge_runtime": "c"},
                     "mac": {"kind": "ported", "os": "macos", "task_root": str(tmp / "tasks")}},
    }


class EnvironmentTests(unittest.TestCase):
    def test_requires_digest_pinned_image_and_matching_os(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            chain = DiskChain(make_layers(tmp), qemu_img=FakeQemuImg())
            with self.assertRaises(ValueError):
                WindowsVM(name="w", image="dockurr/windows:latest", top_layer="win-base", chain=chain, run_root=d)
            with self.assertRaises(ValueError):
                LinuxVM(name="l", image="x@" + DIGEST, top_layer="win-base", chain=chain, run_root=d)

    def test_windows_docker_argv(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            make_layers(tmp)
            env = environment_from_config(platform_config(tmp), "windows", top_layer="win-waa",
                                          chain=DiskChain(make_layers_noop(tmp), qemu_img=FakeQemuImg()))
            env.run_dir = tmp / "runs" / "r1"
            env.ports = {"guest": 40001, "viewer": 40002}
            argv = env.docker_run_argv("r1")
            self.assertEqual(argv[argv.index("--network") + 1], "dynbench-egress")
            self.assertIn("127.0.0.1:40001:5000", argv)
            self.assertIn("127.0.0.1:40002:8006", argv)
            self.assertFalse(any(a.startswith("0.0.0.0") for a in argv))
            self.assertIn(f"{tmp / 'win-base'}:/layers/win-base:ro", argv)
            self.assertIn(f"{tmp / 'win-waa'}:/layers/win-waa:ro", argv)
            self.assertIn("RAM_SIZE=6G", argv)
            self.assertTrue(any(a.startswith("ARGUMENTS=-qmp unix:/dynbench/qmp.sock") for a in argv))
            self.assertEqual(argv[-1], "dockurr/windows@" + DIGEST)

    def test_macos_runtime_env(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            layers = {"mac-base": LayerSpec("mac-base", "macos", "base", str(tmp / "mac-base"))}
            env = MacOSVM(name="m", image="sickcodes/docker-osx@" + DIGEST, top_layer="mac-base",
                          chain=DiskChain(layers), run_root=d, options={"ssh_key": "/k"})
            renv = env.runtime_env()
            self.assertEqual(renv["IMAGE_PATH"], "/w/task.qcow2")
            self.assertIn("-vnc 0.0.0.0:1", renv["EXTRA"])   # inside the container; published on loopback only
            self.assertIn("-qmp unix:/dynbench/qmp.sock", renv["EXTRA"])
            self.assertFalse(env.runtime_user_is_root)

    def test_macos_basesystem_is_a_per_run_writable_copy(self):
        # docker-osx opens BaseSystem.img read-write; mounting the layer file :ro made QEMU exit.
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            base = LayerSpec("mac-base", "macos", "base", str(tmp / "mac-base"))
            base.disk.parent.mkdir(parents=True)
            base.disk.write_bytes(b"disk")
            (base.disk.parent / "aux").mkdir()
            (base.disk.parent / "aux" / "BaseSystem.img").write_bytes(b"bs")
            finalise_layer(base, {"test": True})
            env = MacOSVM(name="m", image="sickcodes/docker-osx@" + DIGEST, top_layer="mac-base",
                          chain=DiskChain({"mac-base": base}, qemu_img=FakeQemuImg()), run_root=d,
                          options={"ssh_key": "/k"})
            env.run_dir = tmp / "run"
            storage = env.run_dir / "storage"
            storage.mkdir(parents=True)
            env.prepare_storage(storage)
            copy = storage / "BaseSystem.img"
            self.assertEqual(copy.read_bytes(), b"bs")
            self.assertTrue(copy.stat().st_mode & stat.S_IWUSR)
            self.assertEqual(env.extra_mounts(), [(str(copy), "/home/arch/OSX-KVM/BaseSystem.img", "rw")])
            self.assertFalse((base.disk.parent / "aux" / "BaseSystem.img").stat().st_mode & stat.S_IWUSR)

    def test_macos_waits_for_desktop_session_not_just_ssh(self):
        # sshd answers during the boot splash; the agent must only start once Dock/Finder run.
        with tempfile.TemporaryDirectory() as d:
            layers = {"mac-base": LayerSpec("mac-base", "macos", "base", str(Path(d) / "mac-base"))}
            env = MacOSVM(name="m", image="sickcodes/docker-osx@" + DIGEST, top_layer="mac-base",
                          chain=DiskChain(layers), run_root=d, options={"ssh_key": "/k"},
                          sleep=lambda s: None, clock=lambda: 0.0,
                          docker=lambda c: subprocess.CompletedProcess(c, 0, "true\n", ""))
            codes = [1, 1, 0]
            seen = []

            class Guest:
                def run(self, command, timeout=0):
                    seen.append(command)
                    return type("R", (), {"returncode": codes.pop(0)})()
            env._guest, env.container = Guest(), "cid"
            env.wait_desktop(deadline=10.0)
            self.assertEqual(len(seen), 3)
            self.assertIn("Dock", seen[0])
            env.clock = lambda: 99.0
            codes[:] = [1]
            with self.assertRaises(RuntimeError):
                env.wait_desktop(deadline=10.0)

    def test_guest_endpoint_uses_container_ip(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            calls = []

            def docker(cmd):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "172.30.0.5\n", "")
            env = WindowsVM(name="w", image="dockurr/windows@" + DIGEST, top_layer="win-base",
                            chain=DiskChain(make_layers(tmp), qemu_img=FakeQemuImg()), run_root=d, docker=docker)
            env.container = "cid"
            self.assertEqual(env.guest_endpoint(), ("172.30.0.5", 5000))

    def test_qemu_vm_retries_port_conflict_and_releases_reserved_ports_on_stop(self):
        from dynbench.platforms.environments import _RESERVED_PORTS

        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            run_attempts = {"n": 0}
            seen_ports = []

            def docker(cmd):
                if cmd[:2] == ["docker", "run"]:
                    run_attempts["n"] += 1
                    ports = [int(cmd[i + 1].split(":")[1]) for i, a in enumerate(cmd) if a == "-p"]
                    seen_ports.append(tuple(ports))
                    if run_attempts["n"] == 1:
                        return subprocess.CompletedProcess(
                            cmd, 125, "", "docker: Error response from daemon: Bind for 127.0.0.1:40000 failed: port is already allocated."
                        )
                    for i, a in enumerate(cmd):
                        if a == "-v" and cmd[i + 1].endswith(":/dynbench"):
                            (Path(cmd[i + 1].split(":", 1)[0]) / "qmp.sock").write_text("", encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "cid-retry\n", "")
                if cmd[:2] == ["docker", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 0, "true\n", "")
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 0, "sha256:img\n", "")
                if cmd[:2] == ["docker", "version"]:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"Version": "27.0"}), "")
                if cmd[:2] == ["docker", "context"]:
                    return subprocess.CompletedProcess(cmd, 0, "default\n", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            class FakeClient:
                def close(self):
                    pass

            class FakeGuest:
                def ready(self):
                    return True

                def run(self, command, timeout=60):
                    return CommandResult(0, "ok\n", "")

                def describe(self):
                    return {"kind": "http"}

            env = WindowsVM(
                name="w",
                image="dockurr/windows@" + DIGEST,
                top_layer="win-base",
                chain=DiskChain(make_layers(tmp), qemu_img=FakeQemuImg()),
                run_root=str(tmp / "runs"),
                docker=docker,
                sleep=lambda _: None,
                qmp_factory=lambda _: FakeClient(),
            )
            env.make_guest = lambda: FakeGuest()
            env.start("retry1")
            try:
                self.assertEqual(run_attempts["n"], 2)
                self.assertEqual(len(set(seen_ports[1])), 2)
                active_ports = list(env.ports.values())
                self.assertTrue(all(p in _RESERVED_PORTS for p in active_ports))
            finally:
                env.stop()
            self.assertTrue(all(p not in _RESERVED_PORTS for p in active_ports))


def make_layers_noop(tmp: Path):
    from dynbench.platforms.environments import load_layers
    return load_layers(platform_config(tmp))


class LayerBuildTests(unittest.TestCase):
    def test_build_mode_mounts_only_the_new_layer_writable(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            make_layers(tmp)
            env = environment_from_config(platform_config(tmp), "windows", top_layer="win-waa", build_layer=True,
                                          chain=DiskChain(make_layers_noop(tmp), qemu_img=FakeQemuImg()))
            env.run_dir = tmp / "runs" / "b1"
            argv = env.docker_run_argv("b1")
            self.assertIn(f"{tmp / 'win-base'}:/layers/win-base:ro", argv)
            self.assertIn(f"{tmp / 'win-waa'}:/layers/win-waa:rw", argv)

    def test_build_mode_rejects_base_layers(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            env = WindowsVM(name="w", image="dockurr/windows@" + DIGEST, top_layer="win-base", build_layer=True,
                            chain=DiskChain(make_layers(tmp), qemu_img=FakeQemuImg()), run_root=d)
            with self.assertRaises(RuntimeError):
                env.start("b2")

    def test_mac_desktop_recipe_pipes_secret_and_records_hashes_only(self):
        from dynbench.platforms.recipes import MacDesktopRecipe, RecipeError
        calls = []

        class Guest:
            def run(self, command, timeout=0, stdin=None):
                calls.append((command, stdin))
                out = "FileVault is Off." if command.startswith("fdesetup") else "docs=0 formatted dynbench\n"
                return CommandResult(0, out, "")
        evidence = MacDesktopRecipe().apply(Guest(), secret="s3cret")
        self.assertEqual([e["step"] for e in evidence][-1], "shutdown")
        self.assertNotIn("s3cret", json.dumps(evidence))
        self.assertTrue(all("s3cret" not in c for c, _ in calls))
        kc = [s for c, s in calls if "kcpassword" in c and "perl" in c][0]
        self.assertEqual(kc, "s3cret\ns3cret\n")      # sudo password + perl input
        with self.assertRaises(RecipeError):
            MacDesktopRecipe().apply(Guest(), secret=None)

    def test_recipe_failure_stops(self):
        from dynbench.platforms.recipes import MacDesktopRecipe, RecipeError

        class Guest:
            def run(self, command, timeout=0, stdin=None):
                return CommandResult(0, "FileVault is On.", "")
        with self.assertRaises(RecipeError):
            MacDesktopRecipe().apply(Guest(), secret="x")


    def test_win_desktop_recipe_hides_server_console(self):
        from dynbench.platforms.recipes import RECIPES, WinDesktopRecipe
        recipe = RECIPES["win-desktop"]()
        self.assertIsInstance(recipe, WinDesktopRecipe)
        commands = {step.name: step.command for step in recipe.steps()}
        self.assertIn("-Execute wscript.exe -Argument '//B", commands["logon-task-hidden"])
        self.assertNotIn("schtasks /change", commands["logon-task-hidden"])   # prompts for a password
        self.assertIn(", 0, False", commands["hidden-launcher"])     # window style 0 = hidden
        self.assertIn("QuickEdit /t REG_DWORD /d 0", commands["console-quickedit-off"])
        self.assertTrue(recipe.steps()[-1].final)
        seen = []

        class Guest:
            def run(self, command, timeout=0):
                seen.append(command)
                out = "WScript.Shell" if "type " in command else "start-server-hidden.vbs cleaned updated"
                return CommandResult(0, out)
        evidence = recipe.apply(Guest())
        self.assertEqual([e["step"] for e in evidence], [s.name for s in recipe.steps()])
        self.assertTrue(all(e["ok"] for e in evidence))

    def test_shipped_windows_env_uses_win_desktop_on_win_base(self):
        config = json.loads((ROOT / "configs/platforms/desktop.json").read_text())
        self.assertEqual(config["environments"]["windows"]["default_layer"], "win-desktop")
        self.assertEqual(config["layers"]["win-desktop"]["parent"], "win-base")
        self.assertEqual(config["adapters"]["waa"]["required_layer"], "win-base")


class AdapterTests(unittest.TestCase):
    def test_waa_bridge_runs_in_pinned_client_image(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "tasks" / "notepad").mkdir(parents=True)
            task_file = tmp / "tasks" / "notepad" / "t.json"
            task_file.write_text(json.dumps({"id": "t", "instruction": "do", "evaluator": {"func": "exact_match"}}))
            seen = {}

            def runner(cmd, env, timeout):
                seen["cmd"], seen["env"] = cmd, env
                return subprocess.CompletedProcess(cmd, 0, 'log\nDYNBENCH_RESULT {"ok": true, "score": 1.0}\n', "")
            os.environ["OPENLUX_API_KEY"] = "secret"
            try:
                adapter = adapter_from_config(platform_config(tmp), "waa", str(ROOT))
                adapter.runner = runner
                task = adapter.load("notepad/t.json")
                env = type("E", (), {"guest_endpoint": lambda self: ("172.30.0.9", 5000)})()
                grade = adapter.grade(env, task, "FAIL")
            finally:
                del os.environ["OPENLUX_API_KEY"]
            self.assertTrue(grade.passed)
            cmd = seen["cmd"]
            self.assertEqual(cmd[:6], ["docker", "run", "--rm", "--network", "dynbench-egress", "--entrypoint"])
            self.assertIn("windowsarena/winarena@" + DIGEST, cmd)
            self.assertEqual(cmd[cmd.index("--host") + 1], "172.30.0.9")
            self.assertEqual(cmd[cmd.index("--task") + 1], "/tasks/notepad/t.json")
            self.assertEqual(cmd[cmd.index("--final-action") + 1], "FAIL")
            self.assertNotIn("OPENLUX_API_KEY", seen["env"])
            with self.assertRaises(ValueError):
                adapter.load("../../etc/passwd")

    def test_bridge_failure_is_a_failed_grade(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "t.json").write_text(json.dumps({"id": "t", "instruction": "x", "evaluator": {"func": "f"}}))
            adapter = OSWorldAdapter(str(tmp), bridge_command=["py"], package_root="/p", bridge_script="/b.py",
                                     cache_dir=str(tmp),
                                     runner=lambda c, e, t: subprocess.CompletedProcess(c, 1, "", "Traceback"))
            env = type("E", (), {"guest_endpoint": lambda self: ("h", 5000)})()
            grade = adapter.grade(env, adapter.load("t.json"), None)
            self.assertFalse(grade.passed)
            self.assertEqual(grade.error, "bridge exit 1")

    def test_reset_runs_before_official_setup_and_failure_blocks_setup(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "t.json").write_text(json.dumps({"id": "t", "instruction": "x", "evaluator": {"func": "f"}}))
            calls = []
            adapter = OSWorldAdapter(str(tmp), bridge_command=["py"], package_root="/p", bridge_script="/b.py",
                                     cache_dir=str(tmp), options={"reset": {"t.json": ["tzutil /s X"]}},
                                     runner=lambda c, e, t: calls.append("bridge") or subprocess.CompletedProcess(
                                         c, 0, 'DYNBENCH_RESULT {"ok": true}', ""))
            codes = [0]

            class Guest:
                def run(self, command, timeout=0):
                    calls.append("reset")
                    return type("R", (), {"returncode": codes[0]})()
            env = type("E", (), {"guest_endpoint": lambda self: ("h", 5000), "guest": Guest()})()
            out = adapter.setup(env, adapter.load("t.json"))
            self.assertEqual(calls, ["reset", "bridge"])
            self.assertTrue(out["ok"])
            self.assertNotIn("tzutil", json.dumps(out))
            codes[0] = 1
            calls.clear()
            out = adapter.setup(env, adapter.load("t.json"))
            self.assertFalse(out["ok"])
            self.assertEqual(calls, ["reset"])

    def test_required_layer_enforced(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            adapter = adapter_from_config(platform_config(tmp), "waa", str(ROOT))
            env = WindowsVM(name="w", image="dockurr/windows@" + DIGEST, top_layer="win-base",
                            chain=DiskChain(make_layers(tmp), qemu_img=FakeQemuImg()), run_root=d)
            with self.assertRaises(ValueError):
                adapter.check_environment(env)

    def test_shipped_macos_ported_tasks_are_valid(self):
        config = json.loads((ROOT / "configs/platforms/desktop.json").read_text())
        adapter = adapter_from_config(config, "macos-ported", str(ROOT))
        for rel in config["adapters"]["macos-ported"]["tasks"]:
            task = adapter.load(rel)
            self.assertTrue(task.raw["setup"])
            self.assertIn("not an official MacArena task", task.raw["source"])
            self.assertIn(rel, config["adapters"]["macos-ported"]["oracle"])
            if task.raw["check"].get("infeasible"):
                self.assertEqual(config["adapters"]["macos-ported"]["oracle"][rel], {"final_action": "fail"})
                continue
            self.assertTrue(task.raw["check"]["expect_stdout"])
            self.assertNotIn(task.raw["check"]["expect_stdout"], task.instruction.replace("'This is a draft.'", ""))

    def test_shipped_config_paths_come_from_env(self):
        text = (ROOT / "configs/platforms/desktop.json").read_text()
        self.assertNotIn("/dev/", text.replace("/dev/kvm", ""))
        config = json.loads(text)
        with mock.patch.dict(os.environ, {"DYNBENCH_IMAGES": "/srv/img", "DYNBENCH_NATIVE": "/srv/native"}):
            self.assertEqual(load_layers(config)["win-base"].disk, Path("/srv/img/layers/win-base/disk.qcow2"))
            adapter = adapter_from_config(config, "osworld", str(ROOT))
            self.assertEqual(adapter.package_root, "/srv/native/OSWorld")
            # Records get the placeholders back, not the host locations.
            described = json.dumps(adapter.describe())
            self.assertIn("${DYNBENCH_NATIVE}/OSWorld", described)
            self.assertNotIn("/srv/native", described)
            self.assertNotIn(str(ROOT), described)
            self.assertEqual(public_path("/srv/img/runs/x"), "${DYNBENCH_IMAGES}/runs/x")
            self.assertEqual(public_path(str(ROOT / "configs/platforms")), "configs/platforms")
            self.assertEqual(public_path("/opt/other"), "/opt/other")
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                expand_path("${DYNBENCH_IMAGES}/runs")

    def test_shipped_config_pins_every_runtime(self):
        config = json.loads((ROOT / "configs/platforms/desktop.json").read_text())
        for runtime in config["runtimes"].values():
            self.assertRegex(runtime["image"], r"@sha256:[0-9a-f]{64}$")
        for env in config["environments"].values():
            self.assertIn(env["default_layer"], config["layers"])


class FakeEnv(DesktopEnvironment):
    os_name = "macos"

    def __init__(self):
        self.actions, self.stopped = [], False
        self.guest_obj = type("G", (), {"run": lambda s, c, timeout=0: CommandResult(0, self.state)})()
        self.state = "MISSING"

    def start(self, run_id):
        return {"environment": "fake"}

    def observe(self, max_width=None):
        return b"png", (100, 100), (100, 100)

    def act(self, action, shown):
        self.actions.append(action)
        if action.kind == "type":
            self.state = action.text

    @property
    def guest(self):
        return self.guest_obj

    def stop(self):
        self.stopped = True
        return {"container_removed": True}


class EpisodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "t.json").write_text(json.dumps({"id": "t1", "instruction": "write hello", "source": "test",
                                                 "setup": ["reset"],
                                                 "check": {"command": "cat f", "expect_stdout": "hello"}}))
        self.adapter = PortedTaskAdapter(str(root), "macos")
        self.task = self.adapter.load("t.json")

    def tearDown(self):
        self.tmp.cleanup()

    def model(self, replies):
        replies = list(replies)
        sent = []

        def transport(url, headers, payload, timeout):
            sent.append(payload)
            body = {"model": "returned-x", "choices": [{"message": {"content": replies.pop(0)},
                                                        "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
            return 200, json.dumps(body).encode()
        return ModelClient("x", "https://api.example", "sk-test", config_id="c", transport=transport), sent

    def test_model_client_can_omit_system_prompt(self):
        sent = []

        def transport(url, headers, payload, timeout):
            sent.append(payload)
            return 200, json.dumps({"model": "x", "choices": [{"message": {"content": "{}"},
                                    "finish_reason": "stop"}]}).encode()
        client = ModelClient("x", "https://api.example", "sk-test", transport=transport,
                             send_system_prompt=False)
        client.complete("fixed system prompt", "user", b"png")
        self.assertEqual([m["role"] for m in sent[0]["messages"]], ["user"])

    def test_model_client_sends_provider_switches(self):
        sent = []

        def transport(url, headers, payload, timeout):
            sent.append(payload)
            return 200, json.dumps({"model": "deepseek-flash", "choices": [{"message": {"content": "{}"},
                                    "finish_reason": "stop"}]}).encode()
        client = ModelClient("deepseek-flash", "https://api.deepseek.com", "sk-test", transport=transport,
                             extra_body={"thinking": {"type": "disabled"}})
        client.complete("s", "u", b"png")
        self.assertEqual(sent[0]["thinking"], {"type": "disabled"})
        self.assertEqual(client.describe()["thinking"], {"type": "disabled"})
        self.assertNotIn("sk-test", json.dumps(client.describe()))

    def test_negative_control_takes_no_actions_and_fails(self):
        env = FakeEnv()
        rec = run_episode(env, self.adapter, self.task, model=None, run_id="r", sleep=lambda s: None)
        self.assertEqual(rec["mode"], "negative_control")
        self.assertFalse(rec["passed"])
        self.assertEqual(env.actions, [])
        self.assertTrue(env.stopped)

    def test_agent_episode_records_hashes_only(self):
        env = FakeEnv()
        model, sent = self.model(['{"action":"type","text":"hello"}', '{"action":"done"}'])
        rec = run_episode(env, self.adapter, self.task, model=model, run_id="r", sleep=lambda s: None)
        self.assertTrue(rec["passed"])
        self.assertEqual(rec["agent_steps"], 2)
        self.assertEqual(rec["returned_models"], ["returned-x"])
        self.assertEqual(rec["token_usage"], {"prompt_tokens": 20, "completion_tokens": 4, "reasoning_tokens": 0})
        self.assertFalse(rec["reference_in_model_input"])
        blob = json.dumps(rec)
        self.assertNotIn("sk-test", blob)
        self.assertNotIn("write hello", blob)          # instruction stored as hash only
        self.assertNotIn('"text": "hello"', blob)     # no raw actions/replies
        # the verifier command and expected output never reach the model
        model_input = json.dumps(sent)
        self.assertNotIn("cat f", model_input)
        self.assertNotIn("expect_stdout", model_input)

    def test_history_carries_thoughts_and_screen_change(self):
        env = FakeEnv()
        frames = iter([b"a", b"b", b"c", b"c", b"c", b"c"])
        env.observe = lambda max_width=None: (next(frames), (100, 100), (100, 100))
        model, sent = self.model(['{"action":"click","x":1,"y":1,"thought":"open it"}',
                                  '{"action":"type","text":"hello"}', '{"action":"done"}'])
        rec = run_episode(env, self.adapter, self.task, model=model, run_id="r", sleep=lambda s: None)
        self.assertTrue(rec["passed"])
        self.assertTrue(rec["steps"][0]["screen_changed"])     # a -> settled on c after b
        self.assertEqual(rec["steps"][0]["settle_extra_s"], 2.0)
        self.assertFalse(rec["steps"][1]["screen_changed"])
        second_prompt = sent[1]["messages"][1]["content"][0]["text"]
        self.assertIn('"thought": "open it"', second_prompt)
        self.assertIn('"screen_changed": true', second_prompt)
        self.assertEqual(rec["agent_loop"]["version"], 3)
        self.assertNotIn("open it", json.dumps(rec))           # thoughts are not stored

    def test_model_http_error_is_recorded_failure(self):
        env = FakeEnv()
        model = ModelClient("x", "https://api.example", "k", transport=lambda *a: (401, b"denied"))
        rec = run_episode(env, self.adapter, self.task, model=model, run_id="r", sleep=lambda s: None)
        self.assertFalse(rec["passed"])
        self.assertEqual(rec["final_action"], "model_error")
        self.assertEqual(rec["steps"][0]["http_status"], 401)

    def test_model_client_retries_transient_errors_only(self):
        ok = json.dumps({"model": "x", "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}).encode()
        replies, waits = [(503, b"busy"), TimeoutError(), (200, ok)], []

        def transport(*a):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        client = ModelClient("x", "https://api.example", "k", transport=transport, sleep=waits.append)
        text, info = client.complete("s", "u", b"png")
        self.assertEqual((text, info["attempts"], waits), ("{}", 3, [1, 2]))
        # a client error is final, and so is a transient status the gateway marks as not retryable
        for reply in ((401, b"denied"), (503, b"no", {"x-should-retry": "false"})):
            client = ModelClient("x", "https://api.example", "k", transport=lambda *a, r=reply: r, sleep=waits.append)
            text, info = client.complete("s", "u", b"png")
            self.assertEqual((text, info["attempts"]), (None, 1))
        client = ModelClient("x", "https://api.example", "k", transport=lambda *a: (503, b"busy"), sleep=lambda s: None)
        self.assertEqual(client.complete("s", "u", b"png")[1]["attempts"], 3)

    def test_oracle_control_proves_verifier_can_pass(self):
        env = FakeEnv()
        env.guest_obj = type("G", (), {"run": lambda s, c, timeout=0: (
            setattr(env, "state", "hello") if c == "make" else None) or CommandResult(0, env.state)})()
        rec = run_episode(env, self.adapter, self.task, model=None, run_id="r", sleep=lambda s: None,
                          oracle=["make"])
        self.assertEqual(rec["mode"], "oracle_control")
        self.assertTrue(rec["passed"])
        self.assertEqual(env.actions, [])
        self.assertNotIn("make", json.dumps(rec["oracle"]))
        with self.assertRaises(ValueError):
            run_episode(env, self.adapter, self.task, model=self.model(["x"])[0], run_id="r", oracle=["make"])

    def test_infeasible_task_passes_only_on_fail(self):
        root = Path(self.tmp.name)
        (root / "inf.json").write_text(json.dumps({"id": "i1", "instruction": "turn on bluetooth", "source": "test",
                                                   "setup": ["reset"], "check": {"infeasible": True}}))
        infeasible = self.adapter.load("inf.json")
        rec = run_episode(FakeEnv(), self.adapter, infeasible, model=None, run_id="r", sleep=lambda s: None)
        self.assertFalse(rec["passed"])
        rec = run_episode(FakeEnv(), self.adapter, infeasible, model=None, run_id="r", sleep=lambda s: None,
                          oracle={"final_action": "fail"})
        self.assertEqual((rec["mode"], rec["final_action"], rec["passed"]), ("oracle_control", "fail", True))
        model = self.model(['{"action":"fail"}'])[0]
        self.assertTrue(run_episode(FakeEnv(), self.adapter, infeasible, model=model, run_id="r",
                                    sleep=lambda s: None)["passed"])
        # Giving up on a feasible task is never a pass, even if the check would hold.
        env = FakeEnv()
        env.state = "hello"
        model = self.model(['{"action":"fail"}'])[0]
        self.assertFalse(run_episode(env, self.adapter, self.task, model=model, run_id="r",
                                     sleep=lambda s: None)["passed"])
        with self.assertRaises(ValueError):
            run_episode(FakeEnv(), self.adapter, infeasible, model=None, run_id="r", oracle={"final_action": "done"})

    def test_runtime_exception_kept_and_env_stopped(self):
        env = FakeEnv()
        env.start = lambda run_id: (_ for _ in ()).throw(RuntimeError("boot failed"))
        rec = run_episode(env, self.adapter, self.task, model=None, run_id="r", sleep=lambda s: None)
        self.assertEqual(rec["harness_error"]["phase"], "runtime")
        self.assertFalse(rec["passed"])
        self.assertTrue(env.stopped)


class LiveSnapshotTests(unittest.TestCase):
    def test_qmp_live_snapshots_and_tag_validation(self):
        from dynbench.platforms.qmp import QMPError

        sent = []
        client = QMPClient("/tmp/unused.sock")
        client._file = io.StringIO()

        def fake_command(name, **arguments):
            sent.append((name, arguments))
            return ""

        client.command = fake_command
        client.save_snapshot("ready-desktop")
        client.load_snapshot("ready-desktop")
        client.delete_snapshot("ready-desktop")
        client.list_snapshots()
        self.assertEqual(
            [a["command-line"] for _, a in sent],
            ["savevm ready-desktop", "loadvm ready-desktop", "delvm ready-desktop", "info snapshots"],
        )
        for bad in ("", "ready; rm -rf /", "../bad", "tag with space"):
            with self.assertRaises(QMPError):
                client.save_snapshot(bad)

    def test_android_layer_and_qemu_img_snapshots(self):
        layer = LayerSpec(name="android-base", os="android", kind="base", directory="/tmp/android-base")
        self.assertEqual(layer.os, "android")

        def fake_runner(cmd):
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({"virtual-size": 1024, "snapshots": [{"name": "ready", "vm-state-size": 512}]}),
                stderr="",
            )

        snaps = QemuImg(runner=fake_runner).snapshots(Path("/tmp/disk.qcow2"))
        self.assertEqual(snaps[0]["name"], "ready")

    def test_adb_guest_and_android_environment_kvm_and_redroid(self):
        from dynbench.platforms.environments import AndroidEnvironment
        from dynbench.platforms.guest import AdbGuest

        cmds = []

        def fake_runner(cmd, timeout=120, stdin=None):
            cmds.append(list(cmd))
            if "getprop" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
            if "dynbench-ready" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout="dynbench-ready\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="OK\n", stderr="")

        tiny_png = encode_png(bytes([0, 0, 0] * 4), 2, 2)

        def fake_bytes(cmd, timeout=30):
            return subprocess.CompletedProcess(cmd, 0, stdout=tiny_png, stderr=b"")

        guest = AdbGuest("127.0.0.1", 15555, runner=fake_runner, bytes_runner=fake_bytes)
        self.assertTrue(guest.ready())
        self.assertEqual(guest.describe(), {"kind": "adb", "endpoint": "127.0.0.1:15555"})

        docker_calls = []

        def fake_docker(cmd):
            docker_calls.append(list(cmd))
            if cmd[:2] == ["docker", "port"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="127.0.0.1:15555\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="cid\n", stderr="")

        env_kvm = AndroidEnvironment(
            name="android-kvm",
            image="ghcr.io/dynamicbench/base-android-emulator:latest",
            backend="kvm",
            docker=fake_docker,
            sleep=lambda s: None,
            guest_factory=lambda port: guest,
        )
        ev = env_kvm.start("run1")
        self.assertEqual(ev["backend"], "kvm")
        self.assertEqual(ev["screen"], [2, 2])
        self.assertIn("--device", docker_calls[0])
        self.assertIn("/dev/kvm", docker_calls[0])
        env_kvm.act(A.Action("click", x=1, y=1), (2, 2))
        env_kvm.act(A.Action("type", text="hello world"), (2, 2))
        env_kvm.act(A.Action("key", keys=("back",)), (2, 2))
        env_kvm.save_ready_snapshot("ready")
        env_kvm.reset_to_snapshot("ready")
        joined = [" ".join(c) for c in cmds]
        self.assertTrue(any("input tap 1 1" in c for c in joined))
        self.assertTrue(any("input text hello%sworld" in c for c in joined))
        self.assertTrue(any("input keyevent 4" in c for c in joined))
        self.assertTrue(any("emu avd snapshot save ready" in c for c in joined))
        self.assertTrue(any("emu avd snapshot load ready" in c for c in joined))
        env_kvm.stop()

        env_redroid = AndroidEnvironment(
            name="android-redroid",
            image="redroid/redroid:14.0.0-latest",
            backend="redroid",
            docker=fake_docker,
            sleep=lambda s: None,
            guest_factory=lambda port: guest,
        )
        argv_r = env_redroid.docker_run_argv("run2")
        self.assertIn("--privileged", argv_r)
        self.assertIn("androidboot.redroid_gpu_mode=guest", argv_r)

    def test_dynbench_vm_entry_mode_for_self_hosted_bases(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "layers" / "win-base"
            p.mkdir(parents=True)
            disk = p / "disk.qcow2"
            disk.write_bytes(b"qcow2")
            layer = LayerSpec(name="win-base", os="windows", kind="base", directory=str(p), sha256="b" * 64)
            chain = DiskChain({"win-base": layer})
            vm = WindowsVM(
                name="win-self",
                image=f"ghcr.io/dynamicbench/base-vm-windows@{DIGEST}",
                top_layer="win-base",
                chain=chain,
                run_root=str(Path(tmp) / "runs"),
            )
            vm.run_dir = Path(tmp) / "runs" / "r1"
            vm.ports = {"guest": 15000, "viewer": 16080}
            argv = vm.docker_run_argv("r1")
            self.assertEqual(argv[-1], "/usr/local/bin/dynbench-vm-entry")
            self.assertIn("DYNBENCH_VM_OS=windows", argv)

    def test_shipped_android_environment_and_profiles(self):
        from dynbench.benchmarks.base import RunContext, get_kind
        from dynbench.environments.profiles import BUILTIN_PROFILES
        from dynbench.platforms.environments import AndroidEnvironment

        self.assertIn("android-kvm", BUILTIN_PROFILES)
        self.assertIn("android-redroid", BUILTIN_PROFILES)
        config = json.loads((ROOT / "configs/platforms/desktop.json").read_text())
        self.assertIn("android", config["environments"])
        env_kvm = environment_from_config(config, "android", backend="vm")
        self.assertIsInstance(env_kvm, AndroidEnvironment)
        self.assertEqual(env_kvm.backend, "kvm")
        env_redroid = environment_from_config(config, "android", backend="redroid")
        self.assertIsInstance(env_redroid, AndroidEnvironment)
        self.assertEqual(env_redroid.backend, "redroid")

        # PortedTaskAdapter works cleanly with AndroidEnvironment without requiring DiskChain
        with tempfile.TemporaryDirectory() as tmp:
            adapter = PortedTaskAdapter(tmp, "android")
            adapter.required_layer = "android-base"
            adapter.check_environment(env_kvm)
            ctx = RunContext(ROOT, Path(tmp), options={"env_profile": "official"})
            prof, override = get_kind("desktop")._resolve_desktop_profile(ctx, config["environments"]["android"])
            self.assertEqual(prof["selected"], "android-kvm")
            self.assertEqual(override, "vm")

    def test_android_world_adapter_and_redroid_backend_gating(self):
        from dynbench.platforms.adapters import ADAPTER_CLASSES, AndroidWorldAdapter
        from dynbench.platforms.environments import AdbGuest, AndroidEnvironment, EnvironmentError_, choose_backend

        self.assertIn("androidworld", ADAPTER_CLASSES)
        # Redroid must NOT be selected when host lacks Linux binder support (e.g. macOS Docker Desktop).
        with self.assertRaises(EnvironmentError_):
            choose_backend({"backends": ["vm", "redroid"]}, kvm=False, redroid=False)
        self.assertEqual(choose_backend({"backends": ["vm", "redroid"]}, kvm=False, redroid=True), "redroid")
        self.assertEqual(choose_backend({"backends": ["vm", "redroid"]}, kvm=True, redroid=False), "vm")

        # AndroidEnvironment.guest_endpoint() exposes (host, adb_port) for AndroidWorldAdapter.
        env = AndroidEnvironment(name="android", image="ghcr.io/dynamicbench/base-android-emulator@" + DIGEST)
        env._guest = AdbGuest("127.0.0.1", 55551)
        self.assertEqual(env.guest_endpoint(), ("127.0.0.1", 55551))

        calls = []

        def fake_runner(argv, child_env, timeout):
            calls.append(list(argv))
            if "--phase" in argv and argv[argv.index("--phase") + 1] == "setup":
                out = 'DYNBENCH_RESULT {"ok": true, "phase": "setup", "goal": "Open Clock"}\n'
            else:
                out = 'DYNBENCH_RESULT {"ok": true, "score": 1.0, "passed": true}\n'
            return subprocess.CompletedProcess(argv, 0, out, "")

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "tasks" / "aw_clock.json"
            tpath.parent.mkdir(parents=True)
            tpath.write_text(json.dumps({
                "id": "androidworld:ClockStopWatchRunning",
                "instruction": "Start the stopwatch.",
                "android_world": {"task_name": "ClockStopWatchRunning", "seed": 42},
            }))
            adapter = AndroidWorldAdapter(
                tmp,
                bridge_command=["python3"],
                package_root="/opt/android_world",
                bridge_script="/opt/eval_bridge.py",
                cache_dir=tmp,
                runner=fake_runner,
            )
            adapter.check_environment(env)
            loaded = adapter.load("tasks/aw_clock.json")
            setup_res = adapter.setup(env, loaded)
            self.assertTrue(setup_res["ok"])
            grade_res = adapter.grade(env, loaded, "done")
            self.assertTrue(grade_res.passed)
            self.assertEqual(grade_res.score, 1.0)
            self.assertIn("127.0.0.1:55551", calls[0])
            self.assertIn("--adb-serial", calls[0])

    def test_android_world_paired_console_adb_and_grpc_ports(self):
        from dynbench.platforms.adapters import AndroidWorldAdapter
        from dynbench.platforms.environments import AdbGuest, AndroidEnvironment

        env = AndroidEnvironment(
            name="android",
            image="ghcr.io/dynamicbench/base-android-emulator@" + DIGEST,
            backend="kvm",
            options={"android_world_ports": True},
        )
        argv = env.docker_run_argv("aw_run1")
        self.assertIsNotNone(env.console_port)
        self.assertIsNotNone(env.grpc_port)
        self.assertEqual(env.console_port % 2, 0)
        self.assertGreaterEqual(env.console_port, 5554)
        self.assertLessEqual(env.console_port, 5584)
        self.assertIn(f"127.0.0.1:{env.console_port}:5554", argv)
        self.assertIn(f"127.0.0.1:{env.console_port + 1}:5555", argv)
        self.assertIn(f"127.0.0.1:{env.grpc_port}:8554", argv)
        self.assertIn("/dev/kvm", argv)

        env._guest = AdbGuest("127.0.0.1", env.console_port + 1)
        calls = []

        def fake_runner(cmd, child_env, timeout):
            calls.append(list(cmd))
            out = 'DYNBENCH_RESULT {"ok": true, "phase": "setup", "goal": "Turn off Wi-Fi"}\n'
            return subprocess.CompletedProcess(cmd, 0, out, "")

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "tasks" / "SystemWifiTurnOff.json"
            tpath.parent.mkdir(parents=True)
            tpath.write_text(json.dumps({
                "id": "androidworld:SystemWifiTurnOff",
                "instruction": "Turn off Wi-Fi.",
                "android_world": {"task_name": "SystemWifiTurnOff", "seed": 7},
            }))
            adapter = AndroidWorldAdapter(
                tmp,
                bridge_command=["python3"],
                package_root="/opt/android_world",
                bridge_script="/opt/eval_bridge.py",
                cache_dir=tmp,
                runner=fake_runner,
            )
            res = adapter.setup(env, adapter.load("tasks/SystemWifiTurnOff.json"))
            self.assertTrue(res["ok"])
            self.assertIn(f"emulator-{env.console_port}", calls[0])
            self.assertIn("--grpc-port", calls[0])
            self.assertIn(str(env.grpc_port), calls[0])

        env.stop()
        self.assertIsNone(env.console_port)
        self.assertIsNone(env._host_adb_port)
        self.assertIsNone(env.grpc_port)

    def test_android_environment_host_network_mode(self):
        from dynbench.platforms.environments import AndroidEnvironment
        from dynbench.platforms.guest import AdbGuest

        docker_calls = []

        def fake_docker(cmd):
            docker_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="cid\n", stderr="")

        tiny_png = encode_png(bytes([0, 0, 0] * 4), 2, 2)
        adb_cmds = []

        def fake_runner(cmd, timeout=120, stdin=None):
            adb_cmds.append(list(cmd))
            joined = " ".join(cmd)
            if "getprop" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
            if "dynbench-ready" in joined:
                return subprocess.CompletedProcess(cmd, 0, stdout="dynbench-ready\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="OK\n", stderr="")

        guest = AdbGuest("127.0.0.1", 5555, serial="emulator-5554", runner=fake_runner,
                         bytes_runner=lambda cmd, timeout=30: subprocess.CompletedProcess(cmd, 0, stdout=tiny_png, stderr=b""))
        self.assertEqual(guest.serial, "emulator-5554")
        self.assertTrue(guest.ready())
        self.assertEqual(adb_cmds[0], ["adb", "start-server"])
        self.assertNotIn("connect", adb_cmds[0])

        with mock.patch.dict(os.environ, {"DYNBENCH_IMAGES": "/srv/img"}):
            env = AndroidEnvironment(
                name="android",
                image="dynbench/androidworld-avd-api33@" + DIGEST,
                backend="kvm",
                resources=Resources(cpus=4, ram_gb=12, disk_gb=32),
                options={
                    "host_network": True,
                    "shm_size": "2g",
                    "avd_dir": "${DYNBENCH_IMAGES}/layers/android-base",
                    "env": {"ANDROID_SNAPSHOT": "ready"},
                },
                docker=fake_docker,
                sleep=lambda _: None,
                guest_factory=lambda port: guest,
            )
            ev = env.start("aw_hostnet")
        run_argv = docker_calls[0]
        self.assertEqual(run_argv[run_argv.index("--network") + 1], "host")
        self.assertNotIn("-p", run_argv)
        self.assertIn("--shm-size", run_argv)
        self.assertIn("2g", run_argv)
        self.assertIn("ANDROID_HOST_NETWORK=1", run_argv)
        self.assertIn(f"ANDROID_CONSOLE_PORT={env.console_port}", run_argv)
        self.assertIn(f"ANDROID_GRPC_PORT={env.grpc_port}", run_argv)
        self.assertIn("ANDROID_SNAPSHOT=ready", run_argv)
        self.assertIn("/srv/img/layers/android-base:/var/cache/dynbench/avd:ro", run_argv)
        self.assertFalse(any(c[:2] == ["docker", "port"] for c in docker_calls))
        self.assertTrue(ev["host_network"])
        self.assertEqual(ev["adb_port"], env.console_port + 1)
        env.stop()

    def test_android_back_key_and_done_answer_and_instruction_sha(self):
        from dynbench.platforms.agent import sha

        # Every key advertised in the Android system prompt must parse cleanly.
        for key_name in ("back", "home", "enter", "tab", "esc", "space", "backspace", "delete", "up", "down", "left", "right"):
            act = A.parse_action(json.dumps({"action": "key", "keys": key_name}), 1080, 2400)
            self.assertEqual(act.kind, "key")
        self.assertEqual(A.key_to_qcodes("back"), ("back",))

        # done action captures explicit "answer" and falls back to "thought"; run_episode forwards it to grade().
        done_ans = A.parse_action('{"action":"done","answer":"Trivia Night","thought":"checked calendar"}', 100, 100)
        self.assertEqual(done_ans.extra["answer"], "Trivia Night")

        seen: dict = {}

        class _IRAdapter(PortedTaskAdapter):
            def setup(self, env, task):
                return {"ok": True, "goal": "Concrete instantiated goal for seed 42"}

            def grade(self, env, task, final_action, final_answer=None):
                from dynbench.platforms.adapters import GradeResult
                seen["final_action"] = final_action
                seen["final_answer"] = final_answer
                passed = final_answer == "Trivia Night"
                return GradeResult(1.0 if passed else 0.0, passed, "mock-ir")

            def close(self):
                seen["closed"] = seen.get("closed", 0) + 1

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ir.json").write_text(json.dumps({"id": "ir1", "instruction": "template {x}", "source": "test"}))
            adapter = _IRAdapter(str(root), "macos")
            task = adapter.load("ir.json")
            # Positive via model "answer" field
            model = ModelClient(
                "x", "https://api.example", "sk-test",
                transport=lambda *a: (200, json.dumps({
                    "model": "x",
                    "choices": [{"message": {"content": '{"action":"done","answer":"Trivia Night"}'}, "finish_reason": "stop"}],
                }).encode()),
            )
            rec = run_episode(FakeEnv(), adapter, task, model=model, run_id="ir_pos", sleep=lambda _: None)
            self.assertTrue(rec["passed"])
            self.assertEqual(seen["final_answer"], "Trivia Night")
            self.assertEqual(rec["instruction_sha256"], sha("Concrete instantiated goal for seed 42"))
            self.assertGreaterEqual(seen["closed"], 1)

            # Negative via wrong answer
            model_wrong = ModelClient(
                "x", "https://api.example", "sk-test",
                transport=lambda *a: (200, json.dumps({
                    "model": "x",
                    "choices": [{"message": {"content": '{"action":"done","answer":"Wrong"}'}, "finish_reason": "stop"}],
                }).encode()),
            )
            rec_wrong = run_episode(FakeEnv(), adapter, task, model=model_wrong, run_id="ir_neg", sleep=lambda _: None)
            self.assertFalse(rec_wrong["passed"])
            self.assertEqual(seen["final_answer"], "Wrong")

            # Positive via IR dict oracle {"final_answer": ...}
            rec_oracle = run_episode(FakeEnv(), adapter, task, model=None, run_id="ir_ora",
                                     oracle={"final_answer": "Trivia Night"}, sleep=lambda _: None)
            self.assertTrue(rec_oracle["passed"])
            self.assertNotIn("Trivia Night", json.dumps(rec_oracle))

    def test_android_world_persistent_serve_session_and_port_parsing(self):
        import importlib.util
        from dynbench.platforms.adapters import AndroidWorldAdapter
        from dynbench.platforms.environments import AdbGuest, AndroidEnvironment

        # P1-3: odd host:port ADB port derives even console_port = port - 1
        bridge_path = ROOT / "benchmarks/androidworld-upstream/eval_bridge.py"
        spec = importlib.util.spec_from_file_location("aw_eval_bridge_test", bridge_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod._parse_adb_port("emulator-5554"), 5554)
        self.assertEqual(mod._parse_adb_port("127.0.0.1:5555"), 5554)
        self.assertEqual(mod._parse_adb_port("127.0.0.1:5554"), 5554)
        self.assertEqual(mod._parse_adb_port("127.0.0.1:5557", console_port=5556), 5556)

        # P0-2: persistent --serve subprocess retains stateful TaskEval across setup -> evaluate -> teardown
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "tasks" / "StatefulIr.json"
            tpath.parent.mkdir(parents=True)
            tpath.write_text(json.dumps({
                "id": "androidworld:StatefulIr",
                "instruction": "Template",
                "android_world": {"task_name": "StatefulIr", "seed": 9},
            }))
            fake_worker = Path(tmp) / "fake_bridge.py"
            fake_worker.write_text(
                "import json, sys\n"
                "state = {'before': None}\n"
                "for line in sys.stdin:\n"
                "    req = json.loads(line)\n"
                "    p = req['phase']\n"
                "    if p == 'setup':\n"
                "        state['before'] = 'persisted-token'\n"
                "        print('noise log before result', flush=True)\n"
                "        print('DYNBENCH_RESULT ' + json.dumps({'ok': True, 'phase': 'setup', 'goal': 'Goal 9'}), flush=True)\n"
                "    elif p == 'evaluate':\n"
                "        ok = state['before'] == 'persisted-token' and req.get('final_answer') == 'Trivia Night'\n"
                "        print('DYNBENCH_RESULT ' + json.dumps({'ok': True, 'phase': 'evaluate', 'score': 1.0 if ok else 0.0, 'passed': ok}), flush=True)\n"
                "    elif p == 'teardown':\n"
                "        print('DYNBENCH_RESULT ' + json.dumps({'ok': True, 'phase': 'teardown'}), flush=True)\n"
                "        break\n"
                "    elif p == 'close':\n"
                "        break\n",
                encoding="utf-8",
            )
            env = AndroidEnvironment(name="android", image="dynbench/androidworld-avd-api33@" + DIGEST)
            env.console_port = 5554
            env.grpc_port = 8554
            env._guest = AdbGuest("127.0.0.1", 5555, serial="emulator-5554")
            adapter = AndroidWorldAdapter(
                tmp,
                bridge_command=[sys.executable],
                package_root="/opt/android_world",
                bridge_script=str(fake_worker),
                cache_dir=tmp,
            )
            loaded = adapter.load("tasks/StatefulIr.json")
            setup_res = adapter.setup(env, loaded)
            self.assertTrue(setup_res["ok"])
            self.assertEqual(setup_res["goal"], "Goal 9")
            self.assertIsNotNone(adapter._session)
            grade_pos = adapter.grade(env, loaded, "done", final_answer="Trivia Night")
            self.assertTrue(grade_pos.passed)
            self.assertEqual(grade_pos.score, 1.0)
            self.assertIsNone(adapter._session)  # cleanly reaped after grade+teardown

            # Negative control with wrong answer fails cleanly and closes session
            self.assertTrue(adapter.setup(env, loaded)["ok"])
            grade_neg = adapter.grade(env, loaded, "done", final_answer="Wrong")
            self.assertFalse(grade_neg.passed)
            self.assertIsNone(adapter._session)


if __name__ == "__main__":
    unittest.main()
