"""One append-only timeline per run. Replay never invokes the agent."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import TextIO
from uuid import uuid4

from .contracts import RepairTicket, State as S

# Each edge records the outcome of the previous stage, not free-form model text.
_EDGES = {
    S.CREATED: {"start": S.REPRODUCING, "prepare": S.PREPARING},
    S.PREPARING: {"start": S.REPRODUCING},
    S.REPRODUCING: {
        "reproduced": S.REPAIRING,
        "reproduction_unavailable": S.REPAIRING,
        "not_reproduced": S.NOT_REPRODUCED,
        "reproduction_invalid": S.INVALID_EVIDENCE,
    },
    S.REPAIRING: {
        "submitted": S.TESTING,
        "empty_patch": S.REWORKING,
        "repeated_patch": S.REJECTED,
    },
    S.TESTING: {
        "defects": S.REWORKING,
        "tests_passed": S.REVIEWING,
        "tests_failed": S.REWORKING,
        "invalid_tests": S.INVALID_EVIDENCE,
    },
    S.REVIEWING: {
        "approved": S.ACCEPTING,
        "defects": S.REWORKING,
        "unavailable": S.VERIFIER_ERROR,
    },
    S.REWORKING: {"retry": S.REPAIRING, "exhausted": S.REJECTED},
    S.ACCEPTING: {
        "grade_passed": S.READY_FOR_REVIEW,
        "grade_failed": S.REJECTED,
        "invalid_grade": S.INVALID_EVIDENCE,
    },
}
_ABORT = {
    "cancel": S.CANCELLED,
    "timeout": S.TIMEOUT,
    "error": S.INTERNAL_ERROR,
    "policy_denied": S.POLICY_DENIED,
    "environment_error": S.ENVIRONMENT_ERROR,
    "budget_exhausted": S.BUDGET_EXHAUSTED,
}


@dataclass(frozen=True, slots=True)
class RunEvent:
    ticket_id: str
    run_id: str
    base_commit: str
    max_rework_rounds: int
    sequence: int = 1
    state: S = S.CREATED
    reason: str = "created"
    attempt: int = 0
    patch_sha256: str | None = None
    schema_version: int = 1

    @property
    def settled(self) -> bool:
        return self.state not in _EDGES

    def advance(self, reason: str, digest: str | None = None) -> "RunEvent":
        if self.state not in _EDGES:
            raise ValueError("already settled")
        state = (_EDGES[self.state] | _ABORT).get(reason)
        if state is None:
            raise ValueError(f"invalid transition {self.state} / {reason}")
        if reason in ("submitted", "repeated_patch"):
            if not digest or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("missing patch digest")
        elif digest is not None:
            raise ValueError("unexpected patch change")
        attempt = self.attempt + int(state == S.REPAIRING)
        if attempt > self.max_rework_rounds + 1:
            raise ValueError("rework budget exceeded")
        return RunEvent(
            self.ticket_id,
            self.run_id,
            self.base_commit,
            self.max_rework_rounds,
            self.sequence + 1,
            state,
            reason,
            attempt,
            None if state == S.REPAIRING else digest or self.patch_sha256,
        )


class Journal:
    def __init__(
        self,
        ticket: RepairTicket,
        stream: TextIO,
        *,
        run_id: str | None = None,
        report_errors: list[str] | None = None,
        progress: Callable[[RunEvent], None] | None = None,
    ):
        self.stream = stream
        self.progress = progress
        self.report_errors = report_errors
        self.current = RunEvent(
            ticket.ticket_id,
            run_id or uuid4().hex,
            ticket.base_commit,
            ticket.max_rework_rounds,
        )
        self._write(self.current)

    def emit(self, reason: str, digest: str | None = None) -> RunEvent:
        event = self.current.advance(reason, digest)
        try:
            self._write(event)
        except OSError as exc:
            if not event.settled or self.report_errors is None:
                raise
            self.report_errors.append(f"workflow.jsonl: {type(exc).__name__}")
        self.current = event
        return event

    def _write(self, event: RunEvent) -> None:
        self.stream.write(json.dumps(asdict(event)) + "\n")
        self.stream.flush()
        if self.progress:
            try:
                self.progress(event)
            except OSError:
                self.progress = None
                if self.report_errors is not None:
                    self.report_errors.append("progress output unavailable")


def replay(path: Path) -> RunEvent:
    """Validate transitions and return the last recorded state, even if interrupted."""
    last = None
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            data = json.loads(line)
            if last is None:
                last = RunEvent(
                    data["ticket_id"],
                    data["run_id"],
                    data["base_commit"],
                    data["max_rework_rounds"],
                )
            else:
                digest = (
                    data["patch_sha256"]
                    if data["reason"] in ("submitted", "repeated_patch")
                    else None
                )
                last = last.advance(data["reason"], digest)
            if data != asdict(last):
                raise ValueError("inconsistent workflow event")
    if last is None:
        raise ValueError("empty workflow journal")
    return last
