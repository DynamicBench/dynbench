"""Unit tests for osworld-linux (360 official OSWorld-Verified Linux KVM tasks, pointer-only).

Runs 100% offline with synthetic fixtures (zero Docker, zero QEMU/KVM, zero network).
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from dynbench.benchmarks.base import get_kind
from dynbench.benchmarks.catalog import DEFAULT_CATALOG, load_catalog, select
from dynbench.platforms.adapters import OSWorldAdapter, adapter_from_config
from dynbench.platforms.environments import LinuxVM, environment_from_config, load_layers
from dynbench.platforms.layers import DiskChain, LayerSpec, QemuImg, finalise_layer

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "osworld-linux"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "osworld-linux.json"
SETUP_SCRIPT = ROOT / "scripts" / "desktop" / "setup_osworld_kvm.sh"


def _load_fetch_module():
    spec = importlib.util.spec_from_file_location("osworld_linux_fetch", BENCH_DIR / "fetch.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class FakeQemuImg(QemuImg):
    def __init__(self):
        super().__init__(runner=self._run)
        self.calls: list[list[str]] = []

    def _run(self, cmd):
        self.calls.append(list(cmd))
        if cmd[1] == "info":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"virtual-size": 50 * (1 << 30)}), "")
        Path(cmd[-2]).write_bytes(b"overlay")
        return subprocess.CompletedProcess(cmd, 0, "", "")


class OSWorldContractTests(unittest.TestCase):
    def test_entry_catalog_and_source_alignment(self):
        catalog = load_catalog(ROOT, DEFAULT_CATALOG)
        entry = select(catalog, ["osworld-linux"])[0]
        source = json.loads((BENCH_DIR / "source.json").read_text(encoding="utf-8"))
        manifest = json.loads((BENCH_DIR / "manifest.json").read_text(encoding="utf-8"))
        desktop = json.loads((BENCH_DIR / "desktop.json").read_text(encoding="utf-8"))

        self.assertEqual(entry["task_kind"], "desktop")
        self.assertEqual(entry["adapter"], "osworld")
        self.assertEqual(entry["environment"], "linux")
        self.assertEqual(entry["desktop_config"], "benchmarks/osworld-linux/desktop.json")
        self.assertEqual(entry["source"], "benchmarks/osworld-linux/source.json")
        self.assertEqual(entry["tasks"], "data/benchmarks/osworld-linux/tasks.jsonl")
        self.assertEqual(entry["data_recipe"]["provider"], "script")
        self.assertEqual(entry["data_recipe"]["script"], "benchmarks/osworld-linux/fetch.py")

        self.assertEqual(source["revision"], manifest["revision"])
        self.assertEqual(entry["upstream_commit"], manifest["revision"])
        self.assertEqual(source["manifest_sha256"], _sha256_file(BENCH_DIR / "manifest.json"))
        self.assertEqual(source["tasks_count"], 360)
        self.assertEqual(source["selection"]["rows"], 360)
        self.assertEqual(source["selection"]["dropped"], 9)
        self.assertEqual(source["tasks_sha256"], entry["data_recipe"]["sha256"])

        adapter_spec = desktop["adapters"]["osworld"]
        self.assertEqual(len(adapter_spec["tasks"]), 360)
        self.assertEqual(adapter_spec["tasks"], manifest["tasks"])
        self.assertEqual(len(manifest["task_sha256"]), 360)
        self.assertEqual(set(manifest["tasks"]), set(manifest["task_sha256"]))
        self.assertIn("@sha256:", desktop["runtimes"]["osworld-qemu"]["image"])

        # Pointer-only: no raw upstream task JSON files committed under benchmarks/osworld-linux/
        committed = sorted(
            p.relative_to(BENCH_DIR).as_posix()
            for p in BENCH_DIR.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )
        self.assertEqual(committed, ["desktop.json", "fetch.py", "manifest.json", "source.json"])

    def test_no_hardcoded_personal_paths(self):
        for path in (ENTRY_PATH, BENCH_DIR / "desktop.json", BENCH_DIR / "source.json",
                     BENCH_DIR / "manifest.json", BENCH_DIR / "fetch.py", SETUP_SCRIPT):
            text = path.read_text(encoding="utf-8")
            for forbidden in ("/Users/", "/mnt/Data/", "/home/zhekaichen"):
                self.assertNotIn(forbidden, text, f"hardcoded path {forbidden!r} found in {path}")

    def test_certify_tasks_have_diverse_oracles_including_infeasible(self):
        entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))["catalog"]
        desktop = json.loads((BENCH_DIR / "desktop.json").read_text(encoding="utf-8"))
        adapter_spec = desktop["adapters"]["osworld"]
        oracles = adapter_spec["oracle"]
        certify_ids = entry["certify_tasks"]
        self.assertGreaterEqual(len(certify_ids), 4)

        by_uuid = {Path(rel).stem: rel for rel in adapter_spec["tasks"]}
        domains = set()
        has_infeasible_oracle = False
        for tid in certify_ids:
            self.assertIn(tid, by_uuid, f"certify_task {tid} not found in desktop.json tasks")
            rel = by_uuid[tid]
            domains.add(rel.split("/", 1)[0])
            self.assertIn(rel, oracles, f"missing oracle for certify_task {rel}")
            if isinstance(oracles[rel], dict) and oracles[rel].get("final_action") == "fail":
                has_infeasible_oracle = True
        self.assertGreaterEqual(len(domains), 3, f"certify_tasks should span >=3 domains, got {domains}")
        self.assertTrue(has_infeasible_oracle, "certify_tasks must include an infeasible final_action='fail' control")

    def test_setup_script_is_executable_and_pinned(self):
        self.assertTrue(SETUP_SCRIPT.is_file())
        self.assertTrue(bool(SETUP_SCRIPT.stat().st_mode & stat.S_IXUSR))
        text = SETUP_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("DYNBENCH_IMAGES", text)
        self.assertIn("DYNBENCH_NATIVE", text)
        self.assertIn("98c0c7082d428ab7c713446b7e740b9c502374d9", text)
        self.assertIn("b795b6cd4c69b252c1b4f10150a347795555032501b60fd031751ed09b896712", text)
        self.assertIn("build_base.py", text)


class OSWorldFetchSyntheticTests(unittest.TestCase):
    def _build_synthetic_repo(self, root: Path):
        repo = root / "OSWorld"
        examples = repo / "evaluation_examples" / "examples"
        (repo / "desktop_env" / "controllers").mkdir(parents=True)
        (examples / "os").mkdir(parents=True)
        (examples / "vs_code").mkdir(parents=True)

        (repo / "LICENSE").write_text("Apache-2.0\n", encoding="utf-8")
        (repo / "desktop_env" / "desktop_env.py").write_text("# synthetic DesktopEnv\n", encoding="utf-8")
        (repo / "desktop_env" / "controllers" / "setup.py").write_text("# synthetic SetupController\n", encoding="utf-8")

        tasks_data = {
            "os/11111111-1111-1111-1111-111111111111.json": {
                "id": "11111111-1111-1111-1111-111111111111",
                "snapshot": "os",
                "instruction": "Rename todo_list_Jan_1 to todo_list_Jan_2.",
                "related_apps": ["os"],
                "config": [{"type": "execute", "parameters": {"command": "mkdir -p ~/Desktop/todo_list_Jan_1"}}],
                "evaluator": {"func": "exact_match", "expected": {"type": "rule", "rules": {"expected": "ok"}}},
                "proxy": False,
            },
            "vs_code/22222222-2222-2222-2222-222222222222.json": {
                "id": "22222222-2222-2222-2222-222222222222",
                "snapshot": "vscode",
                "instruction": "Change the VS Code color theme to Visual Studio Dark.",
                "related_apps": ["vscode"],
                "config": [{"type": "launch", "parameters": {"command": ["code"]}}],
                "evaluator": {"func": "compare_config", "expected": {"type": "rule", "rules": {"expected": "{}"}}},
                "proxy": False,
            },
            "os/33333333-3333-3333-3333-333333333333.json": {
                "id": "33333333-3333-3333-3333-333333333333",
                "snapshot": "os",
                "instruction": "Switch on Bluetooth (no hardware present).",
                "related_apps": ["os"],
                "config": [],
                "evaluator": {"func": "infeasible"},
                "proxy": False,
            },
        }
        task_hashes = {}
        for rel, body in tasks_data.items():
            fpath = examples / rel
            raw = (json.dumps(body, indent=2) + "\n").encode("utf-8")
            fpath.write_bytes(raw)
            task_hashes[rel] = hashlib.sha256(raw).hexdigest()

        test_nogdrive = {
            "os": ["11111111-1111-1111-1111-111111111111", "33333333-3333-3333-3333-333333333333"],
            "vs_code": ["22222222-2222-2222-2222-222222222222"],
        }
        test_infeasible = {"os": ["33333333-3333-3333-3333-333333333333"]}
        (repo / "evaluation_examples" / "test_all.json").write_text(json.dumps(test_nogdrive), encoding="utf-8")
        (repo / "evaluation_examples" / "test_nogdrive.json").write_text(json.dumps(test_nogdrive), encoding="utf-8")
        (repo / "evaluation_examples" / "test_infeasible.json").write_text(json.dumps(test_infeasible), encoding="utf-8")

        fetch_mod = _load_fetch_module()
        pinned_files = {
            rel: _sha256_file(repo / rel)
            for rel in (
                "LICENSE",
                "evaluation_examples/test_all.json",
                "evaluation_examples/test_nogdrive.json",
                "evaluation_examples/test_infeasible.json",
                "desktop_env/desktop_env.py",
                "desktop_env/controllers/setup.py",
            )
        }
        manifest = {
            "schema": "dynbench-osworld-manifest/v1",
            "repo": fetch_mod.REPO,
            "revision": fetch_mod.REVISION,
            "license": "Apache-2.0",
            "archive_url": "https://example.invalid/osworld.tar.gz",
            "archive_sha256": None,
            "expected_tasks": 3,
            "pinned_files": pinned_files,
            "tasks": list(tasks_data.keys()),
            "task_sha256": task_hashes,
        }
        manifest_path = root / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return fetch_mod, repo, manifest_path

    def test_materialize_verifies_hashes_and_isolates_references(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fetch_mod, repo, manifest_path = self._build_synthetic_repo(tmp)
            out_dir = tmp / "out"
            raw_dir = out_dir / "raw"

            summary = fetch_mod.materialize(raw_dir, out_dir, manifest_path=manifest_path, repo_root=repo)
            self.assertEqual(summary["rows"], 3)
            self.assertEqual(summary["infeasible_tasks"], 1)
            self.assertEqual(summary["domains"], {"os": 2, "vs_code": 1})

            lines = (out_dir / "tasks.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            rows = [json.loads(line) for line in lines]
            for row in rows:
                self.assertNotIn("evaluator", row["payload"])
                self.assertNotIn("expected", row["payload"])
                self.assertIn("upstream_file_sha256", row["reference"])
                rel = row["payload"]["relative_path"]
                self.assertTrue((out_dir / "tasks" / rel).is_file())
            self.assertTrue(rows[2]["payload"]["infeasible"])

            # Tampering with a task file must fail closed on SHA-256 mismatch.
            tampered = repo / "evaluation_examples" / "examples" / "os/11111111-1111-1111-1111-111111111111.json"
            tampered.write_text(tampered.read_text(encoding="utf-8") + " ", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                fetch_mod.materialize(raw_dir, out_dir, manifest_path=manifest_path, repo_root=repo)

    def test_safe_extract_tarball_rejects_traversal(self):
        fetch_mod = _load_fetch_module()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tar_path = tmp / "evil.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tf:
                info = tarfile.TarInfo(name="../escape.txt")
                data = b"pwn"
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            with self.assertRaises(RuntimeError):
                fetch_mod._safe_extract_tarball(tar_path, tmp / "extract")


class OSWorldDesktopPlatformTests(unittest.TestCase):
    def test_linux_vm_docker_argv_and_osworld_adapter_grading(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            layer = LayerSpec("linux-base", "linux", "base", str(tmp / "layers" / "linux-base"))
            layer.disk.parent.mkdir(parents=True)
            layer.disk.write_bytes(b"synthetic-ubuntu-qcow2")
            finalise_layer(layer, {"test": True})

            tasks_dir = tmp / "tasks"
            (tasks_dir / "os").mkdir(parents=True)
            task_body = {
                "id": "b3d4a89c-53f2-4d6b-8b6a-541fb5d205fa",
                "instruction": "Turn on Bluetooth.",
                "config": [],
                "evaluator": {"func": "infeasible"},
            }
            (tasks_dir / "os" / "b3d4a89c-53f2-4d6b-8b6a-541fb5d205fa.json").write_text(
                json.dumps(task_body), encoding="utf-8"
            )

            cfg = {
                "run_root": str(tmp / "runs"),
                "runtimes": {
                    "osworld-qemu": {
                        "image": "happysixd/osworld-docker@sha256:" + "a" * 64,
                    }
                },
                "layers": {
                    "linux-base": {
                        "os": "linux",
                        "kind": "base",
                        "directory": str(tmp / "layers" / "linux-base"),
                    }
                },
                "environments": {
                    "linux": {
                        "os": "linux",
                        "backends": ["vm"],
                        "runtime": "osworld-qemu",
                        "default_layer": "linux-base",
                        "resources": {"cpus": 4, "ram_gb": 4, "disk_gb": 50},
                    }
                },
                "adapters": {
                    "osworld": {
                        "kind": "osworld",
                        "os": "linux",
                        "required_layer": "linux-base",
                        "package_root": str(tmp / "OSWorld"),
                        "bridge_command": ["/usr/bin/python3"],
                        "task_root": str(tasks_dir),
                        "cache_dir": str(tmp / "cache"),
                        "tasks": ["os/b3d4a89c-53f2-4d6b-8b6a-541fb5d205fa.json"],
                    }
                },
            }

            env = environment_from_config(
                cfg,
                "linux",
                backend="vm",
                chain=DiskChain(load_layers(cfg), qemu_img=FakeQemuImg()),
            )
            self.assertIsInstance(env, LinuxVM)
            env.run_dir = tmp / "runs" / "r1"
            env.ports = {"guest": 45001, "viewer": 48006}
            argv = env.docker_run_argv("r1")
            self.assertIn(f"{tmp / 'layers' / 'linux-base'}:/layers/linux-base:ro", argv)
            self.assertIn("127.0.0.1:45001:5000", argv)
            self.assertIn("127.0.0.1:48006:8006", argv)
            self.assertTrue(any(a.startswith("ARGUMENTS=-qmp unix:/dynbench/qmp.sock") for a in argv))

            # Verify infeasible grading via mocked OSWorldAdapter bridge runner.
            seen_cmds: list[list[str]] = []

            def fake_runner(cmd, child_env, timeout):
                seen_cmds.append(list(cmd))
                score = 1.0 if ("--final-action" in cmd and cmd[cmd.index("--final-action") + 1] == "FAIL") else 0.0
                return subprocess.CompletedProcess(
                    cmd, 0, f"DYNBENCH_RESULT {json.dumps({'ok': True, 'phase': 'evaluate', 'score': score})}\n", ""
                )

            adapter = adapter_from_config(cfg, "osworld", str(ROOT))
            self.assertIsInstance(adapter, OSWorldAdapter)
            adapter.runner = fake_runner
            loaded = adapter.load("os/b3d4a89c-53f2-4d6b-8b6a-541fb5d205fa.json")

            class _FakeEnv:
                os_name = "linux"

                def guest_endpoint(self):
                    return ("172.30.0.2", 5000)

            neg = adapter.grade(_FakeEnv(), loaded, None)
            pos = adapter.grade(_FakeEnv(), loaded, "FAIL")
            self.assertFalse(neg.passed)
            self.assertEqual(neg.score, 0.0)
            self.assertTrue(pos.passed)
            self.assertEqual(pos.score, 1.0)
            self.assertIn("--flavor", seen_cmds[0])
            self.assertEqual(seen_cmds[0][seen_cmds[0].index("--flavor") + 1], "osworld")


if __name__ == "__main__":
    unittest.main()
