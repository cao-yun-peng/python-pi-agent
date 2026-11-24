"""Run a restricted child Session or abort it; offline and no SDK required."""

from __future__ import annotations

import argparse
import asyncio

from pi_agent_py.api import (
    AgentComponents, AgentRuntime, DeclaredSideEffectGate, Finish, FunctionTool,
    InMemoryEventSink, InMemorySessionStore, JSONObject, RestrictedSubagentFactory,
    SubagentTool, TextDelta, ToolCall, ToolDefinition, ToolExecutionContext, ToolOutput,
)
from pi_agent_py.testing import FakeProvider, WaitUntilCancelled


async def demo(abort: bool) -> None:
    async def read(arguments: JSONObject, context: ToolExecutionContext) -> ToolOutput:
        del arguments, context
        return ToolOutput("sample workspace: only in-memory data")

    first = [ToolCall("delegate", "subagent", {"prompt": "inspect sample workspace", "max_steps": 3}),
             Finish("tool_calls")]
    scripts = [first, [WaitUntilCancelled()], [TextDelta("continued after recovery"), Finish()]] if abort else [
        first, [ToolCall("inspect", "read", {}), Finish("tool_calls")],
        [TextDelta("child inspected the sample"), Finish()], [TextDelta("parent done"), Finish()],
    ]
    provider = FakeProvider(scripts)
    base = AgentComponents(provider, tools=(FunctionTool(ToolDefinition(
        "read", "Read sample data", {"type": "object"}, side_effects="read"), read),),
        execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read",)),
        system_prompt="Parent-only instructions", max_concurrent_tool_calls=2)
    delegate = SubagentTool(RestrictedSubagentFactory(base, max_depth=1, max_steps=3))
    events = InMemoryEventSink()
    runtime = AgentRuntime(base.replace(tools=(*base.tools, delegate)), InMemorySessionStore(), event_sink=events)
    async with runtime:
        session = await runtime.open_session("parent")
        handle = await session.submit("delegate one inspection")
        await handle.events().aclose()
        if abort:
            await provider.blocked.wait()
            await handle.abort()
            try:
                await handle.result()
            except asyncio.CancelledError:
                print("parent and child cancelled; no child task remains")
            result = await session.run("continue after interruption")
        else:
            result = await handle.result()
        print("input: delegate one inspection; child history starts fresh")
        for event in events.events:
            if event.kind in ("run_started", "tool_execution_started", "run_cancelled", "run_settled"):
                env = event.envelope
                print(event.kind, "session=" + str(env.session_id), "parent=" + str(env.run_parent))
        outputs = [m for m in result.messages if m.role == "tool"]
        for output in outputs:
            print("parent result:", output.tool_call_id, output.is_error, output.content)
        print("final:", result.message.content)
        assert len(outputs) == 1
        assert outputs[0].is_error is abort
        if abort:
            assert outputs[0].structured_content is not None
            assert outputs[0].structured_content["outcome"] == "unknown"
        else:
            assert provider.requests[1][0].content == "inspect sample workspace"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--abort", action="store_true")
    asyncio.run(demo(parser.parse_args().abort))
