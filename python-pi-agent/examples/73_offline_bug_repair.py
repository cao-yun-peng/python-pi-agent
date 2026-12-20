"""Run a simulated ticket with real session, review, journal and replay."""

import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from pi_agent_py.api import (
    AgentComponents,
    AgentSession,
    DeclaredSideEffectGate,
    Finish,
    InMemorySessionStore,
    StaticApprovalPolicy,
    TextDelta,
)
from pi_agent_py.application.repair import (
    PatchCandidate,
    RepairTicket,
    RepairWorkflow,
    RunEvent,
    TestEvidence,
    replay,
)
from pi_agent_py.application.supervision.verification import FreshContextVerifier
from pi_agent_py.testing import FakeProvider


class SimulatedChecks:
    """No repository, subprocess, or Docker. These are scripted outcomes."""

    async def reproduce(self, ticket: RepairTicket) -> bool:
        return True

    async def test(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        return TestEvidence(patch.sha256, 2, "if value is None" in patch.diff)

    async def grade(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        return TestEvidence(patch.sha256, 1, "return ''" in patch.diff)


async def run_demo(path: Path) -> RunEvent:
    ticket = RepairTicket(
        "BUG-001",
        "normalize(None) raises AttributeError.",
        "a" * 40,
        ("Return empty text for None", "Keep string behavior"),
    )
    first = """diff --git a/parser.py b/parser.py
--- a/parser.py
+++ b/parser.py
@@ -1,2 +1,5 @@
 def normalize(value):
+    breakpoint()
+    if value is None:
+        return ''
     return value.strip()
"""
    second = first.replace("+    breakpoint()\n", "").replace("+1,5", "+1,4")
    provider = FakeProvider(
        [[TextDelta(diff), Finish("stop")] for diff in (first, second)]
    )
    builder = AgentComponents(
        provider=provider,
        approval_policy=StaticApprovalPolicy(True),
        execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read",)),
        system_prompt="Return only a candidate unified diff.",
    )
    # Even optimistic model responses cannot override the real hygiene check.
    ok = json.dumps(
        {"accepted": True, "review_ready": True, "defects": [], "summary": "OK"}
    )
    reviewer = FreshContextVerifier(
        builder.replace(
            provider=FakeProvider(
                [
                    [TextDelta(ok), Finish("stop")],
                    [TextDelta(ok), Finish("stop")],
                ]
            )
        )
    )
    session = AgentSession("builder-001", InMemorySessionStore(), builder)

    async def repair(prompt: str) -> str:
        return (await session.run(prompt)).message.content

    try:
        return await RepairWorkflow(repair, SimulatedChecks(), reviewer).run(
            ticket, path
        )
    finally:
        await session.close()


def demonstrate(path: Path) -> None:
    result = asyncio.run(run_demo(path))
    print("BUG-001 | SIMULATED checks and patches | offline")
    for line in path.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        print(
            f"{event['sequence']:02}  attempt={event['attempt']}  "
            f"{event['state']:18} {event['reason']:18} {(event['patch_sha256'] or '')[:12]}"
        )
    if result != replay(path):
        raise RuntimeError("replay mismatch")
    print(f"Replay matched: {result.state} | attempts={result.attempt}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--journal", type=Path, help="New file in an existing directory"
    )
    args = parser.parse_args()
    if args.journal:
        demonstrate(args.journal)
    else:
        with TemporaryDirectory() as tmp:
            demonstrate(Path(tmp) / "workflow.jsonl")
