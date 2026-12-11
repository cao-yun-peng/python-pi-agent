"""Offline demonstration of Subagent Artifact Handoff vs raw inline dump.

Quantifies parent-context character reduction when a child subagent produces a
large (~8,000-char) exploration report and persists the full output to an
artifact store while returning only a bounded preview + reference to the parent.

Run directly (zero network, zero paid API calls):

    python examples/70_subagent_artifact_handoff.py
"""

from __future__ import annotations

import asyncio
import json

from pi_agent_py.api import (
    AgentComponents,
    AgentRuntime,
    DeclaredSideEffectGate,
    Finish,
    InMemorySessionStore,
    StaticApprovalPolicy,
    TextDelta,
    ToolCall,
)
from pi_agent_py.application.supervision.subagents import (
    ArtifactHandoffPolicy,
    InMemorySubagentArtifactStore,
    ReadSubagentArtifactTool,
    RestrictedSubagentFactory,
    SubagentProfile,
    SubagentTool,
)
from pi_agent_py.testing import FakeProvider


async def _run_arm(*, with_handoff: bool) -> dict[str, object]:
    large_report = (
        "Summary: parser.py:42 skips empty strings.\n"
        + ("Detailed trace line: module_x -> fn_y -> token_z\n" * 160)
    )
    provider = FakeProvider([
        [ToolCall("d1", "subagent", {"prompt": "Inspect parser"}), Finish("tool_calls")],
        [TextDelta(large_report), Finish("stop")],
        [TextDelta("Got it: parser.py:42."), Finish("stop")],
    ])
    store = InMemorySubagentArtifactStore()
    base = AgentComponents(
        provider=provider,
        approval_policy=StaticApprovalPolicy(True),
        execution_gate=DeclaredSideEffectGate(
            allowed_side_effects=("read",),
            allowed_tools=("subagent", "read_subagent_artifact"),
        ),
        system_prompt="Parent coordinator.",
    )
    factory = RestrictedSubagentFactory(
        base,
        profiles={"read-only": SubagentProfile()},
        max_depth=1,
        max_steps=2,
        artifact_handoff=(
            ArtifactHandoffPolicy(store=store, max_inline_chars=300)
            if with_handoff
            else None
        ),
    )
    parent = base.replace(tools=(SubagentTool(factory), ReadSubagentArtifactTool(store)))
    runtime = AgentRuntime(parent, InMemorySessionStore(), graceful_shutdown_seconds=0)
    async with runtime:
        result = await runtime.run("demo-parent", "Find parser bug.")
    tool_msg = next(m for m in result.messages if m.role == "tool")
    return {
        "child_raw_chars": len(large_report),
        "parent_received_chars": len(tool_msg.content),
        "artifact_persisted": "[subagent artifact persisted]" in tool_msg.content,
    }


async def run_demo() -> dict[str, object]:
    raw = await _run_arm(with_handoff=False)
    handoff = await _run_arm(with_handoff=True)
    reduction_pct = round(
        (1.0 - handoff["parent_received_chars"] / raw["parent_received_chars"]) * 100, 1
    )
    return {
        "inline_dump": raw,
        "artifact_handoff": handoff,
        "parent_context_char_reduction_pct": reduction_pct,
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_demo()), ensure_ascii=False, indent=2))
