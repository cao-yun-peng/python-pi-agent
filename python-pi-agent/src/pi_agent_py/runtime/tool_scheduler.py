"""Ordered read waves with exclusive barriers and a single durable committer.

Only invocation-local state lives here. TaskGroup owns all execution tasks;
completed outputs remain ephemeral until the caller's commit succeeds.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass

from ..domain import ToolCall, ToolExecutionContext, ToolOutput
from ..errors import SessionConflictError, SessionStorageError
from ..ports import Tool


@dataclass(frozen=True, slots=True)
class PreparedToolCall:
    call: ToolCall
    tool: Tool
    context: ToolExecutionContext
    parallel_safe: bool


@dataclass(frozen=True, slots=True)
class RejectedToolCall:
    call: ToolCall
    output: ToolOutput


ToolEntry = PreparedToolCall | RejectedToolCall


def ordered_waves(entries: Sequence[ToolEntry]) -> Iterator[tuple[ToolEntry, ...]]:
    """Never move a read across an exclusive or rejected original entry."""
    reads: list[ToolEntry] = []
    for entry in entries:
        if isinstance(entry, PreparedToolCall) and entry.parallel_safe:
            reads.append(entry)
            continue
        if reads:
            yield tuple(reads)
            reads.clear()
        yield (entry,)
    if reads:
        yield tuple(reads)


class _WaveCancelled(Exception):
    """Turn child-only cancellation into TaskGroup-wide fail-fast cleanup."""


def _leaves(error: BaseException) -> Iterator[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        for nested in error.exceptions:
            yield from _leaves(nested)
    else:
        yield error


def _wave_failure(group: BaseExceptionGroup[BaseException]) -> BaseException:
    errors = tuple(_leaves(group))
    # Fencing/storage failures must reach distributed orchestration as their
    # original domain type, rather than becoming a terminal InternalError.
    for error in errors:
        if isinstance(error, (SessionConflictError, SessionStorageError)):
            return error
    failures = [
        error for error in errors
        if not isinstance(error, (_WaveCancelled, asyncio.CancelledError))
    ]
    if not failures:
        return asyncio.CancelledError()
    if len(failures) == 1:
        return failures[0]
    return BaseExceptionGroup("tool wave failed", failures)


async def execute_ordered_waves(
    entries: Sequence[ToolEntry],
    *,
    concurrency: int,
    execute: Callable[[PreparedToolCall], Awaitable[ToolOutput]],
    commit: Callable[[ToolCall, ToolOutput], Awaitable[None]],
    ensure_active: Callable[[], None],
) -> None:
    """Execute waves, committing each ready prefix inside the owning scope.

    The semaphore includes result middleware, but not durable I/O. A tool's own
    timeout begins inside execute(), after the semaphore has been acquired.
    """
    semaphore = asyncio.Semaphore(concurrency)

    async def worker(entry: PreparedToolCall) -> ToolOutput:
        try:
            async with semaphore:
                ensure_active()
                return await execute(entry)
        except asyncio.CancelledError as error:
            raise _WaveCancelled() from error

    for wave in ordered_waves(entries):
        first = wave[0]
        if isinstance(first, RejectedToolCall):
            ensure_active()
            await commit(first.call, first.output)
        elif not first.parallel_safe:
            ensure_active()
            output = await execute(first)
            ensure_active()
            await commit(first.call, output)
        else:
            try:
                async with asyncio.TaskGroup() as group:
                    tasks: list[tuple[ToolCall, asyncio.Task[ToolOutput]]] = []
                    for entry in wave:
                        assert isinstance(entry, PreparedToolCall)
                        ensure_active()
                        tasks.append((entry.call, group.create_task(
                            worker(entry), name="tool-call:" + entry.call.id,
                        )))
                    for call, task in tasks:
                        output = await task
                        ensure_active()
                        await commit(call, output)
            except BaseExceptionGroup as error:
                raise _wave_failure(error) from error
