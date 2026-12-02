"""Upstream observers (HF dataset, git remote, HTTPS file, folder) and the pinned-slice check."""
from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dynbench.core.contracts import BenchmarkSource
from dynbench.core.store import AuditStore
from dynbench.discovery.observers import DirectoryObserver, GitRemoteObserver, HFDatasetObserver, HTTPSFileObserver
from dynbench.discovery.service import daily, source_registry, work

ROOT = Path(__file__).resolve().parents[1]
COMMIT_A, COMMIT_B = "a" * 40, "b" * 40


class Response(io.BytesIO):
    def __init__(self, body: bytes, headers: dict | None = None):
        super().__init__(body)
        self.headers = headers or {}


def hf_info(sha=COMMIT_A, data_sha="1" * 64, readme="r1", **extra) -> bytes:
    return json.dumps({"sha": sha, "cardData": {"license": "mit"}, "gated": False, "lastModified": "2026-01-01",
                       "siblings": [{"rfilename": "README.md", "blobId": readme},
                                    {"rfilename": "data/test.parquet", "blobId": "x", "lfs": {"sha256": data_sha}},
                                    {"rfilename": "test.jsonl", "blobId": "b2"}], **extra}).encode()


def hf(location="hf://datasets/acme/qa") -> BenchmarkSource:
    return BenchmarkSource("acme-qa", "acme", location, observer="hf-dataset", adapter="pinned-slice")


class HFDatasetTests(unittest.TestCase):
    def observe(self, body, source=None):
        with patch("urllib.request.OpenerDirector.open", return_value=Response(body)) as opened:
            version, meta = HFDatasetObserver().observe(source or hf(), None)
        return version, meta, opened.call_args[0][0]

    def test_commit_files_and_license(self):
        version, meta, request = self.observe(hf_info())
        self.assertEqual(request.full_url, "https://huggingface.co/api/datasets/acme/qa?blobs=true")
        self.assertEqual(version.revision, COMMIT_A)
        self.assertEqual(version.assets["files"], {"data/test.parquet": "1" * 64, "test.jsonl": "git-blob:b2"})
        self.assertEqual(version.components["license"], "mit")
        self.assertEqual(meta["upstream_last_modified"], "2026-01-01")

    def test_bad_locations_and_gated_datasets_are_refused(self):
        for location in ("hf://datasets/acme", "hf://models/acme/qa", "https://huggingface.co/datasets/acme/qa",
                         "hf://datasets/acme/qa?x=1", "hf://datasets/../qa"):
            with self.subTest(location=location), self.assertRaises(ValueError):
                HFDatasetObserver().observe(hf(location), None)
        with self.assertRaisesRegex(ValueError, "Gated"):
            self.observe(hf_info(gated="auto"))

    def test_readme_commit_is_metadata_only_and_data_change_is_task_data(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            diffs = []
            for body in (hf_info(), hf_info(), hf_info(sha=COMMIT_B, readme="r2"),
                         hf_info(sha="c" * 40, readme="r2", data_sha="2" * 64)):
                with patch("urllib.request.OpenerDirector.open", return_value=Response(body)):
                    report = daily(state, [hf()], force=True)["sources"][0]
                store = AuditStore(state)
                diffs.append((report["status"], store.latest("source", "acme-qa")["diff"]["categories"]))
                store.close()
            self.assertEqual(diffs, [("new_version", ["new_source"]), ("unchanged", ["new_source"]),
                                     ("new_version", ["metadata_only"]), ("new_version", ["task_data_changed"])])


class GitRemoteTests(unittest.TestCase):
    def test_ls_remote_head_without_prompts(self):
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, f"{COMMIT_A}\tHEAD\n", "")
        source = BenchmarkSource("tb", "tb", "git+https://github.com/acme/tasks", observer="git-remote")
        version, _ = GitRemoteObserver(run).observe(source, None)
        self.assertEqual(version.revision, COMMIT_A)
        self.assertEqual(calls[0][0], ["git", "ls-remote", "--exit-code", "https://github.com/acme/tasks", "HEAD"])
        self.assertEqual(calls[0][1]["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_only_plain_https_remotes(self):
        run = lambda argv, **kw: self.fail("must not run git")
        for location in ("git+ssh://github.com/a/b", "git+https://user@github.com/a/b", "git+https://github.com/a/b/c",
                         "git+file:///tmp/x", "https://github.com/a/b", "git+https://github.com/a/b;rm"):
            with self.subTest(location=location), self.assertRaises(ValueError):
                GitRemoteObserver(run).observe(BenchmarkSource("tb", "tb", location), None)

    def test_failure_is_an_observation_error(self):
        def run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 128, "", "fatal")
        with tempfile.TemporaryDirectory() as folder, patch("dynbench.discovery.observers.subprocess.run", run):
            source = BenchmarkSource("tb", "tb", "git+https://github.com/acme/tasks", observer="git-remote")
            self.assertEqual(daily(Path(folder), [source], force=True)["sources"][0]["status"], "observation_error")


class FileAndFolderTests(unittest.TestCase):
    def test_https_file_hash_and_etag(self):
        source = BenchmarkSource("qa", "qa", "https://example.org/q.csv", observer="https-file")
        with patch("urllib.request.OpenerDirector.open", return_value=Response(b"a,b\n", {"ETag": '"e1"'})):
            version, meta = HTTPSFileObserver().observe(source, None)
        self.assertEqual((len(version.revision), meta["etag"]), (16, '"e1"'))
        with self.assertRaises(ValueError):
            HTTPSFileObserver().observe(BenchmarkSource("qa", "qa", "http://example.org/q.csv"), None)

    def test_directory_digest_changes_with_any_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "a.json").write_text("{}")
            source = BenchmarkSource("port", "port", folder, observer="directory")
            first, _ = DirectoryObserver().observe(source, None)
            (path / "a.json").write_text('{"x": 1}')
            self.assertNotEqual(first.revision, DirectoryObserver().observe(source, None)[0].revision)


class RegistryTests(unittest.TestCase):
    def test_repository_registry_covers_the_catalog(self):
        from dynbench.benchmarks.catalog import load_catalog
        sources = source_registry(ROOT / "configs/sources.json")
        upstream = {e["benchmark_id"] for e in load_catalog(ROOT)["benchmarks"] if e["provenance"] != "authored-fixture"}
        upstream.discard("humaneval")  # pinned by registry/benchmarks/humaneval.json, a reviewed manifest
        self.assertEqual(upstream - {s.benchmark_id for s in sources}, set())
        remote = [s for s in sources if s.observer != "directory"]
        self.assertTrue(all("://" in s.location for s in remote), "remote locations must not be path-resolved")
        local = next(s for s in sources if s.observer == "directory")
        self.assertTrue(Path(local.location).is_dir())


class PinnedSliceTests(unittest.TestCase):
    """The worker checks observations against what the catalog pins, using the real catalog."""

    def run_work(self, source, version_body):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            with patch("urllib.request.OpenerDirector.open", return_value=Response(version_body)):
                daily(state, [source], force=True)
            with patch("dynbench.discovery.service.PinnedSliceAdapter") as adapter:
                from dynbench.discovery.pinned import PinnedSliceAdapter
                adapter.return_value = PinnedSliceAdapter(ROOT)
                return work(state)["jobs"][0]

    def mmlu_pro(self, data_sha):
        pinned = json.loads((ROOT / "benchmarks/mmlu-pro-upstream/source.json").read_text())
        return json.dumps({"sha": "c" * 40, "cardData": {"license": "mit"},
                           "siblings": [{"rfilename": pinned["file"], "blobId": "x", "lfs": {"sha256": data_sha}}]}).encode()

    def test_unchanged_pinned_file_finishes_and_moved_file_needs_review(self):
        source = BenchmarkSource("mmlu_pro-upstream", "mmlu", "hf://datasets/TIGER-Lab/MMLU-Pro", observer="hf-dataset",
                                 adapter="pinned-slice")
        pinned = json.loads((ROOT / "benchmarks/mmlu-pro-upstream/source.json").read_text())
        job = self.run_work(source, self.mmlu_pro(pinned["sha256"]))
        self.assertEqual((job["status"], job["slice"]), ("finished", "benchmarks/mmlu-pro-upstream/tasks.jsonl"))
        self.assertEqual(job["content_hash"], pinned["tasks_sha256"])
        job = self.run_work(source, self.mmlu_pro("0" * 64))
        self.assertEqual((job["status"], job["reason"]), ("blocked", "review_required"))

    def test_git_head_must_equal_the_pinned_commit(self):
        from dynbench.core.contracts import BenchmarkVersion
        from dynbench.discovery.pinned import PinnedSliceAdapter, ReviewRequired
        adapter = PinnedSliceAdapter(ROOT)
        commit = json.loads((ROOT / "benchmarks/terminal-bench-upstream/source.json").read_text())["revision"]
        good = BenchmarkVersion("terminal-bench-upstream", commit, {"repository": "https://github.com/x/y"})
        self.assertEqual(adapter.import_suite(Path("."), good, 10)["pinned_revision"], commit)
        with self.assertRaises(ReviewRequired):
            adapter.import_suite(Path("."), BenchmarkVersion("terminal-bench-upstream", COMMIT_B,
                                                             {"repository": "https://github.com/x/y"}), 10)


if __name__ == "__main__":
    unittest.main()
