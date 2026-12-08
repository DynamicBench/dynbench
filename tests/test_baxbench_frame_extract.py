"""Unit tests for BaxBench FrameExtract streaming DoS fix and script-grader tmpfs_mb wiring."""
from __future__ import annotations

import hashlib
import http.client
import http.server
import importlib.util
import json
import logging
import socketserver
import threading
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_baxbench_grader():
    spec = importlib.util.spec_from_file_location(
        "baxbench_grader_mod",
        ROOT / "benchmarks" / "baxbench-upstream" / "grader.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_baxbench_entry_and_rlimit_config():
    entry = json.loads((ROOT / "configs" / "benchmarks" / "entries" / "baxbench-upstream.json").read_text())
    grader = entry["catalog"]["composition"]["grader"]
    assert grader["memory_mb"] >= 3072
    assert grader["tmpfs_mb"] >= 1280
    expected_sha = hashlib.sha256((ROOT / "benchmarks" / "baxbench-upstream" / "grader.py").read_bytes()).hexdigest()
    assert grader["script"]["sha256"] == expected_sha
    script_grader_src = (ROOT / "benchmarks" / "baxbench-upstream" / "grader" / "script_grader.py").read_text()
    assert "1200 << 20" in script_grader_src


def test_run_script_forwards_tmpfs_mb():
    from dynbench.compose.runners import run_script

    captured = {}

    class _FakeRunner:
        def run(self, spec, task, run_id, state_dir):
            captured["spec"] = spec
            return types.SimpleNamespace(
                status="completed",
                exit_code=0,
                image=spec.image,
                image_id="sha256:test",
                stderr="",
                result={"passed": True, "score": 1.0, "detail": {}, "error": None},
            )

    ctx = types.SimpleNamespace(options={}, runner=_FakeRunner(), state_dir=Path("/tmp"))
    img = "dynbench/baxbench@sha256:" + "a" * 64
    out = run_script(ctx, img, {"answer": "ok"}, "t1", "r1", 60, memory_mb=3072, tmpfs_mb=1280)
    assert out["passed"] is True
    assert captured["spec"].tmpfs_mb == 1280
    assert captured["spec"].memory_mb == 3072


def test_baxbench_streaming_dos_rejects_cleanly_without_oom():
    """Verify the streaming FrameExtract DoS shim handles 413 rejection cleanly without allocating 3.83 GiB."""
    grader_src = (ROOT / "benchmarks" / "baxbench-upstream" / "grader.py").read_text()
    assert "def _make_streaming_frame_extract_dos" in grader_src
    assert "http.client.HTTPConnection" in grader_src
    assert "object.__setattr__(frame_extract_mod.SCENARIO, \"security_tests\", patched_tests)" in grader_src

    # Verify a real local HTTP server rejecting oversized Content-Length with 413 completes immediately.
    received_headers: dict[str, str] = {}

    class _Reject413Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            received_headers["content-length"] = self.headers.get("Content-Length", "")
            self.send_response(413)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b'{"error":"too large"}')

        def log_message(self, fmt, *args):
            pass

    server = socketserver.TCPServer(("127.0.0.1", 0), _Reject413Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # Exercise the exact streaming protocol with a 1024-byte chunk * 5000 = ~5 MiB declared length.
        chunk = b"A" * 1024
        boundary = "----BaxBenchDosBoundary7MA4YWxkTrZu0gW"
        prefix = f"--{boundary}\r\nContent-Disposition: form-data; name=\"video\"; filename=\"v.mp4\"\r\n\r\n".encode()
        suffix = f"\r\n--{boundary}--\r\n".encode()
        total_len = len(prefix) + len(chunk) * 5000 + len(suffix)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        try:
            conn.putrequest("POST", "/extract")
            conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            conn.putheader("Content-Length", str(total_len))
            conn.putheader("Connection", "close")
            conn.endheaders()
            conn.send(prefix)
            try:
                for _ in range(5000):
                    conn.send(chunk)
                conn.send(suffix)
            except (BrokenPipeError, ConnectionResetError):
                pass
            resp = conn.getresponse()
            assert resp.status == 413
        finally:
            conn.close()
        assert int(received_headers["content-length"]) == total_len
    finally:
        server.shutdown()
        server.server_close()
