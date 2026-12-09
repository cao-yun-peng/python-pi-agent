"""Operations recipe accounting is offline and never builds a real provider."""
import contextlib
import argparse
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import tarfile
import unittest
from unittest.mock import patch

from pi_agent_py.domain import Finish, Message, ModelRequestTarget, ProviderRequestContext, TokenUsage
from pi_agent_py.testing import FakeProvider
from pi_agent_py.application.evaluation.compare import compare_batches


def recipe_module(filename='run.py'):
    path=Path(__file__).resolve().parents[1]/'evaluation/recipes/qianwen-swebench'/filename
    spec=importlib.util.spec_from_file_location('swe_ops_test_'+path.stem,path)
    assert spec is not None and spec.loader is not None
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def context():
    return ProviderRequestContext('request','attempt','agent_turn',1,run_id='run',turn_id='turn')


class RecipeAccountingTests(unittest.IsolatedAsyncioTestCase):
    async def test_price_parameters_prior_accounting_and_pre_dispatch_guard(self):
        module=recipe_module()
        with tempfile.TemporaryDirectory() as directory,contextlib.redirect_stdout(io.StringIO()):
            folder=Path(directory)
            module.HERE=folder
            raw=FakeProvider([[TokenUsage(100,10,110),Finish()]])
            meter=module.Meter(raw,path=folder,case_limit=1,global_limit=2,
                               input_price=1,output_price=4,prior_accounted=2.5)
            meter.phase='sample__task-1'
            _=[event async for event in meter.stream([Message('user','hello')],context=context())]
            self.assertEqual(meter.totals()['budget_accounted_cny'],0.00014)
            module.publish({'rows':{}},meter)
            summary=json.loads((folder/'summary.json').read_text(encoding='utf-8'))
            self.assertEqual(summary['combined_budget_accounted_cny'],2.50014)
            meter.case_limit=0
            with self.assertRaises(module.FormalBudgetExceeded):
                _=[event async for event in meter.stream([Message('user','hello')],context=context())]
            self.assertEqual(len(raw.requests),1)
            self.assertEqual(meter.totals()['physical_calls_started'],1)

    async def test_dual_basis_cache_aware_accounting_keeps_conservative_guard(self):
        module=recipe_module()
        with tempfile.TemporaryDirectory() as directory,contextlib.redirect_stdout(io.StringIO()):
            folder=Path(directory)
            module.HERE=folder
            # 1_000_000 input tokens (900_000 cached), 100_000 output tokens.
            # Busy: 1.0 * 2 + 0.1 * 8 = 2.8 CNY
            # Cache-aware (0.04/M): 0.1 * 2 + 0.9 * 0.04 + 0.1 * 8 = 0.2 + 0.036 + 0.8 = 1.036 CNY
            raw=FakeProvider([[TokenUsage(1_000_000,100_000,1_100_000,900_000),Finish()]])
            meter=module.Meter(raw,path=folder,case_limit=10,global_limit=20,
                               input_price=2.0,output_price=8.0,cached_input_price=0.04)
            meter.phase='sample__task-1'
            _=[event async for event in meter.stream([Message('user','hello')],context=context())]
            totals=meter.totals()
            self.assertEqual(totals['reported_busy_estimate_cny'],2.8)
            self.assertEqual(totals['budget_accounted_cny'],2.8)
            self.assertEqual(totals['reported_cache_aware_estimate_cny'],1.036)
            self.assertEqual(totals['cache_hit_ratio'],0.9)

    async def test_publish_uses_selected_batch_size(self):
        module=recipe_module()
        with tempfile.TemporaryDirectory() as directory:
            folder=Path(directory)
            module.HERE=folder
            meter=module.Meter(FakeProvider([]),path=folder)
            state={'rows': {f'i{index}': {'finished': True, 'resolved': index == 1}
                            for index in range(1,8)}}
            module.publish(state,meter)
            summary=json.loads((folder/'summary.json').read_text(encoding='utf-8'))
            self.assertEqual(summary['selected_instances'],7)
            self.assertEqual(summary['fixed_denominator'],7)
            self.assertEqual(summary['status'],'finished')

    async def test_missing_usage_reservation_is_not_forgotten(self):
        module=recipe_module()

        class BrokenProvider:
            async def stream(self,messages,tools=(),*,context):
                if False:
                    yield Finish()
                raise RuntimeError('synthetic transport interruption')

        with tempfile.TemporaryDirectory() as directory,contextlib.redirect_stdout(io.StringIO()):
            folder=Path(directory)
            module.HERE=folder
            meter=module.Meter(BrokenProvider(),path=folder)
            meter.phase='sample__task-1'
            with self.assertRaises(RuntimeError):
                _=[event async for event in meter.stream([Message('user','hello')],context=context())]
            totals=meter.totals()
            self.assertEqual(totals['physical_calls_started'],1)
            self.assertEqual(totals['usage_received_calls'],0)
            self.assertGreater(totals['missing_usage_reservations_cny'],0)
            self.assertEqual(totals['budget_accounted_cny'],totals['missing_usage_reservations_cny'])
            (folder/'STOP').write_text('stop',encoding='utf-8')
            with self.assertRaises(module.FormalBudgetExceeded):
                _=[event async for event in meter.stream([Message('user','hello')],context=context())]
            self.assertEqual(meter.totals()['physical_calls_started'],1)


class RecipeFreezeTests(unittest.TestCase):
    def test_arm_source_and_batch_manifest_are_paired_without_experiment_metadata(self):
        module=recipe_module()
        selected={'case_cost_guard_cny':6.0,'formal_cost_guard_cny':40.0,
            'overall_user_budget_cny':50.0,'prior_calibration_accounted_cny':2.0,
            'pricing':{'input_cny_per_million':2,'output_cny_per_million':8,
                       'cache_discount_applied':False}}
        first=module.paired_source({'dataset':'synthetic','experiment':'g1-run',
            'selection_sha256':'one'},selected,'snapshot','tasks')
        second=module.paired_source({'dataset':'synthetic','experiment':'g4-run',
            'selection_sha256':'two'},selected,'snapshot','tasks')
        self.assertEqual(first,second)
        task=module.CodingTask('sample__task-1','sample/task','a'*40,'problem','image:latest')
        target=ModelRequestTarget('fake','model')
        policy=module.EvaluationPolicy()
        g1=module.make_batch_manifest([task],target,policy,first,'commit','grader',
            module.EvaluationVariant.g1_cache_friendly(),{})
        g4=module.make_batch_manifest([task],target,policy,second,'commit','grader',
            module.EvaluationVariant.g4_observation_masking(),{})
        self.assertEqual(g1['instance_ids'],['sample__task-1'])
        left=dict(g1['identity'])
        left.pop('variant')
        right=dict(g4['identity'])
        right.pop('variant')
        self.assertEqual(left,right)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            arms=[]
            for label,manifest in (('g1',g1),('g4',g4)):
                arm=root/label
                arm.mkdir()
                module.write_record(arm/'batch.json',manifest)
                module.write_record(arm/'state.json',{'rows': {'sample__task-1': {
                    'instance_id':'sample__task-1','execution_status':'completed',
                    'grade_status':'graded','resolved':True}}})
                arms.append((label,arm))
            report=compare_batches(arms)
            self.assertEqual(report['task_count'],1)
            self.assertEqual(report['arms']['g1']['variant_name'],'g1_cache_friendly')
            self.assertEqual(report['arms']['g4']['variant_name'],'g4_observation_masking')

    def test_diagnostics_do_not_treat_source_line_502_as_http_failure(self):
        module=recipe_module('diagnose_preflight.py')
        self.assertEqual(module.observed_categories('requests/sessions.py:502\nfile test_requests.py, line 502'),[])
        self.assertEqual(module.observed_categories('E assert 502 == 200\n<Response [502]>'),['external_http_502_observed'])
        self.assertEqual(module.observed_categories("recursive dependency involving fixture 'httpbin' detected"),['pytest_fixture_recursive_dependency'])

    def test_prepare_rejects_offline_fallback_to_different_revision(self):
        module=recipe_module('prepare.py')

        class CachedRows(list):
            cache_files=[{'filename':'cache/'+('b'*40)+'/data.arrow'}]

        rows=CachedRows([{'instance_id':'sample__task-1'}])
        with self.assertRaisesRegex(ValueError,'actual cached dataset revision'):
            module.select_rows(rows,['sample__task-1'],'a'*40)
        self.assertEqual(module.select_rows(rows,['sample__task-1'],'b'*40),list(rows))

    def fixture(self,folder,count=10):
        ids=[f'sample__task-{n}' for n in range(1,count+1)]
        rows=[{'instance_id':i,'repo':'sample/task','base_commit':'a'*40,
               'problem_statement':'Synthetic UTF-8 问题','image':'swebench/fake:latest',
               'patch':'reference-not-for-model','test_patch':'hidden-not-for-model'} for i in ids]
        paths={name:folder/name for name in ('tasks.json','grader.json','instances.json','policy.json','provider.yaml')}
        paths['tasks.json'].write_text(json.dumps({'source':{'dataset':'synthetic','revision':'a'*40,'split':'test'},'tasks':rows}),encoding='utf-8')
        paths['grader.json'].write_text(json.dumps(rows),encoding='utf-8')
        paths['instances.json'].write_text(json.dumps(ids),encoding='utf-8')
        paths['policy.json'].write_text('{}',encoding='utf-8')
        paths['provider.yaml'].write_text('version: 1\nprovider:\n  name: qianwen\n  model: synthetic\n  max_tokens: 16000\n  api_key_env: TEST_KEY\n',encoding='utf-8')
        return argparse.Namespace(output=folder/f'.tmp/evaluation/experiments/check-{count:03d}',
            tasks=paths['tasks.json'],grader_data=paths['grader.json'],instances=paths['instances.json'],
            policy=paths['policy.json'],config=paths['provider.yaml'],code_commit='HEAD',case_limit=4,
            formal_limit=40,overall_limit=50,prior_accounted=2,input_price=2,output_price=8,pricing_date='2026-11-24')

    def test_freeze_isolates_gold_exports_committed_source_and_refuses_overwrite(self):
        module=recipe_module('freeze.py')
        with tempfile.TemporaryDirectory() as directory:
            folder=Path(directory)
            module.ROOT=folder
            args=self.fixture(folder)
            buffer=io.BytesIO()
            with tarfile.open(fileobj=buffer,mode='w') as archive:
                body=b'"""Synthetic committed source."""\n'
                info=tarfile.TarInfo('python-pi-agent/src/pi_agent_py/__init__.py')
                info.size=len(body)
                archive.addfile(info,io.BytesIO(body))
            with patch.object(module.subprocess,'check_output',side_effect=['a'*40+'\n','',buffer.getvalue()]) as git, \
                 patch.object(module.subprocess,'run',return_value=module.subprocess.CompletedProcess([],0)):
                output=module.freeze(args)
                self.assertEqual(git.call_count,3)
                with self.assertRaisesRegex(ValueError,'already exists'):
                    module.freeze(args)
                self.assertEqual(git.call_count,3)
            model=json.loads((output/'data/tasks.json').read_text(encoding='utf-8'))
            gold=json.loads((output/'data/grader-data.json').read_text(encoding='utf-8'))
            self.assertNotIn('patch',model['tasks'][0])
            self.assertNotIn('test_patch',model['tasks'][0])
            self.assertEqual(gold[0]['patch'],'reference-not-for-model')
            self.assertEqual((output/'frozen-code/python-pi-agent/src/pi_agent_py/__init__.py').read_bytes(),body)
            record=json.loads((output/'selection.json').read_text(encoding='utf-8'))
            self.assertEqual(record['tasks_sha256'],module.digest(output/'data/tasks.json'))
            self.assertEqual(record['prior_calibration_accounted_cny'],2)
            self.assertEqual(record['fixed_denominator'],10)

    def test_freeze_accepts_arbitrary_nonempty_unique_selection_sizes(self):
        module=recipe_module('freeze.py')
        for count in (7,24):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as directory:
                folder=Path(directory)
                module.ROOT=folder
                args=self.fixture(folder,count)
                buffer=io.BytesIO()
                with tarfile.open(fileobj=buffer,mode='w') as archive:
                    body=b'"""Synthetic committed source."""\n'
                    info=tarfile.TarInfo('python-pi-agent/src/pi_agent_py/__init__.py')
                    info.size=len(body)
                    archive.addfile(info,io.BytesIO(body))
                with patch.object(module.subprocess,'check_output',side_effect=['a'*40+'\n','',buffer.getvalue()]), \
                     patch.object(module.subprocess,'run',return_value=module.subprocess.CompletedProcess([],0)):
                    output=module.freeze(args)
                selection=json.loads((output/'selection.json').read_text(encoding='utf-8'))
                self.assertEqual(selection['fixed_denominator'],count)
                self.assertEqual(len(selection['selected']),count)

    def test_freeze_rejects_uncommitted_runtime_source(self):
        module=recipe_module('freeze.py')
        with tempfile.TemporaryDirectory() as directory:
            folder=Path(directory)
            module.ROOT=folder
            args=self.fixture(folder)
            with patch.object(module.subprocess,'check_output',side_effect=['a'*40+'\n',' M python-pi-agent/src/example.py\n']):
                with self.assertRaisesRegex(ValueError,'commit runtime source changes'):
                    module.freeze(args)
            self.assertFalse(args.output.exists())

    def test_invalid_price_and_mismatched_grader_are_rejected_before_source_export(self):
        module=recipe_module('freeze.py')
        with tempfile.TemporaryDirectory() as directory:
            folder=Path(directory)
            module.ROOT=folder
            args=self.fixture(folder)
            with patch.object(module.subprocess,'check_output') as git:
                args.input_price=float('nan')
                with self.assertRaisesRegex(ValueError,'finite'):
                    module.freeze(args)
                args.input_price=2
                rows=json.loads(args.grader_data.read_text(encoding='utf-8'))
                rows[0]['image']='swebench/different:latest'
                args.grader_data.write_text(json.dumps(rows),encoding='utf-8')
                with self.assertRaisesRegex(ValueError,'same task'):
                    module.freeze(args)
                git.assert_not_called()
                self.assertFalse(args.output.exists())


if __name__=='__main__':
    unittest.main()
