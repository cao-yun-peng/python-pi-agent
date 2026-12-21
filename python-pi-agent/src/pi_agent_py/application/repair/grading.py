"""Independent final grading for trusted local fixtures and SWE-bench."""

from collections.abc import Callable, Mapping
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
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


def _archive_official_details(
    *,
    instance_id: str,
    report_path: str,
    output: Path,
    eval_logs_root: Path,
) -> tuple[str, str | None]:
    """Archive per-test F2P/P2P breakdown from official evaluation logs if present."""
    name = Path(report_path).name if report_path else ""
    prefix = "pi-repair."
    if not (name.startswith(prefix) and name.endswith(".json")):
        return "", None
    run_id = name[len(prefix) : -len(".json")]
    source = eval_logs_root / run_id / "pi-repair" / instance_id / "report.json"
    if not source.is_file():
        return "", None
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
        entry = raw.get(instance_id) if isinstance(raw, dict) else None
        tests_status = entry.get("tests_status") if isinstance(entry, dict) else None
        if not isinstance(entry, dict) or not isinstance(tests_status, dict):
            return "", None
        f2p = tests_status.get("FAIL_TO_PASS", {})
        p2p = tests_status.get("PASS_TO_PASS", {})
        f2p_ok = f2p.get("success", []) if isinstance(f2p, dict) else []
        f2p_fail = f2p.get("failure", []) if isinstance(f2p, dict) else []
        p2p_ok = p2p.get("success", []) if isinstance(p2p, dict) else []
        p2p_fail = p2p.get("failure", []) if isinstance(p2p, dict) else []
        if not all(isinstance(v, list) for v in (f2p_ok, f2p_fail, p2p_ok, p2p_fail)):
            return "", None
        f2p_total = len(f2p_ok) + len(f2p_fail)
        p2p_total = len(p2p_ok) + len(p2p_fail)
        total_ok = len(f2p_ok) + len(p2p_ok)
        total = f2p_total + p2p_total
        archived = {
            "instance_id": instance_id,
            "official_run_id": run_id,
            "patch_successfully_applied": bool(entry.get("patch_successfully_applied")),
            "resolved": bool(entry.get("resolved")),
            "fail_to_pass": {
                "passed": len(f2p_ok),
                "failed": len(f2p_fail),
                "total": f2p_total,
                "success": list(f2p_ok),
                "failure": list(f2p_fail),
            },
            "pass_to_pass": {
                "passed": len(p2p_ok),
                "failed": len(p2p_fail),
                "total": p2p_total,
            },
            "total_passed": total_ok,
            "total_tests": total,
        }
        dest = output / "final" / "official-details.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(archived, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        verdict = "resolved" if entry.get("resolved") else "unresolved"
        summary = (
            f"SWE-bench {verdict}: FAIL_TO_PASS {len(f2p_ok)}/{f2p_total}, "
            f"PASS_TO_PASS {len(p2p_ok)}/{p2p_total} ({total_ok}/{total} tests)"
        )
        return summary, "final/official-details.json"
    except (OSError, ValueError, TypeError):
        return "", None


class SWEbenchGraderAdapter:
    """One official instance is one aggregate check, not a count of unit tests."""

    def __init__(
        self,
        task: CodingTask,
        grader: OfficialGrader,
        output: Path,
        *,
        eval_logs_root: Path = Path("logs/run_evaluation"),
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.task = task
        self.grader = grader
        self.output = output
        self._eval_logs_root = eval_logs_root
        self._clock = clock
        key = json.dumps(
            [grader.data_sha256, grader.split, task.instance_id, task.base_commit]
        )
        self.grade_spec = GradeSpec(
            sha256(key.encode()).hexdigest(), "swebench", (task.instance_id,)
        )

    async def grade(self, ticket: RepairTicket, patch: PatchCandidate) -> TestEvidence:
        started = self._clock()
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
                duration_ms=max(0, round((self._clock() - started) * 1000)),
                summary="Official grader timed out",
            )
        except Exception:
            return replace(
                evidence,
                outcome="environment_error",
                duration_ms=max(0, round((self._clock() - started) * 1000)),
                summary="Official grader unavailable",
            )
        elapsed_ms = max(0, round((self._clock() - started) * 1000))
        if result.status == "empty_patch":
            return replace(
                evidence,
                outcome="apply_failed",
                duration_ms=elapsed_ms,
                summary="No applicable patch",
            )
        if (
            result.status != "graded"
            or result.tests_executed is not True
            or type(result.resolved) is not bool
        ):
            return replace(
                evidence,
                outcome="environment_error",
                duration_ms=elapsed_ms,
                summary="Missing official result",
            )
        passed = result.resolved
        detail_summary, detail_ref = _archive_official_details(
            instance_id=self.task.instance_id,
            report_path=result.report,
            output=self.output,
            eval_logs_root=self._eval_logs_root,
        )
        summary = detail_summary or (
            "SWE-bench resolved (1/1 instance)"
            if passed
            else "SWE-bench unresolved (0/1 instance)"
        )
        return replace(
            evidence,
            executed=1,
            passed=passed,
            outcome="passed" if passed else "failed",
            passed_count=int(passed),
            failed_count=int(not passed),
            exit_code=int(not passed),
            duration_ms=elapsed_ms,
            summary=summary,
            log_ref=detail_ref,
            case_ids=self.grade_spec.case_ids,
        )
