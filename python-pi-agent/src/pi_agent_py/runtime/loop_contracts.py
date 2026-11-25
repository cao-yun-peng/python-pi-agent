"""Package-internal values shared by the loop, control and recovery owners.

These are collaboration contracts, not public extension ports. They contain no
execution or storage I/O; the owner of each callback retains its lifecycle.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ..domain import DurableEventIdentity, Finish, Message, SessionEventContext, TokenUsage
from ..ports import ProviderRequestHook


@dataclass(frozen=True, slots=True)
class _ModelTurn:
    message: Message
    finish: Finish
    usage: TokenUsage | None


@dataclass(frozen=True, slots=True)
class _SteeringInstruction:
    prompt: str
    control_id: str
    claim_id: str


_MessageCommitter = Callable[[Message, SessionEventContext], Awaitable[DurableEventIdentity]]
_SteeringCommitter = Callable[
    [Message, SessionEventContext, str, str], Awaitable[DurableEventIdentity]
]
_SteeringReceiver = Callable[[bool], Awaitable[tuple[_SteeringInstruction, ...]]]


@dataclass(frozen=True, slots=True)
class _BoundaryDecision:
    continue_run: bool
    messages: tuple[Message, ...]


@dataclass(frozen=True, slots=True)
class _LoopResume:
    request_number: int
    boundary_turn: _ModelTurn | None = None
    prepare_turn: bool = False


@dataclass(frozen=True, slots=True)
class _AgentWiring:
    message_committer: _MessageCommitter | None = None
    steering_committer: _SteeringCommitter | None = None
    provider_request_hook: ProviderRequestHook | None = None
    steering_receiver: _SteeringReceiver | None = None
    dispatch_started: bool = False
    assistant_committer: (
        Callable[
            [Message, SessionEventContext, Finish], Awaitable[DurableEventIdentity]
        ]
        | None
    ) = None
    boundary: Callable[[], Awaitable[_BoundaryDecision]] | None = None
    dispatch_gate: Callable[[], None] | None = None
    external_settlement: bool = False
    execution_depth: int = 0


