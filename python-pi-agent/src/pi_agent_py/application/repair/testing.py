"""Local execution for the trusted teaching fixture only, not a security sandbox."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Literal
from xml.etree import ElementTree

from ...errors import SandboxUnavailableError
from ..evaluation.docker import run_command
from .contracts import (
    Outcome,
    PatchCandidate,
    Phase,
    RepairTicket,
    ReproductionResult,
    State,
    TestEvidence,
)
from .git_workspace import ParserWorkspace, minimal_environment
from .patch_checks import validate_patch_scope

_TARGET = "test_parser.ParserTests.test_none_input"
_EXPECTED = {"AssertionError", "AttributeError"}
_SETUP = {"ImportError", "ModuleNotFoundError", "SyntaxError", "IndentationError"}


@dataclass(frozen=True)
class _Counts:
    ran: int = 0
    skipped: int = 0
    failures: tuple[tuple[str, str], ...] = ()
    invalid: bool = False


def _results(root: Path, framework: str) -> _Counts:
    if framework == "unittest":
        data = json.loads((root / "result.json").read_text(encoding="utf-8"))
        return _Counts(
            data["ran"],
            data["skipped"],
            tuple((name, kind) for name, kind in data["failures"]),
            data["invalid"],
        )
    cases = ElementTree.parse(root / "result.xml").findall(".//testcase")
    failures = []
    skipped = 0
    for case in cases:
        skipped += int(case.find("skipped") is not None)
        for node in case:
            if node.tag in {"failure", "error"}:
                name = case.get("classname", "") + "." + case.get("name", "")
                kind = node.get("message", "").split(":", 1)[0]
                failures.append((name, kind))
    return _Counts(len(cases), skipped, tuple(failures))


def _classify(phase: Phase, code: int, counts: _Counts) -> Outcome:
    if any(kind in _SETUP or "_FailedTest" in name for name, kind in counts.failures):
        return "environment_error"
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
        if name.removeprefix("tests.") == _TARGET and kind in _EXPECTED:
            return "reproduced"
    return "test_invalid"


def _suite_hash(root: Path, suite: tuple[str, ...]) -> str:
    digest = sha256()
    for name in sorted(suite):
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid test file")
        digest.update(name.encode() + b"\0" + sha256(path.read_bytes()).digest())
    return digest.hexdigest()


class LocalPythonTestRunner:
    """One runner per ticket. Pin the committed suite before applying any patch."""

    def __init__(
        self,
        workspace: ParserWorkspace,
        output: Path,
        *,
        framework: Literal["unittest", "pytest"] = "unittest",
        timeout: int = 30,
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
        self.timeout = timeout
        self.suite_sha256 = ""
        self.baseline: TestEvidence | None = None

    async def reproduce(self, ticket: RepairTicket) -> ReproductionResult:
        self.baseline = await self._run(ticket, PatchCandidate(0, ""), "reproduce")
        return ReproductionResult(self.baseline.outcome)

    async def test(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        return await self._run(ticket, patch, "verify")

    async def grade(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        # The same trusted suite in a fresh tree, not a hidden external grader.
        return await self._run(ticket, patch, "grade")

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
        folder.mkdir(parents=True, exist_ok=True)
        counts = _Counts()
        code = None
        raw = ""
        suite = ""
        outcome: Outcome = "test_invalid"
        try:
            if (
                ticket.base_commit != self.workspace.base_commit
                or ticket.acceptance_profile not in (None, "parser-v1")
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
                await self.workspace.snapshot(root, patch.diff)
                suite = _suite_hash(root, self.workspace.suite)
                if phase == "reproduce":
                    self.suite_sha256 = suite
                if suite != self.suite_sha256:
                    raise ValueError("changed suite")
                env = minimal_environment()
                env.update(
                    TEMP=tmp, TMP=tmp, TMPDIR=tmp, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"
                )
                driver = Path(__file__).resolve().with_name("_local_driver.py")
                result = await run_command(
                    (
                        sys.executable,
                        "-I",
                        "-B",
                        "-X",
                        "utf8",
                        str(driver),
                        str(root),
                        self.framework,
                        phase,
                    ),
                    self.timeout,
                    env=env,
                )
                raw = result.stdout + "\n" + result.stderr
                code = result.code
                if result.truncated or _suite_hash(root, self.workspace.suite) != suite:
                    raise ValueError("unreliable test record")
                counts = _results(root, self.framework)
                outcome = _classify(phase, code, counts)
                if outcome == "passed" and counts.ran != 3:
                    # parser-v1 requires one fix case and two regression cases.
                    outcome = "test_invalid"
        except TimeoutError:
            outcome = "timeout"
        except (OSError, SandboxUnavailableError):
            outcome = "environment_error"
        except (ValueError, KeyError, TypeError, ElementTree.ParseError):
            outcome = "test_invalid"
        executed = counts.ran - counts.skipped
        failed = len(counts.failures)
        # Never send tracebacks, local paths, exception messages or source to the model.
        details = [
            f"{name.rsplit('.', 1)[-1]}: {kind if kind in _EXPECTED | _SETUP else 'error'}"
            for name, kind in counts.failures
            if name.rsplit(".", 1)[-1]
            in {"test_none_input", "test_strip", "test_empty"}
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
            (relative / "tests.log").as_posix(),
        )
        (folder / "tests.log").write_text(raw, encoding="utf-8")
        (folder / "tests.json").write_text(
            json.dumps(asdict(evidence), indent=2), encoding="utf-8"
        )
        return evidence
