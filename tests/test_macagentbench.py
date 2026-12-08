"""Offline unit tests for macagentbench-upstream and MacAgentBenchAdapter (no VM, no Docker, no network)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.benchmarks.base import get_kind
from dynbench.platforms.adapters import ADAPTER_CLASSES, MacAgentBenchAdapter, adapter_from_config
from dynbench.platforms.agent import run_episode
from dynbench.platforms.environments import DesktopEnvironment, MacOSVM, environment_from_config
from dynbench.platforms.guest import CommandResult, SshGuest
from dynbench.platforms.layers import DiskChain, LayerSpec, QemuImg, finalise_layer
from dynbench.platforms.qmp import encode_png

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmarks" / "macagentbench-upstream"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "macagentbench-upstream.json"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeQemuImg(QemuImg):
    def __init__(self):
        super().__init__(runner=self._run)

    def _run(self, cmd):
        if cmd[1] == "info":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"virtual-size": 1 << 30}), "")
        Path(cmd[-2]).write_bytes(b"overlay")
        return subprocess.CompletedProcess(cmd, 0, "", "")


class _FakeMacEnv(DesktopEnvironment):
    os_name = "macos"
    vm_backend = "vm"

    def __init__(self, guest: SshGuest, chain: DiskChain | None = None):
        self._guest = guest
        self.chain = chain
        self.top_layer = "mac-desktop"
        self.stopped = False

    def start(self, run_id: str) -> dict:
        return {"environment": "macos", "os": "macos", "run_id": run_id}

    def observe(self, max_width: int | None = None):
        png = encode_png(bytes([20, 40, 60] * 4), 2, 2)
        return png, (2, 2), (2, 2)

    def act(self, action, shown):
        return None

    @property
    def guest(self):
        return self._guest

    def stop(self) -> dict:
        self.stopped = True
        return {"container_removed": True, "run_dir_removed": True}

    def evidence(self) -> dict:
        return {"os": "macos"}


class MacAgentBenchStaticContractsTests(unittest.TestCase):
    def test_entry_manifest_source_and_desktop_config_are_consistent(self):
        entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
        source = json.loads((BENCH_DIR / "source.json").read_text(encoding="utf-8"))
        manifest = json.loads((BENCH_DIR / "manifest.json").read_text(encoding="utf-8"))
        desktop = json.loads((BENCH_DIR / "desktop.json").read_text(encoding="utf-8"))

        self.assertEqual(entry["schema"], "dynbench-benchmark/v1")
        cat = entry["catalog"]
        self.assertEqual(cat["benchmark_id"], "macagentbench-upstream")
        self.assertEqual(cat["task_kind"], "desktop")
        self.assertEqual(cat["provenance"], "upstream")
        self.assertEqual(cat["adapter"], "macagentbench")
        self.assertEqual(cat["environment"], "macos")
        self.assertEqual(entry["upstream"]["license"], "MIT")

        # Exact pointer-only hash pins
        manifest_sha = hashlib.sha256((BENCH_DIR / "manifest.json").read_bytes()).hexdigest()
        self.assertEqual(source["manifest_sha256"], manifest_sha)
        self.assertEqual(manifest["expected_task_count"], 676)
        self.assertEqual(len(manifest["task_files_sha256"]), 676)
        self.assertEqual(source["tasks_count"], 676)
        self.assertEqual(source["selection"]["rows"], 676)
        self.assertEqual(source["selection"]["dropped"], 0)
        self.assertEqual(cat["data_recipe"]["sha256"], source["tasks_sha256"])

        # Desktop config alignment & no hardcoded personal paths
        desktop_text = (BENCH_DIR / "desktop.json").read_text(encoding="utf-8")
        self.assertNotIn("/mnt/Data", desktop_text)
        self.assertNotIn("/Users/azily", desktop_text)
        self.assertNotIn("/home/", desktop_text)
        self.assertEqual(len(desktop["adapters"]["macagentbench"]["tasks"]), 676)
        self.assertEqual(len(set(desktop["adapters"]["macagentbench"]["tasks"])), 676)

        # Certify tasks are first in desktop.json and each has an oracle control
        certify_ids = cat["certify_tasks"]
        self.assertEqual(len(certify_ids), 4)
        first_four = desktop["adapters"]["macagentbench"]["tasks"][:4]
        self.assertEqual(
            [f"macagentbench:{p[:-5]}" for p in first_four],
            certify_ids,
        )
        oracles = desktop["adapters"]["macagentbench"]["oracle"]
        for rel in first_four:
            self.assertIn(rel, oracles)
            self.assertTrue(oracles[rel])

        # DesktopTask.check_entry passes cleanly
        get_kind("desktop").check_entry(ROOT, cat)

    def test_eval_bridge_self_test_and_normalization(self):
        bridge = _load_module("mab_eval_bridge", BENCH_DIR / "eval_bridge.py")
        self.assertEqual(bridge.run_self_test(), 0)

        res_ok = bridge.normalize_eval_result(True, "macagentbench:finder/2_1")
        self.assertEqual(res_ok["score"], 1.0)
        self.assertTrue(res_ok["passed"])
        self.assertEqual(res_ok["evaluation_mode"], "legacy")

        res_fail = bridge.normalize_eval_result(False, "macagentbench:finder/2_1")
        self.assertEqual(res_fail["score"], 0.0)
        self.assertFalse(res_fail["passed"])

        class _Partial:
            task_id = "macagentbench:multi_app/calendar_multi_1_1"
            score = 0.5
            completed = False
            n_checkpoints = 2
            n_checkpoints_passed = 1

        res_fg = bridge.normalize_eval_result(_Partial(), "ignored")
        self.assertEqual(res_fg["score"], 0.5)
        self.assertFalse(res_fg["passed"])
        self.assertEqual(res_fg["evaluation_mode"], "fine_grained")
        self.assertEqual(res_fg["n_checkpoints"], 2)
        self.assertEqual(res_fg["n_checkpoints_passed"], 1)


class MacAgentBenchFetcherAndAdapterTests(unittest.TestCase):
    def test_fetch_materialize_strips_reference_command_and_disambiguates_ids(self):
        fetch = _load_module("mab_fetch", BENCH_DIR / "fetch.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            task_hashes = {}
            samples = {
                "new_peekaboo/1_1.json": {
                    "id": "new_peekaboo_1_1",
                    "instruction": "Open TextEdit.",
                    "related_apps": ["textedit"],
                    "reference_command": "SECRET_ORACLE_CMD_DO_NOT_LEAK",
                    "evaluator": {"func": ["new_peekaboo_check_app_running"], "conj": "and"},
                },
                "new_reminders/1_1.json": {
                    "id": "1_1",
                    "instruction": "Create reminder.",
                    "related_apps": ["reminders"],
                    "reference_command": "remindctl add --title test",
                    "evaluator": {"func": ["new_reminders_check_reminder_exists"], "conj": "and"},
                },
                "new_tmux/1_1.json": {
                    "id": "new_tmux_1_1",
                    "instruction": "Inspect tmux session.",
                    "related_apps": ["terminal_no_reset"],
                    "reference_command": "tmux capture-pane",
                    "evaluator": {"func": ["new_tmux_check_json_key_value"], "conj": "and"},
                },
                "terminal/3_1.json": {
                    "id": "1_1",  # intentionally collides with new_reminders/1_1 upstream id
                    "instruction": "Create hidden script.",
                    "related_apps": ["terminal"],
                    "scoring_components": [{"name": "c1", "weight": 1.0}],
                },
            }
            for rel, obj in samples.items():
                fp = repo / "tasks" / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                raw = json.dumps(obj).encode("utf-8")
                fp.write_bytes(raw)
                task_hashes[f"tasks/{rel}"] = hashlib.sha256(raw).hexdigest()

            fake_manifest = {
                "repo": fetch.REPO,
                "revision": fetch.REVISION,
                "task_files_sha256": task_hashes,
            }
            out_dir = root / "out"
            with mock.patch.object(fetch, "EXPECTED_TOTAL_TASKS", len(samples)):
                summary = fetch.materialize(repo, fake_manifest, out_dir)

            self.assertEqual(summary["rows"], 4)
            lines = (out_dir / "tasks.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 4)
            recs = [json.loads(line) for line in lines]
            self.assertEqual(
                [r["task_id"] for r in recs],
                [
                    "macagentbench:new_peekaboo/1_1",
                    "macagentbench:new_reminders/1_1",
                    "macagentbench:new_tmux/1_1",
                    "macagentbench:terminal/3_1",
                ],
            )
            self.assertEqual(recs[3]["evaluation_mode"], "fine_grained")
            # Zero leakage of reference_command in either tasks.jsonl or materialized task JSONs
            self.assertNotIn("SECRET_ORACLE_CMD_DO_NOT_LEAK", (out_dir / "tasks.jsonl").read_text(encoding="utf-8"))
            mat_task = json.loads((out_dir / "tasks" / "new_peekaboo/1_1.json").read_text(encoding="utf-8"))
            self.assertNotIn("reference_command", mat_task)
            self.assertEqual(mat_task["id"], "macagentbench:new_peekaboo/1_1")
            self.assertEqual(mat_task["macagentbench"]["category"], "new_peekaboo")

    def test_adapter_registration_ssh_endpoint_and_controls(self):
        self.assertIn("macagentbench", ADAPTER_CLASSES)
        desktop_cfg = json.loads((BENCH_DIR / "desktop.json").read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            env_vars = {
                "DYNBENCH_IMAGES": str(t / "images"),
                "DYNBENCH_NATIVE": str(t / "native"),
            }
            with mock.patch.dict(os.environ, env_vars):
                adapter = adapter_from_config(desktop_cfg, "macagentbench", str(ROOT))
                self.assertIsInstance(adapter, MacAgentBenchAdapter)
                self.assertEqual(adapter.os_name, "macos")
                self.assertEqual(adapter.required_layer, "mac-desktop")

                env = environment_from_config(desktop_cfg, "macos", backend="vm")
                self.assertIsInstance(env, MacOSVM)
                self.assertEqual(env.top_layer, "mac-desktop")
                self.assertEqual(env.options["shortname"], "sonoma")
                self.assertEqual(env.options["ssh_user"], "pipiwu")

            # Build fake read-only mac-base -> mac-desktop layer chain
            base = LayerSpec("mac-base", "macos", "base", str(t / "mac-base"))
            desk = LayerSpec("mac-desktop", "macos", "adapter", str(t / "mac-desktop"), parent="mac-base")
            for layer in (base, desk):
                layer.disk.parent.mkdir(parents=True)
                layer.disk.write_bytes(layer.name.encode())
                finalise_layer(layer, {"test": True})
            chain = DiskChain({"mac-base": base, "mac-desktop": desk}, qemu_img=_FakeQemuImg())

            # Synthetic task JSON + non-tautological state toggle driven by oracle command
            task_dir = t / "tasks" / "new_peekaboo"
            task_dir.mkdir(parents=True)
            (task_dir / "1_1.json").write_text(
                json.dumps(
                    {
                        "id": "macagentbench:new_peekaboo/1_1",
                        "instruction": 'Open "TextEdit" and bring it to the foreground.',
                        "macagentbench": {"category": "new_peekaboo"},
                        "evaluator": {"func": ["new_peekaboo_check_app_running"], "conj": "and"},
                    }
                ),
                encoding="utf-8",
            )

            guest_state = {"textedit_open": False}
            bridge_calls: list[list[str]] = []

            def fake_ssh_run(cmd, timeout=120, stdin=None):
                joined = " ".join(cmd)
                if "TextEdit" in joined:
                    guest_state["textedit_open"] = True
                return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

            def fake_bridge(argv, child_env, timeout):
                bridge_calls.append(list(argv))
                self.assertNotIn("OPENAI_API_KEY", child_env)
                phase = argv[argv.index("--phase") + 1]
                if phase == "setup":
                    guest_state["textedit_open"] = False
                    out = 'DYNBENCH_RESULT {"ok": true, "phase": "setup", "goal": "Open TextEdit"}\n'
                else:
                    passed = guest_state["textedit_open"]
                    out = f'DYNBENCH_RESULT {{"ok": true, "phase": "evaluate", "score": {1.0 if passed else 0.0}, "passed": {json.dumps(passed)}}}\n'
                return subprocess.CompletedProcess(argv, 0, out, "")

            guest = SshGuest("127.0.0.1", 51234, "pipiwu", str(t / "mac_guest_key"), runner=fake_ssh_run)
            fake_env = _FakeMacEnv(guest, chain=chain)
            mab = MacAgentBenchAdapter(
                str(t / "tasks"),
                bridge_command=[sys.executable],
                package_root=str(t / "native" / "MacAgentBench"),
                bridge_script=str(BENCH_DIR / "eval_bridge.py"),
                cache_dir=str(t / "cache"),
                runner=fake_bridge,
            )
            mab.required_layer = "mac-desktop"
            loaded = mab.load("new_peekaboo/1_1.json")

            # Negative control must fail
            with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-secret-must-not-leak"}):
                neg = run_episode(fake_env, mab, loaded, model=None, run_id="mab_neg", sleep=lambda _: None)
            self.assertFalse(neg["passed"])
            self.assertEqual(neg["mode"], "negative_control")
            self.assertIn("--port", bridge_calls[0])
            self.assertIn("51234", bridge_calls[0])
            self.assertIn("--user", bridge_calls[0])
            self.assertIn("pipiwu", bridge_calls[0])
            self.assertIn("--key-file", bridge_calls[0])

            # Positive oracle control must pass
            pos = run_episode(
                fake_env,
                mab,
                loaded,
                model=None,
                run_id="mab_pos",
                oracle=["open -a 'TextEdit'"],
                sleep=lambda _: None,
            )
            self.assertTrue(pos["passed"])
            self.assertEqual(pos["mode"], "oracle_control")


if __name__ == "__main__":
    unittest.main()
