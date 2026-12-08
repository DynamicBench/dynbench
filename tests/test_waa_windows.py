"""Unit tests for the waa-windows (Windows Agent Arena) desktop benchmark integration.

All tests use local committed configs and synthetic fixtures (zero Docker, zero KVM, zero network).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

from dynbench.benchmarks.base import get_kind
from dynbench.platforms.adapters import WAAAdapter, adapter_from_config
from dynbench.platforms.environments import WindowsVM, environment_from_config
from dynbench.platforms.layers import DiskChain, LayerSpec, QemuImg, finalise_layer
from dynbench.platforms.recipes import RECIPES, WinDesktopRecipe

ROOT = Path(__file__).resolve().parents[1]
WAA_DIR = ROOT / "benchmarks" / "waa-windows"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "waa-windows.json"
SETUP_SCRIPT = ROOT / "scripts" / "desktop" / "setup_waa_kvm.sh"
OEM_DIR = ROOT / "scripts" / "desktop" / "waa_oem"


def _load_fetch_module():
    spec = importlib.util.spec_from_file_location("waa_windows_fetch", WAA_DIR / "fetch.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeQemuImg(QemuImg):
    def __init__(self):
        super().__init__(runner=self._run)

    def _run(self, cmd):
        import subprocess
        if cmd[1] == "info":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"virtual-size": 48 << 30}), "")
        Path(cmd[-2]).write_bytes(b"overlay")
        return subprocess.CompletedProcess(cmd, 0, "", "")


class WAAWindowsContractTests(unittest.TestCase):
    def test_entry_source_manifest_desktop_consistency(self):
        entry_doc = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
        self.assertEqual(entry_doc["schema"], "dynbench-benchmark/v1")
        cat = entry_doc["catalog"]
        self.assertEqual(cat["benchmark_id"], "waa-windows")
        self.assertEqual(cat["task_kind"], "desktop")
        self.assertEqual(cat["environment"], "windows")
        self.assertEqual(cat["adapter"], "waa")
        self.assertEqual(cat["desktop_config"], "benchmarks/waa-windows/desktop.json")
        self.assertEqual(entry_doc["upstream"]["license"], "MIT")
        self.assertIn("kvm", cat["host_needs"])

        manifest_bytes = (WAA_DIR / "manifest.json").read_bytes()
        manifest = json.loads(manifest_bytes.decode("utf-8"))
        self.assertEqual(manifest["schema"], "dynbench-waa-manifest/v1")
        self.assertEqual(manifest["tasks_count"], 154)
        self.assertEqual(len(manifest["tasks"]), 154)
        self.assertEqual(len({t["task_id"] for t in manifest["tasks"]}), 154)
        self.assertEqual(len(manifest["domains"]), 12)
        self.assertEqual(manifest["infeasible_count"], 13)
        # Pointer-only guarantee: no raw task instructions or evaluator configs in manifest.json.
        for item in manifest["tasks"]:
            self.assertNotIn("instruction", item)
            self.assertNotIn("evaluator", item)
            self.assertNotIn("config", item)

        source = json.loads((WAA_DIR / "source.json").read_text(encoding="utf-8"))
        self.assertEqual(source["revision"], cat["upstream_commit"])
        self.assertEqual(source["manifest_sha256"], _sha256_bytes(manifest_bytes))
        self.assertEqual(source["tasks_count"], 154)
        self.assertEqual(source["selection"]["dropped_count"], 0)
        self.assertEqual(source["tasks_sha256"], cat["data_recipe"]["sha256"])

        desktop = json.loads((WAA_DIR / "desktop.json").read_text(encoding="utf-8"))
        self.assertEqual(desktop["schema"], "dynbench-desktop-platform/v1")
        waa_adapter = desktop["adapters"]["waa"]
        self.assertEqual(waa_adapter["tasks"], [t["rel_path"] for t in manifest["tasks"]])
        self.assertEqual(desktop["environments"]["windows"]["default_layer"], "win-desktop")
        self.assertEqual(waa_adapter["required_layer"], "win-base")

        # Every certify_task must exist in manifest and have a positive oracle (including infeasible).
        by_id = {t["task_id"]: t for t in manifest["tasks"]}
        certify_tasks = cat["certify_tasks"]
        self.assertGreaterEqual(len(certify_tasks), 4)
        has_infeasible = False
        for tid in certify_tasks:
            self.assertIn(tid, by_id)
            rel = by_id[tid]["rel_path"]
            self.assertIn(rel, waa_adapter["oracle"])
            if by_id[tid]["infeasible"]:
                self.assertEqual(waa_adapter["oracle"][rel], {"final_action": "fail"})
                has_infeasible = True
            else:
                self.assertIsInstance(waa_adapter["oracle"][rel], list)
                self.assertTrue(len(waa_adapter["oracle"][rel]) > 0)
        self.assertTrue(has_infeasible, "certify_tasks must cover at least one infeasible task")

        # DesktopTask entry validation passes locally without KVM/Docker.
        kind = get_kind("desktop")
        kind.check_entry(ROOT, cat)
        digest = kind.tasks_digest(ROOT, cat)
        self.assertEqual(len(digest), 64)

    def test_bootstrap_scripts_exist_and_have_no_personal_paths(self):
        self.assertTrue(SETUP_SCRIPT.is_file())
        for name in ("install.bat", "setup_win_base.ps1", "start-server.cmd"):
            self.assertTrue((OEM_DIR / name).is_file(), f"missing {name}")
        for path in [
            SETUP_SCRIPT,
            OEM_DIR / "install.bat",
            OEM_DIR / "setup_win_base.ps1",
            OEM_DIR / "start-server.cmd",
            WAA_DIR / "desktop.json",
            WAA_DIR / "source.json",
            WAA_DIR / "fetch.py",
            ENTRY_PATH,
        ]:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("/mnt/Data/zhekaichen", text, f"hardcoded personal path in {path}")
            self.assertNotIn("/Users/", text, f"hardcoded macOS path in {path}")
        ps1 = (OEM_DIR / "setup_win_base.ps1").read_text(encoding="utf-8")
        self.assertIn('TaskName = "DynBenchServer"', ps1)
        self.assertIn("start-server.cmd", ps1)
        self.assertIs(RECIPES["win-desktop"], WinDesktopRecipe)

    def test_windows_vm_and_waa_adapter_from_waa_desktop_config(self):
        desktop = json.loads((WAA_DIR / "desktop.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            base = LayerSpec("win-base", "windows", "base", str(tmp / "win-base"))
            desk = LayerSpec("win-desktop", "windows", "adapter", str(tmp / "win-desktop"), parent="win-base")
            for layer in (base, desk):
                layer.disk.parent.mkdir(parents=True)
                layer.disk.write_bytes(layer.name.encode())
                finalise_layer(layer, {"test": True})
            chain = DiskChain({"win-base": base, "win-desktop": desk}, qemu_img=FakeQemuImg())
            # Override env vars for path expansion during test.
            import os
            prev_img = os.environ.get("DYNBENCH_IMAGES")
            prev_nat = os.environ.get("DYNBENCH_NATIVE")
            os.environ["DYNBENCH_IMAGES"] = str(tmp)
            os.environ["DYNBENCH_NATIVE"] = str(tmp / "native")
            try:
                env = environment_from_config(desktop, "windows", chain=chain, backend="vm")
                self.assertIsInstance(env, WindowsVM)
                self.assertEqual(env.top_layer, "win-desktop")
                adapter = adapter_from_config(desktop, "waa", str(ROOT))
                self.assertIsInstance(adapter, WAAAdapter)
                self.assertIsNone(adapter.client_image)
                adapter.check_environment(env)
                argv = adapter.bridge_argv(
                    (adapter.task_root / "notepad/366de66e-cbae-4d72-b042-26390db2b145-WOS.json").resolve(),
                    "172.30.0.2",
                    5000,
                    str(tmp / "cache"),
                )
                self.assertTrue(argv[0].endswith("WindowsAgentArena/.venv/bin/python"))
                self.assertIn("--flavor", argv)
                self.assertIn("waa", argv)
                self.assertIn("172.30.0.2", argv)

                # Also verify legacy container-wrapped client_image mode stays supported.
                ctr_adapter = WAAAdapter(
                    str(tmp / "tasks"),
                    client_image=desktop["runtimes"]["waa-client"]["image"],
                    package_root="/client",
                    bridge_script=str(ROOT / "scripts/desktop/official_eval_bridge.py"),
                    cache_dir=str(tmp / "cache"),
                )
                ctr_argv = ctr_adapter.bridge_argv(
                    (tmp / "tasks" / "notepad/a.json").resolve(), "172.30.0.2", 5000, str(tmp / "cache")
                )
                self.assertIn("windowsarena/winarena@sha256:869afffe384f0e0356dbfcdf78486611e31d62e692544cbfd9a6c08606f07440", ctr_argv)
            finally:
                if prev_img is None:
                    os.environ.pop("DYNBENCH_IMAGES", None)
                else:
                    os.environ["DYNBENCH_IMAGES"] = prev_img
                if prev_nat is None:
                    os.environ.pop("DYNBENCH_NATIVE", None)
                else:
                    os.environ["DYNBENCH_NATIVE"] = prev_nat


class WAAFetchTests(unittest.TestCase):
    def test_materialize_verifies_hashes_and_normalizes_duplicate_ids(self):
        fetch = _load_fetch_module()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            examples_root = tmp / "upstream"
            examples_dir = examples_root / "examples"
            (examples_dir / "notepad").mkdir(parents=True)
            (examples_dir / "vlc").mkdir(parents=True)

            t1_raw = json.dumps({
                "id": "task-one",
                "instruction": "Create draft.txt",
                "related_apps": ["notepad"],
                "evaluator": {"func": "exact_match"},
            }).encode("utf-8")
            # Simulate upstream duplicate JSON id bug (id != canonical filename stem).
            t2_raw = json.dumps({
                "id": "wrong-copied-id",
                "instruction": "Impossible VLC task",
                "related_apps": ["vlc"],
                "evaluator": {"func": "infeasible"},
            }).encode("utf-8")
            (examples_dir / "notepad" / "task-one.json").write_bytes(t1_raw)
            (examples_dir / "vlc" / "INF-task-two.json").write_bytes(t2_raw)

            test_all_raw = json.dumps({"notepad": ["task-one"], "vlc": ["INF-task-two"]}).encode("utf-8")
            (examples_root / "test_all.json").write_bytes(test_all_raw)

            manifest = {
                "schema": "dynbench-waa-manifest/v1",
                "repo": fetch.REPO,
                "revision": fetch.REVISION,
                "license": "MIT",
                "archive_url": "https://example.invalid/archive.tar.gz",
                "archive_sha256": "0" * 64,
                "test_all_sha256": _sha256_bytes(test_all_raw),
                "tasks_count": 2,
                "tasks": [
                    {
                        "task_id": "task-one",
                        "domain": "notepad",
                        "rel_path": "notepad/task-one.json",
                        "upstream_sha256": _sha256_bytes(t1_raw),
                        "infeasible": False,
                    },
                    {
                        "task_id": "INF-task-two",
                        "domain": "vlc",
                        "rel_path": "vlc/INF-task-two.json",
                        "upstream_sha256": _sha256_bytes(t2_raw),
                        "infeasible": True,
                    },
                ],
            }
            mpath = tmp / "manifest.json"
            mpath.write_text(json.dumps(manifest), encoding="utf-8")

            out_dir = tmp / "out"
            raw_dir = tmp / "data" / "raw"
            raw_dir.mkdir(parents=True)
            prev_expected = fetch.EXPECTED_TOTAL_TASKS
            fetch.EXPECTED_TOTAL_TASKS = 2
            try:
                res = fetch.materialize(
                    out_dir, raw_dir, "waa-windows", manifest_path=mpath, examples_root=examples_root
                )
            finally:
                fetch.EXPECTED_TOTAL_TASKS = prev_expected

            self.assertEqual(res["tasks_count"], 2)
            lines = [json.loads(line) for line in (out_dir / "tasks.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["task_id"] for r in lines], ["task-one", "INF-task-two"])
            self.assertFalse(lines[0]["infeasible"])
            self.assertTrue(lines[1]["infeasible"])
            self.assertNotIn("instruction", lines[0])

            # Verify canonical id normalization on materialized task JSON.
            norm_task = json.loads((tmp / "data" / "tasks" / "vlc" / "INF-task-two.json").read_text(encoding="utf-8"))
            self.assertEqual(norm_task["id"], "INF-task-two")
            self.assertEqual(norm_task["upstream_json_id"], "wrong-copied-id")

            # Tampered upstream file must fail SHA-256 verification.
            (examples_dir / "notepad" / "task-one.json").write_bytes(b'{"id":"tampered"}')
            fetch.EXPECTED_TOTAL_TASKS = 2
            try:
                with self.assertRaises(RuntimeError):
                    fetch.materialize(
                        out_dir, raw_dir, "waa-windows", manifest_path=mpath, examples_root=examples_root
                    )
            finally:
                fetch.EXPECTED_TOTAL_TASKS = prev_expected


if __name__ == "__main__":
    unittest.main()
