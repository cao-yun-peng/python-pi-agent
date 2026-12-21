"""Application contracts. No model, filesystem or network dependencies."""

from dataclasses import dataclass
from enum import StrEnum, auto
from hashlib import sha256
import re
from typing import Literal, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class RepairTicket:
    ticket_id: str
    problem: str
    base_commit: str
    criteria: tuple[str, ...]
    max_rework_rounds: int = 2
    timeout_seconds: int = 600
    allowed_paths: tuple[str, ...] = ()
    protected_paths: tuple[str, ...] = ()
    acceptance_profile: str | None = None
    max_model_requests: int = 30

    def __post_init__(self) -> None:
        if not isinstance(self.ticket_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", self.ticket_id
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
        if type(self.max_model_requests) is not int or self.max_model_requests <= 0:
            raise ValueError("invalid request budget")
        if self.acceptance_profile is not None and (
            not isinstance(self.acceptance_profile, str)
            or not self.acceptance_profile.strip()
        ):
            raise ValueError("invalid acceptance profile")
        for paths in (self.allowed_paths, self.protected_paths):
            if not isinstance(paths, tuple) or any(
                not isinstance(p, str) or not safe_path(p.removesuffix("/"))
                for p in paths
            ):
                raise ValueError("expected relative POSIX paths")

    @property
    def prompt(self) -> str:
        return self.problem + "\nAcceptance criteria:\n- " + "\n- ".join(self.criteria)


def safe_path(path: str) -> bool:
    return not any(c in path for c in "\\\x00:\r\n") and all(
        part not in ("", ".", "..")
        and part.casefold() != ".git"
        and part == part.rstrip(" .")
        for part in path.split("/")
    )


@dataclass(frozen=True, slots=True)
class PatchMetadata:
    changed_files: tuple[str, ...]
    additions: int
    deletions: int
    symlink: bool = False


def parse_patch_metadata(diff: str) -> PatchMetadata:
    """Collect both sides of renames/deletions. Unknown path encodings fail closed."""
    paths: dict[str, None] = {}
    additions = deletions = 0
    symlink = False
    old_left = new_left = 0

    def record(name: str) -> None:
        if not safe_path(name) or '"' in name:
            raise ValueError("unsafe or unsupported diff path")
        paths[name] = None

    for line in diff.split("\n"):
        line = line.removesuffix("\r")
        if old_left or new_left:
            if line.startswith("\\ No newline at end of file"):
                continue
            if line.startswith(("-", " ")):
                old_left -= 1
            if line.startswith(("+", " ")):
                new_left -= 1
            if old_left < 0 or new_left < 0 or not line.startswith(("+", "-", " ")):
                raise ValueError("invalid unified diff hunk")
            additions += int(line.startswith("+"))
            deletions += int(line.startswith("-"))
        elif line.startswith("diff --git "):
            match = re.fullmatch(r"diff --git a/(.+?) b/(.+)", line)
            if not match:
                raise ValueError("unsupported git header")
            record(match[1])
            record(match[2])
        elif line.startswith("@@ "):
            ranges = re.match(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
            if not ranges:
                raise ValueError("invalid hunk ranges")
            old_left, new_left = (int(value) for value in ranges.groups("1"))
        elif line.startswith(("--- ", "+++ ")):
            name = line[4:].split("\t", 1)[0]
            if name != "/dev/null":
                record(name[2:] if name.startswith(("a/", "b/")) else name)
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            record(line.split(" ", 2)[2])
        elif line.startswith(
            ("new file mode ", "deleted file mode ", "old mode ", "new mode ", "index ")
        ):
            symlink |= line.rstrip().endswith(" 120000")
    if old_left or new_left:
        raise ValueError("incomplete unified diff")
    return PatchMetadata(tuple(paths), additions, deletions, symlink)


@dataclass(frozen=True, slots=True)
class PatchCandidate:
    attempt: int
    diff: str
    changed_files: tuple[str, ...] = ()
    additions: int = 0
    deletions: int = 0

    @classmethod
    def from_diff(cls, attempt: int, diff: str) -> "PatchCandidate":
        meta = parse_patch_metadata(diff)
        return cls(attempt, diff, meta.changed_files, meta.additions, meta.deletions)

    @property
    def sha256(self) -> str:
        return sha256(self.diff.encode("utf-8")).hexdigest()


class ReproductionResult(StrEnum):
    REPRODUCED = auto()
    REPRODUCTION_UNAVAILABLE = auto()
    NOT_REPRODUCED = auto()
    ENVIRONMENT_ERROR = auto()
    TEST_INVALID = auto()
    TIMEOUT = auto()


Phase = Literal["reproduce", "verify", "grade"]
Outcome = Literal[
    "reproduced",
    "not_reproduced",
    "passed",
    "failed",
    "environment_error",
    "test_invalid",
    "apply_failed",
    "timeout",
]


@dataclass(frozen=True, slots=True)
class AcceptanceProfile:
    """Trusted policy for tests/<module>.py unittest cases, shared by both drivers."""

    name: str
    target: str
    regression_ids: tuple[str, ...]
    expected_exceptions: tuple[str, ...] = ("AssertionError", "AttributeError")

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]+", self.name
        ):
            raise ValueError("invalid acceptance profile name")
        if not isinstance(self.regression_ids, tuple) or not self.regression_ids:
            raise ValueError("regression cases required")
        if any(
            not isinstance(case, str)
            or not re.fullmatch(r"test_\w+\.[A-Za-z_]\w*\.test_\w+", case, re.ASCII)
            for case in self.required_ids
        ) or len(set(self.required_ids)) != len(self.required_ids):
            raise ValueError("expected unique module.Class.test_method IDs")
        if (
            not isinstance(self.expected_exceptions, tuple)
            or not self.expected_exceptions
            or any(
                not isinstance(name, str) or not name.isidentifier()
                for name in self.expected_exceptions
            )
            or len(set(self.expected_exceptions)) != len(self.expected_exceptions)
        ):
            raise ValueError("expected unique exception names")

    @property
    def required_ids(self) -> tuple[str, ...]:
        return (self.target, *self.regression_ids)

    @property
    def files(self) -> tuple[str, ...]:
        return tuple(
            sorted({f"tests/{case.split('.')[0]}.py" for case in self.required_ids})
        )


PARSER_V1 = AcceptanceProfile(
    "parser-v1",
    "test_parser.ParserTests.test_none_input",
    (
        "test_regression.RegressionTests.test_empty",
        "test_regression.RegressionTests.test_strip",
    ),
)


@dataclass(frozen=True, slots=True)
class TestEvidence:
    patch_sha256: str
    executed: int
    passed: bool

    base_commit: str = ""
    suite_sha256: str = ""
    phase: Phase = "verify"
    outcome: Outcome = "passed"
    passed_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0
    exit_code: int | None = None
    duration_ms: int = 0
    summary: str = ""
    log_ref: str | None = None
    acceptance_profile: str | None = None
    case_ids: tuple[str, ...] = ()

    def valid_for(
        self, patch: PatchCandidate, *, base_commit: str, suite_sha256: str
    ) -> bool:
        return (
            self.patch_sha256 == patch.sha256
            and self.base_commit == base_commit
            and self.suite_sha256 == suite_sha256
            and re.fullmatch("[a-f0-9]{40}", base_commit) is not None
            and re.fullmatch("[a-f0-9]{64}", suite_sha256) is not None
            and type(self.executed) is int
            and self.executed > 0
            and type(self.passed) is bool
        )


@dataclass(frozen=True, slots=True)
class GradeSpec:
    suite_sha256: str
    profile: str
    case_ids: tuple[str, ...]


@runtime_checkable
class IndependentGrader(Protocol):
    @property
    def grade_spec(self) -> GradeSpec: ...

    async def grade(
        self, ticket: RepairTicket, patch: PatchCandidate
    ) -> TestEvidence: ...


class Checks(Protocol):
    """Profiled runners return a classified result and pin suite_sha256.

    Boolean reproduction is reserved for the original unprofiled simulators.
    """

    async def reproduce(self, ticket: RepairTicket) -> ReproductionResult | bool: ...
    async def test(
        self, ticket: RepairTicket, patch: PatchCandidate
    ) -> TestEvidence: ...
    async def grade(
        self, ticket: RepairTicket, patch: PatchCandidate
    ) -> TestEvidence: ...


@runtime_checkable
class ProfiledChecks(Checks, Protocol):
    @property
    def suite_sha256(self) -> str: ...

    async def reproduce(self, ticket: RepairTicket) -> ReproductionResult: ...


class State(StrEnum):
    CREATED = auto()
    PREPARING = auto()
    POLICY_DENIED = auto()
    ENVIRONMENT_ERROR = auto()
    BUDGET_EXHAUSTED = auto()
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
