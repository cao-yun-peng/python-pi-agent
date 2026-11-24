"""Explicit call-local supervision, independent of any provider or SDK."""

from collections.abc import Callable
from dataclasses import dataclass

from ..domain import ProviderRequestContext
from ..ports import EventSink


@dataclass(frozen=True, slots=True)
class ExecutionScope:
    """A child borrows its parent's guard; it never borrows the parent's writer."""

    depth: int
    event_sink: EventSink
    guard: Callable[[], None]

    def __post_init__(self) -> None:
        if type(self.depth) is not int or self.depth < 0:
            raise ValueError("execution depth must be a non-negative integer")

    def ensure_active(self) -> None:
        self.guard()

    async def before_dispatch(self, context: ProviderRequestContext) -> None:
        del context
        self.ensure_active()
