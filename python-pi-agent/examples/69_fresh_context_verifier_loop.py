"""Offline demonstration of Fresh-Context Verifier + Default-FAIL rework loop.

Shows a builder agent attempting premature completion with a leftover
``breakpoint()`` in its diff; the independent read-only verifier (which never
sees the builder's transcript) rejects it, triggering one bounded rework round
that produces a clean, accepted patch.

Run directly (zero network, zero paid API calls):

    python examples/69_fresh_context_verifier_loop.py
"""

from __future__ import annotations

import asyncio
import json

from pi_agent_py.api import (
    AgentComponents,
    AgentSession,
    DeclaredSideEffectGate,
    Finish,
    InMemorySessionStore,
    StaticApprovalPolicy,
    TextDelta,
)
from pi_agent_py.application.supervision.verification import (
    FreshContextVerifier,
    run_with_fresh_verifier,
)
from pi_agent_py.testing import FakeProvider


async def run_demo() -> dict[str, object]:
    builder_provider = FakeProvider([
        [TextDelta("I am confident the fix is complete!"), Finish("stop")],
        [TextDelta("Removed the leftover breakpoint() and re-checked the diff."), Finish("stop")],
    ])
    verifier_provider = FakeProvider([
        [
            TextDelta(json.dumps({
                "accepted": False,
                "review_ready": False,
                "defects": ["leftover breakpoint() call in diff"],
                "summary": "Rejected: debug breakpoint left in candidate diff.",
            })),
            Finish("stop"),
        ],
        [
            TextDelta(json.dumps({
                "accepted": True,
                "review_ready": True,
                "defects": [],
                "summary": "Accepted: clean diff matches task requirements.",
            })),
            Finish("stop"),
        ],
    ])
    builder_components = AgentComponents(
        provider=builder_provider,
        approval_policy=StaticApprovalPolicy(True),
        execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read", "write")),
        system_prompt="Builder session (internal reasoning hidden from verifier).",
    )
    verifier = FreshContextVerifier(
        builder_components.replace(provider=verifier_provider),
        max_steps=2,
    )
    patches = [
        "diff --git a/parser.py b/parser.py\n+++ b/parser.py\n+    breakpoint()\n+    return ''\n",
        "diff --git a/parser.py b/parser.py\n+++ b/parser.py\n+    return ''\n",
    ]
    step = 0

    async def _collect_patch() -> str:
        nonlocal step
        current = patches[step]
        step += 1
        return current

    session = AgentSession("builder-demo", InMemorySessionStore(), builder_components)
    outcome = await run_with_fresh_verifier(
        session,
        task_description="Handle None input safely in parser.py.",
        verifier=verifier,
        collect_patch=_collect_patch,
        max_rework_rounds=2,
    )
    return {
        "accepted": outcome.accepted,
        "rework_rounds_used": outcome.rework_rounds_used,
        "verdicts": [v.to_dict() for v in outcome.verdicts],
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_demo()), ensure_ascii=False, indent=2))
