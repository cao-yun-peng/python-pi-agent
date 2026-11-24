"""Exactly one real SWE-bench case: D configuration, gold control and scoring."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import importlib.metadata
import json
from pathlib import Path
import platform
import subprocess

from pi_agent_py.application.configuration import load_app_config
from pi_agent_py.application.provider_catalog import default_provider_catalog
from pi_agent_py.application.evaluation.batch import OfficialGrader
from pi_agent_py.application.evaluation.cases import digest, read_record, write_record
from pi_agent_py.application.evaluation.d_trial import SETTINGS
from pi_agent_py.application.evaluation.docker import DockerTaskEnvironment
from pi_agent_py.application.evaluation.policy import EvaluationPolicy
from pi_agent_py.application.evaluation.runner import run_task
from pi_agent_py.application.evaluation.tasks import CodingTask
from pi_agent_py.domain import ModelRequestTarget


async def main(args: argparse.Namespace) -> None:
    manifest = read_record(args.tasks)
    rows = [row for row in manifest['tasks'] if row['instance_id'] == args.instance_id]
    if len(rows) != 1:
        raise ValueError('select exactly one prepared task')
    task = CodingTask.from_row(rows[0])
    policy = EvaluationPolicy.parse(read_record(args.policy))
    catalog = default_provider_catalog()
    loaded = load_app_config(args.config, env_path=args.env, provider_catalog=catalog)
    if loaded.spec.capabilities or loaded.spec.resilience.enabled:
        raise ValueError('use provider-only config and the explicit evaluation policy')
    commit = subprocess.check_output(('git', 'rev-parse', 'HEAD'), text=True).strip()
    dirty = bool(subprocess.check_output(('git', 'status', '--porcelain', '--ignore-submodules=all'), text=True).strip())
    args.output.mkdir(parents=True, exist_ok=False)
    source = dict(manifest['source'])
    source.update(tasks_sha256=digest(args.tasks), grader_data_sha256=digest(args.grader_data),
        harness_dirty=str(dirty).lower(), provider_config_sha256=digest(args.config),
        experiment='D-one-case-v1')
    write_record(args.output / 'experiment.json', {
        'settings': dict(SETTINGS), 'task': asdict(task), 'policy': policy.record(),
        'source': source, 'code_commit': commit, 'python': platform.python_version(),
        'versions': {name: importlib.metadata.version(name) for name in ('swebench', 'datasets', 'docker', 'httpx')},
    })
    grader = OfficialGrader(args.grader_data, source.get('split', 'dev'))
    print('phase=gold_control instance=' + task.instance_id, flush=True)
    gold = await grader.evaluate(task, None, args.output / 'gold', gold=True)
    write_record(args.output / 'gold-result.json', asdict(gold))
    if not gold.resolved:
        write_record(args.output / 'summary.json', {'status': 'gold_preflight_failed', 'model_attempts': 0, 'gold': asdict(gold)})
        print('phase=stopped gold_control_failed model_attempts=0', flush=True)
        return
    built = await catalog.build(loaded.provider_name, loaded.provider_config)
    try:
        settings = {name: getattr(loaded.provider_config, name) for name in (
            'temperature', 'max_tokens', 'thinking', 'thinking_keep', 'reasoning_effort', 'tool_stream',
        ) if isinstance(getattr(loaded.provider_config, name, None), (str, int, float, bool))}
        target = ModelRequestTarget(loaded.provider_name, loaded.spec.provider.model, settings)
        print('phase=inference group=D concurrency=4 depth=1 model=' + target.model, flush=True)
        report = await run_task(task, DockerTaskEnvironment(), built.provider, target,
            args.output / 'inference', source=source, code_commit=commit,
            max_requests=policy.max_requests, timeout_seconds=policy.timeout_seconds,
            policy=policy, environment_factory=DockerTaskEnvironment, d_trial=True)
    finally:
        close = getattr(built.provider, 'aclose', None)
        if close is not None:
            await close()
    print('phase=official_grading execution_status=' + str(report['status']), flush=True)
    prediction = args.output / 'inference' / 'predictions.jsonl'
    verdict = await grader.evaluate(task, prediction if prediction.is_file() else None, args.output / 'grade')
    summary = {
        'instance_id': task.instance_id, 'group': 'D', 'model_attempts': 1,
        'model': target.model, 'code_commit': commit, 'source': source,
        'gold': asdict(gold), 'grade': asdict(verdict),
        'execution_status': report['status'], 'resolved': verdict.resolved,
        'duration_seconds': report.get('duration_seconds'),
        'rate_limit_wait_seconds': report.get('rate_limit_wait_seconds'),
        'physical_attempt_counts': report.get('physical_attempt_counts'),
        'reported_usage': report.get('reported_usage'), 'trial_metrics': report.get('trial_metrics'),
        'verification': report.get('verification'),
        'patch_sha256': digest(args.output / 'inference' / 'patch.diff') if (args.output / 'inference' / 'patch.diff').exists() else None,
    }
    write_record(args.output / 'summary.json', summary)
    print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tasks', type=Path, required=True)
    parser.add_argument('--grader-data', type=Path, required=True)
    parser.add_argument('--instance-id', required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--env', type=Path)
    parser.add_argument('--policy', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    asyncio.run(main(parser.parse_args()))
