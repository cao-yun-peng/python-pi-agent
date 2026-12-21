"""Run-owned files. Required inputs fail closed, reporting errors stay separate."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from uuid import uuid4

from ..supervision.verification import VerifierVerdict
from .contracts import PatchCandidate, RepairTicket, TestEvidence
from .journal import RunEvent


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)


@dataclass
class RepairArtifacts:
    root: Path
    ticket: RepairTicket
    run_id: str
    progress: Callable[[RunEvent], None] | None = None
    usage_summary: Callable[[], dict[str, object]] | None = None
    grade: TestEvidence | None = None
    report_errors: list[str] = field(default_factory=list)

    @classmethod
    def create(
        cls, runs: Path, ticket: RepairTicket, *, flat: bool = False
    ) -> "RepairArtifacts":
        run_id = uuid4().hex
        root = runs if flat else runs / ticket.ticket_id / run_id
        root.mkdir(parents=True, exist_ok=False)
        for name in ("baseline", "builder", "attempts", "final"):
            (root / name).mkdir()
        write_json(root / "ticket.json", asdict(ticket))
        write_json(
            root / "manifest.json",
            {
                "schema_version": 1,
                "ticket_id": ticket.ticket_id,
                "run_id": run_id,
                "base_commit": ticket.base_commit,
                "profile": ticket.acceptance_profile,
                "problem": ticket.problem,
                "criteria": ticket.criteria,
            },
        )
        return cls(root, ticket, run_id)

    def record_patch(self, patch: PatchCandidate) -> None:
        folder = self.root / "attempts" / f"{patch.attempt:02d}"
        folder.mkdir(exist_ok=True)
        with (folder / "patch.diff").open("xb") as stream:
            stream.write(patch.diff.encode("utf-8"))
        write_json(
            folder / "patch.json",
            {
                "attempt": patch.attempt,
                "patch_sha256": patch.sha256,
                "base_commit": self.ticket.base_commit,
                "changed_files": patch.changed_files,
                "additions": patch.additions,
                "deletions": patch.deletions,
            },
        )

    def record_checks(self, patch: PatchCandidate, tests: TestEvidence) -> None:
        path = f"attempts/{patch.attempt:02d}/tests.json"
        if not (self.root / path).exists():
            self.report(path, asdict(tests))

    def record_review(self, patch: PatchCandidate, review: VerifierVerdict) -> None:
        path = f"attempts/{patch.attempt:02d}/review.json"
        if not (self.root / path).exists():
            self.report(
                path,
                {
                    "attempt": patch.attempt,
                    "patch_sha256": patch.sha256,
                    **review.to_dict(),
                    "verification_error": review.verification_error,
                },
            )

    def stage_final(self, patch: PatchCandidate) -> PatchCandidate:
        source = self.root / "attempts" / f"{patch.attempt:02d}" / "patch.diff"
        data = source.read_bytes()
        if data != patch.diff.encode("utf-8"):
            raise ValueError("reviewed patch changed")
        path = self.root / "final" / "patch.diff"
        with path.open("xb") as stream:
            stream.write(data)
        if path.read_bytes() != data:
            raise ValueError("final patch changed")
        return PatchCandidate.from_diff(patch.attempt, data.decode("utf-8"))

    def report(self, relative: str, value: object) -> None:
        try:
            write_json(self.root / relative, value)
        except (OSError, ValueError, TypeError) as exc:
            self.report_errors.append(f"{relative}: {type(exc).__name__}")

    def finish(self, result: RunEvent, used: int | None) -> None:
        if self.grade is not None:
            self.report("final/grade.json", asdict(self.grade))
        self.report(
            "usage.json",
            {
                **(self.usage_summary() if self.usage_summary else {}),
                "model_requests": used,
                "max_model_requests": self.ticket.max_model_requests,
            },
        )
        self.report(
            "final/acceptance.json",
            {
                **asdict(result),
                "accepted": result.reason == "grade_passed",
                "report_errors": list(self.report_errors),
            },
        )
        if self.report_errors:
            self.report("report-errors.json", list(self.report_errors))
