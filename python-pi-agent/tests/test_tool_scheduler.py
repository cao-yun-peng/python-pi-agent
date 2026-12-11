"""Deterministic wave scheduling through model-visible history and events."""

import asyncio
import unittest

from pi_agent_py.api import (
    Agent, AgentComponents, AgentProfile, AgentRuntimeBuilder, ApprovalDecision,
    Finish, FunctionTool, InMemoryEventSink, Middleware, SessionSpec, TextDelta,
    ToolCall, ToolDefinition, ToolOutput,
)
from pi_agent_py.errors import LeaseLostError, SessionStorageError
from pi_agent_py.runtime.loop_contracts import _AgentWiring
from pi_agent_py.runtime.tool_scheduler import (
    PreparedToolCall, RejectedToolCall, execute_ordered_waves, ordered_waves,
)
from pi_agent_py.domain import ToolExecutionContext
from pi_agent_py.testing import FakeProvider
from pi_agent_py.tools.policy.gates import TrustedToolExecutionGate
from lease_fakes import pump_until


def tool(name, execute, effect="read", **kwargs):
    return FunctionTool(ToolDefinition(
        name, name, {"type": "object"}, side_effects=effect, **kwargs,
    ), execute)


def provider(calls):
    return FakeProvider([list(calls) + [Finish("tool_calls")], [TextDelta("done"), Finish()]])


def results(agent):
    return [m for m in agent.messages if m.role == "tool"]


async def cancel_join(task):
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class SchedulerConfigurationTests(unittest.TestCase):
    def test_profile_and_spec_compare_concurrency_by_value(self):
        base = AgentProfile("p", max_concurrent_tool_calls=1000).build_components(FakeProvider([]))
        self.assertEqual(base.max_concurrent_tool_calls, 1000)
        other = base.replace(max_concurrent_tool_calls=int("1000"))
        self.assertTrue(SessionSpec(base)._matches(SessionSpec(other)))
        self.assertFalse(SessionSpec(base)._matches(SessionSpec(base.replace(max_concurrent_tool_calls=2))))
        self.assertEqual(AgentProfile("p").build_components(FakeProvider([])).max_concurrent_tool_calls, 1)
        for value in (True, False, 0, -1, 1.5, "2", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                AgentRuntimeBuilder().with_max_concurrent_tool_calls(value)

    def test_planner_preserves_rejected_and_exclusive_boundaries(self):
        async def run(arguments, context):
            return ToolOutput("ok")

        entries = []
        for i, effect in enumerate(("read", "none", "write", "read", "external", "write")):
            call = ToolCall(str(i), str(i), {})
            implementation = tool(str(i), run, effect)
            context = ToolExecutionContext(call, implementation.definition, 1, i + 1, None)
            entries.append(PreparedToolCall(call, implementation, context, effect in ("read", "none")))
        entries.insert(4, RejectedToolCall(ToolCall("missing", "missing", {}), ToolOutput("missing", True)))
        self.assertEqual(
            [[entry.call.id for entry in wave] for wave in ordered_waves(entries)],
            [["0", "1"], ["2"], ["3"], ["missing"], ["4"], ["5"]],
        )


class ToolSchedulerTests(unittest.IsolatedAsyncioTestCase):
    def agent(self, calls, tools, *, concurrency=2, **kwargs):
        events = InMemoryEventSink()
        agent = Agent(AgentComponents(
            provider(calls), tools=tuple(tools), execution_gate=TrustedToolExecutionGate(),
            max_concurrent_tool_calls=concurrency, **kwargs,
        ), event_sink=events)
        return agent, events

    def start(self, agent):
        task = asyncio.create_task(agent.run("go"))
        self.addAsyncCleanup(cancel_join, task)
        return task

    async def asyncTearDown(self):
        # Cancellation assertions in tests happen after the owning run exits.
        self.assertFalse(any(t.get_name().startswith("tool-call:") for t in asyncio.all_tasks()))

    async def test_default_serial_lifecycle_and_opt_in_preflight_order(self):
        for concurrency in (1, 2):
            trace = []

            class Validator:
                def validate(self, schema, arguments):
                    trace.append("validate:" + arguments["id"])

            class Policy:
                async def review(self, context):
                    trace.append("approve:" + context.call.id)
                    return ApprovalDecision(True)

            class Sink(InMemoryEventSink):
                def emit(self, event):
                    super().emit(event)
                    if event.kind == "message_committed" and event.payload.get("role") == "tool":
                        trace.append("commit:" + event.payload["tool_call_id"])

            async def run(arguments, context):
                trace.append("execute:" + context.call.id)
                return ToolOutput(context.call.id)

            agent = Agent(AgentComponents(
                provider([ToolCall("a", "do", {"id": "a"}), ToolCall("b", "do", {"id": "b"})]),
                tools=(tool("do", run, "none", requires_approval=True),),
                schema_validator=Validator(), approval_policy=Policy(),
                max_concurrent_tool_calls=concurrency,
            ), event_sink=Sink())
            await agent.run("go")
            if concurrency == 1:
                self.assertEqual(trace, ["validate:a", "approve:a", "execute:a", "commit:a",
                                         "validate:b", "approve:b", "execute:b", "commit:b"])
            else:
                self.assertEqual(trace[:4], ["validate:a", "approve:a", "validate:b", "approve:b"])

    async def test_bounded_reads_finish_out_of_order_and_commit_ready_prefix(self):
        started, finished = [], []
        gates = {name: asyncio.Event() for name in ("z", "b", "a")}
        active = peak = 0

        async def run(arguments, context):
            nonlocal active, peak
            name = context.call.id
            started.append(name)
            active += 1
            peak = max(peak, active)
            try:
                await gates[name].wait()
                finished.append(name)
                return ToolOutput(name)
            finally:
                active -= 1

        agent, _ = self.agent([ToolCall(n, "read", {}) for n in gates], [tool("read", run)])
        task = self.start(agent)
        await pump_until(lambda: len(started) == 2)
        self.assertEqual(started, ["z", "b"])
        gates["b"].set()
        await pump_until(lambda: "a" in started)
        gates["a"].set()
        await pump_until(lambda: len(finished) == 2)
        self.assertEqual(results(agent), [])
        gates["z"].set()
        await task
        self.assertEqual(finished, ["b", "a", "z"])
        self.assertEqual([m.tool_call_id for m in results(agent)], ["z", "b", "a"])
        self.assertEqual(peak, 2)

    async def test_read_write_read_and_external_barriers(self):
        state = "old"
        trace = []

        async def run(arguments, context):
            nonlocal state
            # Earlier results must already have committed before a new wave.
            trace.append((context.call.id, len(results(agent))))
            if context.definition.side_effects == "write":
                state = "new"
            return ToolOutput(state)

        calls = [ToolCall(str(i), name, {}) for i, name in enumerate(("read", "write", "read", "external", "write"))]
        agent, _ = self.agent(calls, [tool(n, run, n) for n in ("read", "write", "external")])
        await agent.run("go")
        self.assertEqual([m.content for m in results(agent)], ["old", "new", "new", "new", "new"])
        self.assertEqual(trace, [(str(i), i) for i in range(5)])

    async def test_preflight_errors_do_not_execute_or_transform_or_commit_early(self):
        executed, transformed = [], []

        class Policy:
            async def review(self, context):
                return ApprovalDecision(False)

        class Hook:
            async def transform(self, context, output):
                transformed.append(context.execution.call.id)
                return output

        async def run(arguments, context):
            executed.append(context.call.id)
            return ToolOutput("ok")

        invalid = FunctionTool(ToolDefinition("invalid", "invalid", {
            "type": "object", "required": ["x"], "properties": {"x": {"type": "string"}},
        }), run)
        calls = [ToolCall("a", "read", {}), ToolCall("b", "missing", {}),
                 ToolCall("c", "invalid", {}), ToolCall("d", "deny", {}), ToolCall("e", "read", {})]
        agent, events = self.agent(calls, [tool("read", run), invalid,
            tool("deny", run, requires_approval=True)], approval_policy=Policy(),
            middleware=(Middleware("hook", tool_result=Hook()),))
        await agent.run("go")
        self.assertEqual(executed, ["a", "e"])
        self.assertEqual(transformed, ["a", "e"])
        self.assertEqual([m.tool_call_id for m in results(agent)], list("abcde"))
        self.assertEqual([m.is_error for m in results(agent)], [False, True, True, True, False])
        kinds = [e.kind for e in events.events]
        self.assertIn("tool_resolution_failed", kinds)
        self.assertIn("tool_validation_failed", kinds)

    async def test_business_errors_timeout_and_middleware_failure_are_isolated(self):
        executed = []

        async def run(arguments, context):
            executed.append(context.call.id)
            if context.call.name == "bad":
                raise ValueError("private diagnostic")
            if context.call.name == "timeout":
                await asyncio.Event().wait()
            return ToolOutput("ok")

        class Hook:
            async def transform(self, context, output):
                if context.execution.call.name == "hookbad":
                    raise ValueError("private hook diagnostic")
                return output

        names = ("bad", "timeout", "hookbad", "good")
        agent, _ = self.agent([ToolCall(n, n, {}) for n in names],
            [tool(n, run, timeout_seconds=0 if n == "timeout" else None) for n in names],
            middleware=(Middleware("hook", tool_result=Hook()),))
        await agent.run("go")
        self.assertEqual(executed, list(names))
        self.assertEqual([m.is_error for m in results(agent)], [True, True, True, False])
        self.assertNotIn("private", str(results(agent)))

    async def test_child_cancellation_cancels_siblings_even_when_later_in_order(self):
        for cancelled_index in (0, 1):
            started, cleaned = set(), set()
            release = asyncio.Event()

            async def run(arguments, context):
                started.add(context.call.id)
                try:
                    await release.wait()
                    if context.call.id == str(cancelled_index):
                        raise asyncio.CancelledError()
                    await asyncio.Event().wait()
                finally:
                    cleaned.add(context.call.id)

            agent, _ = self.agent([ToolCall(str(i), "read", {}) for i in range(3)], [tool("read", run)])
            task = self.start(agent)
            await pump_until(lambda: len(started) == 2)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(cleaned, started)
            self.assertEqual(results(agent), [])

    async def test_parent_cancellation_joins_tools_and_middleware(self):
        for middleware in (False, True):
            started, cleaned = set(), set()

            async def block(context):
                started.add(context.call.id)
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaned.add(context.call.id)

            async def run(arguments, context):
                if not middleware:
                    await block(context)
                return ToolOutput("ok")

            class Hook:
                async def transform(self, context, output):
                    await block(context.execution)
                    return output

            agent, _ = self.agent([ToolCall(str(i), "read", {}) for i in range(3)], [tool("read", run)],
                middleware=(Middleware("block", tool_result=Hook()),) if middleware else ())
            task = self.start(agent)
            await pump_until(lambda: len(started) == 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(cleaned, started)
            self.assertEqual(results(agent), [])

    async def test_dispatch_lease_error_keeps_domain_type_and_stops_queued_calls(self):
        entered = []
        lost = False
        release = asyncio.Event()
        failure = LeaseLostError("injected")

        def check():
            if lost:
                raise failure

        async def run(arguments, context):
            nonlocal lost
            entered.append(context.call.id)
            await release.wait()
            lost = True
            return ToolOutput("ok")

        agent, _ = self.agent([ToolCall(str(i), "read", {}) for i in range(4)], [tool("read", run)])
        agent._wiring = _AgentWiring(dispatch_gate=check)
        task = self.start(agent)
        await pump_until(lambda: len(entered) == 2)
        release.set()
        with self.assertRaises(LeaseLostError) as caught:
            await task
        self.assertIs(caught.exception, failure)
        self.assertEqual(entered, ["0", "1"])
        self.assertEqual(results(agent), [])

    async def test_commit_failure_cancels_wave_and_does_not_start_barrier(self):
        started, cleaned = [], []
        ready = asyncio.Event()
        committed = []
        failure = SessionStorageError("commit interrupted")

        async def run(arguments, context):
            started.append(context.call.id)
            if len(started) == 2:
                ready.set()
            try:
                await ready.wait()
                if context.call.id == "a":
                    return ToolOutput("a")
                await asyncio.Event().wait()
            finally:
                cleaned.append(context.call.id)

        async def commit(message, context):
            if message.role == "tool":
                committed.append(message.tool_call_id)
                raise failure
            # No identity is needed by the standalone observation sink.
            return None

        agent, _ = self.agent([ToolCall("a", "read", {}), ToolCall("b", "read", {}),
                               ToolCall("c", "write", {})], [tool("read", run), tool("write", run, "write")])
        agent._wiring = _AgentWiring(message_committer=commit)
        with self.assertRaises(SessionStorageError) as caught:
            await agent.run("go")
        self.assertIs(caught.exception, failure)
        self.assertEqual(committed, ["a"])
        self.assertEqual(started, ["a", "b"])
        self.assertCountEqual(cleaned, started)
        self.assertEqual(results(agent), [])

    async def test_builder_profile_and_explicit_override_reach_scheduler(self):
        for profile_limit, override in ((2, None), (1, 2)):
            started = []
            both = asyncio.Event()

            async def run(arguments, context):
                started.append(context.call.id)
                if len(started) == 2:
                    both.set()
                await both.wait()
                return ToolOutput("ok")

            builder = (AgentRuntimeBuilder().with_provider(provider([ToolCall("a", "do", {}), ToolCall("b", "do", {})]))
                .with_profile(AgentProfile("p", max_concurrent_tool_calls=profile_limit))
                .with_tools((tool("do", run, "none"),)))
            if override is not None:
                builder.with_max_concurrent_tool_calls(override)
            runtime = await builder.build()
            async with runtime:
                task = asyncio.create_task(runtime.run("s", "go"))
                self.addAsyncCleanup(cancel_join, task)
                await pump_until(both.is_set)
                await task

    async def test_ready_prefix_commits_before_later_tool_finishes(self):
        release = asyncio.Event()

        async def run(arguments, context):
            if context.call.id == "b":
                await release.wait()
            return ToolOutput(context.call.id)

        agent, _ = self.agent([ToolCall(n, "read", {}) for n in "ab"], [tool("read", run)])
        task = self.start(agent)
        await pump_until(lambda: len(results(agent)) == 1)
        self.assertFalse(task.done())
        self.assertEqual(results(agent)[0].tool_call_id, "a")
        release.set()
        await task

    async def test_middleware_holds_permit_and_preserves_execution_snapshot(self):
        started, transformed = [], []
        release = asyncio.Event()

        async def run(arguments, context):
            started.append(context.call.id)
            arguments["nested"]["value"] = "mutated"
            return ToolOutput("ok")

        class Hook:
            async def transform(self, context, output):
                transformed.append(context.execution.call.arguments["nested"]["value"])
                await release.wait()
                return output

        calls = [ToolCall(n, "read", {"nested": {"value": n}}) for n in "abc"]
        agent, _ = self.agent(calls, [tool("read", run)], middleware=(Middleware("hold", tool_result=Hook()),))
        task = self.start(agent)
        await pump_until(lambda: len(transformed) == 2)
        self.assertEqual(started, ["a", "b"])
        self.assertEqual(transformed, ["a", "b"])
        release.set()
        await task
        self.assertEqual(transformed, list("abc"))
        self.assertEqual([c.arguments["nested"]["value"] for c in calls], list("abc"))

    async def test_shared_declared_gate_denial_does_not_cancel_other_reads(self):
        entered = []

        async def run(arguments, context):
            entered.append(context.call.id)
            return ToolOutput("ok")

        from pi_agent_py.tools.policy.gates import DeclaredSideEffectGate
        agent = Agent(AgentComponents(provider([ToolCall("a", "denied", {}), ToolCall("b", "allowed", {})]),
            tools=(tool("denied", run), tool("allowed", run)),
            execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read",), allowed_tools=("allowed",)),
            max_concurrent_tool_calls=2))
        await agent.run("go")
        self.assertEqual(entered, ["b"])
        self.assertEqual([m.is_error for m in results(agent)], [True, False])

    async def test_fatal_worker_failure_keeps_lease_priority_over_other_failures(self):
        # Exercise scheduler boundary directly: ordinary tool exceptions are
        # deliberately converted by ToolCallExecutor._run_tool before reaching it.
        ready = asyncio.Event()
        entered = []
        failure = LeaseLostError("injected")

        async def unused(arguments, context):
            return ToolOutput("unused")

        implementation = tool("read", unused)
        entries = []
        for i in range(2):
            call = ToolCall(str(i), "read", {})
            entries.append(PreparedToolCall(call, implementation,
                ToolExecutionContext(call, implementation.definition, 1, i + 1, None), True))

        async def execute(entry):
            entered.append(entry.call.id)
            if len(entered) == 2:
                ready.set()
            await ready.wait()
            if entry.call.id == "0":
                raise failure
            raise RuntimeError("scheduler failed")

        async def commit(call, output):
            self.fail("no failure may commit a result")

        with self.assertRaises(LeaseLostError) as caught:
            await execute_ordered_waves(entries, concurrency=2, execute=execute,
                commit=commit, ensure_active=lambda: None)
        self.assertIs(caught.exception, failure)


if __name__ == "__main__":
    unittest.main()
