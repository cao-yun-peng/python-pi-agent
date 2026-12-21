"""One fixed formal subset, production batch/grader, bounded paid dispatch.

This local experiment consumer does not implement an Agent loop. Per-task and
global cost checks use busy prices without cache discounts and retain missing-
usage reservations. These estimates do not replace a provider invoice hard cap.
"""
import argparse
import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
import importlib.metadata
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

from pi_agent_py.application.configuration import load_app_config
from pi_agent_py.application.inspection import load_case_trajectory_inspection
from pi_agent_py.application.provider_catalog import default_provider_catalog
from pi_agent_py.application.evaluation import CodingTask, ContextConfig
from pi_agent_py.application.evaluation.batch import OfficialGrader, digest, read_record, run_batch, write_record
from pi_agent_py.application.evaluation.docker import DockerTaskEnvironment, run_command
from pi_agent_py.application.evaluation.config import REPAIR_VARIANTS, parse_recipe_policy, with_resilience
from pi_agent_py.application.repair.swebench_runner import run_repair_task
from pi_agent_py.ports import ProviderCandidate
from pi_agent_py.domain import Finish, Message, ModelRequestTarget, ProviderRequestContext, TextDelta, ThinkingDelta, TokenUsage
from pi_agent_py.errors import AgentLoopLimitError, ProviderAuthenticationError, SandboxUnavailableError
from pi_agent_py.observability.usage import ModelPrice
from pi_agent_py.providers._openai_compat import serialize_message, serialize_tool
from pi_agent_py.testing import FakeProvider

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]


def emit(kind, **data):
    row = {'time_utc': datetime.now(timezone.utc).isoformat(), 'kind': kind, **data}
    print(json.dumps(row, ensure_ascii=False), flush=True)
    with (HERE / 'progress.jsonl').open('a', encoding='utf-8', newline='\n') as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + '\n')


class FormalBudgetExceeded(AgentLoopLimitError):
    pass


class Meter:
    def __init__(self, provider, *, path=HERE, case_limit=6.0, global_limit=40.0, prior_accounted=0.0,
                 input_price=2.0, output_price=8.0, cached_input_price=0.04):
        self.provider, self.path = provider, path
        self.case_limit, self.global_limit = case_limit, global_limit
        self.prior_accounted, self.input_price, self.output_price = prior_accounted, input_price, output_price
        self.cached_input_price = input_price if cached_input_price is None else cached_input_price
        self.phase = ''
        self.rows = []
        self.stop_reason = None

    def totals(self, phase=None):
        rows = [r for r in self.rows if phase is None or r['instance_id'] == phase]
        actual = sum(r.get('estimated_busy_cny', 0) for r in rows)
        cache_aware = sum(r.get('estimated_cache_aware_cny', r.get('estimated_busy_cny', 0)) for r in rows)
        held = sum(r['reserved_cny'] for r in rows if 'usage' not in r)
        input_tokens = sum(r.get('usage', {}).get('input_tokens', 0) for r in rows)
        cached_tokens = sum(r.get('usage', {}).get('cached_input_tokens') or 0 for r in rows)
        return {'reported_busy_estimate_cny': round(actual, 6),
                'reported_cache_aware_estimate_cny': round(cache_aware, 6),
                'missing_usage_reservations_cny': round(held, 6),
                'budget_accounted_cny': round(actual + held, 6),
                'physical_calls_started': len(rows), 'usage_received_calls': sum('usage' in r for r in rows),
                'input_tokens': input_tokens,
                'output_tokens': sum(r.get('usage', {}).get('output_tokens', 0) for r in rows),
                'cached_input_tokens': cached_tokens,
                'cache_hit_ratio': round(cached_tokens / input_tokens, 6) if input_tokens else 0.0}

    def save(self):
        write_record(self.path / 'meter.json', {'totals': self.totals(), 'requests': self.rows,
            'global_limit_cny': self.global_limit, 'case_limit_cny': self.case_limit,
            'stop_reason': self.stop_reason, 'pricing': {
                'input_cny_per_million': self.input_price,
                'cached_input_cny_per_million': self.cached_input_price,
                'output_cny_per_million': self.output_price,
                'cache_discount_applied': False,
                'dual_basis_accounting': True},
            'reservation_method': 'serialized UTF-8 bytes + 8192 framing allowance + max output 16000; conservative estimate, not exact tokenizer guarantee'})

    async def stream(self, messages, tools=(), *, context):
        if self.stop_reason or (self.path / 'STOP').exists():
            self.stop_reason = self.stop_reason or 'operator_stop'
            self.save()
            raise FormalBudgetExceeded('formal evaluation stopped before dispatch')
        wire = {'messages': [serialize_message(m, include_reasoning_content=True) for m in messages],
                'tools': [serialize_tool(t) for t in tools]}
        upper_input = len(json.dumps(wire, ensure_ascii=False).encode('utf-8')) + 8192
        reserve = (upper_input * self.input_price + 16000 * self.output_price) / 1_000_000
        if self.totals()['budget_accounted_cny'] + reserve > self.global_limit:
            self.stop_reason = 'global_cost_guard'
            self.save()
            raise FormalBudgetExceeded('global cost guard reached')
        if self.totals(self.phase)['budget_accounted_cny'] + reserve > self.case_limit:
            emit('case_cost_guard', instance_id=self.phase, **self.totals(self.phase))
            raise FormalBudgetExceeded('case cost guard reached')
        row = {'instance_id': self.phase, 'request_id': context.request_id, 'attempt_id': context.attempt_id,
               'request_number': context.request_number, 'reserved_cny': reserve, 'thinking_chars': 0, 'text_chars': 0}
        self.rows.append(row)
        self.save()
        emit('request_started', instance_id=self.phase, logical_number=context.request_number,
             physical_started=self.totals(self.phase)['physical_calls_started'])
        started = time.monotonic()
        try:
            async for event in self.provider.stream(messages, tools, context=context):
                if isinstance(event, TokenUsage):
                    row['usage'] = asdict(event)
                    cached = event.cached_input_tokens or 0
                    row['estimated_busy_cny'] = (event.input_tokens * self.input_price + event.output_tokens * self.output_price) / 1_000_000
                    row['estimated_cache_aware_cny'] = (
                        (event.input_tokens - cached) * self.input_price
                        + cached * self.cached_input_price
                        + event.output_tokens * self.output_price
                    ) / 1_000_000
                    self.save()
                elif isinstance(event, Finish):
                    row['finish_reason'] = event.reason
                elif isinstance(event, ThinkingDelta):
                    row['thinking_chars'] += len(event.text)
                elif isinstance(event, TextDelta):
                    row['text_chars'] += len(event.text)
                yield event
        except BaseException as error:
            row['error_type'] = type(error).__name__
            if isinstance(error, ProviderAuthenticationError):
                self.stop_reason = 'authentication_error'
            raise
        finally:
            row['duration_seconds'] = round(time.monotonic() - started, 3)
            self.save()
            emit('request_finished', instance_id=self.phase, logical_number=context.request_number,
                 output_tokens=row.get('usage', {}).get('output_tokens'), finish_reason=row.get('finish_reason'),
                 error_type=row.get('error_type'), case_cost=self.totals(self.phase)['budget_accounted_cny'],
                 formal_cost=self.totals()['budget_accounted_cny'])


def paired_source(task_source, selected, snapshot_sha256, tasks_sha256):
    source = dict(task_source)
    source.pop('selection_sha256', None)
    source.pop('experiment', None)
    source.update(harness_dirty='false', runtime_source_snapshot_sha256=snapshot_sha256,
        runtime_source_isolated='true', tasks_sha256=tasks_sha256,
        case_cost_guard_cny=str(selected['case_cost_guard_cny']),
        formal_cost_guard_cny=str(selected['formal_cost_guard_cny']),
        overall_user_budget_cny=str(selected['overall_user_budget_cny']),
        prior_calibration_accounted_cny=str(selected['prior_calibration_accounted_cny']),
        input_cny_per_million=str(selected['pricing']['input_cny_per_million']),
        output_cny_per_million=str(selected['pricing']['output_cny_per_million']),
        cache_discount_applied=str(selected['pricing']['cache_discount_applied']).lower())
    if 'cached_input_cny_per_million' in selected['pricing']:
        source['cached_input_cny_per_million'] = str(selected['pricing']['cached_input_cny_per_million'])
    return source


def make_batch_manifest(tasks, target, policy, source, code_commit, grader_sha256, variant, versions):
    identity = {'tasks': [asdict(task) for task in tasks],
        'target': {'provider': target.provider, 'model': target.model, 'parameters': dict(target.parameters)},
        'policy': policy, 'source': source, 'code_commit': code_commit,
        'grading_data_sha256': grader_sha256, 'gold_preflight': True,
        'history': 'base-only', 'runtime_versions': versions}
    if variant is not None:
        identity['variant'] = variant.record()
        if variant.name in REPAIR_VARIANTS:
            identity['repair'] = REPAIR_VARIANTS[variant.name].record()
    identity_hash = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return {'schema_version': 1, 'identity_hash': identity_hash, 'identity': identity,
        'instance_ids': [task.instance_id for task in tasks]}


def publish(state, meter):
    rows = state['rows']
    selected = len(rows)
    finished = sum(r.get('finished') is True for r in rows.values())
    summary = {'status': 'finished' if selected and finished == selected else 'running', 'selected_instances': selected,
        'finished_instances': finished, 'resolved_instances': sum(r.get('resolved') is True for r in rows.values()),
        'fixed_denominator': selected, 'rows': rows, 'formal_cost_accounting': meter.totals(),
        'prior_calibration_accounted_cny': meter.prior_accounted,
        'combined_budget_accounted_cny': round(meter.totals()['budget_accounted_cny'] + meter.prior_accounted, 6),
        'global_stop_reason': meter.stop_reason}
    write_record(HERE / 'state.json', state)
    write_record(HERE / 'summary.json', summary)


async def main(resume_preparation=False, retain_images=False):
    if not sys.flags.utf8_mode:
        raise ValueError('formal grader requires inherited PYTHONUTF8=1 on Windows')
    selected = read_record(HERE / 'selection.json')
    previous_preparation = None
    if (HERE / 'experiment.json').exists():
        if not resume_preparation:
            raise ValueError('formal run already started; refusing automatic rerun')
        old_meter = read_record(HERE/'meter.json') if (HERE/'meter.json').exists() else {'requests':[]}
        old_state = read_record(HERE/'state.json')
        preparation_states = {'not_started','preparing_image','interrupted',
                              'not_started_budget_or_operator_stop','environment_preparation_failed'}
        if old_meter['requests'] or any(
                r['execution_status'] not in preparation_states and r.get('grade_status') != 'preflight_failed'
                for r in old_state['rows'].values()):
            raise ValueError('preparation restart forbidden after model, gold or case execution')
        previous_preparation = read_record(HERE/'experiment.json')
        archive_number = 1
        while (HERE/f'preparation-attempt-{archive_number:03d}').exists():
            archive_number += 1
        archive = HERE/f'preparation-attempt-{archive_number:03d}'
        archive.mkdir(exist_ok=False)
        for name in ('experiment.json','state.json','summary.json'):
            (archive/name).write_bytes((HERE/name).read_bytes())
        for name in ('batch.json','cases','meter.json','STOP'):
            owned = HERE/name
            if owned.exists():
                owned.resolve().relative_to(HERE.resolve())
                (archive/name).resolve().relative_to(HERE.resolve())
                owned.rename(archive/name)
        write_record(archive/'reason.json',{'reason':'Zero-model environment preparation: verified official OCI transport, frozen source snapshot and inherited Windows UTF-8 mode',
                                         'model_calls_before_restart':0,'selection_changed':False})
    for name, expected in [('data/tasks.json', selected['tasks_sha256']), ('data/grader-data.json', selected['grader_data_sha256']),
                           ('provider.yaml', selected['provider_config_sha256']), ('policy.json', selected['policy_sha256'])]:
        if digest(HERE / name) != expected:
            raise ValueError('frozen experiment input changed')
    commit = selected['code_commit']
    snapshot = read_record(HERE/'frozen-code.json')
    frozen_root = HERE/'frozen-code'
    if snapshot['code_commit'] != commit:
        raise ValueError('source snapshot commit mismatch')
    source_archive = subprocess.check_output(['git','archive',commit,'python-pi-agent/src'])
    if hashlib.sha256(source_archive).hexdigest() != snapshot['git_archive_sha256']:
        raise ValueError('source snapshot does not match committed archive')
    for name, expected in snapshot['files'].items():
        if digest(frozen_root/name) != expected:
            raise ValueError('frozen runtime source changed')
    imported = Path(sys.modules[ModelRequestTarget.__module__].__file__).resolve()
    imported.relative_to((frozen_root/'python-pi-agent/src').resolve())
    worktree_status = subprocess.check_output(['git','status','--porcelain','--ignore-submodules=all'], text=True).strip()
    policy = read_record(HERE / 'policy.json')
    budget, retry = parse_recipe_policy(policy)
    variant_record = selected.get('variant')
    variant = ContextConfig.from_mapping(variant_record) if variant_record is not None else None
    repair = REPAIR_VARIANTS.get(variant.name) if variant else None
    if selected.get('repair') != (repair.record() if repair else None):
        raise ValueError('frozen repair settings disagree with the selected arm')
    runner_options = {'task_runner': run_repair_task} if repair else {}
    manifest = read_record(HERE / 'data/tasks.json')
    tasks = [CodingTask.from_row(r) for r in manifest['tasks']]
    catalog = default_provider_catalog()
    loaded = load_app_config(HERE / 'provider.yaml', env_path=ROOT / '.env', provider_catalog=catalog)
    config = loaded.provider_config
    assert loaded.provider_name == 'qianwen' and config.model == selected['model'] and config.max_tokens == 16000
    parameters = {n: getattr(config,n) for n in ('thinking','reasoning_effort','max_tokens')}
    target = ModelRequestTarget(loaded.provider_name, config.model, parameters)
    initial_tags = set(previous_preparation['initial_image_tags'] if previous_preparation else
        subprocess.check_output(['docker','image','ls','--format','{{.Repository}}:{{.Tag}}'],text=True).splitlines())
    initial_ids = set(previous_preparation['initial_image_ids'] if previous_preparation else
        subprocess.check_output(['docker','image','ls','--no-trunc','--format','{{.ID}}'],text=True).splitlines())
    write_record(HERE / 'experiment.json', {'selection_sha256': digest(HERE / 'selection.json'), 'script_sha256': digest(Path(__file__)),
        'started_at_utc':datetime.now(timezone.utc).isoformat(),
        'preparation_restarted_without_model_calls':bool(previous_preparation),
        'image_transport_sha256':digest(HERE/'image_transport.py'),
        'runtime_source_snapshot_sha256':digest(HERE/'frozen-code.json'),
        'runtime_source_root':str(frozen_root/'python-pi-agent/src'),
        'python_utf8_mode':sys.flags.utf8_mode,
        'unrelated_worktree_status':worktree_status,
        'code_commit': commit, 'initial_image_tags': sorted(initial_tags), 'initial_image_ids': sorted(initial_ids),
        'target': {'provider': target.provider, 'model': target.model, 'parameters': parameters}, 'policy': policy,
        'variant': variant.record() if variant is not None else None,
        **({'repair': repair.record()} if repair else {}),
        'versions': {n: importlib.metadata.version(n) for n in ('swebench','datasets','docker','httpx','pi-agent-py')}})
    source = paired_source(manifest['source'], selected, digest(HERE/'frozen-code.json'),
                           digest(HERE/'data/tasks.json'))
    grader = OfficialGrader(HERE / 'data/grader-data.json', 'test')
    built = await catalog.build(loaded.provider_name, config)
    meter = Meter(built.provider, case_limit=selected['case_cost_guard_cny'],
                  global_limit=selected['formal_cost_guard_cny'],
                  prior_accounted=selected['prior_calibration_accounted_cny'],
                  input_price=selected['pricing']['input_cny_per_million'],
                  output_price=selected['pricing']['output_cny_per_million'],
                  cached_input_price=selected['pricing'].get(
                      'cached_input_cny_per_million',
                      selected['pricing']['input_cny_per_million'],
                  ))
    provider = with_resilience(ProviderCandidate(
        built.name, meter, supports_tools=built.supports_tools, state_owners=built.state_owners,
    ), retry)
    case_price = ModelPrice(
        Decimal(str(meter.input_price)),
        Decimal(str(meter.output_price)),
        Decimal(str(meter.cached_input_price)),
    )
    state = {'rows': {t.instance_id: {'index': i+1, 'instance_id': t.instance_id, 'repo': t.repo,
        'execution_status': 'not_started', 'resolved': None, 'finished': False} for i,t in enumerate(tasks)}}
    versions = {}
    for name in ('pi-agent-py', 'datasets', 'swebench', 'docker'):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = 'not-installed'
    write_record(HERE / 'batch.json', make_batch_manifest(
        tasks, target, policy, source, commit, grader.data_sha256, variant, versions))
    publish(state, meter)
    try:
        for index, task in enumerate(tasks, 1):
            row = state['rows'][task.instance_id]
            meter.phase = task.instance_id
            if meter.stop_reason or (HERE / 'STOP').exists():
                row.update(execution_status='not_started_budget_or_operator_stop', finished=True)
                publish(state, meter)
                continue
            row['execution_status'] = 'preparing_image'
            publish(state, meter)
            emit('case_preparation', index=index, instance_id=task.instance_id,
                 free_gb=round(shutil.disk_usage(ROOT).free/1024**3,2))
            owned_image = None
            image_id = None
            try:
                if shutil.disk_usage(ROOT).free < 6 * 1024**3:
                    raise SandboxUnavailableError('workspace disk reserve reached')
                inspected = await run_command(('docker','image','inspect','--format','{{.Id}}',task.image),30)
                if inspected.code:
                    for transport_attempt in range(1,4):
                        pulled = await run_command((sys.executable,'-u',str(HERE/'image_transport.py'),task.image),1800)
                        emit('image_transport_attempt',index=index,instance_id=task.instance_id,
                             attempt=transport_attempt,exit_code=pulled.code,model_calls=meter.totals()['physical_calls_started'])
                        if pulled.code == 0:
                            break
                    if pulled.code:
                        raise SandboxUnavailableError('task image pull failed')
                    inspected = await run_command(('docker','image','inspect','--format','{{.Id}}',task.image),30)
                if inspected.code or not inspected.stdout.strip().startswith('sha256:'):
                    raise SandboxUnavailableError('task image identity unavailable')
                image_id = inspected.stdout.strip()
                if task.image not in initial_tags and image_id not in initial_ids:
                    owned_image = task.image
                metadata = await run_command(('docker','image','inspect','--format','{{json .RepoDigests}}',task.image),30)
                row.update(image_id=image_id, registry_digests=metadata.stdout.strip(), execution_status='gold_control_or_execution')
                transport_evidence=HERE/'image-evidence'/(task.image.split('/')[-1].split(':')[0]+'.json')
                if transport_evidence.exists():
                    proof=read_record(transport_evidence)
                    if proof['image_id']!=image_id:
                        raise SandboxUnavailableError('official registry import proof does not match local image')
                    row['official_registry_manifest_digest']=proof['manifest_digest']
                    row['image_transport_evidence']=str(transport_evidence)
                publish(state,meter)
                emit('image_ready',index=index,instance_id=task.instance_id,image_id=image_id)
                expected = image_id
                class PinnedEnvironment(DockerTaskEnvironment):
                    async def start(self, selected_task):
                        identity = await super().start(selected_task)
                        if identity != expected:
                            raise SandboxUnavailableError('task image changed after preparation')
                        return identity
                batch = await run_batch([task],PinnedEnvironment,provider,target,grader,HERE/'cases'/f'{index:02d}',
                    budget=budget,source=source,code_commit=commit,grading_data_sha256=grader.data_sha256,context_config=variant, **runner_options)
                detail = batch['rows'][task.instance_id]
                row.update(detail)
                case_path = detail.get('case_path')
                if isinstance(case_path, str):
                    try:
                        if repair:
                            case_report = read_record(Path(case_path) / 'report.json')
                            for key in ('repair_state','repair_reason','repair_accepted','repair_attempts',
                                        'verifier_requests','role_requests','shadow_attempt','shadow_patch_sha256','prior_gate_rejection'):
                                row[key] = case_report.get(key)
                        loaded_inspection = await load_case_trajectory_inspection(case_path, price=case_price)
                        row['trajectory_diagnostics'] = loaded_inspection.inspection.diagnostics.to_dict()
                    except Exception as error:
                        row['trajectory_inspection_error_type'] = type(error).__name__
                row['finished'] = True
                row['physical_cost_accounting'] = meter.totals(task.instance_id)
                publish(state,meter)
                emit('case_finished',index=index,instance_id=task.instance_id,execution=row['execution_status'],
                    grade=row.get('grade_status'),resolved=row.get('resolved'),
                    cost=meter.totals(task.instance_id)['budget_accounted_cny'])
            except asyncio.CancelledError:
                row.update(execution_status='interrupted',finished=True)
                publish(state,meter)
                raise
            except Exception as error:
                row.update(execution_status='environment_preparation_failed',error_type=type(error).__name__,
                           grade_status='not_graded',resolved=False,finished=True)
                publish(state,meter)
                emit('case_preparation_failed',index=index,instance_id=task.instance_id,error_type=type(error).__name__)
            finally:
                if owned_image is not None and retain_images:
                    row['owned_image_cleanup'] = 'retained_for_paired_arms'
                    publish(state,meter)
                elif owned_image is not None:
                    # Remove only the exact tag and ID introduced by this case.
                    current = await run_command(('docker','image','inspect','--format','{{.Id}}',owned_image),30)
                    if current.code == 0 and current.stdout.strip() == image_id and image_id not in initial_ids:
                        cleaned = await run_command(('docker','image','rm',owned_image),120)
                        row['owned_image_cleanup'] = 'removed' if cleaned.code == 0 else 'not_removed'
                        publish(state,meter)
        emit('formal_evaluation_finished',resolved=sum(r.get('resolved') is True for r in state['rows'].values()),
             selected=len(tasks),**meter.totals())
    finally:
        await built.provider.aclose()
        publish(state,meter)


async def self_check():
    folder=HERE/'self-check'
    folder.mkdir(exist_ok=False)
    raw=FakeProvider([[TokenUsage(100,10,110,50),Finish()], [TokenUsage(100,10,110,50),Finish()]])
    meter=Meter(raw,path=folder,case_limit=0.2,global_limit=0.4)
    context=ProviderRequestContext('r','a','agent_turn',1,run_id='run',turn_id='turn')
    meter.phase='first'
    events=[e async for e in meter.stream([Message('user','x')],context=context)]
    assert events and meter.totals()['budget_accounted_cny']==0.00028
    meter.case_limit=0.01
    try:
        _=[e async for e in meter.stream([Message('user','x')],context=context)]
        raise AssertionError('cost guard failed')
    except FormalBudgetExceeded:
        assert len(raw.requests)==1
    (folder/'STOP').write_text('stop')
    try:
        _=[e async for e in meter.stream([Message('user','x')],context=context)]
        raise AssertionError('operator stop failed')
    except FormalBudgetExceeded:
        assert len(raw.requests)==1
    emit('offline_budget_self_check_passed',paid_model_calls=0)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--self-check',action='store_true')
    parser.add_argument('--resume-preparation',action='store_true')
    parser.add_argument('--retain-images',action='store_true',
        help='keep images imported during this arm so later paired arms can reuse them')
    args=parser.parse_args()
    try:
        asyncio.run(self_check() if args.self_check else main(args.resume_preparation,args.retain_images))
    except BaseException as error:
        emit('runner_stopped',error_type=type(error).__name__)
        raise SystemExit(1) from None
