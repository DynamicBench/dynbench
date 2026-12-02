from __future__ import annotations

import json
import tempfile
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from dynbench.core.contracts import BenchmarkSource, BenchmarkVersion, Registry
from dynbench.core.io import file_digest
from dynbench.core.store import AuditStore
from dynbench.discovery.service import ManifestObserver, WorkQueue, daily, source_registry, work
from test_pipeline import problem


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
