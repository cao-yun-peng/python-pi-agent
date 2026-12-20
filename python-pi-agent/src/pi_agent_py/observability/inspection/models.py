"""Data structures and serialization helpers for offline trajectory inspection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, TypeAlias, cast

from ..._metadata import _freeze_metadata
from ...domain import (
    DurableSessionEvent,
    JSONValue,
    Message,
    RecordedModelRequest,
    SessionCompaction,
    TokenUsage,
)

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


@dataclass(frozen=True, slots=True)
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
