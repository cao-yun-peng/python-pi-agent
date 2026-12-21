"""Prepare a fresh fixed ten-case experiment; no network or model calls.

Run from the repository root after the official prepare command. Sources are
exported from an explicit Git commit, independently of uncommitted examples.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import shutil
import subprocess
import tarfile

import yaml

from pi_agent_py.application.evaluation import CodingTask, resolve_variant
from pi_agent_py.application.evaluation.config import REPAIR_VARIANTS, parse_recipe_policy

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[3]


def read(path: Path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path: Path,value) -> None:
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def freeze(args: argparse.Namespace) -> Path:
    output=args.output.resolve()
    if output.parent!=(ROOT/'.tmp/evaluation/experiments').resolve():
        raise ValueError('output must be ROOT/.tmp/evaluation/experiments/NEW_NAME')
    if output.exists():
        raise ValueError('output already exists; never overwrite experiment evidence')
    if not all(math.isfinite(n) for n in (args.case_limit,args.formal_limit,args.overall_limit,args.prior_accounted,args.input_price,args.output_price)):
        raise ValueError('prices and budgets must be finite numbers')
    if not 0<args.case_limit<=args.formal_limit or args.formal_limit+args.prior_accounted>args.overall_limit:
        raise ValueError('cost guards must fit the total budget, including prior accounting')
    if args.prior_accounted<0 or args.input_price<=0 or args.output_price<=0:
        raise ValueError('invalid price or prior accounting')
    manifest=read(args.tasks)
    raw=read(args.grader_data)
    ids=read(args.instances)
    if not isinstance(ids,list) or not ids or any(not isinstance(i,str) or not i for i in ids) or len(set(ids))!=len(ids):
        raise ValueError('instances must contain nonempty unique ordered IDs')
    tasks={r['instance_id']:CodingTask.from_row(r) for r in manifest['tasks']}
    gold={r['instance_id']:r for r in raw}
    if set(tasks)!=set(ids) or set(gold)!=set(ids) or len(raw)!=len(ids) or len(manifest['tasks'])!=len(ids):
        raise ValueError('prepared model tasks and isolated grader rows must match the selected IDs')
    if any(tasks[i]!=CodingTask.from_row(gold[i]) for i in ids):
        raise ValueError('model and grader must use the same task, base commit and image')
    config=yaml.safe_load(args.config.read_text(encoding='utf-8'))
    provider=config['provider']
    if 'api_key' in provider or not provider.get('api_key_env'):
        raise ValueError('use api_key_env; inline credentials are forbidden')
    if provider['name']!='qianwen' or provider['max_tokens']!=16000:
        raise ValueError('this recipe targets Qianwen with max_tokens=16000')
    if config.get('resilience',{}).get('enabled') or config.get('capabilities'):
        raise ValueError('provider-only configuration required; retries belong to policy.json')
    policy=read(args.policy)
    budget, retry = parse_recipe_policy(policy)
    policy = {key: value for key, value in budget.record().items() if key not in ('enable_verify', 'gold_preflight')}
    policy.update(retry_attempts=retry.max_total_attempts, retry_base_seconds=retry.base_delay_seconds,
                  retry_max_seconds=retry.max_delay_seconds, retry_elapsed_seconds=retry.max_elapsed_seconds)
    name = getattr(args, 'variant', None)
    repair = REPAIR_VARIANTS.get(name)
    if repair is not None:
        variant = replace(resolve_variant('g1_cache_friendly'), name=name)
    else:
        variant = resolve_variant(name, getattr(args, 'variant_file', None))
        if variant and variant.name in REPAIR_VARIANTS:
            raise ValueError('use --variant for a registered repair arm')
    commit=subprocess.check_output(['git','rev-parse',args.code_commit],cwd=ROOT,text=True).strip()
    runtime_status=subprocess.check_output(
        ['git','status','--porcelain','--untracked-files=all','--','python-pi-agent/src'],
        cwd=ROOT,text=True,
    )
    if runtime_status.strip():
        raise ValueError('commit runtime source changes before freezing the experiment')
    runtime_diff=subprocess.run(
        ['git','diff','--quiet',commit,'--','python-pi-agent/src'],cwd=ROOT,check=False,
    )
    if runtime_diff.returncode:
        raise ValueError('selected code commit does not contain the current runtime source')
    archive_bytes=subprocess.check_output(['git','archive',commit,'python-pi-agent/src'],cwd=ROOT)
    archive=tarfile.open(fileobj=io.BytesIO(archive_bytes))
    members=archive.getmembers()
    if any(not (m.isfile() or m.isdir()) for m in members):
        raise ValueError('source archive contains unsupported entries')
    output.mkdir(parents=True)
    (output/'data').mkdir()
    frozen=output/'frozen-code'
    frozen.mkdir()
    hashes={}
    for member in members:
        if not member.isfile():
            continue
        target=frozen/member.name
        target.resolve().relative_to(frozen.resolve())
        target.parent.mkdir(parents=True,exist_ok=True)
        stream=archive.extractfile(member)
        assert stream is not None
        target.write_bytes(stream.read())
        hashes[member.name]=digest(target)
    write(output/'frozen-code.json',{'code_commit':commit,
        'git_archive_sha256':hashlib.sha256(archive_bytes).hexdigest(),'files':hashes})
    write(output/'data/tasks.json',{'source':manifest['source'],'tasks':[asdict(tasks[i]) for i in ids]})
    write(output/'data/grader-data.json',[gold[i] for i in ids])
    write(output/'policy.json',policy)
    shutil.copyfile(args.config,output/'provider.yaml')
    for name in ('run.py','image_transport.py','report.py','diagnose_preflight.py'):
        shutil.copyfile(HERE/name,output/name)
    write(output/'selection.json',{'frozen_at_utc':datetime.now(timezone.utc).isoformat(),
        'source':manifest['source'],'selection_fields_used':['explicit ordered instance IDs'],
        'strata':dict(Counter(tasks[i].repo for i in ids)),
        'selected':[{'index':n+1,'instance_id':i,'repo':tasks[i].repo,'image':tasks[i].image} for n,i in enumerate(ids)],
        'scope':'fixed small-repository subset, not a full SWE-bench Lite score',
        'fixed_denominator':len(ids),'attempts_per_task':1,'replace_failed_tasks':False,
        'model':provider['model'],'max_tokens':16000,'thinking':provider.get('thinking'),
        'reasoning_effort':provider.get('reasoning_effort'),
        'case_cost_guard_cny':args.case_limit,'formal_cost_guard_cny':args.formal_limit,
        'overall_user_budget_cny':args.overall_limit,'prior_calibration_accounted_cny':args.prior_accounted,
        'pricing':{'input_cny_per_million':args.input_price,
                   'cached_input_cny_per_million':getattr(args,'cached_input_price',0.04),
                   'output_cny_per_million':args.output_price,
                   'reference_date':args.pricing_date,'cache_discount_applied':False,
                   'dual_basis_accounting':True},
        'tasks_sha256':digest(output/'data/tasks.json'),'grader_data_sha256':digest(output/'data/grader-data.json'),
        'provider_config_sha256':digest(output/'provider.yaml'),'policy_sha256':digest(output/'policy.json'),
        'variant':variant.record() if variant is not None else None,
        **({'repair':repair.record()} if repair else {}),
        'code_commit':commit})
    return output


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tasks',type=Path,required=True)
    parser.add_argument('--grader-data',type=Path,required=True)
    parser.add_argument('--config',type=Path,default=HERE/'provider.example.yaml')
    parser.add_argument('--policy',type=Path,default=HERE/'policy.example.json')
    parser.add_argument('--instances',type=Path,default=HERE/'instances.json')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--code-commit',default='HEAD')
    parser.add_argument('--case-limit',type=float,default=6)
    parser.add_argument('--formal-limit',type=float,default=40)
    parser.add_argument('--overall-limit',type=float,default=50)
    parser.add_argument('--prior-accounted',type=float,default=0)
    parser.add_argument('--input-price',type=float,default=2)
    parser.add_argument('--cached-input-price',type=float,default=0.04)
    parser.add_argument('--output-price',type=float,default=8)
    parser.add_argument('--pricing-date',default='2026-11-24')
    variants=parser.add_mutually_exclusive_group()
    variants.add_argument('--variant',choices=('g0_baseline','g1_cache_friendly','g2_sliding_budget',
                                               'g3_auto_compaction','g4_observation_masking',
                                               'g5_mask_stride_1','g6_cache_aware_masking',
                                               'g_ptc_read_batch', *REPAIR_VARIANTS))
    variants.add_argument('--variant-file',type=Path)
    print(json.dumps({'prepared':str(freeze(parser.parse_args())),'paid_model_calls':0}))
