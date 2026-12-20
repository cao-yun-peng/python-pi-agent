"""Pure offline trajectory alignment and diagnostic metrics; no file or network I/O."""

from __future__ import annotations

from collections.abc import Sequence

from ...domain import AgentEvent, DurableSessionEvent, RecordedModelRequest
from ...storage.transitions import replay_session, validate_session_id
from ..events import EventRedactionPolicy
from ..usage import ModelPrice
from .alignment import _align_turns, _group_requests, _index_observer_events
from .diagnostics import _analyze_turns, _build_compaction_request
from .models import (
    EditFailureReason,
    InspectedCompactionRequest,
    InspectedToolCall,
    InspectedTurn,
    PrefixChangeReason,
    ToolOutcome,
    TrajectoryDiagnostics,
    TrajectoryInspection,
    TurnStatus,
)


def build_trajectory_inspection(
    session_id: str,
    events: Sequence[DurableSessionEvent],
    *,
    requests: Sequence[RecordedModelRequest] = (),
    observer_events: Sequence[AgentEvent] = (),
    redaction: EventRedactionPolicy | None = None,
    price: ModelPrice | None = None,
) -> TrajectoryInspection:
    """Align durable session events, recorded model requests, and observer events."""
    validate_session_id(session_id)
    final_snapshot = replay_session(session_id, events)

    known_runs = {event.run_id for event in events if event.run_id is not None}
    agent_groups, compaction_groups = _group_requests(
        session_id,
        requests,
        known_runs=known_runs,
        has_durable_events=bool(events),
    )
    observer = _index_observer_events(session_id, observer_events)

    raw_turns, compaction_event_count = _align_turns(
        session_id,
        events,
        agent_groups,
    )
    turns, diagnostics = _analyze_turns(
        raw_turns,
        compaction_event_count=compaction_event_count,
        compaction_request_count=len(compaction_groups),
        compaction_groups=compaction_groups,
        observer=observer,
        redaction=redaction,
        price=price,
    )
    compaction_requests = tuple(
        _build_compaction_request(group, observer, redaction=redaction)
        for group in compaction_groups
    )
    return TrajectoryInspection(
        session_id=session_id,
        final_version=final_snapshot.version,
        turns=turns,
        compaction_requests=compaction_requests,
        diagnostics=diagnostics,
    )


__all__ = [
    "EditFailureReason",
    "InspectedCompactionRequest",
    "InspectedToolCall",
    "InspectedTurn",
    "PrefixChangeReason",
    "ToolOutcome",
    "TrajectoryDiagnostics",
    "TrajectoryInspection",
    "TurnStatus",
    "build_trajectory_inspection",
]
