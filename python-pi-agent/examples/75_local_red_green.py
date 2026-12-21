"""Trusted local parser fixture. Only the model responses are scripted."""

import argparse
import asyncio
import json
from pathlib import Path
from typing import Literal

from pi_agent_py.api import (
    AgentComponents,
    AgentSession,
    DeclaredSideEffectGate,
    EditTool,
    Finish,
    InMemorySessionStore,
    Message,
    ReadTool,
    StaticApprovalPolicy,
    TextDelta,
    ToolCall,
)
from pi_agent_py.application.repair import (
    PARSER_V1,
    AcceptanceProfile,
    LocalPythonTestRunner,
    RepairBudget,
    RepairTicket,
    RepairWorkflow,
    RunEvent,
    State,
)
from pi_agent_py.application.repair.executor import SessionRepairExecutor
from pi_agent_py.application.repair.git_workspace import temporary_parser_repo
from pi_agent_py.application.supervision.verification import FreshContextVerifier
from pi_agent_py.testing import FakeProvider, FakeResponse


def scripted_builder() -> FakeProvider:
    steps: list[FakeResponse] = []
    edits = (
        (
            "    return value.strip()",
            "    if value is None:\n        return 'none'\n    return value.strip()",
        ),
        ("return 'none'", "return ''"),
    )
    for number, (old, new) in enumerate(edits, 1):
        steps.append(
            [
                ToolCall(f"read-{number}", "read", {"path": "src/parser.py"}),
                Finish("tool_calls"),
            ]
        )

        def edit(
            messages: tuple[Message, ...],
            previous: str = old,
            replacement: str = new,
            attempt: int = number,
        ) -> list[ToolCall | Finish]:
            message = messages[-1]
            meta = message.structured_content
            if (
                message.is_error
                or not isinstance(meta, dict)
                or previous not in message.content
            ):
                raise ValueError("unexpected workspace read")
            return [
                ToolCall(
                    f"edit-{attempt}",
                    "edit",
                    {
                        "path": "src/parser.py",
                        "expected_version": meta["version"],
                        "old_text": previous,
                        "new_text": replacement,
                    },
                ),
                Finish("tool_calls"),
            ]

        steps.extend([edit, [TextDelta("Review this candidate."), Finish("stop")]])
    return FakeProvider(steps)


async def run_demo(
    output: Path,
    framework: Literal["unittest", "pytest"] = "unittest",
    *,
    profile: AcceptanceProfile = PARSER_V1,
) -> RunEvent:
    output.mkdir(exist_ok=False)
    async with temporary_parser_repo(multi_file=True) as repo:
        ticket = RepairTicket(
            "BUG-001",
            "normalize(None) raises AttributeError",
            repo.base_commit,
            ("Return empty text for None", "Preserve string normalization"),
            allowed_paths=("src/",),
            protected_paths=("tests/",),
            acceptance_profile=profile.name,
        )
        budget = RepairBudget(ticket)
        components = AgentComponents(
            provider=budget.bind(scripted_builder()),
            tools=(ReadTool(repo), EditTool(repo)),
            approval_policy=StaticApprovalPolicy(
                True, reason="Disposable parser fixture only"
            ),
            execution_gate=DeclaredSideEffectGate(
                allowed_side_effects=("read", "write")
            ),
        )
        verdict = json.dumps(
            {"accepted": True, "review_ready": True, "defects": [], "summary": "OK"}
        )
        reviewer = FreshContextVerifier(
            components.replace(
                provider=budget.bind(
                    FakeProvider([[TextDelta(verdict), Finish("stop")]])
                )
            )
        )
        session = AgentSession("parser-builder", InMemorySessionStore(), components)
        try:
            executor = SessionRepairExecutor(session, repo, output)
            checks = LocalPythonTestRunner(
                repo, output, framework=framework, profile=profile
            )
            workflow = RepairWorkflow(executor.repair, checks, reviewer, budget=budget)
            result = await workflow.run(ticket, output / "workflow.jsonl")
            if result.state == State.READY_FOR_REVIEW:
                executor.publish(result)
            return result
        finally:
            await session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--framework", choices=("unittest", "pytest"), default="unittest"
    )
    args = parser.parse_args()
    final = asyncio.run(run_demo(args.output, args.framework))
    print(final.state, final.reason, final.attempt)
