"""Bounded orchestrator above the existing builder session and fresh verifier."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict
import json
from pathlib import Path
from typing import Protocol

from ..supervision.verification import VerifierVerdict
from .contracts import Checks, PatchCandidate, RepairTicket, TestEvidence
from .journal import Journal, RunEvent


class Reviewer(Protocol):
    async def verify(
        self, *, task_description: str, patch: str, deterministic_evidence: str
    ) -> VerifierVerdict: ...


class StrictAcceptancePolicy:
    """The state machine requires reproduction, tests and review before grading."""

    @staticmethod
    def decide(
        patch: PatchCandidate,
        tests: TestEvidence,
        review: VerifierVerdict,
        grade: TestEvidence,
    ) -> str:
        if not tests.valid_for(patch) or not grade.valid_for(patch):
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
    ):
        self.repair = repair
        self.checks = checks
        self.reviewer = reviewer

    async def run(self, ticket: RepairTicket, path: Path) -> RunEvent:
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
            except Exception:
                log.emit("error")
                raise

    async def _execute(self, ticket: RepairTicket, log: Journal) -> RunEvent:
        log.emit("start")
        reproduced = await self.checks.reproduce(ticket)
        if type(reproduced) is not bool:
            raise ValueError("invalid reproduction outcome")
        if not reproduced:
            return log.emit("not_reproduced")

        log.emit("reproduced")
        seen: set[str] = set()
        prompt = ticket.prompt
        while True:
            feedback = ""
            patch = PatchCandidate(log.current.attempt, await self.repair(prompt))
            if not patch.diff.strip():
                log.emit("empty_patch")
            elif patch.sha256 in seen:
                return log.emit("repeated_patch", patch.sha256)
            else:
                seen.add(patch.sha256)
                log.emit("submitted", patch.sha256)
                tests = await self.checks.test(ticket, patch)
                if not tests.valid_for(patch):
                    return log.emit("invalid_tests")
                if not tests.passed:
                    log.emit("tests_failed")
                else:
                    log.emit("tests_passed")
                    review = await self.reviewer.verify(
                        task_description=ticket.prompt,
                        patch=patch.diff,
                        deterministic_evidence=json.dumps(asdict(tests)),
                    )
                    if review.verification_error:
                        return log.emit("unavailable")
                    if review.accepted and review.review_ready and not review.defects:
                        log.emit("approved")
                        grade = await self.checks.grade(ticket, patch)
                        return log.emit(
                            StrictAcceptancePolicy.decide(patch, tests, review, grade)
                        )
                    log.emit("defects")
                    feedback = "\n".join(review.defects or (review.summary,))[:2000]

            if log.current.attempt > ticket.max_rework_rounds:
                return log.emit("exhausted")
            prompt = f"Revise the previous patch: {log.current.reason}."
            if feedback:
                prompt += "\n" + feedback
            log.emit("retry")
