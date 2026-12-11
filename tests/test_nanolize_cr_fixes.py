"""Regression tests for Track 3 nanolize simplification & /cr hygiene fixes."""
from __future__ import annotations

import io
import json
import subprocess
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from dynbench.benchmarks.catalog import load_catalog
from dynbench.compose.mcp import McpHost
from dynbench.compose.tools import CompositeToolHost, close_container_proc, json_pipe_readline, json_pipe_send
from dynbench.core.contracts import BenchmarkSource, BenchmarkVersion
from dynbench.discovery.pinned import PinnedSliceAdapter, ReviewRequired, pins
from dynbench.discovery.service import WorkQueue, source_rows, work
from dynbench.platforms.guest import AdbGuest, HttpGuest
from dynbench.platforms.qmp import QMPClient, QMPError
from dynbench.platforms.vnc import RFBClient, RFBError

ROOT = Path(__file__).resolve().parents[1]
SHA_A = "a" * 64
SHA_B = "b" * 64
REV_1 = "1" * 40
REV_2 = "2" * 40


class DiscoveryPinnedSchemaTests(unittest.TestCase):
    def _write_case(self, tmp: Path, source_doc: dict, entry_extra: dict | None = None) -> tuple[Path, dict]:
        src_path = tmp / "source.json"
        src_path.write_text(json.dumps(source_doc), encoding="utf-8")
        entry = {
            "benchmark_id": "demo-upstream",
            "source": "source.json",
            "tasks": "data/benchmarks/demo-upstream/tasks.jsonl",
            "data_recipe": {"provider": "script", "script": "fetch.py", "sha256": SHA_A},
            **(entry_extra or {}),
        }
        return tmp, entry

    def test_pins_extracts_all_source_schemas(self):
        cases = [
            ({"revision": REV_1, "files": {"a.csv": {"sha256": SHA_A, "bytes": 12}}}, {"a.csv": SHA_A}),
            ({"revision": REV_1, "asset_file": "data.csv", "asset_sha256": SHA_A}, {"data.csv": SHA_A}),
            ({"revision": REV_1, "asset_files": {"test.parquet": SHA_A}}, {"test.parquet": SHA_A}),
            ({"revision": REV_1, "upstream_files": {"sp": {"path": "s/test.jsonl", "sha256": SHA_A}}}, {"s/test.jsonl": SHA_A}),
            ({"revision": REV_1, "parquet_path": "data/fast.parquet", "parquet_sha256": SHA_A}, {"data/fast.parquet": SHA_A}),
            ({"revision": REV_1, "shards": [{"relpath": "data/s0.parquet", "sha256": SHA_A}]}, {"data/s0.parquet": SHA_A}),
            ({"revision": REV_1, "assets": {"parquet": "data/train.parquet", "parquet_sha256": SHA_A}}, {"data/train.parquet": SHA_A}),
            ({"revision": REV_1, "assets": [{"file": "data/lvl1.parquet", "sha256": SHA_A}]}, {"data/lvl1.parquet": SHA_A}),
            ({"revision": REV_1, "assets": {"data.zip": SHA_A}}, {"data.zip": SHA_A}),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for doc, expected in cases:
                with self.subTest(keys=sorted(doc.keys())):
                    _, entry = self._write_case(root, doc)
                    p = pins(root, entry)
                    self.assertEqual(p["files"], expected)
                    self.assertEqual(p["revision"], REV_1)

    def test_all_68_certified_hf_benchmarks_have_pins(self):
        cat = {e["benchmark_id"]: e for e in load_catalog(ROOT)["benchmarks"]}
        rows = {r["benchmark_id"]: r for r, _ in source_rows(ROOT / "configs/sources.json")}
        certs = sorted(p.stem for p in (ROOT / "configs/benchmarks/certified").glob("*.json"))
        self.assertGreaterEqual(len(certs), 68)
        missing = []
        for bid in certs:
            row = rows.get(bid)
            if row and row.get("observer") == "hf-dataset":
                p = pins(ROOT, cat[bid])
                if not p["files"] and not p["revision"]:
                    missing.append(bid)
        self.assertEqual(missing, [])

    def test_import_suite_revision_fallback_and_git_blob_compat(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) Revision-only fallback when source.json has no file pins
            _, entry = self._write_case(root, {"revision": REV_1, "tasks_sha256": SHA_B})
            adapter = PinnedSliceAdapter(root)
            with mock.patch.object(adapter, "entry", return_value=entry):
                v_ok = BenchmarkVersion("demo-upstream", REV_1, {"dataset": "org/ds", "files": {"x.parquet": SHA_A}}, {})
                res = adapter.import_suite(root, v_ok, limit=10)
                self.assertEqual(res["content_hash"], SHA_A)  # falls back to data_recipe.sha256 when tasks file absent
                v_moved = BenchmarkVersion("demo-upstream", REV_2, {"dataset": "org/ds", "files": {"x.parquet": SHA_A}}, {})
                with self.assertRaises(ReviewRequired):
                    adapter.import_suite(root, v_moved, limit=10)

            # 2) Non-LFS git-blob vs plain sha256 does not false-positive when revision matches
            _, entry2 = self._write_case(root, {"revision": REV_1, "asset_file": "data.csv", "asset_sha256": SHA_A})
            with mock.patch.object(adapter, "entry", return_value=entry2):
                v_blob_same = BenchmarkVersion("demo-upstream", REV_1, {"dataset": "org/ds", "files": {"data.csv": "git-blob:" + "c" * 40}}, {})
                self.assertEqual(adapter.import_suite(root, v_blob_same, limit=10)["observed_revision"], REV_1)
                v_blob_moved = BenchmarkVersion("demo-upstream", REV_2, {"dataset": "org/ds", "files": {"data.csv": "git-blob:" + "c" * 40}}, {})
                with self.assertRaises(ReviewRequired):
                    adapter.import_suite(root, v_blob_moved, limit=10)

    def test_work_registers_composed_on_demand_adapter(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            cat = {e["benchmark_id"]: e for e in load_catalog(ROOT)["benchmarks"]}
            bid = "browsecomp-upstream"
            p = pins(ROOT, cat[bid])
            src = BenchmarkSource(
                benchmark_id=bid, family="browsecomp", location="hf://datasets/test/ds",
                observer="hf-dataset", adapter="composed-on-demand", license="MIT",
            )
            obs_files = dict(p["files"]) or {"placeholder.parquet": SHA_A}
            ver = BenchmarkVersion(bid, p["revision"], {"dataset": "test/ds", "files": obs_files}, {})
            q = WorkQueue(state)
            try:
                q.enqueue(src, ver)
            finally:
                q.close()
            report = work(state, max_jobs=5)
            self.assertEqual(len(report["jobs"]), 1)
            self.assertEqual(report["jobs"][0]["status"], "finished")


class ResourceCleanupAndHygieneTests(unittest.TestCase):
    def test_qmp_client_closes_stream_on_bad_greeting(self):
        closed = []

        class _FakeFile:
            def readline(self):
                return json.dumps({"not_qmp": True}) + "\n"

            def close(self):
                closed.append(True)

        client = QMPClient("/tmp/fake.qmp", connector=lambda _p: _FakeFile())
        with self.assertRaises(QMPError):
            client.connect()
        self.assertEqual(closed, [True])
        self.assertIsNone(client._file)

    def test_rfb_client_closes_socket_on_bad_handshake(self):
        closed = []

        class _FakeSock:
            def settimeout(self, _t):
                pass

            def recv(self, _n):
                return b"HTTP/1.1 200"

            def close(self):
                closed.append(True)

        with self.assertRaises(RFBError):
            RFBClient("127.0.0.1", 5900, connect=lambda _a, _t: _FakeSock())
        self.assertEqual(closed, [True])

    def test_http_guest_closes_http_error(self):
        closed = []

        class _TrackedHTTPError(urllib.error.HTTPError):
            def close(self):
                closed.append(True)
                super().close()

        def _failing_opener(_req, _timeout):
            raise _TrackedHTTPError("http://127.0.0.1:5000/execute", 500, "err", {}, io.BytesIO(b"err"))

        guest = HttpGuest("127.0.0.1", 5000, opener=_failing_opener)
        res = guest.run("echo hi")
        self.assertEqual(res.returncode, -1)
        self.assertIsNone(guest.read_file("/etc/hosts"))
        self.assertEqual(len(closed), 2)

        # Python 3.11 compatibility: synthetic HTTPError with fp=None must not crash on close().
        def _none_fp_opener(_req, _timeout):
            raise urllib.error.HTTPError("http://127.0.0.1:5000/execute", 502, "bad gw", {}, None)

        guest_none = HttpGuest("127.0.0.1", 5000, opener=_none_fp_opener)
        self.assertEqual(guest_none.run("echo hi").stderr, "http 502")
        self.assertIsNone(guest_none.read_file("/etc/hosts"))

    def test_adb_guest_timeout_returns_error_result(self):
        def _timeout_runner(cmd, timeout):
            raise subprocess.TimeoutExpired(cmd, timeout)

        guest = AdbGuest("127.0.0.1", 5555, runner=_timeout_runner)
        self.assertEqual(guest.connect().stderr, "timeout")
        self.assertEqual(guest.run("ls").stderr, "timeout")
        self.assertEqual(guest.emu("kill").stderr, "timeout")

    def test_pipe_helpers_and_resilient_host_close(self):
        class _FakeProc:
            def __init__(self):
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(b'{"ok": true}\n')
                self.stderr = None

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired(["docker"], timeout)

            def kill(self):
                pass

        proc = _FakeProc()
        json_pipe_send(proc, {"op": "ping"})
        self.assertEqual(proc.stdin.getvalue(), b'{"op": "ping"}\n')
        line = json_pipe_readline(proc, bytearray(), time.monotonic() + 5, "timed out")
        self.assertEqual(json.loads(line), {"ok": True})

        with mock.patch("dynbench.compose.tools.subprocess.run") as run_mock:
            close_container_proc(proc, "docker", "cid-1")
            run_mock.assert_called_once_with(["docker", "rm", "-f", "cid-1"], capture_output=True, timeout=60)

        closed_labels = []

        class _Host:
            def __init__(self, label, fail=False):
                self.name = label
                self.fail = fail

            def close(self):
                closed_labels.append(self.name)
                if self.fail:
                    raise RuntimeError("boom")

        comp = CompositeToolHost([("a", _Host("a")), ("b", _Host("b", fail=True))])
        comp.close()
        self.assertEqual(closed_labels, ["b", "a"])

        closed_labels.clear()
        mcp_host = McpHost([_Host("s1", fail=True), _Host("s2")])
        mcp_host.close()
        self.assertEqual(closed_labels, ["s1", "s2"])


if __name__ == "__main__":
    unittest.main()
