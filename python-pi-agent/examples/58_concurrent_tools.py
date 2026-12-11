"""Offline ordered waves and abort recovery; no model or network requests."""

from __future__ import annotations

import argparse
import asyncio

from pi_agent_py.api import (
    AgentRuntimeBuilder, Finish, FunctionTool, InMemoryEventSink,
    InMemorySessionStore, JSONObject, TextDelta, ToolCall, ToolDefinition,
    ToolExecutionContext, ToolOutput,
)
from pi_agent_py.testing import FakeProvider
from pi_agent_py.tools.policy.gates import TrustedToolExecutionGate


async def demo(concurrency: int, abort: bool) -> None:
    state = "old"
    second_read = asyncio.Event()
    blocked = asyncio.Event()
    trace: list[str] = []

    async def read(arguments: JSONObject, context: ToolExecutionContext) -> ToolOutput:
        name = context.call.id
        trace.append("start " + name)
        if name == "read-a" and concurrency > 1:
            await second_read.wait()
        if name == "read-b":
            second_read.set()
        if name == "read-after" and abort:
            blocked.set()
            try:
                await asyncio.Event().wait()
            finally:
                trace.append("cancelled " + name)
        trace.append("finish " + name + "=" + state)
        return ToolOutput(state)

    async def write(arguments: JSONObject, context: ToolExecutionContext) -> ToolOutput:
        nonlocal state
        state = "new"
        trace.append("write state=" + state)
        return ToolOutput("written")

    calls = [ToolCall("read-a", "read", {}), ToolCall("read-b", "read", {}),
             ToolCall("write-a", "write", {}), ToolCall("read-after", "read", {})]
    events = InMemoryEventSink()
    store = InMemorySessionStore()
    provider = FakeProvider([calls + [Finish("tool_calls")], [TextDelta("done"), Finish()]])
    runtime = await (AgentRuntimeBuilder().with_provider(provider)
        .with_session_store(store).with_event_sink(events)
        .with_tools((
            FunctionTool(ToolDefinition("read", "Read state", {"type": "object"}, side_effects="read"), read),
            FunctionTool(ToolDefinition("write", "Write state", {"type": "object"}, side_effects="write"), write),
        )).with_execution_gate(TrustedToolExecutionGate())
        .with_max_concurrent_tool_calls(concurrency).build())
    async with runtime:
        session = await runtime.open_session("waves")
        handle = await session.submit("read twice, write, then read")
        await handle.events().aclose()
        if abort:
            await blocked.wait()
            await handle.abort()
            try:
                await handle.result()
            except asyncio.CancelledError:
                trace.append("run cancelled; missing results remain unresolved")
            result = await session.run("continue with durable history")
        else:
            result = await handle.result()
        for line in trace:
            print(line)
        print("committed results:")
        outputs = [m for m in result.messages if m.role == "tool"]
        for message in outputs:
            print(message.tool_call_id, "error=" + str(message.is_error), message.content)
        print("events:", ", ".join(e.kind for e in events.events if e.kind in (
            "tool_execution_started", "tool_execution_finished", "message_committed",
        )))
        print("max_concurrent_tool_calls=", concurrency)
        print("final:", result.message.content)
        assert [m.tool_call_id for m in outputs] == [c.id for c in calls]
        assert [m.content for m in outputs[:3]] == ["old", "old", "written"]
        if abort:
            assert outputs[-1].structured_content is not None
            assert outputs[-1].structured_content["outcome"] == "unknown"
        else:
            assert outputs[-1].content == "new"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--abort", action="store_true")
    args = parser.parse_args()
    asyncio.run(demo(args.concurrency, args.abort))


if __name__ == "__main__":
    main()
