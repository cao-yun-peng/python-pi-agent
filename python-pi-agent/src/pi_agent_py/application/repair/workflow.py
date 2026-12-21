"""Bounded orchestrator above the existing builder session and fresh verifier."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import asdict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol, runtime_checkable

from ...errors import AgentLoopLimitError, SandboxUnavailableError
from ..supervision.verification import VerifierVerdict
from .artifacts import RepairArtifacts
from .grading import DockerRepairEnvironment
from .contracts import (
    GradeSpec,
    IndependentGrader,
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


@runtime_checkable
class _StatefulChecks(Protocol):
    def evidence_key(self, patch: PatchCandidate) -> str: ...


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
        grade_spec: GradeSpec | None = None,
    ) -> str:
        expected = grade_spec.suite_sha256 if grade_spec else suite_sha256
        if not _bound(tests, patch, "verify", base_commit, suite_sha256):
            return "invalid_grade"
        if grade.outcome == "apply_failed":
            if (
                grade.phase == "grade"
                and grade.patch_sha256 == patch.sha256
                and grade.base_commit == base_commit
                and grade.suite_sha256 == expected
                and not grade.passed
                and grade.executed == 0
            ):
                return "grade_failed"
            return "invalid_grade"
        if grade_spec is not None:
            if (
                grade.acceptance_profile != grade_spec.profile
                or grade.case_ids != grade_spec.case_ids
            ):
                return "invalid_grade"
        elif (
            tests.acceptance_profile != grade.acceptance_profile
            or tests.case_ids != grade.case_ids
        ):
            return "invalid_grade"
        if not _bound(grade, patch, "grade", base_commit, expected):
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
        grader: IndependentGrader | None = None,
        environment: DockerRepairEnvironment | None = None,
    ):
        self.environment = environment
        self.repair = repair
        self.checks = checks
        self.grader = grader or (
            checks if isinstance(checks, IndependentGrader) else None
        )
        self.reviewer = reviewer
        if isinstance(reviewer, FreshVerifierReviewer):
            if budget is not None and reviewer.budget is not budget:
                raise ValueError("reviewer must share the workflow budget")
            budget = reviewer.budget
        self.budget = budget

    async def run(self, ticket: RepairTicket, path: Path | RepairArtifacts) -> RunEvent:
        if isinstance(path, RepairArtifacts):
            if ticket != path.ticket:
                raise ValueError("wrong run directory")
            return await self._run(ticket, path.root / "workflow.jsonl", path)
        return await self._run(ticket, path, None)

    async def _run(
        self, ticket: RepairTicket, path: Path, artifacts: RepairArtifacts | None
    ) -> RunEvent:
        if self.budget is not None and self.budget.ticket != ticket:
            raise ValueError("budget belongs to a different ticket")
        stream = path.open("x", encoding="utf-8")
        log: Journal | None = None
        try:
            log = Journal(
                ticket,
                stream,
                run_id=artifacts.run_id if artifacts else None,
                progress=artifacts.progress if artifacts else None,
                report_errors=artifacts.report_errors if artifacts else None,
            )
            try:
                async with asyncio.timeout(ticket.timeout_seconds):
                    async with AsyncExitStack() as resources:
                        if self.environment:
                            task = self.environment.task
                            if (
                                task.base_commit != ticket.base_commit
                                or task.instance_id != ticket.ticket_id
                            ):
                                return log.emit("environment_error")
                            await resources.enter_async_context(self.environment)
                        return await self._execute(ticket, log, artifacts, resources)
            except asyncio.CancelledError:
                if not log.current.settled:
                    log.emit("cancel")
                raise
            except TimeoutError:
                return log.current if log.current.settled else log.emit("timeout")
            except ToolPolicyDenied:
                return log.emit("policy_denied")
            except (ToolUnavailable, SandboxUnavailableError):
                if log.current.settled:
                    if artifacts:
                        artifacts.report_errors.append("Docker cleanup failed")
                    return log.current
                return log.emit("environment_error")
            except AgentLoopLimitError:
                return log.emit("budget_exhausted")
            except Exception:
                if self.budget is not None and self.budget.exhausted:
                    return log.emit("budget_exhausted")
                log.emit("error")
                raise

        finally:
            terminal = log.current if log and log.current.settled else None
            try:
                stream.close()
            except OSError as exc:
                if not artifacts or not terminal:
                    raise
                artifacts.report_errors.append(
                    f"workflow.jsonl close: {type(exc).__name__}"
                )

            if artifacts and terminal:
                artifacts.finish(terminal, self.budget.used if self.budget else None)

    async def _execute(
        self,
        ticket: RepairTicket,
        log: Journal,
        artifacts: RepairArtifacts | None,
        resources: AsyncExitStack,
    ) -> RunEvent:
        log.emit("prepare")
        log.emit("start")
        reproduced = await self.checks.reproduce(ticket)
        if artifacts:
            baseline = getattr(self.checks, "baseline", None)
            artifacts.report(
                "baseline/reproduction.json",
                asdict(baseline)
                if isinstance(baseline, TestEvidence)
                else {"result": reproduced},
            )
        suite: str | None = None
        enter_reason = "reproduced"
        if isinstance(reproduced, ReproductionResult):
            if reproduced == ReproductionResult.REPRODUCTION_UNAVAILABLE:
                if ticket.acceptance_profile is not None:
                    return log.emit("reproduction_invalid")
                enter_reason = "reproduction_unavailable"
                if isinstance(self.checks, ProfiledChecks):
                    suite = self.checks.suite_sha256
                    if not isinstance(suite, str) or not suite:
                        return log.emit("reproduction_invalid")
            elif reproduced != ReproductionResult.REPRODUCED:
                return log.emit(
                    "reproduction_invalid"
                    if reproduced == ReproductionResult.TEST_INVALID
                    else reproduced.value
                )
            else:
                if not isinstance(self.checks, ProfiledChecks):
                    return log.emit("reproduction_invalid")
                suite = self.checks.suite_sha256
                if not isinstance(suite, str) or not suite:
                    return log.emit("reproduction_invalid")
        elif type(reproduced) is not bool or ticket.acceptance_profile is not None:
            return log.emit("reproduction_invalid")
        elif not reproduced:
            return log.emit("not_reproduced")

        grade_spec = self.grader.grade_spec if self.grader else None
        log.emit(enter_reason)
        seen: set[tuple[str, str]] = set()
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
            if artifacts:
                artifacts.record_patch(patch)
            evidence_key = (
                "hygiene"
                if scope.state == State.REWORKING
                else (
                    self.checks.evidence_key(patch)
                    if isinstance(self.checks, _StatefulChecks)
                    else ""
                )
            )
            submission_key = (patch.sha256, evidence_key)
            if not patch.diff.strip():
                log.emit("empty_patch")
            elif submission_key in seen:
                return log.emit("repeated_patch", patch.sha256)
            elif scope.state == State.REWORKING:
                seen.add(submission_key)
                log.emit("submitted", patch.sha256)
                log.emit("defects")
                feedback = scope.feedback
            else:
                seen.add(submission_key)
                log.emit("submitted", patch.sha256)
                tests = await self.checks.test(ticket, patch)
                if artifacts:
                    artifacts.record_checks(patch, tests)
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
                    if artifacts:
                        artifacts.record_review(patch, review)
                    if self.budget is not None and self.budget.exhausted:
                        return log.emit("budget_exhausted")
                    if review.verification_error:
                        return log.emit("unavailable")
                    if review.accepted and review.review_ready and not review.defects:
                        log.emit("approved")
                        await resources.aclose()
                        if artifacts:
                            try:
                                patch = artifacts.stage_final(patch)
                            except ValueError:
                                return log.emit("invalid_grade")
                            except OSError:
                                return log.emit("environment_error")
                        grade = await (self.grader or self.checks).grade(ticket, patch)
                        if artifacts:
                            artifacts.grade = grade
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
                                grade_spec=grade_spec,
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
