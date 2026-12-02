"""Harbor-format tasks: pinned task trees, file checks and reward parsing (no network, no Docker)."""
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dynbench.benchmarks.base import RunContext, get_kind
from dynbench.benchmarks.kinds import harbor as H

ROOT = Path(__file__).parents[1]


def blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class TreeAndFiles(unittest.TestCase):
    FILES = {"tasks/t/instruction.md": b"Do it.", "tasks/t/tests/test.sh": b"echo 1 > /logs/verifier/reward.txt",
             "tasks/t/environment/data.bin": b"\x00" * 10}

    def listing(self):
        out = []
        for path, data in self.FILES.items():
            meta = {"path": path, "size": len(data)}
            meta.update({"sha256": hashlib.sha256(data).hexdigest()} if path.endswith(".bin") else {"git_sha1": blob(data)})
            out.append(meta)
        return sorted(out, key=lambda m: m["path"])

    def test_fetch_checks_tree_and_each_file(self):
        files = self.listing()
        pinned = H.tree_digest(files)
        fake_get = lambda url, attempts=4: self.FILES[url.split("/resolve/rev/")[1]]  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(H, "tree", return_value=files), \
                mock.patch.object(H, "_get", side_effect=fake_get):
            path = H.fetch_task(Path(tmp), "hf://datasets/o/d", "rev", "tasks/t", pinned)
            self.assertEqual((path / "instruction.md").read_bytes(), b"Do it.")
            with self.assertRaises(H.AssetError):     # upstream changed: the pinned tree no longer matches
                H.fetch_task(Path(tmp) / "other", "hf://datasets/o/d", "rev", "tasks/t", "0" * 64)
        tampered = dict(self.FILES, **{"tasks/t/instruction.md": b"Do something else."})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(H, "tree", return_value=files), \
                mock.patch.object(H, "_get", side_effect=lambda url, attempts=4: tampered[url.split("/resolve/rev/")[1]]):
            with self.assertRaises(H.AssetError):
                H.fetch_task(Path(tmp), "hf://datasets/o/d", "rev", "tasks/t", pinned)

    def test_entry_needs_a_pinned_dataset(self):
        kind = get_kind("harbor")
        good = {"benchmark_id": "x", "tasks": "t.jsonl",
                "harbor": {"dataset": "hf://datasets/o/d", "revision": "a" * 40}}
        kind.check_entry(ROOT, good)
        with self.assertRaises(ValueError):
            kind.check_entry(ROOT, {**good, "harbor": {"dataset": "hf://datasets/o/d", "revision": "main"}})


class Support(unittest.TestCase):
    def test_build_scripts_and_runs_agree_on_what_is_runnable(self):
        self.assertIsNone(H.unsupported({"environment": {"gpus": 0}}, "pytest /tests -rA", False))
        # compose stacks and service collect hooks run since phase 3
        self.assertIsNone(H.unsupported({"verifier": {"collect": [{"service": "kafka"}]}}, "", False))
        self.assertEqual(H.unsupported({"environment": {"gpus": 1}}, "", True), "needs a GPU")
        # a verifier that installs from a registry fails with no network, whatever the agent did
        script = "# pip install is how you would do it\nnpm ci --no-audit || npm install\npython -m pip install -r r.txt\n"
        self.assertEqual(H.unsupported({}, script, False),
                         "verifier installs packages while grading (npm ci, npm install, pip install): needs egress")
        self.assertIsNone(H.unsupported({}, "pip install --no-index --find-links /wheels -r r.txt\nnpm ci --offline", False))
        self.assertIsNone(H.unsupported({}, script, True))   # a maintainer found the install conditional


class Stack(unittest.TestCase):
    def test_override_isolates_the_stack_and_keeps_the_task_tree_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            task_dir = Path(tmp) / "task"
            (task_dir / "environment").mkdir(parents=True)
            ctx = RunContext(ROOT, Path(tmp) / "state")
            kind = get_kind("harbor")
            with mock.patch.dict("os.environ", {}, clear=False) as env:
                env.pop("DYNBENCH_BUILD_PROXY", None)
                path = kind._stack_override(ctx, task_dir, {"main": "m:1", "api": "a:1"}, name="c1",
                                            limits={"cpus": 2, "memory": "4g"})
            override = json.loads(path.read_text())
            self.assertEqual(override["networks"], {"default": {"internal": True}})   # no egress
            main = override["services"]["main"]
            self.assertEqual((main["image"], main["container_name"], main["cpus"], main["mem_limit"]), ("m:1", "c1", 2.0, "4g"))
            self.assertTrue(Path(main["build"]["context"]).is_absolute())
            self.assertEqual(override["services"]["api"]["build"], {"network": "host"})
            self.assertEqual(list(task_dir.rglob("*")), [task_dir / "environment"])   # nothing written into the task
            with mock.patch.dict("os.environ", {"DYNBENCH_BUILD_PROXY": "http://host.docker.internal:7890"}):
                proxied = json.loads(kind._stack_override(ctx, task_dir, {"main": "m:1"}).read_text())
            build = proxied["services"]["main"]["build"]
            self.assertEqual((build["args"]["HTTPS_PROXY"], build["extra_hosts"]),
                             ("http://host.docker.internal:7890", ["host.docker.internal:host-gateway"]))


class Reward(unittest.TestCase):
    def test_reward_files(self):
        kind = get_kind("harbor")
        ctx = RunContext(ROOT, Path("/nonexistent"))
        for files, want in (({"/logs/verifier/reward.txt": b"1\n"}, 1.0),
                            ({"/logs/verifier/reward.json": json.dumps({"reward": 0.5}).encode()}, 0.5),
                            ({}, None)):
            def run(cmd, **kw):
                path = cmd[-1]
                if cmd[1] == "exec" and path in files:
                    return subprocess.CompletedProcess(cmd, 0, files[path], b"")
                return subprocess.CompletedProcess(cmd, 1, b"", b"")
            ctx._cache.pop("terminal-docker", None)
            ctx.options["docker_run"] = run
            self.assertEqual(kind._reward(ctx, "c")[0], want)


if __name__ == "__main__":
    unittest.main()
