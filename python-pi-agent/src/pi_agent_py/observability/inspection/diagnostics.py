"""Pure diagnostic analyzers for aligned trajectory turns."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import PurePosixPath

from ...domain import DurableSessionEvent, JSONValue, Message, SessionCompaction
from ..events import EventRedactionPolicy
from ..usage import ModelPrice
from .models import (
    EditFailureReason,
    InspectedCompactionRequest,
    InspectedToolCall,
    InspectedTurn,
    PrefixChangeReason,
    ToolOutcome,
    TrajectoryDiagnostics,
    _LogicalRequestGroup,
    _ObserverIndex,
    _RawAlignedTurn,
    _ReadRecord,
)
from .redaction import (
    _redact_mapping,
    _redact_message,
    _redact_recorded_request,
    _redact_structured_value,
)

_DUPLICATE_READ_OVERLAP_THRESHOLD = 0.80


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
