from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock,patch

from dynbench.adapters.agents import DirectAgent,MCPToolProvider,RemoteTextEnvironment,ToolRegistry
from dynbench.adapters.models.api import APIModelAdapter,ModelError
from dynbench.core.config import ModelEndpoint,doctor,load_role_models
from dynbench.core.contracts import AgentInput,Asset,DependencyUnavailable,EnvironmentSpec,Registry
from dynbench.core.models import ModelResponse,TaskSpec
from dynbench.core.schema import schema,validate_entity
from dynbench.graders.model import JudgeModelGrader,rescore_with_judges
from dynbench.maintenance.runner import run_suite
from dynbench.publishing.report import public_summary
from test_pipeline import problem,suite_file


class JudgeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.models=[ModelEndpoint('target','fixture','openai_compatible','https://example.org/v1',auth='none')]
        self.judges=[ModelEndpoint('judge','fixture-judge','openai_compatible','https://example.org/v1',auth='none')]
        with patch.object(APIModelAdapter,'generate',return_value=ModelResponse('FINAL: A','fixture',{})):
            run_suite(self.root,suite_file(self.root),self.models,TaskSpec(),1,'original')

    def tearDown(self):self.temp.cleanup()

    def test_judge_regrade_appends_new_protocol_without_target_calls(self):
        with patch.object(APIModelAdapter,'generate',return_value=ModelResponse('{"passed":true,"reason":"correct"}','judge-revision',{})) as generate:
            result=rescore_with_judges(self.root,'original','rejudged',self.judges,'Check the reference option.')
            repeated=rescore_with_judges(self.root,'original','rejudged',self.judges,'Check the reference option.')
        self.assertEqual(result['target_model_calls'],0)
        self.assertEqual(result['judge_calls'],2)
        self.assertEqual(repeated['judge_calls'],0)
        self.assertEqual(generate.call_count,2)
        original=public_summary(self.root,'original')
        judged=public_summary(self.root,'rejudged')
        self.assertEqual(original['models']['target']['failures'],2)
        self.assertEqual(judged['models']['target']['successes'],2)
        self.assertNotEqual(original['protocol_hash'],judged['protocol_hash'])

    def test_judge_failure_and_disagreement_remain_unscored(self):
        judges=self.judges+[ModelEndpoint('judge-b','fixture-other','openai_compatible','https://example.org/v1',auth='none')]
        for outcomes in ([ModelResponse('{"passed":true,"reason":"ok"}','j',{}), ModelResponse('{"passed":false,"reason":"no"}','j',{})],
                         [ModelError('transport_error'),ModelResponse('{"passed":false,"reason":"no"}','j',{})]):
            with patch.object(APIModelAdapter,'generate',side_effect=outcomes):
                score=JudgeModelGrader(judges,'Check the reference.').score(problem(),ModelResponse('FINAL: B','target',{}))
            self.assertEqual(score.status,'unscored')
            self.assertIsNone(score.passed)

    def test_judge_identity_and_rubric_are_protocol_dependencies(self):
        first=JudgeModelGrader(self.judges,'rubric one')
        other=JudgeModelGrader(self.judges,'rubric two')
        self.assertNotEqual(first.evaluator_id,other.evaluator_id)
        self.assertNotIn('https://',json.dumps(asdict(first.spec)))
        with patch.object(APIModelAdapter,'generate') as generate:
            result=rescore_with_judges(self.root,'original','limited',self.judges,'rubric',max_calls=1)
            self.assertEqual(result['judge_calls'],1)
            self.assertEqual(generate.call_count,1)

    def test_invalid_judge_string_boolean_is_not_a_failure(self):
        with patch.object(APIModelAdapter,'generate',return_value=ModelResponse('{"passed":"false","reason":"bad format"}','j',{})):
            score=JudgeModelGrader(self.judges,'rubric').score(problem(),ModelResponse('x','x',{}))
        self.assertIsNone(score.passed)

    def test_role_binding_resolves_only_required_judges(self):
        config=self.root/'roles.toml'
        config.write_text('schema_version=1\n[[models]]\nconfig_id="judge"\nmodel_name="j"\nprotocol="mock"\n[bindings.judges]\ngeneral=["judge"]\n')
        self.assertEqual(load_role_models(config,'general')[0].config_id,'judge')
        with self.assertRaisesRegex(ValueError,'binding'):load_role_models(config,'audio')


class AgentTests(unittest.TestCase):
    def test_direct_agent_sees_no_reference_and_closes_session(self):
        model=Mock()
        model.generate.return_value=ModelResponse('FINAL: B','fixture',{})
        environment=RemoteTextEnvironment()
        agent=DirectAgent(model,environment=environment)
        result=agent.run(AgentInput(problem().model_input()),TaskSpec(),EnvironmentSpec())
        self.assertEqual(result.status,'completed')
        self.assertFalse(environment.sessions)
        self.assertFalse(hasattr(model.generate.call_args.args[0],'answer'))

    def test_tool_loop_allowlist_and_step_budget(self):
        registry=ToolRegistry()
        registry.register('add',lambda args:{'value':args['x']+args['y']},
                          {'type':'object','properties':{'x':{},'y':{}},'required':['x','y'],'additionalProperties':False},revision='authored/v1')
        model=Mock()
        model.generate.side_effect=[ModelResponse('{"action":"tool","name":"add","arguments":{"x":1,"y":1}}','fixture',{}),
                                    ModelResponse('{"action":"final","answer":"FINAL: B"}','fixture',{})]
        agent=DirectAgent(model,tools=registry)
        result=agent.run(AgentInput(problem().model_input()),TaskSpec(tools=('add',)),
                         EnvironmentSpec(network='allowlisted-tools',max_steps=2))
        self.assertEqual(result.response.text,'FINAL: B')
        self.assertEqual(agent.calls,2)
        self.assertEqual(result.trace[1]['result'],{'value':2})
        with self.assertRaises(DependencyUnavailable):registry.call('shell',{})

    def test_cancel_and_unsupported_assets_fail_before_model_call(self):
        model=Mock()
        agent=DirectAgent(model)
        agent.cancel()
        self.assertEqual(agent.run(AgentInput(problem().model_input()),TaskSpec(),EnvironmentSpec()).status,'cancelled_error')
        with self.assertRaises(DependencyUnavailable):
            agent.run(AgentInput(problem().model_input(),(Asset('image','image/png','a'*64,'private.png'),)),TaskSpec(),EnvironmentSpec())
        model.generate.assert_not_called()

    def test_mcp_bridge_pagination_and_explicit_tool_permissions(self):
        transport=Mock()
        transport.call.side_effect=[{'tools':[{'name':'forbidden','inputSchema':{'type':'object'}}],'nextCursor':'next'},
                                    {'tools':[{'name':'lookup','inputSchema':{'type':'object'}}]},
                                    {'content':[{'type':'text','text':'ok'}],'isError':False}]
        registry=ToolRegistry()
        provider=MCPToolProvider(transport,{'lookup'},'server-commit')
        provider.register(registry)
        self.assertEqual(set(registry.definitions),{'lookup'})
        self.assertEqual(registry.call('lookup',{})['content'][0]['text'],'ok')
        self.assertEqual(transport.call.call_args.args,('tools/call',{'name':'lookup','arguments':{}}))
        provider.close()
        transport.close.assert_called_once()

    def test_schema_and_extension_errors_are_explicit(self):
        validate_entity('EnvironmentSpec',{'platform':'remote'})
        with self.assertRaises(ValueError):validate_entity('EnvironmentSpec',{'max_steps':True})
        with self.assertRaises(ValueError):validate_entity('EnvironmentSpec',{'unknown':'private'})
        self.assertEqual(schema('TaskInput')['properties']['question']['type'],'string')
        registry=Registry()
        with self.assertRaises(DependencyUnavailable):registry.require('audio-runner')

    def test_agent_tool_revision_changes_resolved_protocol(self):
        from dynbench.core.io import digest
        registry=ToolRegistry()
        registry.register('lookup',lambda _:0,{'type':'object'},revision='v1')
        agent=DirectAgent(Mock(),tools=registry)
        first=digest(agent.protocol(TaskSpec(tools=('lookup',)),EnvironmentSpec(network='allowlisted-tools')))
        registry.definitions['lookup']['revision']='v2'
        second=digest(agent.protocol(TaskSpec(tools=('lookup',)),EnvironmentSpec(network='allowlisted-tools')))
        self.assertNotEqual(first,second)

    def test_declared_capability_gap_is_reported_before_network(self):
        model=ModelEndpoint('text','text','mock')
        self.assertFalse(doctor([model],('image',))['ready'])
        self.assertFalse(doctor([model],('image',))['network_probed'])
