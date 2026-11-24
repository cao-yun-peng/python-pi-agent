"""FakeProvider timeout -> feedback -> revised verify; optional real local Docker.

Default: offline deterministic task ports. --tasks/--instance-id select an already
prepared local image for a synthetic recovery exercise, not an SWE task score.
Neither mode uses credentials or a paid model.
"""
import argparse
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import shlex

from pi_agent_py.application.evaluation.docker import DockerTaskEnvironment
from pi_agent_py.application.evaluation.policy import EvaluationPolicy
from pi_agent_py.application.evaluation.runner import run_task
from pi_agent_py.application.evaluation.tasks import CodingTask
from pi_agent_py.domain import Finish, ModelRequestTarget, ShellCollectedOutput, ShellExecSpec, ShellRunResult, TextDelta, ToolCall
from pi_agent_py.testing import FakeProvider


class MemoryEnvironment:
    """Deterministic process replacement; all orchestration uses the real package."""
    def __init__(self):
        self.patch = ''

    async def start(self, task):
        return 'sha256:synthetic'

    def resolve(self, request):
        return ShellExecSpec(request.command, '/testbed', request.timeout_seconds or 120)

    async def execute(self, spec):
        if spec.command.startswith('printf'):
            self.patch = 'synthetic preserved patch'
            return ShellRunResult(None, 'SIGKILL', True, False, spec.timeout_seconds,
                ShellCollectedOutput('command-running'), ShellCollectedOutput(''))
        script = json.loads(shlex.split(spec.command)[-1])['script']
        if self.patch and 'while True' in script:
            return ShellRunResult(None, 'SIGTERM', True, False, spec.timeout_seconds,
                ShellCollectedOutput('checking candidate'), ShellCollectedOutput('synthetic timeout diagnostic'))
        passed = bool(self.patch)
        record = {'passed': passed, 'assertions_executed': 1, 'script_completed': passed,
                  'error_type': None if passed else 'AssertionError'}
        return ShellRunResult(0 if passed else 1, None, False, False, spec.timeout_seconds,
            ShellCollectedOutput('_PI_ASSERTION_RESULT_' + json.dumps(record)), ShellCollectedOutput(''))

    async def export_patch(self):
        return self.patch

    async def restore_patch(self, patch):
        self.patch = patch

    async def close(self):
        pass


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--tasks', type=Path)
    parser.add_argument('--instance-id')
    args = parser.parse_args()
    task = CodingTask('demo__recovery-1', 'demo/project', 'a' * 40, 'Synthetic recovery', 'fixture:offline')
    factory = MemoryEnvironment
    if args.tasks:
        rows = json.loads(args.tasks.read_text(encoding='utf-8'))['tasks']
        selected = [r for r in rows if r['instance_id'] == args.instance_id]
        if len(selected) != 1:
            parser.error('select exactly one prepared instance with --instance-id')
        task = replace(CodingTask.from_row(selected[0]), problem_statement='Synthetic timeout recovery exercise')
        factory = DockerTaskEnvironment
    script = "from pathlib import Path\nassert Path('pi_timeout_example.txt').is_file()\nassert Path('pi_timeout_example.txt').read_text() == 'preserved'\n"
    child = 'import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); exec("while True: pass")'
    command = ('printf preserved > pi_timeout_example.txt; python -u -c ' + shlex.quote(
        'import subprocess,sys,signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
        f'subprocess.Popen([sys.executable,"-c",{child!r}]); '
        'print("command-running",flush=True); exec("while True: pass")'))
    provider = FakeProvider([
        [ToolCall('create', 'bash', {'command': command, 'timeout_seconds': 2}), Finish('tool_calls')],
        [ToolCall('hang', 'verify', {'script': script + "print('checking candidate', flush=True)\nwhile True: pass\n"}), Finish('tool_calls')],
        [ToolCall('revised', 'verify', {'script': script}), Finish('tool_calls')],
        [TextDelta('Received timeout feedback, revised the script and verified the preserved patch.'), Finish()],
    ])
    report = await run_task(task, factory(), provider, ModelRequestTarget('fake', 'scripted'), args.output,
        source={'dataset': 'synthetic-timeout-recovery', 'official_swe_score': 'false'}, code_commit='example',
        policy=EvaluationPolicy(max_requests=4, timeout_seconds=300, min_request_interval_seconds=0,
                                verification_timeout_seconds=2), max_requests=4, timeout_seconds=300,
        environment_factory=factory)
    feedback = next(m for m in provider.requests[2] if m.role == 'tool' and m.tool_call_id == 'hang')
    command_feedback = next(m for m in provider.requests[1] if m.role == 'tool')
    assert command_feedback.structured_content['timed_out'] is True
    assert feedback.is_error and feedback.structured_content['timed_out'] is True
    assert report['status'] == 'completed' and report['verification']['current_patch_verified'] is True
    print(json.dumps({'paid_model_calls': 0, 'real_docker': bool(args.tasks),
        'timeout_feedback': feedback.structured_content, 'final_status': report['status'],
        'bash_timeout_preserved_patch': True, 'patch_verified_after_retry': True}, ensure_ascii=False))


if __name__ == '__main__':
    asyncio.run(main())
