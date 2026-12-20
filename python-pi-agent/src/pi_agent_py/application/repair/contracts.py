"""Application contracts. No model, filesystem or network dependencies."""

from dataclasses import dataclass
from enum import StrEnum, auto
from hashlib import sha256
import re
from typing import Protocol


@dataclass(frozen=True, slots=True)
class RepairTicket:
    ticket_id: str
    problem: str
    base_commit: str
    criteria: tuple[str, ...]
    max_rework_rounds: int = 2
    timeout_seconds: int = 600

    def __post_init__(self) -> None:
        if not isinstance(self.ticket_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", self.ticket_id
        ):
            raise ValueError("invalid ticket_id")
        if not isinstance(self.base_commit, str) or not re.fullmatch(
            "[0-9a-f]{40}", self.base_commit
        ):
            raise ValueError("expected full base commit")
        if (
            not isinstance(self.criteria, tuple)
            or not self.criteria
            or any(
                not isinstance(text, str) or not text.strip()
                for text in (self.problem, *self.criteria)
            )
        ):
            raise ValueError("problem and criteria required")
        if type(self.max_rework_rounds) is not int or self.max_rework_rounds < 0:
            raise ValueError("invalid rework budget")
        if type(self.timeout_seconds) is not int or self.timeout_seconds <= 0:
            raise ValueError("invalid timeout")

    @property
    def prompt(self) -> str:
        return self.problem + "\nAcceptance criteria:\n- " + "\n- ".join(self.criteria)


@dataclass(frozen=True, slots=True)
class PatchCandidate:
    attempt: int
    diff: str

    @property
    def sha256(self) -> str:
        return sha256(self.diff.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class TestEvidence:
    patch_sha256: str
    executed: int
    passed: bool

    def valid_for(self, patch: PatchCandidate) -> bool:
        return (
            self.patch_sha256 == patch.sha256
            and type(self.executed) is int
            and self.executed > 0
            and type(self.passed) is bool
        )


class Checks(Protocol):
    """Implementations own their environments. False means a valid negative result."""

    async def reproduce(self, ticket: RepairTicket) -> bool: ...
    async def test(
        self, ticket: RepairTicket, patch: PatchCandidate
    ) -> TestEvidence: ...
    async def grade(
        self, ticket: RepairTicket, patch: PatchCandidate
    ) -> TestEvidence: ...


class State(StrEnum):
    CREATED = auto()
    REPRODUCING = auto()
    REPAIRING = auto()
    TESTING = auto()
    REVIEWING = auto()
    REWORKING = auto()
    ACCEPTING = auto()
    READY_FOR_REVIEW = auto()
    NOT_REPRODUCED = auto()
    REJECTED = auto()
    CANCELLED = auto()
    TIMEOUT = auto()
    VERIFIER_ERROR = auto()
    INVALID_EVIDENCE = auto()
    INTERNAL_ERROR = auto()
