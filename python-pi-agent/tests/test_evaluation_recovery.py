"""Model-visible timeout recovery and terminal workspace loss, without paid APIs."""
import asyncio
import json
from pathlib import Path
import shlex
import tempfile
import unittest

from pi_agent_py.application.evaluation.runner import run_task
from pi_agent_py.application.evaluation.policy import EvaluationPolicy
from pi_agent_py.application.evaluation.tasks import CodingTask
from pi_agent_py.application.evaluation.workflow import AssertionVerifier
from pi_agent_py.application.evaluation.workspace import ManagedTaskEnvironment
from pi_agent_py.domain import (
    Finish, ModelRequestTarget, ShellCollectedOutput, ShellExecSpec, ShellRunResult,
    TextDelta, ToolCall, ToolExecutionContext,
)
from pi_agent_py.errors import SandboxUnavailableError
from pi_agent_py.testing import FakeProvider

TASK = CodingTask('demo__project-1', 'demo/project', 'a' * 40, 'Fix it', 'fixture:local')


class Environment:
    def __init__(self, patch='', outcome='normal'):
        self.patch, self.outcome = patch, outcome
        self.available, self.closed = True, False
        self.executions = []

    async def start(self, task):
        return 'sha256:fixture'

    def ensure_available(self):
        if not self.available:
            raise SandboxUnavailableError('workspace unavailable')

    def resolve(self, request):
        return ShellExecSpec(request.command, '/testbed', request.timeout_seconds or 120)

    async def execute(self, spec):
        self.executions.append(spec)
        if self.outcome == 'lost':
            self.available = False
            raise SandboxUnavailableError('workspace unavailable')
        if self.outcome == 'cancel':
            raise asyncio.CancelledError()
        if self.outcome == 'timeout':
            return ShellRunResult(124, None, True, False, spec.timeout_seconds,
                ShellCollectedOutput('reached candidate check'), ShellCollectedOutput('stack evidence'))
        # The helper itself is production code; only process execution is replaced.
        shlex.split(spec.command)
        passed = bool(self.patch)
        metadata = {'passed': passed, 'assertions_executed': 1,
                    'error_type': None if passed else 'AssertionError', 'script_completed': passed}
        return ShellRunResult(0 if passed else 1, None, False, False, spec.timeout_seconds,
            ShellCollectedOutput('_PI_ASSERTION_RESULT_' + json.dumps(metadata)), ShellCollectedOutput(''))

    async def export_patch(self):
        self.ensure_available()
        return self.patch

    async def restore_patch(self, patch):
        self.patch = patch

    async def close(self):
        self.closed = True


async def invoke(tool):
    args = {'script': 'assert useful_behavior()'}
    call = ToolCall('v', 'verify', args)
    return await tool.execute(args, ToolExecutionContext(call, tool.definition, 1, 1))


class VerificationIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_candidate_script_cannot_verify_by_changing_its_own_copy(self):
        workspace = Environment('patch-v1')
        class Mutating(Environment):
            async def execute(self, spec):
                result = await super().execute(spec)
                if self.patch:
                    self.patch = 'script-modified-candidate'
                return result
        verifier = AssertionVerifier(workspace, Mutating, TASK, 'sha256:fixture')
        result = await invoke(verifier)
        self.assertTrue(result.is_error)
        self.assertEqual(result.structured_content['status'], 'candidate_modified')
        self.assertFalse(verifier.snapshot('patch-v1')['current_patch_verified'])

    async def test_repeated_cancellation_joins_candidate_cleanup(self):
        workspace, created = Environment('patch-v1'), []
        entered, closing, released = asyncio.Event(), asyncio.Event(), asyncio.Event()
        class Blocking(Environment):
            async def execute(self, spec):
                if self.patch:
                    entered.set()
                    await asyncio.Event().wait()
                return await super().execute(spec)
            async def close(self):
                if self.patch:
                    closing.set()
                    await released.wait()
                await super().close()
        def factory():
            env = Blocking()
            created.append(env)
            return env
        verifier = AssertionVerifier(workspace, factory, TASK, 'sha256:fixture')
        task = asyncio.create_task(invoke(verifier))
        await entered.wait()
        task.cancel()
        await closing.wait()
        task.cancel()
        released.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(all(e.closed for e in created))
        self.assertFalse(workspace.closed)

    async def test_candidate_runs_in_fresh_restored_container_not_working_environment(self):
        workspace, created = Environment('patch-v1'), []
        def factory():
            env = Environment()
            created.append(env)
            return env
        verifier = AssertionVerifier(workspace, factory, TASK, 'sha256:fixture')
        result = await invoke(verifier)
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(len(created), 2)
        self.assertEqual(created[1].patch, 'patch-v1')
        self.assertEqual(workspace.executions, [])
        self.assertTrue(all(e.closed for e in created))
        self.assertFalse(workspace.closed)
        self.assertTrue(verifier.snapshot('patch-v1')['current_patch_verified'])
        self.assertFalse(verifier.snapshot('patch-v2')['current_patch_verified'])

    async def test_candidate_timeout_returns_diagnostics_and_model_can_verify_again(self):
        workspace, created = Environment('patch-v1'), []
        def factory():
            env = Environment(outcome='timeout' if len(created) == 1 else 'normal')
            created.append(env)
            return env
        verifier = AssertionVerifier(workspace, factory, TASK, 'sha256:fixture')
        result = await invoke(verifier)
        self.assertTrue(result.is_error)
        self.assertTrue(result.structured_content['timed_out'])
        self.assertEqual(result.structured_content['phase'], 'candidate')
        self.assertEqual(result.structured_content['workspace_status'], 'available')
        self.assertIn('stack evidence', result.content)
        self.assertIn('reached candidate check', result.content)
        self.assertEqual(await workspace.export_patch(), 'patch-v1')
        self.assertFalse(verifier.snapshot('patch-v1')['current_patch_verified'])
        self.assertTrue(all(e.closed for e in created))
        retried = await invoke(verifier)
        self.assertFalse(retried.is_error, retried.content)

    async def test_cancel_candidate_closes_both_temporary_environments(self):
        workspace, created = Environment('patch-v1'), []
        def factory():
            env = Environment(outcome='cancel' if created else 'normal')
            created.append(env)
            return env
        verifier = AssertionVerifier(workspace, factory, TASK, 'sha256:fixture')
        with self.assertRaises(asyncio.CancelledError):
            await invoke(verifier)
        self.assertEqual(len(created), 2)
        self.assertTrue(all(e.closed for e in created))
        self.assertFalse(workspace.closed)

    async def test_working_patch_changed_during_verification_is_not_accepted(self):
        workspace, created = Environment('patch-v1'), []
        def factory():
            env = Environment()
            if created:
                workspace.patch = 'patch-v2'
            created.append(env)
            return env
        verifier = AssertionVerifier(workspace, factory, TASK, 'sha256:fixture')
        result = await invoke(verifier)
        self.assertTrue(result.is_error)
        self.assertFalse(verifier.snapshot('patch-v2')['current_patch_verified'])


class WorkspaceLossTests(unittest.IsolatedAsyncioTestCase):
    async def test_abort_that_invalidates_workspace_still_reports_cancelled(self):
        class CancelledWorkspace(Environment):
            async def execute(self, spec):
                self.available = False
                raise asyncio.CancelledError()
        provider = FakeProvider([[ToolCall('b', 'bash', {'command': 'cancel'}), Finish('tool_calls')]])
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'run'
            with self.assertRaises(asyncio.CancelledError):
                await run_task(TASK, CancelledWorkspace('prior-patch'), provider,
                    ModelRequestTarget('fake', 'scripted'), output, source={}, code_commit='fixture')
            report = json.loads((output / 'report.json').read_text())
            self.assertEqual(report['status'], 'cancelled')
            self.assertFalse((output / 'checkpoint.json').exists())

    async def test_concurrent_read_tools_do_not_race_git_patch_exports(self):
        class ExclusiveExport(Environment):
            active = 0
            async def export_patch(self):
                self.active += 1
                if self.active > 1:
                    raise SandboxUnavailableError('concurrent git index update')
                await asyncio.sleep(0)
                self.active -= 1
                return 'patch'
        with tempfile.TemporaryDirectory() as directory:
            managed = ManagedTaskEnvironment(ExclusiveExport(), Path(directory))
            patches = await asyncio.gather(managed.export_patch(), managed.export_patch())
            self.assertEqual(patches, ['patch', 'patch'])

    async def test_verification_cleanup_failure_stops_new_model_requests(self):
        workspace = Environment('patch-v1')
        class BrokenCleanup(Environment):
            async def close(self):
                raise SandboxUnavailableError('cleanup failed')
        provider = FakeProvider([
            [ToolCall('v', 'verify', {'script': 'assert useful_behavior()'}), Finish('tool_calls')],
            [TextDelta('must not be dispatched'), Finish()],
        ])
        with tempfile.TemporaryDirectory() as directory:
            report = await run_task(TASK, workspace, provider, ModelRequestTarget('fake', 'scripted'),
                Path(directory) / 'run', source={}, code_commit='fixture', environment_factory=BrokenCleanup)
            self.assertEqual(report['status'], 'environment_lost')
            self.assertEqual(len(provider.requests), 1)

    async def test_model_receives_timeout_result_and_can_continue(self):
        workspace, created = Environment('patch-v1'), []
        def factory():
            env = Environment(outcome='timeout' if len(created) == 1 else 'normal')
            created.append(env)
            return env
        provider = FakeProvider([
            [ToolCall('v', 'verify', {'script': 'assert useful_behavior()'}), Finish('tool_calls')],
            [TextDelta('Verification timed out; I can adjust the script.'), Finish()],
        ])
        with tempfile.TemporaryDirectory() as directory:
            report = await run_task(TASK, workspace, provider, ModelRequestTarget('fake', 'scripted'),
                Path(directory) / 'run', source={}, code_commit='fixture', environment_factory=factory)
            self.assertEqual(report['status'], 'completed')
            result = next(m for m in provider.requests[1] if m.role == 'tool')
            self.assertTrue(result.is_error)
            self.assertTrue(result.structured_content['timed_out'])
            self.assertEqual(result.structured_content['workspace_status'], 'available')
            self.assertFalse(report['verification']['current_patch_verified'])

    async def test_workspace_loss_during_admission_does_not_reach_physical_provider(self):
        workspace = Environment('patch-v1')
        class Limiter:
            waited_seconds = 0
            calls = 0
            async def acquire(self):
                self.calls += 1
                if self.calls == 2:
                    workspace.available = False
        provider = FakeProvider([
            [ToolCall('b', 'bash', {'command': 'first'}), Finish('tool_calls')],
            [TextDelta('must not be dispatched'), Finish()],
        ])
        with tempfile.TemporaryDirectory() as directory:
            report = await run_task(TASK, workspace, provider, ModelRequestTarget('fake', 'scripted'),
                Path(directory) / 'run', source={}, code_commit='fixture', limiter=Limiter(),
                policy=EvaluationPolicy(min_request_interval_seconds=0))
            self.assertEqual(len(provider.requests), 1)
            self.assertEqual(report['status'], 'environment_lost')

    async def test_workspace_loss_stops_before_second_model_request_and_preserves_prior_patch(self):
        workspace = Environment('last-known-patch', 'lost')
        provider = FakeProvider([
            [ToolCall('b', 'bash', {'command': 'anything'}), Finish('tool_calls')],
            [TextDelta('must not be requested'), Finish()],
        ])
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'run'
            report = await run_task(TASK, workspace, provider, ModelRequestTarget('fake', 'scripted'),
                output, source={}, code_commit='fixture')
            self.assertEqual(len(provider.requests), 1)
            self.assertEqual(report['status'], 'environment_lost')
            self.assertIsNone(report['resolved'])
            self.assertEqual((output / 'last-known.patch.diff').read_text(), 'last-known-patch')
            self.assertFalse((output / 'predictions.jsonl').exists())
            self.assertFalse((output / 'checkpoint.json').exists())
            self.assertTrue(workspace.closed)
