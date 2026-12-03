"""Harbor-format tasks: pinned task trees, file checks and reward parsing (no network, no Docker)."""
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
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


class Response:
    def __init__(self, body, headers=None):
        self.body = body
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


class Registry:
    def __init__(self, manifest, challenge=True, failures=0):
        self.manifest = manifest
        self.challenge = challenge
        self.failures = failures
        self.calls = []

    def open(self, req, timeout=60):
        self.calls.append(req)
        if self.failures:
            self.failures -= 1
            raise urllib.error.URLError("temporary")
        if "token" in req.full_url:
            return Response(b'{"token":"abc"}')
        if self.challenge and "Authorization" not in req.headers:
            hdrs = {"WWW-Authenticate": 'Bearer realm="https://auth/token",service="ghcr.io",scope="repository:x/y:pull"'}
            raise urllib.error.HTTPError(req.full_url, 401, "auth", hdrs, io.BytesIO())
        return Response(json.dumps(self.manifest).encode(), {"Docker-Content-Digest": "sha256:index123"})


def _make_task(tmp: Path, *, task_toml: str, dockerfile: str | None = None, pins: dict | None = None):
    task_dir = tmp / "task"
    (task_dir / "tests").mkdir(parents=True, exist_ok=True)
    (task_dir / "tests" / "test.sh").write_text("#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n")
    (task_dir / "task.toml").write_text(task_toml)
    if dockerfile is not None:
        (task_dir / "environment").mkdir(parents=True, exist_ok=True)
        (task_dir / "environment" / "Dockerfile").write_text(dockerfile)
    ref = {"harbor_task": "tasks/t1"}
    if pins is not None:
        ref["image_pins"] = pins
    record = SimpleNamespace(
        task=SimpleNamespace(task_id="t1", benchmark_id="b", source_revision="r1", payload={"harbor_task": "tasks/t1"}),
        reference=ref,
    )
    entry = {"benchmark_id": "b", "harbor": {"offline_reviewed": {}}}
    return task_dir, entry, record


class DigestTests(unittest.TestCase):
    def test_token_index_and_platform_digests(self):
        manifest = {
            "manifests": [
                {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}},
                {"digest": "sha256:att", "platform": {"os": "unknown", "architecture": "unknown"}},
            ]
        }
        reg = Registry(manifest)
        got = H.resolve_image_digest("ghcr.io/x/y:v1", opener=reg)
        self.assertEqual(got, {"digest": "sha256:index123", "platform_digests": {"linux/amd64": "sha256:amd"}})
        self.assertTrue(any("token" in r.full_url for r in reg.calls))

    def test_docker_hub_library_and_user_repo_and_missing_tag(self):
        reg = Registry({})
        H.resolve_image_digest("ubuntu:22.04", opener=reg)
        self.assertIn("registry-1.docker.io/v2/library/ubuntu/manifests/22.04", reg.calls[0].full_url)
        reg2 = Registry({}, challenge=False)
        H.resolve_image_digest("myorg/myimg:v2", opener=reg2)
        self.assertIn("registry-1.docker.io/v2/myorg/myimg/manifests/v2", reg2.calls[0].full_url)
        bad = Registry({})
        bad.open = mock.Mock(side_effect=urllib.error.HTTPError("u", 404, "missing", {}, io.BytesIO()))
        with self.assertRaises(H.AssetError):
            H.resolve_image_digest("ghcr.io/x/y:nope", opener=bad)

    def test_retry_and_pin_slice(self):
        reg = Registry({}, challenge=False, failures=2)
        pins = H.pin_slice(["ghcr.io/x/y:a", "ghcr.io/x/y:b"], opener=reg)
        self.assertEqual(set(pins), {"ghcr.io/x/y:a", "ghcr.io/x/y:b"})
        self.assertEqual(pins["ghcr.io/x/y:a"]["digest"], "sha256:index123")

    def test_build_prebuilt_pinned_and_unpinned(self):
        kind = get_kind("harbor")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ctx = RunContext(tmp, tmp / "state")
            ctx.state_dir.mkdir()
            tag = "ghcr.io/scaleapi/swe-bench_pro-v2:inst1"
            task_dir, entry, unpinned = _make_task(tmp, task_toml=f'[environment]\ndocker_image = "{tag}"\n')
            with mock.patch.object(kind, "_task_dir", return_value=task_dir), \
                 mock.patch.object(kind, "_docker", return_value=mock.Mock()):
                with self.assertRaisesRegex(ValueError, "not pinned by digest"):
                    kind._build(ctx, entry, unpinned)

            _, _, pinned = _make_task(
                tmp,
                task_toml=f'[environment]\ndocker_image = "{tag}"\n',
                pins={tag: {"digest": "sha256:deadbeef", "platform_digests": {}}},
            )
            calls = []

            def fake_docker(*args, **kwargs):
                calls.append(args)
                if args[:2] == ("image", "inspect") and len(args) == 3:
                    return subprocess.CompletedProcess(args, 1, b"", b"")
                return subprocess.CompletedProcess(args, 0, b"sha256:imgid\n", b"")

            with mock.patch.object(kind, "_task_dir", return_value=task_dir), \
                 mock.patch.object(kind, "_docker", return_value=fake_docker):
                res = kind._build(ctx, entry, pinned)
            expected = "ghcr.io/scaleapi/swe-bench_pro-v2@sha256:deadbeef"
            self.assertEqual(res["image"], expected)
            self.assertIn(("pull", expected), calls)

    def test_build_dockerfile_from_rewrite_leaves_source_untouched(self):
        kind = get_kind("harbor")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ctx = RunContext(tmp, tmp / "state")
            ctx.state_dir.mkdir()
            tag = "ghcr.io/scaleapi/swe-bench_pro-v2:inst2"
            original_df = f"FROM {tag} AS base\nRUN echo hi\n"
            task_dir, entry, unpinned = _make_task(tmp, task_toml="[environment]\n", dockerfile=original_df)
            with mock.patch.object(kind, "_task_dir", return_value=task_dir), \
                 mock.patch.object(kind, "_docker", return_value=mock.Mock()):
                with self.assertRaisesRegex(ValueError, "not pinned by digest"):
                    kind._build(ctx, entry, unpinned)

            _, _, pinned = _make_task(
                tmp,
                task_toml="[environment]\n",
                dockerfile=original_df,
                pins={tag: {"digest": "sha256:cafebabe"}},
            )
            built_df = []

            def fake_docker(*args, **kwargs):
                if args[:2] == ("image", "inspect") and len(args) == 3:
                    return subprocess.CompletedProcess(args, 1, b"", b"")
                if args[0] == "build":
                    built_df.append((Path(args[-1]) / "Dockerfile").read_text())
                return subprocess.CompletedProcess(args, 0, b"sha256:built\n", b"")

            with mock.patch.object(kind, "_task_dir", return_value=task_dir), \
                 mock.patch.object(kind, "_docker", return_value=fake_docker):
                res = kind._build(ctx, entry, pinned)
            self.assertEqual(res["base_images"], ["ghcr.io/scaleapi/swe-bench_pro-v2@sha256:cafebabe"])
            self.assertEqual(len(built_df), 1)
            self.assertIn("FROM ghcr.io/scaleapi/swe-bench_pro-v2@sha256:cafebabe AS base", built_df[0])
            # Original Dockerfile must remain unmodified and temp context cleaned up
            self.assertEqual((task_dir / "environment" / "Dockerfile").read_text(), original_df)
            self.assertEqual(list(ctx.state_dir.glob(".harbor-build-*")), [])


class OfflineVerifierShimTests(unittest.TestCase):
    def test_grade_container_injects_offline_npm_and_ipv4first_shim_under_network_none(self):
        kind = get_kind("harbor")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ctx = RunContext(tmp, tmp / "state")
            ctx.state_dir.mkdir()
            task_dir, entry, record = _make_task(tmp, task_toml='[verifier]\ntimeout_sec = 30\n')
            exec_calls = []

            def fake_docker(*args, **kwargs):
                exec_calls.append(args)
                if args[:1] == ("info",):
                    return subprocess.CompletedProcess(args, 0, b"8 17179869184\n", b"")
                if args[:1] == ("exec",) and "cat" in args:
                    return subprocess.CompletedProcess(args, 0, b"1\n", b"")
                return subprocess.CompletedProcess(args, 0, b"ok\n", b"")

            with mock.patch.object(kind, "_task_dir", return_value=task_dir), \
                 mock.patch.object(kind, "_docker", return_value=fake_docker):
                res = kind._grade_container(ctx, entry, record, "ctr-nodebb")

            self.assertTrue(res["passed"])
            self.assertEqual(res["grader_network"], "none")
            run_cmd = next(c for c in exec_calls if "timeout" in c)
            self.assertIn("-e", run_cmd)
            self.assertIn("npm_config_offline=true", run_cmd)
            self.assertIn("bash", run_cmd)
            self.assertIn("-c", run_cmd)
            shim = run_cmd[-1]
            self.assertIn("--dns-result-order=ipv4first", shim)
            self.assertIn("exec bash /tests/test.sh", shim)

    def test_grade_container_respects_verifier_env_override_and_skips_shim_with_network(self):
        kind = get_kind("harbor")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ctx = RunContext(tmp, tmp / "state")
            ctx.state_dir.mkdir()
            # 1) verifier.env can explicitly override npm_config_offline
            task_dir, entry, record = _make_task(
                tmp,
                task_toml='[verifier]\ntimeout_sec = 30\n[verifier.env]\nnpm_config_offline = "false"\n',
            )
            exec_calls = []

            def fake_docker(*args, **kwargs):
                exec_calls.append(args)
                if args[:1] == ("info",):
                    return subprocess.CompletedProcess(args, 0, b"8 17179869184\n", b"")
                if args[:1] == ("exec",) and "cat" in args:
                    return subprocess.CompletedProcess(args, 0, b"1\n", b"")
                return subprocess.CompletedProcess(args, 0, b"ok\n", b"")

            with mock.patch.object(kind, "_task_dir", return_value=task_dir), \
                 mock.patch.object(kind, "_docker", return_value=fake_docker):
                kind._grade_container(ctx, entry, record, "ctr-override")

            run_cmd = next(c for c in exec_calls if "timeout" in c)
            self.assertIn("npm_config_offline=false", run_cmd)
            self.assertNotIn("npm_config_offline=true", run_cmd)

            # 2) separate verifier with non-none network does not inject offline npm/Node shim
            (task_dir / "tests" / "Dockerfile").write_text("FROM scratch\n")
            (task_dir / "task.toml").write_text('[verifier]\ntimeout_sec = 30\nenvironment_mode = "separate"\n')
            entry_net = {"benchmark_id": "b", "harbor": {"offline_reviewed": {}, "verifier_network": "bridge"}}
            exec_calls.clear()
            with mock.patch.object(kind, "_task_dir", return_value=task_dir), \
                 mock.patch.object(kind, "_docker", return_value=fake_docker):
                res = kind._grade_container(ctx, entry_net, record, "ctr-net")

            self.assertEqual(res["grader_network"], "bridge")
            run_cmd = next(c for c in exec_calls if "timeout" in c)
            self.assertNotIn("npm_config_offline=true", run_cmd)
            self.assertEqual(run_cmd[-2:], ("bash", "/tests/test.sh"))


if __name__ == "__main__":
    unittest.main()
