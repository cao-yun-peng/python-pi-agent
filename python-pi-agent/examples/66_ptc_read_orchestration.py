"""Offline comparison: turn-by-turn ReAct reads vs Programmatic Tool Calling (PTC).

Uses ``FakeProvider``, ``AgentSession``, ``InMemoryPtcExecutor``, and
``build_trajectory_inspection`` with a 50x cache-discount ``ModelPrice`` to
quantify how PTC collapses a 6-file exploration loop into 1 tool turn without
dumping raw file bodies into durable history.

Run directly (zero network, zero paid API calls):

    python examples/66_ptc_read_orchestration.py
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json

from pi_agent_py.api import (
    AgentComponents,
    AgentSession,
    DeclaredSideEffectGate,
    Finish,
    FunctionTool,
    InMemoryEventSink,
    InMemorySessionStore,
    ModelRequestTarget,
    StaticApprovalPolicy,
    TextDelta,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    ToolOutput,
    build_trajectory_inspection,
)
from pi_agent_py.observability.usage import ModelPrice
from pi_agent_py.testing import FakeProvider
from pi_agent_py.tools.ptc import InMemoryPtcExecutor, PtcScriptTool


def _workspace() -> dict[str, str]:
    files = {
        f"src/module_{i}.py": (
            f"# module_{i}.py\n"
            + "\n".join(f"CONST_{j} = {j}" for j in range(120))
            + "\n"
        )
        for i in range(6)
    }
    files["src/module_4.py"] += "DEFECT_FLAG = 'missing_null_check'\n"
    return files


async def run_demo() -> dict[str, object]:
    files = _workspace()
    price = ModelPrice(Decimal("2.00"), Decimal("8.00"), Decimal("0.04"))

    # --- Arm 1: Classic ReAct loop reading 6 files one-by-one ---
    async def _read_file(args, ctx):
        del ctx
        path = str(args["path"])
        return ToolOutput(files[path], {"path": path})

    read_tool = FunctionTool(
        ToolDefinition(
            name="read",
            description="Read a file by relative path.",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
            side_effects="read",
        ),
        _read_file,
    )
    react_turns = []
    # Each raw file adds ~600 input tokens to every subsequent turn.
    base_in = 1_000
    for i in range(6):
        cur_in = base_in + i * 600
        cached = 0 if i == 0 else base_in + (i - 1) * 600
        react_turns.append([
            TokenUsage(cur_in, 40, cur_in + 40, cached),
            ToolCall(f"r{i}", "read", {"path": f"src/module_{i}.py"}),
            Finish("tool_calls"),
        ])
    final_in = base_in + 6 * 600
    react_turns.append([
        TokenUsage(final_in, 60, final_in + 60, base_in + 5 * 600),
        TextDelta("Found DEFECT_FLAG='missing_null_check' in src/module_4.py."),
        Finish("stop"),
    ])

    react_store = InMemorySessionStore()
    react_sink = InMemoryEventSink()
    react_session = AgentSession(
        "react-arm",
        react_store,
        AgentComponents(
            provider=FakeProvider(react_turns),
            tools=(read_tool,),
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read",), allowed_tools=("read",)),
            system_prompt="Find DEFECT_FLAG across src/.",
        ),
        event_sink=react_sink,
    )
    await react_session.run("Locate DEFECT_FLAG across src/.")
    react_insp = build_trajectory_inspection(
        "react-arm",
        await react_store.read_events("react-arm"),
        observer_events=react_sink.events,
        price=price,
    )

    # --- Arm 2: PTC single-turn read-only script aggregation ---
    ptc_tool = PtcScriptTool(InMemoryPtcExecutor(files))
    ptc_script = (
        "hits = grep('DEFECT_FLAG', '*.py')\n"
        "print(hits[0]['path'], hits[0]['line'], hits[0]['text'])\n"
    )
    ptc_turns = [
        [
            TokenUsage(1_100, 50, 1_150, 0),
            ToolCall("p1", "ptc_run", {"script": ptc_script}),
            Finish("tool_calls"),
        ],
        [
            TokenUsage(1_180, 60, 1_240, 1_100),
            TextDelta("Found DEFECT_FLAG='missing_null_check' in src/module_4.py."),
            Finish("stop"),
        ],
    ]
    ptc_store = InMemorySessionStore()
    ptc_sink = InMemoryEventSink()
    ptc_session = AgentSession(
        "ptc-arm",
        ptc_store,
        AgentComponents(
            provider=FakeProvider(ptc_turns),
            tools=(ptc_tool,),
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read",), allowed_tools=("ptc_run",)),
            system_prompt="Use ptc_run to filter multi-file reads before returning findings.",
        ),
        event_sink=ptc_sink,
    )
    await ptc_session.run("Locate DEFECT_FLAG across src/.")
    ptc_insp = build_trajectory_inspection(
        "ptc-arm",
        await ptc_store.read_events("ptc-arm"),
        observer_events=ptc_sink.events,
        price=price,
    )

    r_diag = react_insp.diagnostics
    p_diag = ptc_insp.diagnostics
    assert r_diag.cache_aware_cost is not None and p_diag.cache_aware_cost is not None
    return {
        "react_loop": {
            "turns": r_diag.total_turns,
            "tool_calls": r_diag.total_tool_calls,
            "input_tokens": r_diag.input_tokens,
            "conservative_cost": r_diag.conservative_cost,
            "cache_aware_cost": r_diag.cache_aware_cost,
        },
        "ptc_read_batch": {
            "turns": p_diag.total_turns,
            "tool_calls": p_diag.total_tool_calls,
            "input_tokens": p_diag.input_tokens,
            "conservative_cost": p_diag.conservative_cost,
            "cache_aware_cost": p_diag.cache_aware_cost,
        },
        "input_token_reduction_pct": round(
            (1.0 - p_diag.input_tokens / r_diag.input_tokens) * 100, 1
        ),
        "cache_aware_cost_reduction_pct": round(
            (1.0 - p_diag.cache_aware_cost / r_diag.cache_aware_cost) * 100, 1
        ),
        "target": ModelRequestTarget("fake", "scripted").model,
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_demo()), ensure_ascii=False, indent=2))
