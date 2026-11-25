"""Delegation contracts through the real Session, tool loop and observation path."""

import asyncio
import unittest

from pi_agent_py.api import (
    Agent, AgentComponents, AgentProfile, AgentRuntime, ApprovalDecision,
    ConfigurationError, DeclaredSideEffectGate, Finish, FunctionTool,
    InMemoryEventSink, InMemorySessionStore, RestrictedSubagentFactory,
    StaticApprovalPolicy, SubagentProfile, SubagentTool, TextDelta,
    TokenUsage, ToolCall, ToolDefinition, ToolOutput,
)
from pi_agent_py.errors import LeaseLostError
from pi_agent_py.runtime.loop_contracts import _AgentWiring
from pi_agent_py.testing import FakeProvider, WaitUntilCancelled


def profile(effects=("none", "read"), names=None, **kwargs):
    return SubagentProfile(AgentProfile(
        "worker", execution_gate_factory=lambda: DeclaredSideEffectGate(allowed_side_effects=effects),
        **kwargs,
    ), allowed_side_effects=effects, allowed_tools=names)


def task_call(name="a", **kwargs):
    return ToolCall(name, "subagent", {"prompt": "child task", **kwargs})


def outputs(result):
    return [m for m in result.messages if m.role == "tool"]


class SubagentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        self.assertFalse(any(t.get_name().startswith(("agent-run:", "agent-session:", "tool-call:"))
            for t in asyncio.all_tasks() if t is not asyncio.current_task()))

    def assemble(self, provider, *, tools=(), child_profile=None, max_steps=4,
                 max_depth=1, side_effects="read", concurrency=1, gate=None, approval=None,
                 timeout=None, middleware=()):
        base = AgentComponents(provider, tools=tools,
            execution_gate=gate or DeclaredSideEffectGate(allowed_side_effects=("none", "read", "write", "external")),
            approval_policy=approval or StaticApprovalPolicy(False),
            max_concurrent_tool_calls=concurrency, middleware=middleware)
        factory = RestrictedSubagentFactory(base,
            profiles={"worker": child_profile or profile()},
            max_steps=max_steps, max_depth=max_depth, side_effects=side_effects)
        delegate = SubagentTool(factory, timeout_seconds=timeout)
        return base.replace(tools=(*tools, delegate)), factory

    async def test_child_uses_isolated_history_and_result_is_the_only_parent_message(self):
        provider = FakeProvider([
            [task_call(), Finish("tool_calls")],
            [TextDelta("child answer"), TokenUsage(2, 3, 5), Finish()],
            [TextDelta("parent answer"), Finish()],
        ])
        components, _ = self.assemble(provider)
        events = InMemoryEventSink()
        runtime = AgentRuntime(components, InMemorySessionStore(), event_sink=events)
        async with runtime:
            result = await runtime.run("parent", "private parent context")
            child_context = provider.request_contexts[1]
            self.assertNotEqual(child_context.session_id, "parent")
            self.assertEqual([m.content for m in provider.requests[1]], ["child task"])
            self.assertEqual(outputs(result)[0].content, "child answer")
            self.assertEqual(outputs(result)[0].structured_content["usage"]["total_tokens"], 5)
            self.assertNotIn("child task", [m.content for m in result.messages])
            self.assertEqual(runtime.usage_ledger.for_session(child_context.session_id).usage.total_tokens, 5)
        starts = [e for e in events.events if e.kind == "run_started"]
        child = next(e for e in starts if e.envelope.session_id != "parent")
        parent_tool = next(e for e in events.events if e.kind == "tool_execution_started")
        self.assertEqual(child.envelope.run_parent.span_id, parent_tool.envelope.span_id)

    async def test_read_children_can_overlap_and_parent_results_stay_ordered(self):
        entered, completed = [], []
        both = asyncio.Event()
        release_first = asyncio.Event()

        class Provider:
            async def stream(self, messages, tools=(), *, context):
                if context.session_id == "parent":
                    if context.request_number == 1:
                        yield ToolCall("z", "subagent", {"prompt": "first"})
                        yield ToolCall("a", "subagent", {"prompt": "second"})
                        yield Finish("tool_calls")
                    else:
                        yield TextDelta("done")
                        yield Finish()
                else:
                    prompt = messages[-1].content
                    entered.append(prompt)
                    if len(entered) == 2:
                        both.set()
                    await both.wait()
                    if prompt == "first":
                        await release_first.wait()
                    else:
                        release_first.set()
                    completed.append(prompt)
                    yield TextDelta(prompt)
                    yield Finish()

        components, _ = self.assemble(Provider(), concurrency=2)
        async with AgentRuntime(components, InMemorySessionStore()) as runtime:
            result = await runtime.run("parent", "go")
        self.assertEqual(completed, ["second", "first"])
        self.assertEqual([m.tool_call_id for m in outputs(result)], ["z", "a"])

    async def test_child_tools_are_intersection_and_execute_once(self):
        executed = []

        async def execute(arguments, context):
            executed.append(context.call.name)
            return ToolOutput("safe")

        tools = tuple(FunctionTool(ToolDefinition(n, n, {"type": "object"}, side_effects=e), execute)
            for n, e in (("read", "read"), ("write", "write"), ("external", "external")))
        provider = FakeProvider([
            [task_call(), Finish("tool_calls")],
            [ToolCall("r", "read", {}), ToolCall("w", "write", {}), Finish("tool_calls")],
            [TextDelta("child"), Finish()], [TextDelta("parent"), Finish()],
        ])
        components, factory = self.assemble(provider, tools=tools)
        self.assertEqual([t.definition.name for t in factory.derive("worker").tools], ["read"])
        result = await Agent(components).run("go")
        self.assertEqual(executed, ["read"])
        self.assertFalse(outputs(result)[0].is_error)
        self.assertEqual([t.name for t in provider.requested_tools[1]], ["read"])

    async def test_parent_gate_cannot_be_replaced_by_more_permissive_profile(self):
        executed = []

        async def execute(arguments, context):
            executed.append(1)
            return ToolOutput("not allowed")

        read = FunctionTool(ToolDefinition("read", "read", {"type": "object"}, side_effects="read"), execute)
        provider = FakeProvider([
            [task_call(), Finish("tool_calls")],
            [ToolCall("r", "read", {}), Finish("tool_calls")],
            [TextDelta("child"), Finish()], [Finish()],
        ])
        components, _ = self.assemble(provider, tools=(read,),
            gate=DeclaredSideEffectGate(allowed_side_effects=("read",), allowed_tools=("subagent",)))
        await Agent(components).run("go")
        self.assertEqual(executed, [])
        self.assertTrue(provider.requests[2][-1].is_error)

    async def test_unknown_profile_and_invalid_request_do_not_dispatch_child(self):
        for arguments in ({"prompt": " "}, {"prompt": "x", "profile": "admin"},
                          {"prompt": "x", "max_steps": 100}, {"prompt": "x", "max_steps": 0},
                          {"prompt": "x", "max_steps": True}, {"prompt": "x", "depth": 0}):
            provider = FakeProvider([[ToolCall("a", "subagent", arguments), Finish("tool_calls")], [Finish()]])
            components, _ = self.assemble(provider)
            result = await Agent(components).run("go")
            self.assertTrue(outputs(result)[0].is_error)
            self.assertEqual(len(provider.requests), 2)

    async def test_recursion_depth_does_not_reset_in_grandchild(self):
        selected = profile(names=("subagent",))
        provider = FakeProvider([
            [task_call(), Finish("tool_calls")],
            [task_call(), Finish("tool_calls")],
            [task_call(), Finish("tool_calls")],
            [TextDelta("grandchild"), Finish()],
            [TextDelta("child"), Finish()], [TextDelta("parent"), Finish()],
        ])
        components, _ = self.assemble(provider, child_profile=selected, max_depth=2)
        events = InMemoryEventSink()
        await Agent(components, event_sink=events).run("go")
        self.assertEqual(len(set(c.session_id for c in provider.request_contexts)), 3)
        self.assertTrue(provider.requests[3][-1].is_error)
        starts = [e for e in events.events if e.kind == "run_started"]
        self.assertEqual(starts[2].envelope.run_parent.run_id, starts[1].envelope.run_id)
        self.assertEqual(starts[1].envelope.run_parent.run_id, starts[0].envelope.run_id)

    async def test_step_budget_uses_child_max_model_requests(self):
        provider = FakeProvider([
            [task_call(max_steps=1), Finish("tool_calls")],
            [ToolCall("missing", "missing", {}), Finish("tool_calls")],
            [TextDelta("parent"), Finish()],
        ])
        components, _ = self.assemble(provider)
        result = await Agent(components).run("go")
        self.assertTrue(outputs(result)[0].is_error)
        self.assertEqual(len(provider.requests), 3)

    async def test_parent_cancellation_and_timeout_join_child_model_stream(self):
        for timeout in (None, 0):
            scripts = [[task_call(), Finish("tool_calls")], [Finish()]] if timeout == 0 else [
                [task_call(), Finish("tool_calls")], [WaitUntilCancelled()],
            ]
            provider = FakeProvider(scripts)
            components, _ = self.assemble(provider, timeout=timeout)
            task = asyncio.create_task(Agent(components).run("go"))
            if timeout is None:
                await provider.blocked.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            else:
                result = await task
                self.assertTrue(outputs(result)[0].is_error)

    async def test_child_dispatch_checks_parent_scope_and_preserves_lease_loss(self):
        lost = False

        def guard():
            if lost:
                raise LeaseLostError("injected")

        async def read(arguments, context):
            nonlocal lost
            lost = True
            return ToolOutput("read")

        provider = FakeProvider([[task_call(), Finish("tool_calls")],
            [ToolCall("r", "read", {}), Finish("tool_calls")]])
        components, _ = self.assemble(provider, tools=(FunctionTool(
            ToolDefinition("read", "read", {"type": "object"}, side_effects="read"), read),))
        agent = Agent(components)
        agent._wiring = _AgentWiring(dispatch_gate=guard)
        with self.assertRaises(LeaseLostError):
            await agent.run("go")
        self.assertEqual(len(provider.requests), 2)

    async def test_child_approval_is_new_and_both_policies_must_allow(self):
        for child_approved in (False, True):
            reviews, executed = [], []

            class ParentPolicy:
                async def review(self, context):
                    reviews.append(context)
                    return ApprovalDecision(True)

            async def read(arguments, context):
                executed.append(context.approval)
                return ToolOutput("read")

            selected = profile(approval_policy_factory=lambda: StaticApprovalPolicy(child_approved))
            provider = FakeProvider([[task_call(), Finish("tool_calls")],
                [ToolCall("read-call", "read", {}), Finish("tool_calls")],
                [TextDelta("child"), Finish()], [Finish()]])
            implementation = FunctionTool(ToolDefinition("read", "read", {"type": "object"},
                side_effects="read", requires_approval=True), read)
            components, _ = self.assemble(provider, tools=(implementation,), child_profile=selected,
                approval=ParentPolicy())
            await Agent(components).run("go")
            self.assertEqual(len(reviews), 1)
            self.assertEqual(reviews[0].call.id, "read-call")
            self.assertIsNone(reviews[0].approval)
            self.assertEqual(len(executed), int(child_approved))

    async def test_invalid_authorization_and_limits_are_rejected_at_boundary(self):
        base = AgentComponents(FakeProvider([]))
        for key in ("max_depth", "max_steps"):
            for value in (True, 0, -1, 1.5):
                with self.subTest(key=key, value=value), self.assertRaises(ConfigurationError):
                    RestrictedSubagentFactory(base, **{key: value})
        with self.assertRaises(ConfigurationError):
            RestrictedSubagentFactory(base, profiles={"writer": profile(("write",))})
        with self.assertRaises(ConfigurationError):
            SubagentProfile(AgentProfile("new-capability", tool_factories=(lambda: None,)))
        provider = FakeProvider([[task_call(profile="unregistered"), Finish("tool_calls")], [Finish()]])
        components, _ = self.assemble(provider)
        self.assertTrue(outputs(await Agent(components).run("go"))[0].is_error)
        self.assertEqual(len(provider.requests), 2)

    async def test_write_delegation_is_exclusive_and_uses_parent_tool_instance(self):
        writes = []

        async def write(arguments, context):
            writes.append(context.call.id)
            return ToolOutput("written")

        provider = FakeProvider([[task_call(), Finish("tool_calls")],
            [ToolCall("write-once", "write", {}), Finish("tool_calls")],
            [TextDelta("child"), Finish()], [Finish()]])
        implementation = FunctionTool(ToolDefinition("write", "write", {"type": "object"}, side_effects="write"), write)
        components, _ = self.assemble(provider, tools=(implementation,), side_effects="write",
            child_profile=profile(("write",)), concurrency=2)
        self.assertEqual(components.tools[-1].definition.side_effects, "write")
        await Agent(components).run("go")
        self.assertEqual(writes, ["write-once"])
        self.assertEqual(len(provider.requests), 4)

    def test_contract_rejects_overclaim_and_new_profile_capabilities(self):
        base = AgentComponents(FakeProvider([]))
        with self.assertRaises(ConfigurationError):
            RestrictedSubagentFactory(base, profiles={"writer": profile(("write",))})
        with self.assertRaises(ConfigurationError):
            SubagentProfile(AgentProfile("bad", next_turn_hook_factory=lambda: object()))
        for value in (0, -1, True, 1.5):
            with self.assertRaises(ConfigurationError):
                RestrictedSubagentFactory(base, max_depth=value)


if __name__ == "__main__":
    unittest.main()
