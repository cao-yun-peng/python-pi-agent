"""Two real read/edit cycles in a disposable Git repository. Checks are simulated."""

import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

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
    ToolCall,
)
from pi_agent_py.application.repair import (
    PatchCandidate,
    RepairTicket,
    RepairWorkflow,
    RunEvent,
    State,
    TestEvidence,
    replay,
)
from pi_agent_py.application.repair.executor import SessionRepairExecutor
from pi_agent_py.application.repair.git_workspace import (
    ParserWorkspace,
    temporary_parser_repo,
)
from pi_agent_py.application.supervision.verification import FreshContextVerifier
from pi_agent_py.testing import FakeProvider, FakeResponse
from pi_agent_py.api import TextDelta


class DemoChecks:
    """No execution of target code yet. Only Git applicability is checked for real."""

    def __init__(self, repo: ParserWorkspace):
        self.repo = repo

    async def reproduce(self, ticket: RepairTicket) -> bool:
        return True

    async def test(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        return TestEvidence(patch.sha256, 1, "+    if value is None:" in patch.diff)

    async def grade(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        await self.repo.check_patch(patch.diff.encode("utf-8"))
        return TestEvidence(patch.sha256, 1, "+        return ''" in patch.diff)


def builder_script() -> FakeProvider:
    responses: list[FakeResponse] = []
    for attempt in (1, 2):
        responses.append(
            [
                ToolCall(f"read-{attempt}", "read", {"path": "parser.py"}),
                Finish("tool_calls"),
            ]
        )

        def edit(
            messages: tuple[Message, ...], number: int = attempt
        ) -> list[ToolCall | Finish]:
            read = messages[-1]
            meta = read.structured_content
            if read.tool_name != "read" or read.is_error or not isinstance(meta, dict):
                raise ValueError("missing successful read")
            old = "    return value.strip()\n" if number == 1 else "    breakpoint()\n"
            if old not in read.content:
                raise ValueError("unexpected parser contents")
            new = (
                "    breakpoint()\n    if value is None:\n        return ''\n" + old
                if number == 1
                else ""
            )
            return [
                ToolCall(
                    f"edit-{number}",
                    "edit",
                    {
                        "path": "parser.py",
                        "old_text": old,
                        "new_text": new,
                        "expected_version": meta["version"],
                    },
                ),
                Finish("tool_calls"),
            ]

        responses.extend([edit, [TextDelta("Candidate ready."), Finish("stop")]])
    return FakeProvider(responses)


async def run_demo(output: Path) -> RunEvent:
    output.mkdir(exist_ok=False)
    async with temporary_parser_repo() as repo:
        ticket = RepairTicket(
            "BUG-001",
            "normalize(None) raises AttributeError.",
            repo.base_commit,
            ("Handle None", "Preserve string handling"),
        )
        components = AgentComponents(
            provider=builder_script(),
            tools=(ReadTool(repo), EditTool(repo)),
            approval_policy=StaticApprovalPolicy(
                True, reason="Only the disposable parser fixture"
            ),
            execution_gate=DeclaredSideEffectGate(
                allowed_side_effects=("read", "write")
            ),
        )
        ok = json.dumps(
            {"accepted": True, "review_ready": True, "defects": [], "summary": "OK"}
        )
        reviewer = FreshContextVerifier(
            components.replace(
                provider=FakeProvider(
                    [
                        [TextDelta(ok), Finish("stop")],
                        [TextDelta(ok), Finish("stop")],
                    ]
                )
            )
        )
        session = AgentSession("builder", InMemorySessionStore(), components)
        try:
            executor = SessionRepairExecutor(session, repo, output)
            result = await RepairWorkflow(
                executor.repair, DemoChecks(repo), reviewer
            ).run(ticket, output / "workflow.jsonl")
            if result.state == State.READY_FOR_REVIEW:
                executor.publish(result)
            return result
        finally:
            await session.close()


def demonstrate(output: Path) -> None:
    result = asyncio.run(run_demo(output))
    if result != replay(output / "workflow.jsonl"):
        raise RuntimeError("replay mismatch")
    print("Real Git and file tools | simulated target tests and grading")
    print((output / "tools.jsonl").read_text(encoding="utf-8"))
    print(f"{result.state} | attempts={result.attempt} | base={result.base_commit}")
    if result.state == State.READY_FOR_REVIEW:
        print((output / "patch.diff").read_text(encoding="utf-8"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output", type=Path, help="New directory to keep the artifacts"
    )
    args = parser.parse_args()
    if args.output:
        demonstrate(args.output)
    else:
        with TemporaryDirectory() as tmp:
            demonstrate(Path(tmp) / "run")
