"""Bounded orchestrator above the existing builder session and fresh verifier."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from ...errors import AgentLoopLimitError, SandboxUnavailableError
from ..supervision.verification import VerifierVerdict
from .contracts import (
    Checks,
    PatchCandidate,
    ProfiledChecks,
    RepairTicket,
    ReproductionResult,
    State,
    TestEvidence,
    Phase,
)
from .review import FreshVerifierReviewer, evidence_summary
from .executor import RepairBudgetTracker, ToolPolicyDenied, ToolUnavailable
from .patch_checks import validate_patch_scope
from .journal import Journal, RunEvent


class Reviewer(Protocol):
    async def verify(
        self, *, task_description: str, patch: str, deterministic_evidence: str
    ) -> VerifierVerdict: ...


def _bound(
    evidence: TestEvidence,
    patch: PatchCandidate,
    phase: Phase,
    base_commit: str,
    suite_sha256: str | None,
) -> bool:
    if suite_sha256 is None:
        # Legacy, explicitly unprofiled P0.1/P0.2 simulators only.
        return (
            not evidence.base_commit
            and not evidence.suite_sha256
            and evidence.patch_sha256 == patch.sha256
            and type(evidence.executed) is int
            and evidence.executed > 0
            and type(evidence.passed) is bool
        )
    return (
        evidence.valid_for(patch, base_commit=base_commit, suite_sha256=suite_sha256)
        and (
            evidence.acceptance_profile is None
            or (
                len(evidence.case_ids)
                == evidence.executed
                == len(set(evidence.case_ids))
            )
        )
        and evidence.phase == phase
        and evidence.outcome == ("passed" if evidence.passed else "failed")
        and evidence.executed == evidence.passed_count + evidence.failed_count
        and evidence.skipped_count == 0
        and evidence.passed_count >= 0
        and (
            evidence.failed_count == 0 and evidence.exit_code == 0
            if evidence.passed
            else evidence.failed_count > 0 and evidence.exit_code == 1
        )
    )


class StrictAcceptancePolicy:
    """The state machine requires reproduction, tests and review before grading."""

    @staticmethod
    def decide(
        patch: PatchCandidate,
        tests: TestEvidence,
        review: VerifierVerdict,
        grade: TestEvidence,
        *,
        base_commit: str,
        suite_sha256: str | None,
    ) -> str:
        if (
            tests.acceptance_profile != grade.acceptance_profile
            or tests.case_ids != grade.case_ids
        ):
            return "invalid_grade"
        if not _bound(tests, patch, "verify", base_commit, suite_sha256) or not _bound(
            grade, patch, "grade", base_commit, suite_sha256
        ):
            return "invalid_grade"
        if (
            tests.passed
            and grade.passed
            and review.accepted
            and review.review_ready
            and not review.verification_error
            and not review.defects
            and patch.diff.strip()
        ):
            return "grade_passed"
        return "grade_failed"


class RepairWorkflow:
    """Caller owns session and check resources. One new journal per invocation."""

    def __init__(
        self,
        repair: Callable[[str], Awaitable[str]],
        checks: Checks,
        reviewer: Reviewer,
        *,
        budget: RepairBudgetTracker | None = None,
    ):
        self.repair = repair
        self.checks = checks
        self.reviewer = reviewer
        if isinstance(reviewer, FreshVerifierReviewer):
            if budget is not None and reviewer.budget is not budget:
                raise ValueError("reviewer must share the workflow budget")
            budget = reviewer.budget
        self.budget = budget

    async def run(self, ticket: RepairTicket, path: Path) -> RunEvent:
        if self.budget is not None and self.budget.ticket != ticket:
            raise ValueError("budget belongs to a different ticket")
        with path.open("x", encoding="utf-8") as stream:
            log = Journal(ticket, stream)
            try:
                async with asyncio.timeout(ticket.timeout_seconds):
                    return await self._execute(ticket, log)
            except asyncio.CancelledError:
                log.emit("cancel")
                raise
            except TimeoutError:
                return log.emit("timeout")
            except ToolPolicyDenied:
                return log.emit("policy_denied")
            except (ToolUnavailable, SandboxUnavailableError):
                return log.emit("environment_error")
            except AgentLoopLimitError:
                return log.emit("budget_exhausted")
            except Exception:
                if self.budget is not None and self.budget.exhausted:
                    return log.emit("budget_exhausted")
                log.emit("error")
                raise

    async def _execute(self, ticket: RepairTicket, log: Journal) -> RunEvent:
        log.emit("prepare")
        log.emit("start")
        reproduced = await self.checks.reproduce(ticket)
        suite: str | None = None
        if isinstance(reproduced, ReproductionResult):
            if reproduced != ReproductionResult.REPRODUCED:
                return log.emit(
                    "reproduction_invalid"
                    if reproduced == ReproductionResult.TEST_INVALID
                    else reproduced.value
                )
            if not isinstance(self.checks, ProfiledChecks):
                return log.emit("reproduction_invalid")
            suite = self.checks.suite_sha256
            if not isinstance(suite, str) or not suite:
                return log.emit("reproduction_invalid")
        elif type(reproduced) is not bool or ticket.acceptance_profile is not None:
            return log.emit("reproduction_invalid")
        elif not reproduced:
            return log.emit("not_reproduced")

        log.emit("reproduced")
        seen: set[str] = set()
        prompt = ticket.prompt
        while True:
            feedback = ""
            diff = await self.repair(prompt)
            if self.budget is not None and self.budget.exhausted:
                return log.emit("budget_exhausted")
            try:
                patch = PatchCandidate.from_diff(log.current.attempt, diff)
            except ValueError:
                return log.emit("policy_denied")
            scope = validate_patch_scope(patch, ticket)
            if scope.state == State.POLICY_DENIED:
                return log.emit("policy_denied")
            if not patch.diff.strip():
                log.emit("empty_patch")
            elif patch.sha256 in seen:
                return log.emit("repeated_patch", patch.sha256)
            elif scope.state == State.REWORKING:
                seen.add(patch.sha256)
                log.emit("submitted", patch.sha256)
                log.emit("defects")
                feedback = scope.feedback
            else:
                seen.add(patch.sha256)
                log.emit("submitted", patch.sha256)
                tests = await self.checks.test(ticket, patch)
                if tests.outcome in ("timeout", "environment_error"):
                    return log.emit(tests.outcome)
                if not _bound(tests, patch, "verify", ticket.base_commit, suite):
                    return log.emit("invalid_tests")
                if not tests.passed:
                    log.emit("tests_failed")
                    feedback = tests.summary[:500]
                else:
                    log.emit("tests_passed")
                    review = await self.reviewer.verify(
                        task_description=ticket.prompt,
                        patch=patch.diff,
                        deterministic_evidence=evidence_summary(patch, tests),
                    )
                    if self.budget is not None and self.budget.exhausted:
                        return log.emit("budget_exhausted")
                    if review.verification_error:
                        return log.emit("unavailable")
                    if review.accepted and review.review_ready and not review.defects:
                        log.emit("approved")
                        grade = await self.checks.grade(ticket, patch)
                        if grade.outcome in ("timeout", "environment_error"):
                            return log.emit(grade.outcome)
                        return log.emit(
                            StrictAcceptancePolicy.decide(
                                patch,
                                tests,
                                review,
                                grade,
                                base_commit=ticket.base_commit,
                                suite_sha256=suite,
                            )
                        )
                    log.emit("defects")
                    feedback = "\n".join(review.defects or (review.summary,))[:2000]

            if log.current.attempt > ticket.max_rework_rounds:
                return log.emit("exhausted")
            prompt = f"Revise the previous patch: {log.current.reason}."
            if feedback:
                prompt += "\n" + feedback
            log.emit("retry")
