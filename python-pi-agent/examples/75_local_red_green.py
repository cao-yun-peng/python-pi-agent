"""Trusted local parser fixture. Only the model responses are scripted."""

import argparse
import asyncio
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from pi_agent_py.api import (
    AgentComponents,
    DeclaredSideEffectGate,
    EditTool,
    ReadTool,
    StaticApprovalPolicy,
)
from pi_agent_py.application.repair import (
    PARSER_V1,
    AcceptanceProfile,
    LocalCleanGrader,
    RepairArtifacts,
    FreshVerifierReviewer,
    RepairBudgetTracker,
    RepairTicket,
    RepairWorkflow,
    RunEvent,
    State,
)
from pi_agent_py.application.repair.executor import SessionRepairExecutor
from pi_agent_py.application.repair.git_workspace import temporary_parser_repo
from pi_agent_py.testing import FakeProvider
from pi_agent_py.application.repair.scripted import scripted_builder, scripted_review


async def run_demo(
    output: Path,
    framework: Literal["unittest", "pytest"] = "unittest",
    *,
    review_rework: bool = False,
    runs_layout: bool = False,
    max_model_requests: int = 30,
    profile: AcceptanceProfile = PARSER_V1,
) -> RunEvent:

    async with temporary_parser_repo(multi_file=True) as repo:
        ticket = RepairTicket(
            "BUG-001",
            "normalize(None) raises AttributeError",
            repo.base_commit,
            (
                "Return empty text for None",
                "Preserve stripping of all whitespace, including tabs and newlines",
            ),
            allowed_paths=("src/",),
            protected_paths=("tests/",),
            max_model_requests=max_model_requests,
            acceptance_profile=profile.name,
        )
        artifacts = RepairArtifacts.create(output, ticket, flat=not runs_layout)
        output = artifacts.root
        budget = RepairBudgetTracker(ticket)
        components = AgentComponents(
            provider=scripted_builder(review_rework=review_rework),
            tools=(ReadTool(repo), EditTool(repo)),
            approval_policy=StaticApprovalPolicy(
                True, reason="Disposable parser fixture only"
            ),
            execution_gate=DeclaredSideEffectGate(
                allowed_side_effects=("read", "write")
            ),
        )
        reviewer = FreshVerifierReviewer(
            FakeProvider([scripted_review, scripted_review]), output, budget
        )
        async with SessionRepairExecutor.budgeted(
            components, repo, artifacts if runs_layout else output, budget
        ) as executor:
            checks = LocalCleanGrader(
                repo, output, framework=framework, profile=profile
            )
            workflow = RepairWorkflow(executor.repair, checks, reviewer, budget=budget)
            result = await workflow.run(ticket, artifacts)
            if not runs_layout:
                if artifacts.grade:
                    artifacts.report("final/tests.json", asdict(artifacts.grade))
                if result.state == State.READY_FOR_REVIEW:
                    try:
                        executor.publish(result)
                    except (OSError, ValueError) as exc:
                        artifacts.report_errors.append(
                            f"patch.diff: {type(exc).__name__}"
                        )
            if artifacts.report_errors:
                print("Reporting errors", artifacts.report_errors)
            if runs_layout:
                print(output)
            return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--framework", choices=("unittest", "pytest"), default="unittest"
    )
    parser.add_argument("--runs-layout", action="store_true")
    parser.add_argument("--review-rework", action="store_true")
    parser.add_argument("--max-model-requests", type=int, default=30)
    args = parser.parse_args()
    final = asyncio.run(
        run_demo(
            args.output,
            args.framework,
            review_rework=args.review_rework,
            runs_layout=args.runs_layout,
            max_model_requests=args.max_model_requests,
        )
    )
    print(final.state, final.reason, final.attempt)
