"""Offline deterministic tests for durable-log stall detection and circuit breaker."""

from __future__ import annotations

import unittest

from pi_agent_py.api import (
    AgentComponents,
    AgentSession,
    DeclaredSideEffectGate,
    Finish,
    FunctionTool,
    InMemorySessionStore,
    Middleware,
    StaticApprovalPolicy,
    TextDelta,
    ToolCall,
    ToolDefinition,
    ToolOutput,
)
from pi_agent_py.domain import DurableSessionEvent, Message
from pi_agent_py.errors import AgentLoopLimitError, MiddlewareError
from pi_agent_py.observability.stall_detection import (
    StallCircuitBreakerHook,
    StallDetectionConfig,
    detect_stall_from_events,
    detect_stall_from_messages,
)
from pi_agent_py.testing import FakeProvider


def _tool_turn(call_id: str, name: str, args: dict[str, object], content: str, *, is_error: bool = False, structured=None):
    return (
        Message("assistant", "", tool_calls=(ToolCall(call_id, name, args),)),
        Message("tool", content, tool_call_id=call_id, tool_name=name, is_error=is_error, structured_content=structured),
    )


class StallDetectionTests(unittest.IsolatedAsyncioTestCase):
    def test_detects_repeated_action_no_progress_error_and_edit_oscillation(self):
        # 1) Repeated identical action 3 times
        repeated = [Message("user", "find bug")]
        for i in range(3):
            repeated.extend(_tool_turn(f"c{i}", "read", {"path": "a.py"}, "same body"))
        rep_report = detect_stall_from_messages(repeated)
        self.assertTrue(rep_report.stalled)
        self.assertEqual(rep_report.first_stall_turn, 3)
        self.assertEqual(rep_report.signals[0].reason, "repeated_action")

        # 2) Zero-progress identical error across distinct actions
        err_msgs = [Message("user", "run tests")]
        for i in range(3):
            err_msgs.extend(_tool_turn(f"e{i}", "bash", {"command": f"pytest -k t{i}"}, "ImportError: no module foo", is_error=True))
        err_report = detect_stall_from_messages(err_msgs)
        self.assertTrue(err_report.stalled)
        self.assertEqual(err_report.signals[0].reason, "no_progress_error")

        # 3) Edit oscillation on same file without accepted verify
        osc_msgs = [Message("user", "fix parser")]
        for i in range(3):
            osc_msgs.extend(_tool_turn(f"ed{i}", "edit", {"path": "parser.py", "n": i}, "ok", structured={"path": "parser.py"}))
        osc_report = detect_stall_from_messages(osc_msgs)
        self.assertTrue(osc_report.stalled)
        self.assertEqual(osc_report.signals[0].reason, "edit_oscillation")

    def test_healthy_trajectory_has_zero_false_positives_and_replays_durable_events(self):
        msgs = [Message("system", "sys"), Message("user", "fix bug")]
        msgs.extend(_tool_turn("c1", "read", {"path": "a.py"}, "body"))
        msgs.extend(_tool_turn("c2", "edit", {"path": "a.py"}, "edited", structured={"path": "a.py"}))
        msgs.extend(_tool_turn("c3", "verify", {"script": "assert True"}, "ok", structured={"accepted": True}))
        msgs.append(Message("assistant", "Fixed and verified."))
        events = tuple(
            DurableSessionEvent("s1", seq, "message_committed", message=m)
            for seq, m in enumerate(msgs, start=1)
        )
        report = detect_stall_from_events("s1", events)
        self.assertFalse(report.stalled)
        self.assertIsNone(report.first_stall_turn)
        self.assertEqual(report.evaluated_steps, 4)

    async def test_circuit_breaker_injects_hint_then_aborts_on_continued_stall(self):
        async def _noop(args, ctx):
            del args, ctx
            return ToolOutput("same output")

        read_tool = FunctionTool(
            ToolDefinition(
                name="read",
                description="Read file.",
                input_schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
                side_effects="read",
            ),
            _noop,
        )
        # Model keeps calling the exact same read("a.py") on every turn.
        provider = FakeProvider([
            [ToolCall("c1", "read", {"path": "a.py"}), Finish("tool_calls")],
            [ToolCall("c2", "read", {"path": "a.py"}), Finish("tool_calls")],
            [ToolCall("c3", "read", {"path": "a.py"}), Finish("tool_calls")],
            [ToolCall("c4", "read", {"path": "a.py"}), Finish("tool_calls")],
            [TextDelta("unreachable"), Finish("stop")],
        ])
        hook = StallCircuitBreakerHook(
            config=StallDetectionConfig(repeat_action_threshold=2),
            mode="inject_recovery_hint",
            max_hints_before_abort=1,
        )
        components = AgentComponents(
            provider=provider,
            tools=(read_tool,),
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read",), allowed_tools=("read",)),
            middleware=(Middleware("stall-guard", provider_request=hook),),
            system_prompt="Rules.",
        )
        session = AgentSession("stall-live", InMemorySessionStore(), components)
        with self.assertRaises(MiddlewareError) as exc_ctx:
            await session.run("Inspect a.py")
        self.assertIsInstance(exc_ctx.exception.__cause__, AgentLoopLimitError)
        self.assertIn("stall circuit breaker aborted run", str(exc_ctx.exception.__cause__))
        # Turn 1: clean, Turn 2: clean, Turn 3: hint injected at tail (after 2 repeats),
        # Turn 4: aborted before calling provider!
        self.assertEqual(hook.hints_emitted, 1)
        self.assertEqual(len(provider.requests), 3)
        self.assertIn("[Stall detected: repeated_action]", provider.requests[2][-1].content)
        # Prefix at messages[1] was never mutated!
        self.assertEqual(provider.requests[2][1].role, "user")

    async def test_circuit_breaker_clears_after_model_pivots_to_new_action(self):
        async def _noop(args, ctx):
            del ctx
            return ToolOutput(f"body:{args['path']}")

        read_tool = FunctionTool(
            ToolDefinition(
                name="read",
                description="Read file.",
                input_schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
                side_effects="read",
            ),
            _noop,
        )
        # Turns 1-2 repeat read("a.py") -> Turn 3 receives hint and pivots to read("b.py")
        # -> Turn 4 must NOT re-trigger hint or abort despite historical stall signal.
        provider = FakeProvider([
            [ToolCall("c1", "read", {"path": "a.py"}), Finish("tool_calls")],
            [ToolCall("c2", "read", {"path": "a.py"}), Finish("tool_calls")],
            [ToolCall("c3", "read", {"path": "b.py"}), Finish("tool_calls")],
            [TextDelta("Recovered and finished."), Finish("stop")],
        ])
        hook = StallCircuitBreakerHook(
            config=StallDetectionConfig(repeat_action_threshold=2),
            mode="inject_recovery_hint",
            max_hints_before_abort=1,
        )
        components = AgentComponents(
            provider=provider,
            tools=(read_tool,),
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read",), allowed_tools=("read",)),
            middleware=(Middleware("stall-guard", provider_request=hook),),
            system_prompt="Rules.",
        )
        session = AgentSession("stall-recover", InMemorySessionStore(), components)
        result = await session.run("Inspect files")
        self.assertEqual(result.message.content, "Recovered and finished.")
        self.assertEqual(hook.hints_emitted_for("stall-recover"), 1)
        self.assertIn("[Stall detected: repeated_action]", provider.requests[2][-1].content)
        self.assertNotIn("[Stall detected:", provider.requests[3][-1].content)

    async def test_shared_circuit_breaker_isolates_hint_counts_across_sessions(self):
        async def _noop(args, ctx):
            del args, ctx
            return ToolOutput("same")

        read_tool = FunctionTool(
            ToolDefinition(
                name="read",
                description="Read file.",
                input_schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
                side_effects="read",
            ),
            _noop,
        )
        shared_hook = StallCircuitBreakerHook(
            config=StallDetectionConfig(repeat_action_threshold=2),
            mode="inject_recovery_hint",
            max_hints_before_abort=1,
        )

        # Session A exhausts its hint and aborts
        prov_a = FakeProvider([
            [ToolCall("a1", "read", {"path": "x.py"}), Finish("tool_calls")],
            [ToolCall("a2", "read", {"path": "x.py"}), Finish("tool_calls")],
            [ToolCall("a3", "read", {"path": "x.py"}), Finish("tool_calls")],
            [TextDelta("unreachable"), Finish("stop")],
        ])
        comp_a = AgentComponents(
            provider=prov_a,
            tools=(read_tool,),
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read",), allowed_tools=("read",)),
            middleware=(Middleware("stall-guard", provider_request=shared_hook),),
            system_prompt="Rules.",
        )
        with self.assertRaises(MiddlewareError):
            await AgentSession("sess-a", InMemorySessionStore(), comp_a).run("Go")
        self.assertEqual(shared_hook.hints_emitted_for("sess-a"), 1)

        # Session B using the same hook instance still gets its own 1 hint and can recover
        prov_b = FakeProvider([
            [ToolCall("b1", "read", {"path": "y.py"}), Finish("tool_calls")],
            [ToolCall("b2", "read", {"path": "y.py"}), Finish("tool_calls")],
            [ToolCall("b3", "read", {"path": "z.py"}), Finish("tool_calls")],
            [TextDelta("Session B recovered."), Finish("stop")],
        ])
        comp_b = comp_a.replace(provider=prov_b)
        res_b = await AgentSession("sess-b", InMemorySessionStore(), comp_b).run("Go")
        self.assertEqual(res_b.message.content, "Session B recovered.")
        self.assertEqual(shared_hook.hints_emitted_for("sess-b"), 1)


if __name__ == "__main__":
    unittest.main()
