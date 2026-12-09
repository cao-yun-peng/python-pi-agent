"""Pure offline trajectory alignment and diagnostic metrics; no file or network I/O."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Literal, TypeAlias, cast

from .._metadata import _freeze_metadata
from ..domain import (
    AgentEvent,
    DurableSessionEvent,
    JSONObject,
    JSONValue,
    Message,
    ProviderState,
    RecordedModelRequest,
    SessionCompaction,
    TokenUsage,
    ToolCall,
)
from ..errors import SessionReplayError
from ..storage.transitions import replay_session, validate_session_id
from .events import EventRedactionPolicy
from .usage import ModelPrice

TurnStatus: TypeAlias = Literal["committed", "uncommitted_request", "session_only"]
PrefixChangeReason: TypeAlias = Literal[
    "none",
    "initial",
    "compaction",
    "context_window_trim",
    "observation_masking",
    "dynamic_injection",
    "history_mutation",
]
EditFailureReason: TypeAlias = Literal[
    "stale_version",
    "ambiguous_or_missing_match",
    "syntax_error",
    "invalid_arguments_or_path",
    "policy_or_timeout",
    "other",
]
ToolOutcome: TypeAlias = Literal[
    "success",
    "error",
    "timeout",
    "sandbox_timeout",
    "sandbox_error",
    "execution_denied",
    "approval_denied",
    "validation_failed",
    "resolution_failed",
    "recovered",
    "cancelled",
    "unresolved",
]

_DUPLICATE_READ_OVERLAP_THRESHOLD = 0.80
_SAFE_TOKEN_KEYS = frozenset(
    {
        "cached_input_tokens",
        "estimated_tokens",
        "input_tokens",
        "output_tokens",
        "token_budget",
        "token_threshold",
        "total_tokens",
    }
)
_SECRET_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth_token",
        "authorization",
        "client_secret",
        "cookie",
        "credential",
        "credentials",
        "password",
        "passwd",
        "refresh_token",
        "secret",
        "set_cookie",
        "token",
    }
)


def _encode_message_dict(message: Message) -> dict[str, JSONValue]:
    return {
        "role": message.role,
        "content": message.content,
        "thinking": message.thinking,
        "tool_calls": [
            {
                "id": call.id,
                "name": call.name,
                "arguments": dict(call.arguments),
            }
            for call in message.tool_calls
        ],
        "tool_call_id": message.tool_call_id,
        "tool_name": message.tool_name,
        "is_error": message.is_error,
        "structured_content": message.structured_content,
        "provider_state_owners": [state.provider for state in message.provider_state],
    }


def _encode_usage_dict(usage: TokenUsage | None) -> dict[str, JSONValue] | None:
    if usage is None:
        return None
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
        "cached_input_tokens": usage.cached_input_tokens,
    }


@dataclass(frozen=True, slots=True)
class InspectedToolCall:
    """One model-requested tool invocation aligned with durable and live outcomes."""

    call_id: str
    tool_name: str
    arguments: Mapping[str, JSONValue]
    result_content: str | None
    structured_content: JSONValue
    is_error: bool
    outcome: ToolOutcome
    duration_ms: float | None = None
    timed_out: bool = False
    recovered: bool = False
    duplicate_read: bool = False
    post_trim_duplicate_read: bool = False
    duplicate_search: bool = False
    edit_failure_reason: EditFailureReason | None = None
    verify_accepted: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "arguments", _freeze_metadata(self.arguments))

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "call_id": self.call_id,
            "tool_name": self.tool_name,
            "arguments": dict(self.arguments),
            "result_content": self.result_content,
            "structured_content": self.structured_content,
            "is_error": self.is_error,
            "outcome": self.outcome,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "recovered": self.recovered,
            "duplicate_read": self.duplicate_read,
            "post_trim_duplicate_read": self.post_trim_duplicate_read,
            "duplicate_search": self.duplicate_search,
            "edit_failure_reason": self.edit_failure_reason,
            "verify_accepted": self.verify_accepted,
        }


@dataclass(frozen=True, slots=True)
class InspectedCompactionRequest:
    """One recorded compaction model invocation separated from main agent turns."""

    request_id: str
    run_id: str | None
    turn_id: str | None
    request_number: int
    physical_attempts: int
    recorded_request: RecordedModelRequest
    usage: TokenUsage | None = None
    duration_ms: float | None = None

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "request_id": self.request_id,
            "run_id": self.run_id,
            "turn_id": self.turn_id,
            "request_number": self.request_number,
            "physical_attempts": self.physical_attempts,
            "target": {
                "provider": self.recorded_request.target.provider,
                "model": self.recorded_request.target.model,
                "parameters": dict(self.recorded_request.target.parameters),
            },
            "message_count": len(self.recorded_request.messages),
            "usage": _encode_usage_dict(self.usage),
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True, slots=True)
class InspectedTurn:
    """One chronological agent turn joining canonical history, request snapshot, and results."""

    index: int
    run_id: str | None
    turn_id: str | None
    request_number: int
    request_id: str | None
    status: TurnStatus
    canonical_version_before: int
    canonical_messages: tuple[Message, ...] = field(repr=False)
    recorded_request: RecordedModelRequest | None = field(default=None, repr=False)
    omitted_history_count: int = 0
    injected_messages_count: int = 0
    folded_message_count: int = 0
    injected_request_indices: tuple[int, ...] = ()
    omitted_canonical_indices: tuple[int, ...] = ()
    folded_request_indices: tuple[int, ...] = ()
    compaction_before_turn: SessionCompaction | None = None
    shared_prefix_messages: int = 0
    prefix_divergence_index: int | None = None
    prefix_preserved_ratio: float = 1.0
    prefix_changed: bool = False
    prefix_change_reason: PrefixChangeReason = "initial"
    assistant_message: Message | None = None
    assistant_event_id: str | None = None
    finish_reason: str | None = None
    tool_executions: tuple[InspectedToolCall, ...] = ()
    usage: TokenUsage | None = None
    duration_ms: float | None = None
    physical_attempts: int = 1

    def to_dict(self) -> dict[str, JSONValue]:
        request_data: dict[str, JSONValue] | None = None
        if self.recorded_request is not None:
            request_data = {
                "target": {
                    "provider": self.recorded_request.target.provider,
                    "model": self.recorded_request.target.model,
                    "parameters": dict(self.recorded_request.target.parameters),
                },
                "messages": [
                    _encode_message_dict(msg) for msg in self.recorded_request.messages
                ],
                "tools": [tool.name for tool in self.recorded_request.tools],
            }
        compaction_data: dict[str, JSONValue] | None = None
        if self.compaction_before_turn is not None:
            compaction_data = {
                "replace_start": self.compaction_before_turn.replace_start,
                "replaced_message_count": self.compaction_before_turn.replaced_message_count,
                "summary_message": _encode_message_dict(
                    self.compaction_before_turn.summary_message
                ),
            }
        return {
            "index": self.index,
            "run_id": self.run_id,
            "turn_id": self.turn_id,
            "request_number": self.request_number,
            "request_id": self.request_id,
            "status": self.status,
            "canonical_version_before": self.canonical_version_before,
            "canonical_messages": [
                _encode_message_dict(msg) for msg in self.canonical_messages
            ],
            "recorded_request": request_data,
            "omitted_history_count": self.omitted_history_count,
            "injected_messages_count": self.injected_messages_count,
            "folded_message_count": self.folded_message_count,
            "injected_request_indices": list(self.injected_request_indices),
            "omitted_canonical_indices": list(self.omitted_canonical_indices),
            "folded_request_indices": list(self.folded_request_indices),
            "compaction_before_turn": compaction_data,
            "shared_prefix_messages": self.shared_prefix_messages,
            "prefix_divergence_index": self.prefix_divergence_index,
            "prefix_preserved_ratio": self.prefix_preserved_ratio,
            "prefix_changed": self.prefix_changed,
            "prefix_change_reason": self.prefix_change_reason,
            "assistant_message": (
                _encode_message_dict(self.assistant_message)
                if self.assistant_message is not None
                else None
            ),
            "assistant_event_id": self.assistant_event_id,
            "finish_reason": self.finish_reason,
            "tool_executions": [tool.to_dict() for tool in self.tool_executions],
            "usage": _encode_usage_dict(self.usage),
            "duration_ms": self.duration_ms,
            "physical_attempts": self.physical_attempts,
        }


@dataclass(frozen=True, slots=True)
class TrajectoryDiagnostics:
    """Deterministic metrics for single-run diagnosis and multi-arm ablations."""

    total_turns: int
    committed_turns: int
    uncommitted_turns: int
    compaction_events: int
    compaction_requests: int
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    total_tokens: int
    cache_hit_ratio: float
    input_growth_ratio: float | None
    peak_input_tokens: int
    prefix_break_turns: tuple[int, ...]
    prefix_breaks_by_reason: Mapping[str, int]
    total_tool_calls: int
    tool_error_count: int
    duplicate_read_count: int
    post_trim_duplicate_read_count: int
    duplicate_search_count: int
    edit_attempts: int
    edit_failures_by_reason: Mapping[str, int]
    tool_timeout_count: int
    recovered_timeout_count: int
    turns_after_last_edit: int | None
    turns_after_first_accepted_verify: int | None
    prefix_break_recomputed_input_tokens: int = 0
    prefix_break_recomputed_tokens_by_reason: Mapping[str, int] = field(default_factory=dict)
    conservative_cost: float | None = None
    cache_aware_cost: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "prefix_breaks_by_reason",
            _freeze_metadata(dict(self.prefix_breaks_by_reason)),
        )
        object.__setattr__(
            self,
            "prefix_break_recomputed_tokens_by_reason",
            _freeze_metadata(dict(self.prefix_break_recomputed_tokens_by_reason)),
        )
        object.__setattr__(
            self,
            "edit_failures_by_reason",
            _freeze_metadata(dict(self.edit_failures_by_reason)),
        )

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "total_turns": self.total_turns,
            "committed_turns": self.committed_turns,
            "uncommitted_turns": self.uncommitted_turns,
            "compaction_events": self.compaction_events,
            "compaction_requests": self.compaction_requests,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "total_tokens": self.total_tokens,
            "cache_hit_ratio": self.cache_hit_ratio,
            "input_growth_ratio": self.input_growth_ratio,
            "peak_input_tokens": self.peak_input_tokens,
            "prefix_break_turns": list(self.prefix_break_turns),
            "prefix_breaks_by_reason": dict(
                cast(Mapping[str, JSONValue], self.prefix_breaks_by_reason)
            ),
            "prefix_break_recomputed_input_tokens": self.prefix_break_recomputed_input_tokens,
            "prefix_break_recomputed_tokens_by_reason": dict(
                cast(Mapping[str, JSONValue], self.prefix_break_recomputed_tokens_by_reason)
            ),
            "conservative_cost": self.conservative_cost,
            "cache_aware_cost": self.cache_aware_cost,
            "total_tool_calls": self.total_tool_calls,
            "tool_error_count": self.tool_error_count,
            "duplicate_read_count": self.duplicate_read_count,
            "post_trim_duplicate_read_count": self.post_trim_duplicate_read_count,
            "duplicate_search_count": self.duplicate_search_count,
            "edit_attempts": self.edit_attempts,
            "edit_failures_by_reason": dict(
                cast(Mapping[str, JSONValue], self.edit_failures_by_reason)
            ),
            "tool_timeout_count": self.tool_timeout_count,
            "recovered_timeout_count": self.recovered_timeout_count,
            "turns_after_last_edit": self.turns_after_last_edit,
            "turns_after_first_accepted_verify": self.turns_after_first_accepted_verify,
        }


@dataclass(frozen=True, slots=True)
class TrajectoryInspection:
    """Complete immutable offline projection of one session trajectory."""

    session_id: str
    final_version: int
    turns: tuple[InspectedTurn, ...]
    compaction_requests: tuple[InspectedCompactionRequest, ...]
    diagnostics: TrajectoryDiagnostics

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "schema_version": 1,
            "session_id": self.session_id,
            "final_version": self.final_version,
            "diagnostics": self.diagnostics.to_dict(),
            "compaction_requests": [req.to_dict() for req in self.compaction_requests],
            "turns": [turn.to_dict() for turn in self.turns],
        }


@dataclass(frozen=True, slots=True)
class _LogicalRequestGroup:
    request_id: str
    purpose: Literal["agent_turn", "compaction"]
    run_id: str | None
    turn_id: str | None
    request_number: int
    effective_request: RecordedModelRequest
    recorded_attempts: int


@dataclass(frozen=True, slots=True)
class _CommittedTurnDraft:
    run_id: str | None
    turn_id: str | None
    request_number: int
    canonical_version_before: int
    canonical_messages: tuple[Message, ...]
    compaction_before_turn: SessionCompaction | None
    assistant_event: DurableSessionEvent
    tool_events_by_call_id: Mapping[str, DurableSessionEvent]


@dataclass(frozen=True, slots=True)
class _ObserverIndex:
    usage_by_request: Mapping[str, TokenUsage]
    usage_by_turn: Mapping[tuple[str, str], TokenUsage]
    duration_by_request: Mapping[str, float]
    duration_by_turn: Mapping[tuple[str, str], float]
    finish_by_request: Mapping[str, str]
    finish_by_turn: Mapping[tuple[str, str], str]
    attempts_by_request: Mapping[str, int]
    omitted_by_turn: Mapping[tuple[str, str], int]
    tool_outcome_by_call: Mapping[tuple[str | None, str], ToolOutcome]
    tool_duration_by_call: Mapping[tuple[str | None, str], float]


@dataclass(frozen=True, slots=True)
class _ReadRecord:
    turn_index: int
    start_line: int
    end_line: int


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


def _group_requests(
    session_id: str,
    requests: Sequence[RecordedModelRequest],
    *,
    known_runs: set[str],
    has_durable_events: bool,
) -> tuple[tuple[_LogicalRequestGroup, ...], tuple[_LogicalRequestGroup, ...]]:
    by_request_id: dict[str, list[RecordedModelRequest]] = defaultdict(list)
    seen_identities: set[tuple[str, str]] = set()

    for request in requests:
        ctx = request.context
        if ctx.session_id is not None and ctx.session_id != session_id:
            continue
        if ctx.session_id is None and has_durable_events and ctx.run_id not in known_runs:
            continue
        identity = (ctx.request_id, ctx.attempt_id)
        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        by_request_id[ctx.request_id].append(request)

    agent_groups: list[_LogicalRequestGroup] = []
    compaction_groups: list[_LogicalRequestGroup] = []

    for request_id, items in by_request_id.items():
        ordered = sorted(items, key=lambda item: (item.context.attempt, item.context.attempt_id))
        first = ordered[0].context
        for item in ordered[1:]:
            other = item.context
            if (
                other.purpose != first.purpose
                or other.run_id != first.run_id
                or other.turn_id != first.turn_id
                or other.request_number != first.request_number
            ):
                raise SessionReplayError(
                    f"inconsistent context across attempts for request_id {request_id!r}"
                )
        group = _LogicalRequestGroup(
            request_id=request_id,
            purpose=first.purpose,
            run_id=first.run_id,
            turn_id=first.turn_id,
            request_number=first.request_number,
            effective_request=ordered[-1],
            recorded_attempts=len(ordered),
        )
        if first.purpose == "compaction":
            compaction_groups.append(group)
        else:
            agent_groups.append(group)

    compaction_groups.sort(
        key=lambda g: (g.run_id or "", g.request_number, g.request_id)
    )
    return tuple(agent_groups), tuple(compaction_groups)


def _index_observer_events(
    session_id: str,
    observer_events: Sequence[AgentEvent],
) -> _ObserverIndex:
    usage_by_request: dict[str, TokenUsage] = {}
    usage_by_turn: dict[tuple[str, str], TokenUsage] = {}
    duration_by_request: dict[str, float] = {}
    duration_by_turn: dict[tuple[str, str], float] = {}
    finish_by_request: dict[str, str] = {}
    finish_by_turn: dict[tuple[str, str], str] = {}
    attempts_by_request_sets: dict[str, set[str]] = defaultdict(set)
    attempts_by_request_counts: Counter[str] = Counter()
    omitted_by_turn: dict[tuple[str, str], int] = {}
    tool_outcome_by_call: dict[tuple[str | None, str], ToolOutcome] = {}
    tool_duration_by_call: dict[tuple[str | None, str], float] = {}

    for event in observer_events:
        env = event.envelope
        if env.session_id is not None and env.session_id != session_id:
            continue
        payload = event.payload
        req_id = env.request_id or (
            str(payload["request_id"])
            if isinstance(payload.get("request_id"), str) and str(payload["request_id"]).strip()
            else None
        )
        turn_key = (
            (env.run_id, env.turn_id)
            if env.run_id is not None and env.turn_id is not None
            else None
        )

        if event.kind == "model_usage":
            in_tok = payload.get("input_tokens")
            out_tok = payload.get("output_tokens")
            tot_tok = payload.get("total_tokens")
            cached_tok = payload.get("cached_input_tokens")
            if (
                type(in_tok) is int
                and type(out_tok) is int
                and type(tot_tok) is int
                and (cached_tok is None or type(cached_tok) is int)
            ):
                usage = TokenUsage(
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    total_tokens=tot_tok,
                    cached_input_tokens=cached_tok,
                )
                if req_id is not None:
                    usage_by_request[req_id] = usage
                if turn_key is not None:
                    usage_by_turn[turn_key] = usage

        elif event.kind in {"model_request_finished", "model_request_failed", "compaction_completed", "compaction_failed"}:
            dur = env.duration_ms
            if dur is None and isinstance(payload.get("duration_ms"), (int, float)) and not isinstance(payload.get("duration_ms"), bool):
                dur = float(cast(int | float, payload["duration_ms"]))
            if dur is not None:
                if req_id is not None:
                    duration_by_request[req_id] = dur
                if turn_key is not None and event.kind.startswith("model_request_"):
                    duration_by_turn[turn_key] = dur
            finish_reason = payload.get("finish_reason")
            if isinstance(finish_reason, str) and finish_reason:
                if req_id is not None:
                    finish_by_request[req_id] = finish_reason
                if turn_key is not None:
                    finish_by_turn[turn_key] = finish_reason

        elif event.kind == "provider_attempt_started" and req_id is not None:
            if env.attempt_id is not None:
                attempts_by_request_sets[req_id].add(env.attempt_id)
            else:
                attempts_by_request_counts[req_id] += 1

        elif event.kind == "context_prepared" and turn_key is not None:
            omitted = payload.get("omitted_message_count")
            if type(omitted) is int and omitted >= 0:
                omitted_by_turn[turn_key] = omitted

        elif event.kind in {
            "tool_execution_finished",
            "tool_execution_denied",
            "tool_approval_decided",
            "tool_validation_failed",
            "tool_resolution_failed",
        }:
            call_id = payload.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                continue
            key = (env.run_id, call_id)
            if event.kind == "tool_resolution_failed":
                tool_outcome_by_call[key] = "resolution_failed"
            elif event.kind == "tool_validation_failed":
                tool_outcome_by_call[key] = "validation_failed"
            elif event.kind == "tool_approval_decided" and payload.get("approved") is False:
                tool_outcome_by_call[key] = "approval_denied"
            elif event.kind == "tool_execution_denied":
                tool_outcome_by_call[key] = "execution_denied"
            elif event.kind == "tool_execution_finished":
                raw_outcome = payload.get("outcome")
                if raw_outcome in {
                    "success",
                    "error",
                    "timeout",
                    "sandbox_timeout",
                    "sandbox_error",
                    "execution_denied",
                    "cancelled",
                }:
                    tool_outcome_by_call[key] = cast(ToolOutcome, raw_outcome)
                dur = env.duration_ms
                if dur is None and isinstance(payload.get("duration_ms"), (int, float)) and not isinstance(payload.get("duration_ms"), bool):
                    dur = float(cast(int | float, payload["duration_ms"]))
                if dur is not None:
                    tool_duration_by_call[key] = dur

    attempts_by_request: dict[str, int] = {}
    for req_id, attempt_ids in attempts_by_request_sets.items():
        attempts_by_request[req_id] = max(len(attempt_ids), attempts_by_request_counts[req_id])
    for req_id, count in attempts_by_request_counts.items():
        attempts_by_request.setdefault(req_id, count)

    return _ObserverIndex(
        usage_by_request=usage_by_request,
        usage_by_turn=usage_by_turn,
        duration_by_request=duration_by_request,
        duration_by_turn=duration_by_turn,
        finish_by_request=finish_by_request,
        finish_by_turn=finish_by_turn,
        attempts_by_request=attempts_by_request,
        omitted_by_turn=omitted_by_turn,
        tool_outcome_by_call=tool_outcome_by_call,
        tool_duration_by_call=tool_duration_by_call,
    )


def _parse_turn_request_number(turn_id: str | None, fallback: int) -> int:
    if turn_id is not None and ":turn:" in turn_id:
        suffix = turn_id.rpartition(":turn:")[2]
        if suffix.isdigit():
            parsed = int(suffix)
            if parsed > 0:
                return parsed
    return fallback


def _apply_event_to_messages(messages: list[Message], event: DurableSessionEvent) -> None:
    if event.kind == "message_committed":
        assert event.message is not None
        messages.append(event.message)
    elif event.kind == "context_compacted":
        assert event.compaction is not None
        start = event.compaction.replace_start
        end = start + event.compaction.replaced_message_count
        messages[start:end] = [event.compaction.summary_message]
    elif event.kind == "control_delivered":
        assert event.control is not None
        from ..domain import ControlDelivery

        if isinstance(event.control, ControlDelivery):
            messages.append(event.control.message)


@dataclass(slots=True)
class _RawAlignedTurn:
    run_id: str | None
    turn_id: str | None
    request_number: int
    status: TurnStatus
    canonical_version_before: int
    canonical_messages: tuple[Message, ...]
    compaction_before_turn: SessionCompaction | None
    request_group: _LogicalRequestGroup | None
    assistant_event: DurableSessionEvent | None
    tool_events_by_call_id: Mapping[str, DurableSessionEvent]


def _align_turns(
    session_id: str,
    events: Sequence[DurableSessionEvent],
    agent_groups: Sequence[_LogicalRequestGroup],
) -> tuple[list[_RawAlignedTurn], int]:
    del session_id
    groups_by_turn_key: dict[tuple[str, str], list[_LogicalRequestGroup]] = defaultdict(list)
    groups_by_run: dict[str | None, list[_LogicalRequestGroup]] = defaultdict(list)
    for group in agent_groups:
        if group.run_id is not None and group.turn_id is not None:
            groups_by_turn_key[(group.run_id, group.turn_id)].append(group)
        groups_by_run[group.run_id].append(group)

    for bucket in groups_by_turn_key.values():
        bucket.sort(key=lambda g: (g.request_number, g.request_id))
    for bucket in groups_by_run.values():
        bucket.sort(key=lambda g: (g.request_number, g.request_id))

    consumed_request_ids: set[str] = set()
    messages: list[Message] = []
    pending_compaction: SessionCompaction | None = None
    compaction_event_count = 0
    committed_drafts: list[_CommittedTurnDraft] = []
    run_order: list[str | None] = []
    run_end_snapshots: dict[str | None, tuple[int, tuple[Message, ...], SessionCompaction | None]] = {}
    per_run_counter: Counter[str | None] = Counter()

    idx = 0
    total_events = len(events)
    while idx < total_events:
        event = events[idx]
        if event.run_id not in run_end_snapshots and event.run_id not in run_order:
            run_order.append(event.run_id)

        if event.kind == "context_compacted":
            assert event.compaction is not None
            _apply_event_to_messages(messages, event)
            pending_compaction = event.compaction
            compaction_event_count += 1
            run_end_snapshots[event.run_id] = (event.sequence, tuple(messages), pending_compaction)
            idx += 1
            continue

        if event.kind == "message_committed" and event.message is not None and event.message.role == "assistant":
            canonical_before = tuple(messages)
            version_before = event.sequence - 1
            compaction_for_turn = pending_compaction
            pending_compaction = None

            _apply_event_to_messages(messages, event)
            expected_call_ids = {call.id for call in event.message.tool_calls}
            tool_events: dict[str, DurableSessionEvent] = {}

            next_idx = idx + 1
            while next_idx < total_events and expected_call_ids:
                tool_event = events[next_idx]
                tool_msg = tool_event.message
                if (
                    tool_event.kind != "message_committed"
                    or tool_msg is None
                    or tool_msg.role != "tool"
                ):
                    break
                call_id = tool_msg.tool_call_id or ""
                if call_id not in expected_call_ids or call_id in tool_events:
                    break
                tool_events[call_id] = tool_event
                _apply_event_to_messages(messages, tool_event)
                next_idx += 1

            per_run_counter[event.run_id] += 1
            req_num = _parse_turn_request_number(event.turn_id, per_run_counter[event.run_id])
            per_run_counter[event.run_id] = max(per_run_counter[event.run_id], req_num)

            committed_drafts.append(
                _CommittedTurnDraft(
                    run_id=event.run_id,
                    turn_id=event.turn_id,
                    request_number=req_num,
                    canonical_version_before=version_before,
                    canonical_messages=canonical_before,
                    compaction_before_turn=compaction_for_turn,
                    assistant_event=event,
                    tool_events_by_call_id=tool_events,
                )
            )
            run_end_snapshots[event.run_id] = (
                events[next_idx - 1].sequence,
                tuple(messages),
                pending_compaction,
            )
            idx = next_idx
            continue

        _apply_event_to_messages(messages, event)
        run_end_snapshots[event.run_id] = (event.sequence, tuple(messages), pending_compaction)
        idx += 1

    final_version = events[-1].sequence if events else 0
    final_messages = tuple(messages)

    raw_turns: list[_RawAlignedTurn] = []
    drafts_by_run: dict[str | None, list[_CommittedTurnDraft]] = defaultdict(list)
    for draft in committed_drafts:
        drafts_by_run[draft.run_id].append(draft)

    seen_runs_in_output: set[str | None] = set()
    ordered_runs = list(run_order)
    for group in agent_groups:
        if group.run_id not in ordered_runs:
            ordered_runs.append(group.run_id)

    for run_id in ordered_runs:
        if run_id in seen_runs_in_output:
            continue
        seen_runs_in_output.add(run_id)
        run_drafts = drafts_by_run.get(run_id, [])
        run_requests = groups_by_run.get(run_id, [])

        matched_for_draft: list[_LogicalRequestGroup | None] = []
        for draft in run_drafts:
            matched: _LogicalRequestGroup | None = None
            if draft.run_id is not None and draft.turn_id is not None:
                for candidate in groups_by_turn_key.get((draft.run_id, draft.turn_id), ()):
                    if candidate.request_id not in consumed_request_ids:
                        matched = candidate
                        break
            if matched is None:
                for candidate in run_requests:
                    if (
                        candidate.request_id not in consumed_request_ids
                        and candidate.request_number == draft.request_number
                    ):
                        matched = candidate
                        break
            if matched is not None:
                consumed_request_ids.add(matched.request_id)
            matched_for_draft.append(matched)

        unmatched_run_requests = [
            req for req in run_requests if req.request_id not in consumed_request_ids
        ]
        unmatched_ptr = 0

        for draft, matched in zip(run_drafts, matched_for_draft, strict=True):
            while (
                unmatched_ptr < len(unmatched_run_requests)
                and unmatched_run_requests[unmatched_ptr].request_number < draft.request_number
            ):
                orphan = unmatched_run_requests[unmatched_ptr]
                consumed_request_ids.add(orphan.request_id)
                raw_turns.append(
                    _RawAlignedTurn(
                        run_id=orphan.run_id,
                        turn_id=orphan.turn_id,
                        request_number=orphan.request_number,
                        status="uncommitted_request",
                        canonical_version_before=draft.canonical_version_before,
                        canonical_messages=draft.canonical_messages,
                        compaction_before_turn=None,
                        request_group=orphan,
                        assistant_event=None,
                        tool_events_by_call_id={},
                    )
                )
                unmatched_ptr += 1

            raw_turns.append(
                _RawAlignedTurn(
                    run_id=draft.run_id,
                    turn_id=draft.turn_id,
                    request_number=draft.request_number,
                    status="committed" if matched is not None else "session_only",
                    canonical_version_before=draft.canonical_version_before,
                    canonical_messages=draft.canonical_messages,
                    compaction_before_turn=draft.compaction_before_turn,
                    request_group=matched,
                    assistant_event=draft.assistant_event,
                    tool_events_by_call_id=draft.tool_events_by_call_id,
                )
            )

        end_version, end_messages, end_compaction = run_end_snapshots.get(
            run_id,
            (final_version, final_messages, pending_compaction),
        )
        first_trailing = True
        while unmatched_ptr < len(unmatched_run_requests):
            orphan = unmatched_run_requests[unmatched_ptr]
            consumed_request_ids.add(orphan.request_id)
            raw_turns.append(
                _RawAlignedTurn(
                    run_id=orphan.run_id,
                    turn_id=orphan.turn_id,
                    request_number=orphan.request_number,
                    status="uncommitted_request",
                    canonical_version_before=end_version,
                    canonical_messages=end_messages,
                    compaction_before_turn=end_compaction if first_trailing else None,
                    request_group=orphan,
                    assistant_event=None,
                    tool_events_by_call_id={},
                )
            )
            first_trailing = False
            unmatched_ptr += 1

    return raw_turns, compaction_event_count


def _message_key(message: Message) -> tuple[object, ...]:
    """Compare model-visible message equality across canonical and request snapshots."""
    calls_key = tuple(
        (call.id, call.name, _freeze_json_key(call.arguments))
        for call in message.tool_calls
    )
    return (
        message.role,
        message.content,
        message.thinking,
        calls_key,
        message.tool_call_id,
        message.tool_name,
        message.is_error,
    )


def _freeze_json_key(value: JSONValue) -> object:
    if isinstance(value, dict):
        return tuple((k, _freeze_json_key(value[k])) for k in sorted(value))
    if isinstance(value, list):
        return tuple(_freeze_json_key(item) for item in value)
    return value


def _is_folded_observation(original: Message, candidate: Message) -> bool:
    """Detect in-place folding of a tool observation into an elided placeholder."""
    return (
        original.role == "tool"
        and _message_key_without_content(original) == _message_key_without_content(candidate)
        and candidate.content != original.content
        and candidate.content.startswith("[elided observation]")
    )


def _align_message_subsequence(
    canonical: Sequence[Message],
    request_messages: Sequence[Message],
) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    """Return omitted canonical indices, injected request indices, and folded request indices."""
    c_keys = [_message_key(m) for m in canonical]
    r_keys = [_message_key(m) for m in request_messages]
    if c_keys == r_keys:
        return (), (), ()

    n, m = len(c_keys), len(r_keys)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        row = dp[i]
        next_row = dp[i + 1]
        c_val = c_keys[i]
        for j in range(m - 1, -1, -1):
            if c_val == r_keys[j]:
                row[j] = 1 + next_row[j + 1]
            else:
                a = next_row[j]
                b = row[j + 1]
                row[j] = a if a >= b else b

    anchors: list[tuple[int, int]] = [(-1, -1)]
    i, j = 0, 0
    while i < n and j < m:
        if c_keys[i] == r_keys[j]:
            anchors.append((i, j))
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    anchors.append((n, m))

    omitted_canonical: list[int] = []
    injected_request: list[int] = []
    folded_request: list[int] = []
    for (c_prev, r_prev), (c_next, r_next) in zip(anchors, anchors[1:], strict=False):
        r_cursor = r_prev + 1
        for c_idx in range(c_prev + 1, c_next):
            matched_r: int | None = None
            for r_idx in range(r_cursor, r_next):
                if _is_folded_observation(canonical[c_idx], request_messages[r_idx]):
                    matched_r = r_idx
                    break
            if matched_r is not None:
                injected_request.extend(range(r_cursor, matched_r))
                folded_request.append(matched_r)
                r_cursor = matched_r + 1
            else:
                omitted_canonical.append(c_idx)
        injected_request.extend(range(r_cursor, r_next))

    return tuple(omitted_canonical), tuple(injected_request), tuple(folded_request)


def _message_key_without_content(message: Message) -> tuple[object, ...]:
    calls_key = tuple(
        (call.id, call.name, _freeze_json_key(call.arguments))
        for call in message.tool_calls
    )
    return (
        message.role,
        message.thinking,
        calls_key,
        message.tool_call_id,
        message.tool_name,
        message.is_error,
    )


def _is_tail_decoration(
    canonical: Sequence[Message],
    request: Sequence[Message],
    omitted_canonical: tuple[int, ...],
    injected_request: tuple[int, ...],
) -> bool:
    """Detect an in-place suffix appended to the final user/tool message.

    Budget reminders are folded into the last message instead of inserting a
    new system turn. Such a projection differs from canonical only at the last
    index (excluding any earlier folded observations), with the canonical
    content as a strict prefix, so it is decoration, not history trimming.
    """
    if not canonical or not request:
        return False
    last_c = len(canonical) - 1
    last_r = len(request) - 1
    if omitted_canonical != (last_c,) or injected_request != (last_r,):
        return False
    original, decorated = canonical[last_c], request[last_r]
    if original.role not in {"user", "tool"}:
        return False
    if _message_key_without_content(original) != _message_key_without_content(decorated):
        return False
    return len(decorated.content) > len(original.content) and decorated.content.startswith(
        original.content
    )


def _normalize_tool_path(raw_path: object) -> str | None:
    if not isinstance(raw_path, str):
        return None
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        return None
    if cleaned.startswith("/testbed/"):
        cleaned = cleaned.removeprefix("/testbed/")
    elif cleaned.startswith("/workspace/"):
        cleaned = cleaned.removeprefix("/workspace/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return "."
    return PurePosixPath(cleaned).as_posix()


def _extract_read_range(
    arguments: Mapping[str, JSONValue],
    structured_content: JSONValue,
) -> tuple[str, int, int] | None:
    path = _normalize_tool_path(arguments.get("path"))
    if path is None and isinstance(structured_content, dict):
        path = _normalize_tool_path(structured_content.get("path"))
    if path is None:
        return None

    if isinstance(structured_content, dict):
        offset = structured_content.get("offset")
        returned = structured_content.get("returned_lines")
        if type(offset) is int and offset >= 1 and type(returned) is int and returned >= 1:
            return path, offset, offset + returned - 1

    start_arg = arguments.get("start_line")
    end_arg = arguments.get("end_line")
    if start_arg is not None or end_arg is not None:
        start = start_arg if type(start_arg) is int and start_arg >= 1 else 1
        end = end_arg if type(end_arg) is int and end_arg >= start else max(start, 160)
        if isinstance(structured_content, dict):
            total = structured_content.get("total_lines")
            if type(total) is int and total >= 1:
                end = max(start, min(end, total))
        return path, start, end

    offset_arg = arguments.get("offset")
    limit_arg = arguments.get("limit")
    start = offset_arg if type(offset_arg) is int and offset_arg >= 1 else 1
    limit = limit_arg if type(limit_arg) is int and limit_arg >= 1 else 200
    return path, start, start + limit - 1


def _read_overlap_ratio(
    previous: _ReadRecord,
    start_line: int,
    end_line: int,
) -> float:
    requested_len = max(1, end_line - start_line + 1)
    overlap = max(0, min(previous.end_line, end_line) - max(previous.start_line, start_line) + 1)
    return overlap / requested_len


def _classify_edit_failure(
    content: str | None,
    structured: JSONValue,
    outcome: ToolOutcome,
) -> EditFailureReason:
    if outcome in {
        "timeout",
        "sandbox_timeout",
        "execution_denied",
        "approval_denied",
        "recovered",
        "unresolved",
    }:
        return "policy_or_timeout"

    code = ""
    details = ""
    if isinstance(structured, dict):
        if isinstance(structured.get("code"), str):
            code = str(structured["code"]).lower()
        if isinstance(structured.get("details"), str):
            details = str(structured["details"])
        if isinstance(structured.get("error"), str):
            details = f"{structured['error']}: {details}"
    combined = f"{details}\n{content or ''}"
    lower = combined.lower()

    if (
        code in {"outcome_unknown", "permission_denied"}
        or "exceeded its timeout" in lower
        or "timed out" in lower
        or "denied by the approval" in lower
        or "blocked by the execution" in lower
    ):
        return "policy_or_timeout"
    if (
        code in {"conflict", "version_conflict", "stale_version"}
        or "stale file version" in lower
        or "version conflict" in lower
    ):
        return "stale_version"
    if "syntaxerror" in lower:
        return "syntax_error"
    if (
        code in {"ambiguous_match", "no_match"}
        or "old_text must match exactly once" in lower
        or "occur exactly once" in lower
        or "old_text was not found" in lower
    ):
        return "ambiguous_or_missing_match"
    if (
        outcome == "validation_failed"
        or code in {"not_found", "not_file", "not_a_file", "invalid_path", "file_not_found", "symlink"}
        or "tool arguments are invalid" in lower
        or "invalid edit request" in lower
        or "path must resolve to a workspace file" in lower
        or "path must be relative" in lower
    ):
        return "invalid_arguments_or_path"
    return "other"


def _infer_tool_outcome(
    tool_event: DurableSessionEvent | None,
    observed_outcome: ToolOutcome | None,
) -> tuple[ToolOutcome, bool, bool]:
    """Return (outcome, timed_out, recovered)."""
    if tool_event is None or tool_event.message is None:
        if observed_outcome is not None:
            timed_out = observed_outcome in {"timeout", "sandbox_timeout"}
            return observed_outcome, timed_out, False
        return "unresolved", False, False

    msg = tool_event.message
    recovered = tool_event.provenance.source == "recovery"
    if recovered:
        return "recovered", False, True

    structured = msg.structured_content
    struct_timed_out = (
        isinstance(structured, dict)
        and (structured.get("timed_out") is True or structured.get("status") == "timeout")
    )
    text_lower = msg.content.lower()
    text_timed_out = (
        "tool execution exceeded its timeout" in text_lower
        or "sandbox execution timed out" in text_lower
    )
    if observed_outcome in {"timeout", "sandbox_timeout"} or struct_timed_out or text_timed_out:
        final_outcome: ToolOutcome = (
            observed_outcome
            if observed_outcome in {"timeout", "sandbox_timeout"}
            else "timeout"
        )
        return final_outcome, True, False

    if observed_outcome is not None:
        return observed_outcome, False, False

    if not msg.is_error:
        return "success", False, False
    if "denied by the approval policy" in text_lower:
        return "approval_denied", False, False
    if "blocked by the execution policy" in text_lower:
        return "execution_denied", False, False
    if "tool arguments are invalid" in text_lower:
        return "validation_failed", False, False
    if "is not available." in text_lower and text_lower.startswith('tool "'):
        return "resolution_failed", False, False
    return "error", False, False


def _analyze_turns(
    raw_turns: Sequence[_RawAlignedTurn],
    *,
    compaction_event_count: int,
    compaction_request_count: int,
    compaction_groups: Sequence[_LogicalRequestGroup],
    observer: _ObserverIndex,
    redaction: EventRedactionPolicy | None = None,
    price: ModelPrice | None = None,
) -> tuple[tuple[InspectedTurn, ...], TrajectoryDiagnostics]:
    prev_request_messages: tuple[Message, ...] | None = None
    prev_injected_set: frozenset[int] = frozenset()
    prev_folded_set: frozenset[int] = frozenset()
    prev_omitted_count = 0
    latest_trim_turn_index = 0

    seen_reads: dict[str, list[_ReadRecord]] = defaultdict(list)
    seen_searches: set[tuple[str, str, str]] = set()

    inspected_turns: list[InspectedTurn] = []
    prefix_break_turns: list[int] = []
    prefix_breaks_by_reason: Counter[str] = Counter()
    prefix_break_recomputed_input_tokens = 0
    prefix_break_recomputed_tokens_by_reason: Counter[str] = Counter()
    edit_failures_by_reason: Counter[str] = Counter()
    total_conservative_cost = Decimal(0)
    total_cache_aware_cost = Decimal(0)
    priced_usage_count = 0

    committed_turns = 0
    uncommitted_turns = 0
    total_tool_calls = 0
    tool_error_count = 0
    duplicate_read_count = 0
    post_trim_duplicate_read_count = 0
    duplicate_search_count = 0
    edit_attempts = 0
    tool_timeout_count = 0
    timeout_turn_indices: list[int] = []
    last_successful_edit_turn: int | None = None
    first_accepted_verify_turn: int | None = None

    turn_input_tokens_series: list[int] = []
    total_input_tokens = 0
    total_output_tokens = 0
    total_cached_input_tokens = 0
    total_reported_tokens = 0

    for offset_idx, raw in enumerate(raw_turns):
        turn_index = offset_idx + 1
        if raw.status == "uncommitted_request":
            uncommitted_turns += 1
        else:
            committed_turns += 1

        req_group = raw.request_group
        recorded_req = req_group.effective_request if req_group is not None else None
        req_id = req_group.request_id if req_group is not None else None
        turn_key = (
            (raw.run_id, raw.turn_id)
            if raw.run_id is not None and raw.turn_id is not None
            else None
        )

        if recorded_req is not None:
            omitted_c, injected_r, folded_r = _align_message_subsequence(
                raw.canonical_messages,
                recorded_req.messages,
            )
            tail_decorated = _is_tail_decoration(
                raw.canonical_messages, recorded_req.messages, omitted_c, injected_r
            )
            obs_omitted = observer.omitted_by_turn.get(turn_key, 0) if turn_key is not None else 0
            omitted_count = 0 if tail_decorated else max(len(omitted_c), obs_omitted)
            injected_count = len(injected_r)
            folded_count = len(folded_r)
            injected_set = frozenset(injected_r)
            folded_set = frozenset(folded_r)
            curr_msgs = recorded_req.messages

            if prev_request_messages is None:
                shared_prefix = len(curr_msgs)
                divergence_idx: int | None = None
                preserved_ratio = 1.0
                prefix_changed = False
                prefix_reason: PrefixChangeReason = "initial"
            else:
                prev_len = len(prev_request_messages)
                limit = min(prev_len, len(curr_msgs))
                shared = 0
                while shared < limit and _message_key(prev_request_messages[shared]) == _message_key(curr_msgs[shared]):
                    shared += 1
                shared_prefix = shared
                preserved_ratio = (shared / prev_len) if prev_len > 0 else 1.0
                if shared == prev_len:
                    divergence_idx = None
                    prefix_changed = False
                    prefix_reason = "none"
                else:
                    divergence_idx = shared
                    prefix_changed = True
                    if raw.compaction_before_turn is not None:
                        prefix_reason = "compaction"
                    elif (shared < len(curr_msgs) and shared in injected_set) or (shared in prev_injected_set):
                        prefix_reason = "dynamic_injection"
                    elif (
                        shared < len(curr_msgs)
                        and (shared in folded_set or shared in prev_folded_set)
                        and _message_key_without_content(prev_request_messages[shared])
                        == _message_key_without_content(curr_msgs[shared])
                    ):
                        prefix_reason = "observation_masking"
                    elif omitted_count > prev_omitted_count or (
                        omitted_count > 0 and any(c_idx <= shared for c_idx in omitted_c)
                    ):
                        prefix_reason = "context_window_trim"
                    else:
                        prefix_reason = "history_mutation"

            prev_request_messages = curr_msgs
            prev_injected_set = injected_set
            prev_folded_set = folded_set
        else:
            omitted_c = ()
            injected_r = ()
            folded_r = ()
            tail_decorated = False
            omitted_count = observer.omitted_by_turn.get(turn_key, 0) if turn_key is not None else 0
            injected_count = 0
            folded_count = 0
            shared_prefix = 0
            divergence_idx = None
            preserved_ratio = 1.0
            if raw.compaction_before_turn is not None and turn_index > 1:
                prefix_changed = True
                prefix_reason = "compaction"
            elif turn_index > 1 and omitted_count > prev_omitted_count:
                prefix_changed = True
                prefix_reason = "context_window_trim"
            else:
                prefix_changed = False
                prefix_reason = "initial" if turn_index == 1 else "none"

        if raw.compaction_before_turn is not None or (
            not tail_decorated and omitted_count > prev_omitted_count
        ):
            latest_trim_turn_index = turn_index
        prev_omitted_count = omitted_count

        if prefix_changed:
            prefix_break_turns.append(turn_index)
            prefix_breaks_by_reason[prefix_reason] += 1

        usage = (
            observer.usage_by_request.get(req_id)
            if req_id is not None and req_id in observer.usage_by_request
            else (observer.usage_by_turn.get(turn_key) if turn_key is not None else None)
        )
        if usage is not None:
            turn_input_tokens_series.append(usage.input_tokens)
            total_input_tokens += usage.input_tokens
            total_output_tokens += usage.output_tokens
            total_cached_input_tokens += usage.cached_input_tokens or 0
            total_reported_tokens += usage.total_tokens
            if prefix_changed:
                recomputed = max(0, usage.input_tokens - (usage.cached_input_tokens or 0))
                prefix_break_recomputed_input_tokens += recomputed
                prefix_break_recomputed_tokens_by_reason[prefix_reason] += recomputed
            if price is not None:
                dual = price.estimate_dual(usage)
                total_conservative_cost += dual.conservative
                total_cache_aware_cost += dual.cache_aware
                priced_usage_count += 1

        duration_ms = (
            observer.duration_by_request.get(req_id)
            if req_id is not None and req_id in observer.duration_by_request
            else (observer.duration_by_turn.get(turn_key) if turn_key is not None else None)
        )
        finish_reason = (
            observer.finish_by_request.get(req_id)
            if req_id is not None and req_id in observer.finish_by_request
            else (observer.finish_by_turn.get(turn_key) if turn_key is not None else None)
        )
        assistant_msg = raw.assistant_event.message if raw.assistant_event is not None else None
        if finish_reason is None and assistant_msg is not None:
            finish_reason = "tool_calls" if assistant_msg.tool_calls else "stop"

        observed_attempts = observer.attempts_by_request.get(req_id, 0) if req_id is not None else 0
        recorded_attempts = req_group.recorded_attempts if req_group is not None else (1 if assistant_msg is not None else 0)
        physical_attempts = max(recorded_attempts, observed_attempts, 1)

        inspected_calls: list[InspectedToolCall] = []
        turn_had_timeout = False
        if assistant_msg is not None:
            for call in assistant_msg.tool_calls:
                total_tool_calls += 1
                tool_event = raw.tool_events_by_call_id.get(call.id)
                obs_key = (raw.run_id, call.id)
                obs_outcome = observer.tool_outcome_by_call.get(obs_key)
                if obs_outcome is None and raw.run_id is not None:
                    obs_outcome = observer.tool_outcome_by_call.get((None, call.id))
                tool_dur = observer.tool_duration_by_call.get(obs_key)
                if tool_dur is None and raw.run_id is not None:
                    tool_dur = observer.tool_duration_by_call.get((None, call.id))

                outcome, timed_out, recovered = _infer_tool_outcome(tool_event, obs_outcome)
                tool_msg = tool_event.message if tool_event is not None else None
                is_error = True if tool_msg is None else tool_msg.is_error
                result_content = tool_msg.content if tool_msg is not None else None
                structured_content = tool_msg.structured_content if tool_msg is not None else None

                if is_error:
                    tool_error_count += 1
                if timed_out:
                    tool_timeout_count += 1
                    turn_had_timeout = True

                is_dup_read = False
                is_post_trim_dup_read = False
                is_dup_search = False
                edit_failure: EditFailureReason | None = None
                verify_accepted: bool | None = None

                if call.name == "read" and not is_error:
                    extracted = _extract_read_range(call.arguments, structured_content)
                    if extracted is not None:
                        norm_path, start_line, end_line = extracted
                        prior_records = seen_reads[norm_path]
                        overlapping = [
                            rec
                            for rec in prior_records
                            if _read_overlap_ratio(rec, start_line, end_line) >= _DUPLICATE_READ_OVERLAP_THRESHOLD
                        ]
                        if overlapping:
                            is_dup_read = True
                            duplicate_read_count += 1
                            if any(rec.turn_index < latest_trim_turn_index for rec in overlapping):
                                is_post_trim_dup_read = True
                                post_trim_duplicate_read_count += 1
                        prior_records.append(_ReadRecord(turn_index, start_line, end_line))

                elif call.name in {"grep", "find"} and not is_error:
                    norm_path = _normalize_tool_path(call.arguments.get("path")) or "."
                    pattern = call.arguments.get("pattern")
                    if isinstance(pattern, str) and pattern:
                        search_key = (call.name, norm_path, pattern)
                        if search_key in seen_searches:
                            is_dup_search = True
                            duplicate_search_count += 1
                        else:
                            seen_searches.add(search_key)

                elif call.name == "edit":
                    edit_attempts += 1
                    if is_error:
                        edit_failure = _classify_edit_failure(result_content, structured_content, outcome)
                        edit_failures_by_reason[edit_failure] += 1
                    else:
                        last_successful_edit_turn = turn_index
                        mut_path = _normalize_tool_path(call.arguments.get("path"))
                        if mut_path is not None:
                            seen_reads.pop(mut_path, None)
                        seen_searches.clear()

                elif call.name == "write" and not is_error:
                    last_successful_edit_turn = turn_index
                    mut_path = _normalize_tool_path(call.arguments.get("path"))
                    if mut_path is not None:
                        seen_reads.pop(mut_path, None)
                    seen_searches.clear()

                elif call.name == "verify":
                    if isinstance(structured_content, dict) and isinstance(structured_content.get("accepted"), bool):
                        verify_accepted = bool(structured_content["accepted"])
                    else:
                        verify_accepted = not is_error
                    if verify_accepted and first_accepted_verify_turn is None:
                        first_accepted_verify_turn = turn_index

                redacted_args = (
                    _redact_mapping(call.arguments, redaction)
                    if redaction is not None
                    else call.arguments
                )
                redacted_result = (
                    redaction.replacement
                    if redaction is not None and redaction.redact_message_content and result_content is not None
                    else result_content
                )
                redacted_structured = (
                    _redact_structured_value(structured_content, redaction)
                    if redaction is not None
                    else structured_content
                )

                inspected_calls.append(
                    InspectedToolCall(
                        call_id=call.id,
                        tool_name=call.name,
                        arguments=redacted_args,
                        result_content=redacted_result,
                        structured_content=redacted_structured,
                        is_error=is_error,
                        outcome=outcome,
                        duration_ms=tool_dur,
                        timed_out=timed_out,
                        recovered=recovered,
                        duplicate_read=is_dup_read,
                        post_trim_duplicate_read=is_post_trim_dup_read,
                        duplicate_search=is_dup_search,
                        edit_failure_reason=edit_failure,
                        verify_accepted=verify_accepted,
                    )
                )

        if turn_had_timeout:
            timeout_turn_indices.append(turn_index)

        out_canonical = (
            tuple(_redact_message(m, redaction) for m in raw.canonical_messages)
            if redaction is not None
            else raw.canonical_messages
        )
        out_request = (
            _redact_recorded_request(recorded_req, redaction)
            if redaction is not None and recorded_req is not None
            else recorded_req
        )
        out_compaction: SessionCompaction | None = raw.compaction_before_turn
        if redaction is not None and raw.compaction_before_turn is not None:
            redacted_summary = _redact_message(
                raw.compaction_before_turn.summary_message,
                redaction,
            )
            if not redacted_summary.content.strip():
                redacted_summary = replace(redacted_summary, content="<redacted>")
            out_compaction = SessionCompaction(
                replace_start=raw.compaction_before_turn.replace_start,
                replaced_message_count=raw.compaction_before_turn.replaced_message_count,
                summary_message=redacted_summary,
            )
        out_assistant = (
            _redact_message(assistant_msg, redaction)
            if redaction is not None and assistant_msg is not None
            else assistant_msg
        )

        inspected_turns.append(
            InspectedTurn(
                index=turn_index,
                run_id=raw.run_id,
                turn_id=raw.turn_id,
                request_number=raw.request_number,
                request_id=req_id,
                status=raw.status,
                canonical_version_before=raw.canonical_version_before,
                canonical_messages=out_canonical,
                recorded_request=out_request,
                omitted_history_count=omitted_count,
                injected_messages_count=injected_count,
                folded_message_count=folded_count,
                injected_request_indices=injected_r,
                omitted_canonical_indices=omitted_c,
                folded_request_indices=folded_r,
                compaction_before_turn=out_compaction,
                shared_prefix_messages=shared_prefix,
                prefix_divergence_index=divergence_idx,
                prefix_preserved_ratio=preserved_ratio,
                prefix_changed=prefix_changed,
                prefix_change_reason=prefix_reason,
                assistant_message=out_assistant,
                assistant_event_id=(
                    raw.assistant_event.event_id if raw.assistant_event is not None else None
                ),
                finish_reason=finish_reason,
                tool_executions=tuple(inspected_calls),
                usage=usage,
                duration_ms=duration_ms,
                physical_attempts=physical_attempts,
            )
        )

    for comp_group in compaction_groups:
        comp_usage = observer.usage_by_request.get(comp_group.request_id)
        if comp_usage is not None:
            total_input_tokens += comp_usage.input_tokens
            total_output_tokens += comp_usage.output_tokens
            total_cached_input_tokens += comp_usage.cached_input_tokens or 0
            total_reported_tokens += comp_usage.total_tokens
            if price is not None:
                dual = price.estimate_dual(comp_usage)
                total_conservative_cost += dual.conservative
                total_cache_aware_cost += dual.cache_aware
                priced_usage_count += 1

    total_turns = len(inspected_turns)
    last_committed_turn_index = max(
        (t.index for t in inspected_turns if t.status != "uncommitted_request"),
        default=0,
    )
    recovered_timeout_count = sum(
        1 for idx in timeout_turn_indices if idx < last_committed_turn_index
    )

    cache_hit_ratio = (
        total_cached_input_tokens / total_input_tokens
        if total_input_tokens > 0
        else 0.0
    )
    peak_input_tokens = max(turn_input_tokens_series, default=0)
    input_growth_ratio = (
        turn_input_tokens_series[-1] / turn_input_tokens_series[0]
        if len(turn_input_tokens_series) >= 2 and turn_input_tokens_series[0] > 0
        else None
    )

    turns_after_last_edit = (
        total_turns - last_successful_edit_turn
        if last_successful_edit_turn is not None
        else None
    )
    turns_after_first_accepted_verify = (
        total_turns - first_accepted_verify_turn
        if first_accepted_verify_turn is not None
        else None
    )

    diagnostics = TrajectoryDiagnostics(
        total_turns=total_turns,
        committed_turns=committed_turns,
        uncommitted_turns=uncommitted_turns,
        compaction_events=compaction_event_count,
        compaction_requests=compaction_request_count,
        input_tokens=total_input_tokens,
        output_tokens=total_output_tokens,
        cached_input_tokens=total_cached_input_tokens,
        total_tokens=total_reported_tokens,
        cache_hit_ratio=cache_hit_ratio,
        input_growth_ratio=input_growth_ratio,
        peak_input_tokens=peak_input_tokens,
        prefix_break_turns=tuple(prefix_break_turns),
        prefix_breaks_by_reason=dict(sorted(prefix_breaks_by_reason.items())),
        prefix_break_recomputed_input_tokens=prefix_break_recomputed_input_tokens,
        prefix_break_recomputed_tokens_by_reason=dict(
            sorted(prefix_break_recomputed_tokens_by_reason.items())
        ),
        conservative_cost=(
            round(float(total_conservative_cost), 6) if priced_usage_count > 0 else None
        ),
        cache_aware_cost=(
            round(float(total_cache_aware_cost), 6) if priced_usage_count > 0 else None
        ),
        total_tool_calls=total_tool_calls,
        tool_error_count=tool_error_count,
        duplicate_read_count=duplicate_read_count,
        post_trim_duplicate_read_count=post_trim_duplicate_read_count,
        duplicate_search_count=duplicate_search_count,
        edit_attempts=edit_attempts,
        edit_failures_by_reason=dict(sorted(edit_failures_by_reason.items())),
        tool_timeout_count=tool_timeout_count,
        recovered_timeout_count=recovered_timeout_count,
        turns_after_last_edit=turns_after_last_edit,
        turns_after_first_accepted_verify=turns_after_first_accepted_verify,
    )
    return tuple(inspected_turns), diagnostics


def _build_compaction_request(
    group: _LogicalRequestGroup,
    observer: _ObserverIndex,
    *,
    redaction: EventRedactionPolicy | None = None,
) -> InspectedCompactionRequest:
    req_id = group.request_id
    observed_attempts = observer.attempts_by_request.get(req_id, 0)
    physical_attempts = max(group.recorded_attempts, observed_attempts, 1)
    recorded = (
        _redact_recorded_request(group.effective_request, redaction)
        if redaction is not None
        else group.effective_request
    )
    return InspectedCompactionRequest(
        request_id=req_id,
        run_id=group.run_id,
        turn_id=group.turn_id,
        request_number=group.request_number,
        physical_attempts=physical_attempts,
        recorded_request=recorded,
        usage=observer.usage_by_request.get(req_id),
        duration_ms=observer.duration_by_request.get(req_id),
    )


def _is_secret_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in _SAFE_TOKEN_KEYS:
        return False
    return (
        normalized in _SECRET_KEYS
        or normalized.endswith(("_api_key", "_password", "_secret", "_token"))
    )


def _redact_json_value(value: JSONValue, policy: EventRedactionPolicy) -> JSONValue:
    if isinstance(value, dict):
        return {
            key: (
                policy.replacement
                if policy.redact_sensitive_keys and _is_secret_key(key)
                else _redact_json_value(item, policy)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_json_value(item, policy) for item in value]
    return value


def _redact_mapping(
    mapping: Mapping[str, JSONValue],
    policy: EventRedactionPolicy,
) -> JSONObject:
    if policy.redact_tool_arguments:
        return {key: policy.replacement for key in mapping}
    return cast(JSONObject, _redact_json_value(dict(mapping), policy))


def _redact_structured_value(
    value: JSONValue,
    policy: EventRedactionPolicy,
) -> JSONValue:
    if value is None:
        return None
    if policy.redact_structured_content:
        return policy.replacement
    return _redact_json_value(value, policy)


def _redact_message(message: Message, policy: EventRedactionPolicy) -> Message:
    content = (
        policy.replacement
        if policy.redact_message_content and message.content
        else message.content
    )
    thinking = (
        policy.replacement
        if policy.redact_thinking and message.thinking
        else message.thinking
    )
    calls = tuple(
        ToolCall(
            id=call.id,
            name=call.name,
            arguments=_redact_mapping(call.arguments, policy),
        )
        for call in message.tool_calls
    )
    structured = _redact_structured_value(message.structured_content, policy)
    states = tuple(
        ProviderState(
            provider=state.provider,
            item=cast(JSONObject, _redact_json_value(dict(state.item), policy)),
        )
        for state in message.provider_state
    )
    if (
        content == message.content
        and thinking == message.thinking
        and calls == message.tool_calls
        and structured == message.structured_content
        and states == message.provider_state
    ):
        return message
    return replace(
        message,
        content=content,
        thinking=thinking,
        tool_calls=calls,
        structured_content=structured,
        provider_state=states,
    )


def _redact_recorded_request(
    request: RecordedModelRequest,
    policy: EventRedactionPolicy,
) -> RecordedModelRequest:
    redacted_params = cast(
        dict[str, JSONValue],
        _redact_json_value(dict(request.target.parameters), policy),
    )
    redacted_target = replace(request.target, parameters=redacted_params)
    redacted_messages = tuple(
        _redact_message(msg, policy) for msg in request.messages
    )
    return RecordedModelRequest(
        context=request.context,
        target=redacted_target,
        messages=redacted_messages,
        tools=request.tools,
    )
