"""Request grouping, observer event indexing, and durable-to-request turn alignment."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from typing import cast

from ...domain import (
    AgentEvent,
    ControlDelivery,
    DurableSessionEvent,
    Message,
    RecordedModelRequest,
    SessionCompaction,
    TokenUsage,
)
from ...errors import SessionReplayError
from .models import (
    ToolOutcome,
    _CommittedTurnDraft,
    _LogicalRequestGroup,
    _ObserverIndex,
    _RawAlignedTurn,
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
        if isinstance(event.control, ControlDelivery):
            messages.append(event.control.message)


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
