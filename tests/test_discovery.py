from __future__ import annotations

import io
import json
import subprocess
import tempfile
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from dynbench.core.contracts import BenchmarkSource, BenchmarkVersion, Registry
from dynbench.core.io import file_digest
from dynbench.core.store import AuditStore
from dynbench.discovery.observers import DirectoryObserver, GitRemoteObserver, HFDatasetObserver, HTTPSFileObserver
from dynbench.discovery.scout import guess_kind, scout, tracked_locations
from dynbench.discovery.service import ManifestObserver, WorkQueue, daily, source_registry, work
from test_pipeline import problem

ROOT = Path(__file__).resolve().parents[1]
COMMIT_A, COMMIT_B = "a" * 40, "b" * 40


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / 'state'
        self.asset = self.root / 'tasks.jsonl'
        self.asset.write_text(json.dumps(asdict(problem()))+'\n')
        self.manifest = self.root / 'manifest.json'
        self.version = BenchmarkVersion('fixture', 'a'*40, {'local_path': 'tasks.jsonl', 'sha256': file_digest(self.asset)})
        self.manifest.write_text(json.dumps(asdict(self.version)))
        self.source = BenchmarkSource('fixture', 'fixture', str(self.manifest))

    def tearDown(self):
        self.temp.cleanup()

    def test_finish_v1_still_discovers_v2_and_repeat_is_idempotent(self):
        first = daily(self.state, [self.source], force=True)
        self.assertEqual(first['sources'][0]['status'], 'new_version')
        self.assertEqual(len(first['queue']), 1)
        self.assertEqual(work(self.state)['jobs'][0]['status'], 'finished')
        same = daily(self.state, [self.source], force=True)
        self.assertEqual(same['sources'][0]['status'], 'unchanged')
        self.assertFalse(same['sources'][0]['needs_update'])
        self.asset.write_text(json.dumps(asdict(replace(problem(),source_revision='b'*40,question='Updated task data?')))+'\n')
        updated = replace(self.version, revision='b'*40,assets={**self.version.assets,'sha256':file_digest(self.asset)})
        self.manifest.write_text(json.dumps(asdict(updated)))
        later = daily(self.state, [self.source], force=True)
        self.assertEqual(len(later['queue']), 2)
        self.assertTrue(later['sources'][0]['needs_update'])
        self.assertEqual(later['queue'][0]['processing_status'], 'finished')
        self.assertEqual(later['queue'][1]['processing_status'], 'queued')

    def test_same_revision_replaced_hash_is_upstream_rewrite(self):
        daily(self.state, [self.source], force=True)
        updated = replace(self.version, assets={**self.version.assets, 'sha256': 'f'*64})
        self.manifest.write_text(json.dumps(asdict(updated)))
        result = daily(self.state, [self.source], force=True)
        self.assertEqual(result['sources'][0]['status'], 'upstream_rewrite')

    def test_metadata_only_new_commit_reuses_validated_tasks_without_extraction(self):
        daily(self.state,[self.source],force=True)
        work(self.state)
        updated=replace(self.version,revision='b'*40,components={'readme':'docs-hash'})
        self.manifest.write_text(json.dumps(asdict(updated)))
        result=daily(self.state,[self.source],force=True)
        self.assertEqual(result['sources'][0]['status'],'metadata_only')
        self.assertFalse(result['sources'][0]['needs_update'])
        self.assertEqual(work(self.state)['jobs'],[])

    def test_source_error_preserves_last_success_and_can_retry(self):
        daily(self.state, [self.source], force=True)
        store = AuditStore(self.state)
        before = store.latest('source','fixture')['last_successful_check_at']
        store.close()
        self.manifest.write_text('not json')
        result = daily(self.state, [self.source], force=True)
        self.assertEqual(result['sources'][0]['status'], 'observation_error')
        store = AuditStore(self.state)
        self.assertEqual(store.latest('source','fixture')['last_successful_check_at'], before)
        store.close()

    def test_lease_recovery_rejects_stale_worker(self):
        queue = WorkQueue(self.state)
        try:
            queue.enqueue(self.source,self.version)
            with patch('time.time',return_value=100):
                first = queue.claim(lease_seconds=1)
            with patch('time.time',return_value=102):
                second = queue.claim()
                self.assertNotEqual(first['lease_token'],second['lease_token'])
                with self.assertRaisesRegex(ValueError,'Lease'):
                    queue.finish(first,'finished',{})
                queue.finish(second,'finished',{})
            self.assertIsNone(queue.claim())
        finally:
            queue.close()

    def test_missing_adapter_is_blocked_and_explicitly_requeueable(self):
        daily(self.state,[replace(self.source,adapter='custom-reviewed')],force=True)
        result = work(self.state)
        self.assertEqual(result['jobs'][0]['status'],'blocked')
        self.assertEqual(work(self.state)['jobs'],[])
        queue = WorkQueue(self.state)
        queue.retry(result['jobs'][0]['job_id'])
        self.assertEqual(queue.status()[0]['processing_status'],'queued')
        queue.close()

    def test_hash_failure_does_not_finish_version(self):
        daily(self.state,[self.source],force=True)
        self.asset.write_text('tampered')
        result=work(self.state,retry=True,max_jobs=3)
        self.assertEqual(result['jobs'][0]['status'],'retryable_error')
        store=AuditStore(self.state)
        self.assertTrue(store.latest('source','fixture')['needs_update'])
        store.close()

    def test_registry_resolves_relative_files_and_paused_sources_are_not_read(self):
        registry=self.root/'sources.json'
        registry.write_text(json.dumps({'schema_version':1,'sources':[asdict(replace(self.source,location='manifest.json'))]}))
        sources=source_registry(registry)
        self.assertEqual(Path(sources[0].location).resolve(),self.manifest.resolve())
        self.assertEqual(daily(self.state,[replace(self.source,tracking_status='paused')])['queue'],[])

    def test_remote_manifests_cannot_read_local_assets(self):
        import io
        class Response(io.BytesIO):
            headers={}
        response=Response(self.manifest.read_bytes())
        source=replace(self.source,location='https://example.org/manifest.json')
        with patch('urllib.request.OpenerDirector.open',return_value=response):
            with self.assertRaisesRegex(ValueError,'local files'):
                ManifestObserver().observe(source,None)


class ObserverHealthTests(unittest.TestCase):
    def test_failing_observer_is_counted_and_reported(self):
        class Broken:
            def observe(self, source, previous):
                raise OSError("upstream unreachable")
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            source = BenchmarkSource("fixture", "fixture", str(Path(tmp) / "m.json"), "broken", "hash-manifest")
            observers = Registry()
            observers.register("broken", Broken())
            first = daily(state, [source], observers=observers, force=True)
            second = daily(state, [source], observers=observers, force=True)
        self.assertEqual(first["sources"][0]["error_detail"], "OSError: upstream unreachable")
        self.assertEqual(second["sources"][0]["consecutive_failures"], 2)
        self.assertFalse(second["health"]["ok"])
        self.assertEqual(second["health"]["failing"][0]["consecutive_failures"], 2)
        self.assertEqual(second["health"]["never_succeeded"], ["fixture"])

    def test_healthy_run_reports_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            asset = root / "tasks.jsonl"
            asset.write_text(json.dumps(asdict(problem())) + "\n")
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps(asdict(BenchmarkVersion("fixture", "a" * 40,
                                                                   {"local_path": "tasks.jsonl", "sha256": file_digest(asset)}))))
            report = daily(root / "state", [BenchmarkSource("fixture", "fixture", str(manifest))], force=True)
        self.assertTrue(report["health"]["ok"], report["health"])


def fake_fetch(url):
    if "huggingface" in url:
        return [{"id": "TIGER-Lab/MMLU-Pro", "tags": ["license:mit"]},
                {"id": "lab/NewMathBench", "tags": ["license:apache-2.0", "task_categories:question-answering", "math"],
                 "downloads": 10, "likes": 2, "lastModified": "2026-11-01T00:00:00.000Z"},
                {"id": "lab/gated", "gated": "auto"}]
    if "github" in url:
        if "leaderboard" in url:
            raise OSError("rate limited")
        return {"items": [{"full_name": "laude-institute/terminal-bench", "topics": []},
                          {"full_name": "org/agent-arena", "html_url": "https://github.com/org/agent-arena",
                           "description": "A terminal agent benchmark", "topics": ["benchmark"], "stargazers_count": 50,
                           "license": {"spdx_id": "MIT"}, "pushed_at": "2026-11-02T00:00:00Z"}]}
    raise AssertionError(url)


class ScoutTests(unittest.TestCase):
    def test_new_candidates_only_with_hints_and_errors_reported(self):
        report = scout(sources_path=ROOT / "configs" / "sources.json", fetch=fake_fetch, queries=("benchmark", "leaderboard"))
        ids = {c["id"]: c for c in report["candidates"]}
        self.assertEqual(set(ids), {"lab/NewMathBench", "org/agent-arena"})
        self.assertGreaterEqual(min(c["relevance"] for c in report["candidates"]), 2)
        self.assertEqual(ids["lab/NewMathBench"]["license"], "apache-2.0")
        self.assertEqual(ids["lab/NewMathBench"]["kind_guess"], "math-expr")
        self.assertEqual(ids["org/agent-arena"]["kind_guess"], "terminal")
        self.assertIn("TIGER-Lab/MMLU-Pro", report["already_tracked"])
        self.assertIn("laude-institute/terminal-bench", report["already_tracked"])
        self.assertEqual([(e["site"], e["query"]) for e in report["errors"]], [("github", "leaderboard")])

    def test_mirrors_of_tracked_and_same_name_candidates_are_folded(self):
        def fetch(url):
            if "huggingface" in url:
                return [{"id": "someone/mmlu_pro", "tags": ["math", "benchmark"]},
                        {"id": "lab/NewMathBench", "tags": ["task_categories:question-answering", "math"], "downloads": 99}]
            return {"items": [{"full_name": "TIGER-AI-Lab/MMLU-Pro", "description": "A benchmark", "topics": ["benchmark"]},
                              {"full_name": "lab/new-math-bench", "html_url": "https://github.com/lab/new-math-bench",
                               "description": "A math benchmark for LLM evaluation", "topics": ["benchmark"]}]}
        report = scout(sources_path=ROOT / "configs" / "sources.json", fetch=fetch, queries=("benchmark",))
        self.assertEqual(sorted(report["likely_mirrors"]), ["TIGER-AI-Lab/MMLU-Pro", "someone/mmlu_pro"])
        # One entry for the dataset and its code repository; the better ranked one carries the other.
        self.assertEqual(len(report["candidates"]), 1)
        kept = report["candidates"][0]
        self.assertEqual({kept["id"], *[d["id"] for d in kept["same_name"]]}, {"lab/NewMathBench", "lab/new-math-bench"})

    def test_tracked_locations_cover_hf_and_github(self):
        known = tracked_locations(ROOT / "configs" / "sources.json")
        self.assertIn("tiger-lab/mmlu-pro", known)
        self.assertIn("xlang-ai/osworld", known)
        self.assertIsNone(guess_kind(["something unrelated"]))

    def test_relevance_drops_libraries_and_result_dumps(self):
        from dynbench.discovery.scout import relevance
        self.assertLess(relevance({"id": "sharkdp/hyperfine", "source": "github", "description": "A command-line benchmarking tool", "tags": []}), 2)
        self.assertLess(relevance({"id": "google/benchmark", "source": "github", "description": "A microbenchmark support library", "tags": []}), 2)
        self.assertLess(relevance({"id": "open-llm-leaderboard/requests", "source": "huggingface", "tags": ["task_categories:x"]}), 2)
        self.assertGreaterEqual(relevance({"id": "org/CodeBench", "source": "github", "description": "A benchmark for LLM agents", "tags": []}), 2)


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
