from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from dynbench.adapters.models.api import APIModelAdapter
from dynbench.core.config import ModelEndpoint
from dynbench.core.io import read_json, write_json
from dynbench.core.models import ModelResponse, TaskSpec
from dynbench.maintenance.budget import BudgetAccount, Price, plan_calls
from dynbench.maintenance.runner import run_lock, run_suite
from dynbench.maintenance.state import Ledger
from dynbench.maintenance.scheduler import IncrementalScheduler
from dynbench.core.store import AuditStore
from dynbench.publishing.releases import build_site,release
from dynbench.publishing.report import public_summary
from dynbench.selection.governance import (TokenSimilarityIndex, build_control, build_fail_collection,
    check_control, compare_runs, confirm_evolution, evolution_view, load_collection, review)
from dynbench.submissions.validation import LocalSubmissionVerifier
from test_pipeline import problem,suite_file


class OperationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.tasks=[problem(),problem(2)]
        self.suite=suite_file(self.root,self.tasks)
        self.models=[ModelEndpoint('target','fixture-model','openai_compatible','https://private.example/v1',auth='none',family='fixture')]

    def tearDown(self):
        self.temp.cleanup()

    def run_evidence(self,name,text='FINAL: A',**kwargs):
        with patch.object(APIModelAdapter,'generate',return_value=ModelResponse(text,'fixture-revision',{'input_tokens':10,'output_tokens':4})):
            return run_suite(self.root,self.suite,self.models,kwargs.pop('spec',TaskSpec()),1,name,**kwargs)

    def approve_tasks(self):
        for task in self.tasks:
            review(self.root,task.revision_hash,'approved','fixture-reviewer','authored fixture checked')

    def test_budget_atomic_reservations_unknown_costs_and_resume(self):
        prices={'target':Price('1','2')}
        first=BudgetAccount(self.root,'budget','0.001',prices)
        second=BudgetAccount(self.root,'budget','0.001',prices)
        try:
            self.assertTrue(first.reserve('one',600))
            self.assertFalse(second.reserve('two',600))
            first.settle('one')
            self.assertEqual(first.summary()['accounted_usd'],'0.0006')
            with self.assertRaises(ValueError):
                BudgetAccount(self.root,'budget','1',prices)
        finally:
            first.close();second.close()

    def test_run_budget_blocks_missing_slots_without_counting_failure(self):
        result=self.run_evidence('capped',budget_usd='0.000001',prices={'target':Price('1','2')})
        self.assertEqual(result['model_calls_this_invocation'],0)
        self.assertEqual(result['budget_blocked_slots'],2)
        self.assertEqual(public_summary(self.root,'capped')['failure_candidates'],[])

    def test_run_budget_settlement_retains_failed_retry_allowance(self):
        with patch.object(APIModelAdapter,'generate',return_value=ModelResponse('FINAL: A','x',{'input_tokens':10,'output_tokens':5},http_requests=2)):
            result=run_suite(self.root,self.suite,self.models,TaskSpec(max_output_tokens=10),1,'accounted',budget_usd='1',prices={'target':Price('1','2')})
        self.assertEqual(result['model_calls_this_invocation'],2)
        self.assertFalse(result['budget']['billing_verified'])
        self.assertGreater(float(result['budget']['accounted_usd']),0.00004)

    def test_review_reapproval_keeps_rejection_in_append_only_history(self):
        first=review(self.root,self.tasks[0].revision_hash,'approved','reviewer','checked')
        review(self.root,self.tasks[0].revision_hash,'rejected','reviewer','correction')
        third=review(self.root,self.tasks[0].revision_hash,'approved','reviewer','checked')
        self.assertNotEqual(first['record_id'],third['record_id'])
        store=AuditStore(self.root)
        self.assertEqual(len(store.records('review:task',latest_only=False)),3)
        self.assertEqual(store.latest('review:task',self.tasks[0].revision_hash)['decision'],'approved')
        store.close()

    def test_incremental_scheduler_skips_valid_evidence_and_config_changes_requeue(self):
        self.run_evidence('failed-panel')
        scheduler=IncrementalScheduler()
        result=scheduler.plan(self.root,self.tasks,self.models,TaskSpec(),['failed-panel'])
        self.assertEqual(result['jobs'],[])
        self.assertEqual(len(result['complete_panel_failure_evidence']),2)
        changed=[replace(self.models[0],url='https://different.example/v1')]
        self.assertEqual(len(scheduler.plan(self.root,self.tasks,changed,TaskSpec(),['failed-panel'])['jobs']),2)
        self.run_evidence('solved-panel','FINAL: B')
        self.assertEqual(len(scheduler.plan(self.root,self.tasks,self.models,TaskSpec(),['solved-panel'])['already_solved']),2)

    def test_cascade_only_plans_first_unresolved_stage_and_executor_is_opt_in(self):
        scheduler=IncrementalScheduler()
        models=self.models+[replace(self.models[0],config_id='strong',model_name='strong-model')]
        plan=scheduler.plan(self.root,self.tasks,models,TaskSpec(),[],stages=[['target'],['strong']])
        self.assertEqual({row['model_id'] for row in plan['jobs']},{'target'})
        self.assertEqual(plan['paid_model_calls'],0)
        self.assertEqual(scheduler.execute([{'x':1},{'x':2}],lambda row:row['x']*2,max_jobs=1),[2])

    def test_duplicate_process_run_lock_prevents_duplicate_invocation(self):
        with run_lock(self.root,'exclusive'):
            with self.assertRaisesRegex(ValueError,'already active'):
                self.run_evidence('exclusive')

    def test_review_and_diversity_quota_gate_immutable_failure_collection(self):
        self.run_evidence('fail')
        empty=build_fail_collection(self.root,'fail',target_size=2,max_family_share=.5)
        self.assertEqual(empty['actual_size'],0)
        self.approve_tasks()
        result=build_fail_collection(self.root,'fail',target_size=2,max_family_share=.5)
        self.assertEqual(result['actual_size'],1)
        self.assertEqual(result['gap'],1)
        self.assertEqual(build_fail_collection(self.root,'fail',target_size=2,max_family_share=.5)['content_hash'],result['content_hash'])
        load_collection(Path(result['snapshot']))
        self.assertNotIn('Fixture question',json.dumps(result))

    def test_control_requires_independent_stable_runs_and_detects_drift(self):
        self.run_evidence('control-a','FINAL: B')
        self.run_evidence('control-b','FINAL: B')
        self.approve_tasks()
        frozen=build_control(self.root,['control-a','control-b'],limit=2)
        self.assertEqual(frozen['actual_size'],2)
        self.run_evidence('control-c','FINAL: A')
        drift=check_control(self.root,Path(frozen['snapshot']),'control-c')
        self.assertEqual(drift['status_counts'],{'drift_observed':2})
        self.assertEqual(check_control(self.root,Path(frozen['snapshot']),'control-a')['status_counts'],{'stable':2})

    def test_protocol_change_is_not_comparable_or_evolution(self):
        self.run_evidence('before')
        self.run_evidence('changed','FINAL: B',spec=TaskSpec(max_output_tokens=1024))
        self.run_evidence('third','FINAL: B',spec=TaskSpec(max_output_tokens=1024))
        self.assertFalse(compare_runs(self.root,'before','changed')['comparable'])
        with self.assertRaisesRegex(ValueError,'Protocol'):
            confirm_evolution(self.root,'before',['changed','third'])

    def test_evolution_requires_two_independent_success_runs_and_is_idempotent(self):
        self.run_evidence('baseline')
        self.run_evidence('success-a','FINAL: B')
        self.run_evidence('success-b','FINAL: B')
        self.assertEqual(confirm_evolution(self.root,'baseline',['success-a','success-b'])['confirmed_events'],0)
        self.approve_tasks()
        result=confirm_evolution(self.root,'baseline',['success-a','success-b'])
        self.assertEqual(result['confirmed_events'],2)
        confirm_evolution(self.root,'baseline',['success-a','success-b'])
        self.assertEqual(evolution_view(self.root)['event_count'],2)
        self.assertEqual(evolution_view(self.root,family='other')['event_count'],0)
        with self.assertRaises(ValueError):
            confirm_evolution(self.root,'baseline',['success-a','success-a'])

    def test_reused_generation_cannot_be_independent_confirmation(self):
        self.run_evidence('baseline')
        self.run_evidence('first','FINAL: B')
        self.run_evidence('second','FINAL: B')
        self.approve_tasks()
        ledger=Ledger(self.root/'state.sqlite')
        first={a['task_id']:a for a in ledger.latest('first').values()}
        with ledger.db:
            for a in ledger.latest('second').values():
                a['origin_attempt_id']=first[a['task_id']]['attempt_id']
                ledger.db.execute('UPDATE attempts SET record=? WHERE attempt_id=?',(json.dumps(a),a['attempt_id']))
        ledger.close()
        self.assertEqual(confirm_evolution(self.root,'baseline',['first','second'])['confirmed_events'],0)

    def test_submission_rejects_unknown_fields_duplicates_and_wrong_denominators(self):
        snapshot={'snapshot_id':'collection-test','protocol_hash':'a'*64,'members':[{'problem_id':self.tasks[0].problem_id,'revision_hash':self.tasks[0].revision_hash}]}
        row={'problem_id':self.tasks[0].problem_id,'revision_hash':self.tasks[0].revision_hash,'slot':0,
             'status':'scored','passed':True,'evidence_sha256':'b'*64}
        bundle={'schema_version':1,'snapshot_id':'collection-test','protocol_hash':'a'*64,'model':{'requested_model':'fixture','declared_revision':'unknown','family':'fixture'},'attempts_per_task':2,'results':[row]}
        verifier=LocalSubmissionVerifier()
        report=verifier.validate(bundle,snapshot)
        self.assertEqual((report['expected_attempts'],report['valid_attempts'],report['not_run']),(2,1,1))
        self.assertEqual(report['verification_level'],'self_reported')
        for bad in ({**bundle,'api_key':'private-secret'}, {**bundle,'results':[row,row]},
                    {**bundle,'results':[{**row,'passed':'true'}]}):
            with self.assertRaises(ValueError):verifier.validate(bad,snapshot)

    def test_release_needs_fresh_review_and_does_not_export_private_fields(self):
        self.run_evidence('fail')
        self.approve_tasks()
        frozen=build_fail_collection(self.root,'fail',target_size=2,max_family_share=1)
        with self.assertRaisesRegex(ValueError,'explicit maintainer'):
            release(self.root,Path(frozen['snapshot']),self.root/'public')
        review(self.root,frozen['content_hash'],'approved','maintainer','collection reviewed',kind='release')
        published=release(self.root,Path(frozen['snapshot']),self.root/'public')
        text=Path(published['release']).read_text()
        self.assertNotIn('private.example',text)
        self.assertNotIn('Fixture question',text)
        load_collection(Path(published['release']))
        review(self.root,self.tasks[0].revision_hash,'rejected','maintainer','reference needs correction')
        with self.assertRaisesRegex(ValueError,'review changed'):
            release(self.root,Path(frozen['snapshot']),self.root/'other-public')

    def test_site_escapes_untrusted_model_ids_and_excludes_provider_data(self):
        self.run_evidence('public-run')
        path=build_site(self.root,['public-run'],self.root/'site')['index']
        text=Path(path).read_text()
        self.assertNotIn('private.example',text)
        self.assertNotIn('Fixture question',text)
        from dynbench.publishing.releases import StaticPublisher
        summary=public_summary(self.root,'public-run')
        metrics=summary['models'].pop('target')
        summary['models']['<script>alert(1)</script>']=metrics
        StaticPublisher().build([summary],self.root/'escaped')
        self.assertNotIn('<script>',(self.root/'escaped/index.html').read_text())
