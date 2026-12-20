"""Redaction helpers for offline trajectory inspection, sharing key rules with events."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import cast

from ...domain import (
    JSONObject,
    JSONValue,
    Message,
    ProviderState,
    RecordedModelRequest,
    ToolCall,
)
from ..events import EventRedactionPolicy, _is_secret_key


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
