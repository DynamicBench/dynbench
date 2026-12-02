import subprocess
import unittest

from dynbench.platforms.actions import Action
from dynbench.platforms.environments import ContainerDesktop, EnvironmentError_, choose_backend
from dynbench.platforms.qmp import encode_png
from dynbench.platforms.x11 import commands, decode_png, shrink


class X11Tests(unittest.TestCase):
    def test_png_round_trip_and_shrink(self):
        pixels = b"".join(bytes((x * 7 % 256, y * 5 % 256, (x + y) % 256)) for y in range(20) for x in range(40))
        png = encode_png(pixels, 40, 20)
        self.assertEqual(decode_png(png), (40, 20, pixels))
        small, screen, shown = shrink(png, 20)
        self.assertEqual((screen, shown), ((40, 20), (20, 10)))
        self.assertEqual(decode_png(small)[:2], (20, 10))

    def test_actions_map_to_xdotool_in_screen_coordinates(self):
        click = commands(Action("double_click", x=50, y=25), (1920, 1080), (960, 540))
        self.assertEqual(click, ["xdotool mousemove --sync 100 50", "xdotool click --repeat 2 --delay 80 1"])
        self.assertEqual(commands(Action("key", keys=("ctrl", "alt", "t")), (1920, 1080), (960, 540)),
                         ["xdotool key Control_L+Alt_L+t"])
        typed = commands(Action("type", text="Hi!"), (1920, 1080), (960, 540))[0]
        self.assertIn("Shift_L+h", typed)
        self.assertIn("Shift_L+1", typed)
        self.assertEqual(commands(Action("scroll", x=1, y=1, amount=-2), (100, 100), (100, 100))[1],
                         "xdotool click --repeat 2 --delay 50 5")


class BackendTests(unittest.TestCase):
    def test_backend_choice_follows_host(self):
        spec = {"backends": ["vm", "container"]}
        self.assertEqual(choose_backend(spec, kvm=True), "vm")
        self.assertEqual(choose_backend(spec, kvm=False), "container")
        self.assertEqual(choose_backend({}, kvm=False), "vm")
        with self.assertRaises(EnvironmentError_):
            choose_backend({"backends": ["vm"]}, kvm=False)

    def test_container_desktop_lifecycle(self):
        calls = []
        png = encode_png(b"\x00" * (8 * 4 * 3), 8, 4)

        def docker(argv):
            calls.append(argv)
            out = "127.0.0.1:49153\n" if argv[1] == "port" else "cid\n"
            return subprocess.CompletedProcess(argv, 0, out, "")

        class Guest:
            base_url = "http://127.0.0.1:49153"
            ran = []

            def ready(self):
                return True

            def run(self, command, timeout=120):
                self.ran.append(command)
                return subprocess.CompletedProcess(command, 0, "", "")
        guest = Guest()
        env = ContainerDesktop(name="linux", image="img@sha256:" + "a" * 64, docker=docker, guest_factory=lambda port: guest)
        env._screenshot_png = lambda: png
        evidence = env.start("run-1")
        self.assertEqual((evidence["vm_backend"], evidence["screen"]), ("container", [8, 4]))
        run = calls[0]
        self.assertIn("--privileged", run)
        self.assertEqual(run[run.index("-p") + 1], "127.0.0.1::5000")
        env.act(Action("click", x=4, y=2), (8, 4))
        self.assertTrue(guest.ran[0].startswith("DISPLAY=:0 xdotool mousemove"))
        env.stop()
        self.assertEqual(calls[-1][:4], ["docker", "rm", "-f", "-v"])


if __name__ == "__main__":
    unittest.main()


class VNCAuthTests(unittest.TestCase):
    def test_vnc_password_response_matches_reference(self):
        try:
            from dynbench.platforms.vnc import vnc_auth_response
        except ImportError:
            self.skipTest("cryptography not installed")
        # DES with the classic test key 0x133457799BBCDFF1 (bit-reversed as VNC keys are) on 0123456789ABCDEF
        # gives 85E813540F0AB405; the VNC password whose reversed bytes form that key encrypts the same block.
        key = bytes.fromhex("133457799BBCDFF1")
        password = bytes(int(f"{b:08b}"[::-1], 2) for b in key).decode("latin-1")
        self.assertEqual(vnc_auth_response(password, bytes.fromhex("0123456789ABCDEF") * 2).hex()[:16], "85e813540f0ab405")

    def test_apple_auth_is_decryptable_by_the_server(self):
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            from dynbench.platforms.vnc import ard_auth_response
        except ImportError:
            self.skipTest("cryptography not installed")
        import hashlib
        prime = (2 ** 127 - 1).to_bytes(16, "big")
        server_private = 123456789
        server_public = pow(2, server_private, 2 ** 127 - 1).to_bytes(16, "big")
        response = ard_auth_response("admin", "secret", 2, prime, server_public, private=987654321)
        ciphertext, client_public = response[:128], response[128:]
        shared = pow(int.from_bytes(client_public, "big"), server_private, 2 ** 127 - 1).to_bytes(16, "big")
        plain = Cipher(algorithms.AES(hashlib.md5(shared).digest()), modes.ECB()).decryptor().update(ciphertext)
        self.assertEqual(plain[:6], b"admin\0")
        self.assertEqual(plain[64:71], b"secret\0")


class TartTests(unittest.TestCase):
    def test_missing_base_vm_is_created_from_the_pinned_image(self):
        from dynbench.platforms.environments import EnvironmentError_
        from dynbench.platforms.tart import TartMacDesktop
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "[]" if argv[1] == "list" else "", "")
        env = TartMacDesktop(name="macos", base_vm="base", image="ghcr.io/x/macos:1", run=run)
        self.assertTrue(env.ensure_base())
        self.assertEqual(calls[-1][:4], ["tart", "clone", "ghcr.io/x/macos:1", "base"])
        with self.assertRaises(EnvironmentError_):
            TartMacDesktop(name="macos", base_vm="base", run=run).ensure_base()

    def test_backend_choice_and_lifecycle(self):
        from dynbench.platforms.tart import TartMacDesktop
        self.assertEqual(choose_backend({"backends": ["vm", "tart"]}, kvm=False, tart=True), "tart")
        self.assertEqual(choose_backend({"backends": ["vm", "tart"]}, kvm=True, tart=True), "vm")
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            out = "192.168.64.5\n" if argv[1] == "ip" else '[{"Name": "base"}]' if argv[1] == "list" else ""
            return subprocess.CompletedProcess(argv, 0, out, "")

        class Proc:
            def wait(self, timeout=None):
                return 0

        class FakeVNC:
            width, height = 1024, 768
            events = []

            def pointer(self, x, y, mask):
                self.events.append(("p", x, y, mask))

            def key(self, code, down):
                self.events.append(("k", code, down))

            def close(self):
                pass
        vnc = FakeVNC()
        env = TartMacDesktop(name="macos", base_vm="base", run=run, popen=lambda *a, **k: Proc(),
                             vnc_factory=lambda host: vnc, sleep=lambda s: None)
        evidence = env.start("r1")
        self.assertEqual((evidence["vm_backend"], evidence["screen"]), ("tart", [1024, 768]))
        self.assertEqual(calls[0][:2], ["tart", "list"])
        self.assertEqual(calls[1][:3], ["tart", "clone", "base"])
        env.act(Action("click", x=50, y=50), (512, 384))
        self.assertIn(("p", 100, 100, 1), vnc.events)
        env.act(Action("key", keys=("meta_l", "c")), (512, 384))
        self.assertEqual([e for e in vnc.events if e[0] == "k"][:2], [("k", 0xFFEB, True), ("k", ord("c"), True)])
        self.assertEqual(env.guest.run("echo hi").returncode, 0)
        self.assertIn(["tart", "exec"], [c[:2] for c in calls])
        env.stop()
        self.assertEqual(calls[-1][:2], ["tart", "delete"])
