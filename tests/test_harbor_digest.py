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


if __name__ == "__main__":
    unittest.main()
