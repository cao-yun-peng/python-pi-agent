"""Trial-local replay up to (and including) the first validated write proposal."""
from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from pi_agent_py.api import (
    Message, ModelPrice, ModelProvider, ModelStreamEvent, ProviderRequestContext,
    TokenUsage, ToolCall, ToolDefinition,
)
from tau2_retail.manifest import digest

Role = Literal["agent", "user"]


@dataclass(frozen=True)
class _Request:
    role: Role
    messages: tuple[Message, ...]
    tools: tuple[ToolDefinition, ...]
    events: tuple[ModelStreamEvent, ...]


class SharedPrefix:
    """One T0 attempt records streams. T1 reconstructs both sessions without another model call."""

    def __init__(self, price: ModelPrice) -> None:
        self.price = price
        self.requests: list[_Request] = []
        self.fingerprint: str | None = None
        self.conservative = Decimal(0)
        self.cached = Decimal(0)
        self.cursor = 0
        self.replaying = False
        self.live = False

    def begin(self, replay: bool) -> None:
        if replay:
            if not self.fingerprint:
                raise ValueError("No recorded write boundary")
        else:
            self.requests.clear()
            self.fingerprint = None
            self.conservative = self.cached = Decimal(0)
        self.cursor = 0
        self.replaying = replay
        self.live = False

    def split(self, call: ToolCall, db_hash: str, dialogue: Sequence[str]) -> None:
        if self.live:
            return
        key = digest([db_hash, list(dialogue), call.id, call.name, call.arguments])
        if self.replaying:
            if self.cursor != len(self.requests) or self.fingerprint != key:
                raise ValueError("First write, dialogue or database diverged during reconstruction")
        else:
            self.fingerprint = key
        self.live = True

    def provider(self, provider: ModelProvider, role: Role) -> ModelProvider:
        return _BranchProvider(self, provider, role)


@dataclass
class _BranchProvider:
    prefix: SharedPrefix
    provider: ModelProvider
    role: Role

    async def stream(self, messages: Sequence[Message], tools: Sequence[ToolDefinition] = (), *,
                     context: ProviderRequestContext) -> AsyncIterator[ModelStreamEvent]:
        p = self.prefix
        if p.live:
            async for event in self.provider.stream(messages, tools, context=context):
                yield event
            return
        if p.replaying:
            if p.cursor >= len(p.requests):
                raise ValueError("No recorded request before fork")
            req = p.requests[p.cursor]
            if (self.role, tuple(messages), tuple(tools)) != (req.role, req.messages, req.tools):
                raise ValueError("Model inputs diverged before fork")
            p.cursor += 1
            for event in deepcopy(req.events):
                yield event
            return

        events = []
        async for event in self.provider.stream(messages, tools, context=context):
            events.append(deepcopy(event))
            if isinstance(event, TokenUsage):
                cost = p.price.estimate_dual(event)
                p.conservative += cost.conservative
                p.cached += cost.cache_aware
            yield event
        p.requests.append(_Request(self.role, tuple(messages), tuple(tools), tuple(events)))
