"""Independent final grading for trusted local fixtures and SWE-bench."""

from collections.abc import Mapping
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import TracebackType
from typing import Literal, Self

from ...errors import SandboxUnavailableError
from ..evaluation.batch import OfficialGrader
from ..evaluation.docker import CodingTask, DockerTaskEnvironment
from .contracts import (
    PARSER_V1,
    AcceptanceProfile,
    GradeSpec,
    PatchCandidate,
    Phase,
    RepairTicket,
    State,
    TestEvidence,
)
from .git_workspace import ParserWorkspace, _git
from .patch_checks import validate_patch_scope
from .testing import LocalPythonTestRunner, _suite_hash


class LocalCleanGrader(LocalPythonTestRunner):
    """Public checks use snapshots. Only final grading receives the hidden files."""

    independent = True

    def __init__(
        self,
        workspace: ParserWorkspace,
        output: Path,
        *,
        framework: Literal["unittest", "pytest"] = "unittest",
        timeout: int = 30,
        profile: AcceptanceProfile = PARSER_V1,
        hidden_ids: tuple[str, ...] = (),
        hidden_files: Mapping[str, bytes] | None = None,
    ) -> None:
        super().__init__(
            workspace, output, framework=framework, timeout=timeout, profile=profile
        )
        self._final = replace(
            profile, regression_ids=profile.regression_ids + hidden_ids
        )
        self._hidden = dict(hidden_files or {})
        if set(self._hidden) != set(self._final.files) - set(profile.files) or (
            any(not isinstance(data, bytes) for data in self._hidden.values())
            or any(
                f"tests/{case.split('.')[0]}.py" not in self._hidden
                for case in hidden_ids
            )
        ):
            raise ValueError("hidden cases require distinct trusted test modules")
        self._digest = ""

    @property
    def grade_spec(self) -> GradeSpec:
        return GradeSpec(
            self._digest, self._final.name, tuple(sorted(self._final.required_ids))
        )

    def _expected_suite(self, phase: Phase) -> str:
        return self._digest if phase == "grade" else self.suite_sha256

    async def _prepare(
        self, root: Path, patch: PatchCandidate, phase: Phase
    ) -> AcceptanceProfile:
        if phase != "grade":
            profile = await super()._prepare(root, patch, phase)
            if phase == "reproduce":
                self._digest = _suite_hash(root, self._final, self._hidden)
            return profile

        # Fetch objects only. No local worktree, index, untracked files or hooks.
        await _git(root, "init", "--quiet", "--template=")
        base = self.workspace.base_commit
        await _git(
            root,
            "fetch",
            "--quiet",
            "--no-tags",
            "--depth=1",
            str(self.workspace.root.resolve()),
            base,
        )
        await _git(root, "checkout", "--quiet", "--detach", base)
        if (await _git(root, "rev-parse", "HEAD")).strip() != base:
            raise ValueError("checkout mismatch")
        if _suite_hash(root, self.profile) != self.suite_sha256:
            raise ValueError("public suite changed")
        await _git(
            root,
            "apply",
            "--index",
            "--whitespace=nowarn",
            "-",
            stdin=patch.diff.encode("utf-8"),
        )
        for name, content in self._hidden.items():
            with (root / name).open("xb") as stream:
                stream.write(content)
        return self._final


class DockerRepairEnvironment:
    """An owned Docker task for Builder. Official grading never receives this container."""

    def __init__(
        self, task: CodingTask, environment: DockerTaskEnvironment | None = None
    ) -> None:
        self.task = task
        self.environment = environment or DockerTaskEnvironment()
        self.image_id = ""

    @classmethod
    def for_ticket(cls, ticket: RepairTicket, *, repo: str, image: str) -> Self:
        return cls(
            CodingTask(ticket.ticket_id, repo, ticket.base_commit, ticket.prompt, image)
        )

    async def __aenter__(self) -> Self:
        try:
            self.image_id = await self.environment.start(self.task)
        except TimeoutError:
            raise
        except Exception as exc:
            raise SandboxUnavailableError("Docker startup failed") from exc
        return self

    async def export_patch(self) -> str:
        try:
            return await self.environment.export_patch()
        except TimeoutError:
            raise
        except Exception as exc:
            raise SandboxUnavailableError("Docker export failed") from exc

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            await self.environment.close()
        except Exception as exc:
            if error is not None:
                error.add_note("Docker cleanup failed")
                return
            raise SandboxUnavailableError("Docker cleanup failed") from exc


class SWEbenchGraderAdapter:
    """One official instance is one aggregate check, not a count of unit tests."""

    def __init__(self, task: CodingTask, grader: OfficialGrader, output: Path) -> None:
        self.task = task
        self.grader = grader
        self.output = output
        key = json.dumps(
            [grader.data_sha256, grader.split, task.instance_id, task.base_commit]
        )
        self.grade_spec = GradeSpec(
            sha256(key.encode()).hexdigest(), "swebench", (task.instance_id,)
        )

    async def grade(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        evidence = TestEvidence(
            patch.sha256,
            0,
            False,
            ticket.base_commit,
            self.grade_spec.suite_sha256,
            "grade",
            "test_invalid",
            acceptance_profile="swebench",
        )
        if (
            ticket.base_commit != self.task.base_commit
            or ticket.ticket_id != self.task.instance_id
            or validate_patch_scope(patch, ticket).state != State.TESTING
        ):
            return evidence
        try:
            with TemporaryDirectory(prefix="repair-grade-") as tmp:
                prediction = Path(tmp) / "predictions.jsonl"
                prediction.write_text(
                    json.dumps(
                        {
                            "instance_id": self.task.instance_id,
                            "model_name_or_path": "pi-repair",
                            "model_patch": patch.diff,
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                result = await self.grader.evaluate(
                    self.task, prediction, self.output / "final" / "official"
                )
        except TimeoutError:
            return replace(
                evidence,
                outcome="timeout",
                summary="Official grader timed out",
            )
        except Exception:
            return replace(
                evidence,
                outcome="environment_error",
                summary="Official grader unavailable",
            )
        if result.status == "empty_patch":
            return replace(
                evidence, outcome="apply_failed", summary="No applicable patch"
            )
        if (
            result.status != "graded"
            or result.tests_executed is not True
            or type(result.resolved) is not bool
        ):
            return replace(
                evidence, outcome="environment_error", summary="Missing official result"
            )
        passed = result.resolved
        return replace(
            evidence,
            executed=1,
            passed=passed,
            outcome="passed" if passed else "failed",
            passed_count=int(passed),
            failed_count=int(not passed),
            exit_code=int(not passed),
            case_ids=self.grade_spec.case_ids,
        )
