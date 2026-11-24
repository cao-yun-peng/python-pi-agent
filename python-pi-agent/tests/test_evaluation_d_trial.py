"""Offline checks before the single real D smoke trial."""

import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from pi_agent_py.application.evaluation.d_trial import TreeBudgetProvider, TreeRequestBudget
from pi_agent_py.application.evaluation.policy import EvaluationPolicy
from pi_agent_py.application.evaluation.runner import run_task
from pi_agent_py.application.evaluation.tasks import CodingTask
from pi_agent_py.domain import (
    Finish, ModelRequestTarget, ProviderRequestContext, ShellCollectedOutput,
    ShellExecSpec, ShellRunResult, TextDelta, ToolCall,
)
from pi_agent_py.errors import AgentLoopLimitError
from pi_agent_py.testing import FakeProvider


class DTrialTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_budget_is_hard_limit_under_concurrent_requests(self):
        raw = FakeProvider([[Finish()], [Finish()]])
        budget = TreeRequestBudget(2)
        provider = TreeBudgetProvider(raw, budget)

        async def call(index):
            context = ProviderRequestContext(str(index), str(index), 'agent_turn', 1,
                session_id='session-' + str(index), run_id='run-' + str(index), turn_id='turn-' + str(index))
            return [e async for e in provider.stream((), context=context)]

        outcomes = await asyncio.gather(*(call(i) for i in range(3)), return_exceptions=True)
        self.assertEqual(sum(isinstance(o, AgentLoopLimitError) for o in outcomes), 1)
        self.assertEqual(len(raw.requests), 2)
        self.assertEqual(budget.used, 2)

    async def test_production_runner_delegates_read_only_and_records_metrics(self):
        class Environment:
            closed = False

            async def start(self, task):
                return 'sha256:fixture'

            def resolve(self, request):
                return ShellExecSpec(request.command, '/testbed', 1)

            async def execute(self, spec):
                return ShellRunResult(0, None, False, False, 1,
                    ShellCollectedOutput(json.dumps({'content': '1: value = 1', 'sha256': 'a' * 64})),
                    ShellCollectedOutput(''))

            async def export_patch(self):
                return ''

            async def close(self):
                self.closed = True

        provider = FakeProvider([
            [ToolCall('delegate', 'subagent', {'prompt': 'Read example.py'}), Finish('tool_calls')],
            [ToolCall('read', 'read', {'path': 'example.py'}), Finish('tool_calls')],
            [TextDelta('read-only findings'), Finish()], [TextDelta('done'), Finish()],
        ])
        environment = Environment()
        with tempfile.TemporaryDirectory() as root:
            report = await run_task(CodingTask('demo__project-1', 'demo/project', 'a' * 40,
                'Inspect fixture.', 'fixture:offline'), environment, provider,
                ModelRequestTarget('fake', 'scripted'), Path(root) / 'run',
                source={'dataset': 'fixture'}, code_commit='test', max_requests=8,
                timeout_seconds=10, d_trial=True,
                policy=EvaluationPolicy(max_requests=8, timeout_seconds=10, min_request_interval_seconds=0))
        self.assertEqual(report['status'], 'completed')
        self.assertTrue(environment.closed)
        self.assertEqual(report['experiment']['parent_tool_concurrency'], 4)
        metrics = report['trial_metrics']
        self.assertEqual(metrics['logical_requests_total'], 4)
        self.assertEqual(metrics['logical_requests_parent'], 2)
        self.assertEqual(metrics['logical_requests_children'], 2)
        self.assertEqual(metrics['child_sessions'], 1)
        self.assertEqual(metrics['unfinished_tool_spans'], 0)
        self.assertEqual([t.name for t in provider.requested_tools[1]], ['read'])
        child_input = ' '.join(m.content for m in provider.requests[1])
        self.assertIn('read-only-child', child_input)
        self.assertNotIn('Use verify with a self-contained', child_input)


if __name__ == '__main__':
    unittest.main()
