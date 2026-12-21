"""Local execution for the trusted teaching fixture only, not a security sandbox."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Literal

from ...errors import SandboxUnavailableError
from ..evaluation.docker import CommandResult, run_command
from .contracts import (
    PARSER_V1,
    AcceptanceProfile,
    Outcome,
    PatchCandidate,
    Phase,
    RepairTicket,
    ReproductionResult,
    State,
    TestEvidence,
)
from .git_workspace import ParserWorkspace, PatchApplyError, minimal_environment
from .patch_checks import validate_patch_scope

_SETUP = {"ImportError", "ModuleNotFoundError", "SyntaxError", "IndentationError"}


@dataclass(frozen=True)
class _Counts:
    ran: int = 0
    skipped: int = 0
    failures: tuple[tuple[str, str], ...] = ()
    invalid: bool = False
    case_ids: tuple[str, ...] = ()
    collection_failed: bool = False


def _results(root: Path) -> _Counts:
    data = json.loads((root / "result.json").read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data["case_ids"], list):
        raise ValueError("invalid result record")
    ids = tuple(data["case_ids"])
    if (
        type(data["ran"]) is not int
        or data["ran"] != len(ids)
        or type(data["skipped"]) is not int
        or not 0 <= data["skipped"] <= len(ids)
        or not all(isinstance(name, str) for name in ids)
        or type(data["invalid"]) is not bool
        or type(data["collection_failed"]) is not bool
        or not isinstance(data["failures"], list)
    ):
        raise ValueError("invalid test result fields")
    failures = []
    for entry in data["failures"]:
        if (
            not isinstance(entry, list)
            or len(entry) != 2
            or not all(isinstance(part, str) for part in entry)
        ):
            raise ValueError("invalid failure record")
        failures.append((entry[0].removeprefix("tests."), entry[1]))
    return _Counts(
        len(ids),
        data["skipped"],
        tuple(sorted(failures)),
        data["invalid"],
        tuple(sorted(ids)),
        data["collection_failed"],
    )


def _classify(
    phase: Phase, code: int, counts: _Counts, profile: AcceptanceProfile = PARSER_V1
) -> Outcome:
    if counts.collection_failed or any(
        kind in _SETUP or "_FailedTest" in name for name, kind in counts.failures
    ):
        return "environment_error"
    if counts.case_ids:
        required = (profile.target,) if phase == "reproduce" else profile.required_ids
        if (
            len(set(counts.case_ids)) != counts.ran
            or not set(required).issubset(counts.case_ids)
            or any(name not in counts.case_ids for name, _ in counts.failures)
        ):
            return "test_invalid"
    if (
        counts.invalid
        or counts.ran <= counts.skipped
        or code not in (0, 1)
        or bool(code) != bool(counts.failures)
        or len(counts.failures) > counts.ran - counts.skipped
    ):
        return "test_invalid"
    if counts.skipped:
        return "test_invalid"
    if phase != "reproduce":
        return "failed" if counts.failures else "passed"
    if counts.ran != 1:
        return "test_invalid"
    if not counts.failures:
        return "not_reproduced"
    if len(counts.failures) == 1:
        name, kind = counts.failures[0]
        if (
            name.removeprefix("tests.") == profile.target
            and kind in profile.expected_exceptions
        ):
            return "reproduced"
    return "test_invalid"


def _suite_hash(
    root: Path, profile: AcceptanceProfile, extra: Mapping[str, bytes] | None = None
) -> str:
    digest = sha256()
    policy = asdict(profile)
    policy["regression_ids"] = sorted(profile.regression_ids)
    policy["expected_exceptions"] = sorted(profile.expected_exceptions)
    digest.update(json.dumps(policy, sort_keys=True).encode("utf-8"))
    for name in profile.files:
        if extra and name in extra:
            data = extra[name]
        else:
            path = root / name
            if path.is_symlink() or not path.is_file():
                raise ValueError("invalid test file")
            data = path.read_bytes()
        digest.update(name.encode() + b"\0" + sha256(data).digest())
    return digest.hexdigest()


class LocalPythonTestRunner:
    """One runner per ticket. Pin the committed suite before applying any patch."""

    independent = False

    def __init__(
        self,
        workspace: ParserWorkspace,
        output: Path,
        *,
        framework: Literal["unittest", "pytest"] = "unittest",
        timeout: int = 30,
        profile: AcceptanceProfile = PARSER_V1,
    ):
        if (
            not workspace.multi_file
            or framework not in ("unittest", "pytest")
            or timeout <= 0
        ):
            raise ValueError(
                "expected multi-file parser fixture and a supported runner"
            )
        self.workspace = workspace
        self.output = output
        self.framework = framework
        self.profile = profile
        self.timeout = timeout
        self.suite_sha256 = ""
        self.baseline: TestEvidence | None = None

    async def reproduce(self, ticket: RepairTicket) -> ReproductionResult:
        self.baseline = await self._run(ticket, PatchCandidate(0, ""), "reproduce")
        return ReproductionResult(self.baseline.outcome)

    async def test(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        return await self._run(ticket, patch, "verify")

    async def grade(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        # _prepare selects the public snapshot or independent final checkout.
        return await self._run(ticket, patch, "grade")

    async def _prepare(
        self, root: Path, patch: PatchCandidate, phase: Phase
    ) -> AcceptanceProfile:
        await self.workspace.snapshot(root, patch.diff, profile=self.profile)
        return self.profile

    def _expected_suite(self, phase: Phase) -> str:
        return self.suite_sha256

    async def _execute_suite(
        self, root: Path, profile: AcceptanceProfile, phase: Phase
    ) -> CommandResult:
        tmp = str(root)
        env = minimal_environment()
        env.update(TEMP=tmp, TMP=tmp, TMPDIR=tmp, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        driver = Path(__file__).resolve().with_name("_local_driver.py")
        return await run_command(
            (
                sys.executable,
                "-I",
                "-B",
                "-X",
                "utf8",
                str(driver),
                str(root),
                self.framework,
                self.profile.target if phase == "reproduce" else "",
            ),
            self.timeout,
            env=env,
        )

    async def _run(
        self, ticket: RepairTicket, patch: PatchCandidate, phase: Phase
    ) -> TestEvidence:
        start = monotonic()
        relative = (
            Path("attempts") / f"{patch.attempt:02d}"
            if phase == "verify"
            else Path("baseline" if phase == "reproduce" else "final")
        )
        folder = self.output / relative
        profile = self.profile
        counts = _Counts()
        code = None
        raw = ""
        suite = ""
        outcome: Outcome = "test_invalid"
        try:
            if (
                ticket.base_commit != self.workspace.base_commit
                or ticket.acceptance_profile not in (None, self.profile.name)
            ):
                raise ValueError("wrong fixture")
            if phase != "reproduce":
                if (
                    self.baseline is None
                    or self.baseline.outcome != "reproduced"
                    or validate_patch_scope(patch, ticket).state != State.TESTING
                    or PatchCandidate.from_diff(patch.attempt, patch.diff).changed_files
                    != (self.workspace.source,)
                ):
                    raise ValueError("unverified candidate")
            with TemporaryDirectory(prefix="repair-check-") as tmp:
                root = Path(tmp).resolve()
                profile = await self._prepare(root, patch, phase)
                suite = _suite_hash(root, profile)
                if phase == "reproduce":
                    self.suite_sha256 = suite
                if suite != self._expected_suite(phase):
                    raise ValueError("changed suite")
                result = await self._execute_suite(root, profile, phase)
                raw = result.stdout + "\n" + result.stderr
                code = result.code
                if result.truncated or _suite_hash(root, profile) != suite:
                    raise ValueError("unreliable test record")
                counts = _results(root)
                outcome = _classify(phase, code, counts, profile)
        except TimeoutError:
            outcome = "timeout"
        except PatchApplyError:
            if phase == "grade":
                suite = self._expected_suite(phase)
                outcome = "apply_failed"
            else:
                outcome = "test_invalid"
        except (OSError, SandboxUnavailableError):
            outcome = "environment_error"
        except (ValueError, KeyError, TypeError):
            outcome = "test_invalid"
        executed = counts.ran - counts.skipped
        failed = len(counts.failures)
        # Never send tracebacks, local paths, exception messages or source to the model.
        details = [
            f"{name.rsplit('.', 1)[-1]}: {kind if kind in set(self.profile.expected_exceptions) | _SETUP else 'error'}"
            for name, kind in counts.failures
            if name in self.profile.required_ids
        ]
        summary = (
            f"{phase} {outcome}, executed={executed}, failed={failed}. "
            + ", ".join(details)
        )
        evidence = TestEvidence(
            patch.sha256,
            executed,
            outcome == "passed",
            self.workspace.base_commit,
            suite,
            phase,
            outcome,
            max(0, executed - failed),
            failed,
            counts.skipped,
            code,
            int((monotonic() - start) * 1000),
            summary[:500],
            None
            if phase == "grade" and self.independent
            else (relative / "tests.log").as_posix(),
            acceptance_profile=profile.name,
            case_ids=counts.case_ids,
        )
        if self.independent and phase == "grade":
            return evidence
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "tests.log").write_text(raw, encoding="utf-8")
        (folder / "tests.json").write_text(
            json.dumps(asdict(evidence), indent=2), encoding="utf-8"
        )
        return evidence
