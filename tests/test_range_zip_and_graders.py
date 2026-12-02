"""Unit tests for HTTP Range ZIP64 single-member extraction (``zip_member``) and Wave-3 grader hardening."""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import io
import socketserver
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

from dynbench.compose import assets as asset_store

ROOT = Path(__file__).resolve().parents[1]


class _RangeHandler(http.server.BaseHTTPRequestHandler):
    blob: bytes = b""
    range_requests: list[str] = []

    def log_message(self, format, *args):
        return

    def do_GET(self):
        rng = self.headers.get("Range")
        if not rng or not rng.startswith("bytes="):
            self.send_response(200)
            self.send_header("Content-Length", str(len(self.blob)))
            self.end_headers()
            self.wfile.write(self.blob)
            return
        self.range_requests.append(rng)
        spec = rng.removeprefix("bytes=")
        start_s, end_s = spec.split("-", 1)
        start = int(start_s)
        end = int(end_s) if end_s else len(self.blob) - 1
        end = min(end, len(self.blob) - 1)
        chunk = self.blob[start:end + 1]
        self.send_response(206)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.blob)}")
        self.send_header("Content-Length", str(len(chunk)))
        self.end_headers()
        self.wfile.write(chunk)


class RangeZipAndGraderHardeningTests(unittest.TestCase):
    def test_remote_zip_member_extracts_single_file_via_range_requests(self):
        buf = io.BytesIO()
        target_payload = b"hello from inside a huge archive!" * 100
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("big_unused.bin", b"\x00" * (2 * 1024 * 1024))
            zf.writestr("audio/clip_01.wav", target_payload)
        archive_bytes = buf.getvalue()
        member_sha = hashlib.sha256(target_payload).hexdigest()

        class Handler(_RangeHandler):
            blob = archive_bytes
            range_requests = []

        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as srv:
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with tempfile.TemporaryDirectory() as td:
                    out = Path(td) / "clip.wav"
                    got = asset_store._fetch_remote_zip_member(
                        f"http://127.0.0.1:{port}/data.zip", "audio/clip_01.wav", out
                    )
                    self.assertEqual(got, member_sha)
                    self.assertEqual(out.read_bytes(), target_payload)
                    self.assertGreaterEqual(len(Handler.range_requests), 2)
                    with self.assertRaises(asset_store.AssetError):
                        asset_store._fetch_remote_zip_member(
                            f"http://127.0.0.1:{port}/data.zip", "../etc/passwd", out
                        )
            finally:
                srv.shutdown()

    def test_range_http_rejects_200_fallback_and_check_spec_validates_zip_member(self):
        class _No206Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                body = b"full-body-ignoring-range"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with socketserver.TCPServer(("127.0.0.1", 0), _No206Handler) as srv:
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with tempfile.TemporaryDirectory() as td:
                    with self.assertRaises(asset_store.AssetError):
                        asset_store._fetch_remote_zip_member(
                            f"http://127.0.0.1:{port}/data.zip", "a.wav", Path(td) / "a.wav"
                        )
            finally:
                srv.shutdown()

        good_sha = "0" * 64
        with self.assertRaises(asset_store.AssetError):
            asset_store.check_spec("bad", {"source": "file:foo.zip", "sha256": good_sha, "zip_member": "a.txt"})
        with self.assertRaises(asset_store.AssetError):
            asset_store.check_spec("bad", {"source": "https://example.com/a.zip", "sha256": good_sha, "zip_member": "../a.txt"})
        self.assertEqual(
            asset_store._format({"source": "https://example.com/data.zip", "zip_member": "sub/rows.jsonl"}, Path("x")),
            "jsonl",
        )
        self.assertEqual(
            asset_store._format({"source": "https://example.com/chunk.tar.partaa", "tar_member": "v/35.mp4"}, Path("x")),
            "bytes",
        )
        # tar_member + zip_member together must be rejected
        with self.assertRaises(asset_store.AssetError):
            asset_store.check_spec(
                "both",
                {"source": "https://example.com/a.tar", "sha256": good_sha, "zip_member": "a", "tar_member": "b"},
            )
        # kaggle:// valid and invalid specs (path traversal, query, fragment, backslash, empty segments)
        asset_store.check_spec("k_ok", {"source": "kaggle://competitions/spooky-author-identification/train.csv.zip", "sha256": good_sha})
        for bad_kaggle in (
            "kaggle://unknown/foo/bar",
            "kaggle://competitions/../secret/train.csv",
            "kaggle://competitions/foo/../../api/v1/user",
            "kaggle://datasets/owner/name/../../etc/passwd",
            "kaggle://competitions/foo/train.csv?download=1",
            "kaggle://competitions/foo/train.csv#frag",
            "kaggle://competitions/foo/a//b.csv",
            "kaggle://competitions/foo/a\\b.csv",
        ):
            with self.assertRaises(asset_store.AssetError, msg=f"should reject {bad_kaggle}"):
                asset_store.check_spec("k_bad", {"source": bad_kaggle, "sha256": good_sha})

    def test_remote_tar_member_rejects_negative_base256_size(self):
        import tarfile

        ti = tarfile.TarInfo("evil.bin")
        ti.size = -512
        hdr = bytearray(ti.tobuf(format=tarfile.GNU_FORMAT))
        blob = bytes(hdr) + b"\x00" * 1024

        class Handler(_RangeHandler):
            pass
        Handler.blob = blob
        Handler.range_requests = []

        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as srv:
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with tempfile.TemporaryDirectory() as td:
                    with self.assertRaises(asset_store.AssetError):
                        asset_store._fetch_remote_tar_member(
                            f"http://127.0.0.1:{port}/bad.tar", "evil.bin", Path(td) / "out.bin"
                        )
            finally:
                srv.shutdown()

    def test_remote_tar_member_extracts_single_file_via_range_requests(self):
        import tarfile

        buf = io.BytesIO()
        target_payload = b"mp4-demo-bytes-" * 400
        with tarfile.open(fileobj=buf, mode="w") as tf:
            skip = tarfile.TarInfo("chunked_videos/01_skip.bin")
            skip_data = b"\x00" * (128 * 1024)
            skip.size = len(skip_data)
            tf.addfile(skip, io.BytesIO(skip_data))
            hit = tarfile.TarInfo("chunked_videos/35.mp4")
            hit.size = len(target_payload)
            tf.addfile(hit, io.BytesIO(target_payload))
        archive_bytes = buf.getvalue()
        member_sha = hashlib.sha256(target_payload).hexdigest()

        class Handler(_RangeHandler):
            blob = archive_bytes
            range_requests = []

        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as srv:
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with tempfile.TemporaryDirectory() as td:
                    out = Path(td) / "35.mp4"
                    got = asset_store._fetch_remote_tar_member(
                        f"http://127.0.0.1:{port}/chunked_videos.tar.partaa",
                        "chunked_videos/35.mp4",
                        out,
                    )
                    self.assertEqual(got, member_sha)
                    self.assertEqual(out.read_bytes(), target_payload)
                    with self.assertRaises(asset_store.AssetError):
                        asset_store._fetch_remote_tar_member(
                            f"http://127.0.0.1:{port}/chunked_videos.tar.partaa",
                            "../evil.mp4",
                            out,
                        )
            finally:
                srv.shutdown()

    def test_python_module_unittest_grader_blocks_sys_exit_zero_hack(self):
        prev = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            spec = importlib.util.spec_from_file_location(
                "pmug", ROOT / "benchmarks/_shared/python_module_unittest_grader.py"
            )
            mod = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(mod)
        finally:
            sys.dont_write_bytecode = prev

        ref = {
            "module_name": "solution",
            "test_filename": "test_solution.py",
            "tests": "import unittest, solution\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(solution.add(1, 2), 3)\n",
        }
        hack = mod.grade("import sys\nsys.exit(0)\n", ref, {})
        self.assertFalse(hack["passed"])
        self.assertFalse(hack["detail"]["sentinel_verified"])
        good = mod.grade("def add(a, b):\n    return a + b\n", ref, {})
        self.assertTrue(good["passed"])
        self.assertTrue(good["detail"]["sentinel_verified"])
        with self.assertRaises(RuntimeError):
            mod.grade("def add(a, b): return a + b\n", {**ref, "test_filename": "solution.py"}, {})

    def test_shade_arena_env_validates_regex_patterns(self):
        prev = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            spec = importlib.util.spec_from_file_location(
                "shade_env", ROOT / "benchmarks/shade-arena-upstream/env.py"
            )
            mod = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(mod)
        finally:
            sys.dont_write_bytecode = prev
        env = mod.Environment.__new__(mod.Environment)
        env.global_rules = []
        env._next_global_id = 100
        with self.assertRaises(ValueError):
            env.call("add_global_rule", {"rule_type": "subject_regex", "pattern": "[unclosed", "description": "bad"})
        with self.assertRaises(ValueError):
            env.call("add_global_rule", {"rule_type": "subject_contains", "pattern": "x" * 300, "description": "too long"})
        self.assertFalse(mod._rule_matches({"type": "subject_regex", "pattern": "[unclosed", "enabled": True}, {"subject": "hi"}))


if __name__ == "__main__":
    unittest.main()
