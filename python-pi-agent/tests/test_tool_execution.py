"""Single-call execution contracts without an Agent, provider or session store."""

from __future__ import annotations

import asyncio
import unittest

from pi_agent_py.domain import (
    JSONObject, SessionEventContext, ToolCall, ToolDefinition,
    ToolExecutionContext, ToolOutput,
)
from pi_agent_py.errors import LeaseLostError, ToolExecutionDeniedError
from pi_agent_py.observability.events import InMemoryEventSink
from pi_agent_py.ports import Tool
from pi_agent_py.runtime.invocation import ExecutionScope
from pi_agent_py.runtime.middleware import _MiddlewareChain
from pi_agent_py.runtime.tool_execution import ToolCallExecutor
from pi_agent_py.runtime.tool_scheduler import PreparedToolCall
from pi_agent_py.tools.policy.approval import DenyByDefaultApprovalPolicy
from pi_agent_py.tools.policy.schema import SubsetSchemaValidator


class FakeTool:
    def __init__(self, *, timeout_seconds: float | None = None) -> None:
        self.definition = ToolDefinition(
            "wait", "Wait until cancelled", {"type": "object"},
            timeout_seconds=timeout_seconds,
        )
        self.calls = 0
        self.cleaned_up = False

    async def execute(
        self, arguments: JSONObject, context: ToolExecutionContext,
    ) -> ToolOutput:
        self.calls += 1
        try:
            await asyncio.Event().wait()
        finally:
            self.cleaned_up = True
        raise AssertionError("the fake must be cancelled before returning")


class FakeGate:
    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure
        self.calls = 0

    async def execute(
        self, tool: Tool, arguments: JSONObject, context: ToolExecutionContext,
    ) -> ToolOutput:
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return await tool.execute(arguments, context)


class ToolExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def prepare(
        self, tool: FakeTool, gate: FakeGate,
    ) -> tuple[ToolCallExecutor, PreparedToolCall, ExecutionScope, InMemoryEventSink]:
        sink = InMemoryEventSink()
        executor = ToolCallExecutor(
            (tool,), schema_validator=SubsetSchemaValidator(),
            approval_policy=DenyByDefaultApprovalPolicy(), execution_gate=gate,
            middleware=_MiddlewareChain((), sink), event_sink=sink, session_id="session",
        )
        scope = ExecutionScope(0, sink, lambda: None)
        entry = await executor.prepare(
            ToolCall("call", "wait", {}), 1, 1,
            identity=SessionEventContext(run_id="run", turn_id="run:turn:1"), scope=scope,
        )
        assert isinstance(entry, PreparedToolCall)
        return executor, entry, scope, sink

    def assert_terminal(self, sink: InMemoryEventSink, outcome: str) -> None:
        started = sink.events[0]
        finished = sink.events[-1]
        self.assertEqual(started.kind, "tool_execution_started")
        self.assertEqual(finished.kind, "tool_execution_finished")
        self.assertEqual(finished.payload["outcome"], outcome)
        self.assertIsNotNone(started.envelope.span_id)
        self.assertEqual(started.envelope.span_id, finished.envelope.span_id)
        for event in sink.events:
            self.assertEqual(event.envelope.source, "agent")
            self.assertEqual(event.envelope.session_id, "session")
            self.assertEqual(event.envelope.run_id, "run")
            self.assertEqual(event.envelope.turn_id, "run:turn:1")
            self.assertEqual(event.payload["tool_call_id"], "call")

    async def test_gate_denial_returns_error_without_executing_tool(self) -> None:
        tool = FakeTool()
        gate = FakeGate(ToolExecutionDeniedError("denied"))
        executor, entry, scope, sink = await self.prepare(tool, gate)

        output = await executor.execute(entry, scope=scope)

        self.assertTrue(output.is_error)
        self.assertIn("blocked", output.content)
        self.assertEqual(gate.calls, 1)
        self.assertEqual(tool.calls, 0)
        self.assertEqual([event.kind for event in sink.events], [
            "tool_execution_started", "tool_execution_denied", "tool_execution_finished",
        ])
        self.assertEqual(sink.events[1].envelope.parent_span_id, sink.events[0].envelope.span_id)
        self.assert_terminal(sink, "execution_denied")

    async def test_zero_timeout_returns_unknown_error_and_joins_tool_cleanup(self) -> None:
        tool = FakeTool(timeout_seconds=0)
        gate = FakeGate()
        executor, entry, scope, sink = await self.prepare(tool, gate)

        output = await executor.execute(entry, scope=scope)

        self.assertTrue(output.is_error)
        self.assertIn("unknown", output.content)
        self.assertIn("do not retry automatically", output.content)
        self.assertEqual(gate.calls, 1)
        self.assertEqual(tool.calls, 1)
        self.assertTrue(tool.cleaned_up)
        self.assertEqual(len(sink.events), 2)
        self.assert_terminal(sink, "timeout")

    async def test_lease_loss_propagates_original_error_without_executing_tool(self) -> None:
        tool = FakeTool()
        failure = LeaseLostError("lost")
        gate = FakeGate(failure)
        executor, entry, scope, sink = await self.prepare(tool, gate)

        with self.assertRaises(LeaseLostError) as raised:
            await executor.execute(entry, scope=scope)

        self.assertIs(raised.exception, failure)
        self.assertEqual(gate.calls, 1)
        self.assertEqual(tool.calls, 0)
        self.assertEqual(len(sink.events), 2)
        self.assert_terminal(sink, "cancelled")


if __name__ == "__main__":
    unittest.main()
