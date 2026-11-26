"""Immediate terminal approval over the existing ApprovalPolicy port.

This adapter is process-local by design. It does not persist approvals, write
sidecar grants, or resume a tool call after the CLI exits. Future durable
approval must use the execution checkpoint/recovery contracts, not this file.
"""

from __future__ import annotations

import asyncio

from ..api import ApprovalDecision, ToolExecutionContext
from .console import Console, ConsoleState, approval_details, summarize_description

_APPROVE = frozenset({"y", "yes"})
_DENY = frozenset({"", "n", "no"})


class _ApprovalInterrupted(Exception):
    """Internal marker; never exposed as an approval state."""


class ConsoleApprovalPolicy:
    """Ask the same console that owns chat input; never create a second reader."""

    def __init__(self, console: Console) -> None:
        self._console = console

    async def review(self, context: ToolExecutionContext) -> ApprovalDecision:
        call = context.call
        definition = context.definition
        self._console.info(
            f"[approval] tool={definition.name} "
            f"side_effects={definition.side_effects}"
        )
        self._console.info(
            f"  purpose: {summarize_description(definition.description)}"
        )
        details = approval_details(call.arguments, definition.input_schema)
        if details is None:
            reason = "cannot fully display operation arguments; approval denied"
            self._console.info(f"[approval] {reason}")
            return ApprovalDecision(approved=False, reason=reason)
        self._console.info("  arguments: " + details)

        while True:
            try:
                answer = await _read_approval_line(self._console)
            except EOFError:
                raise asyncio.CancelledError from None
            except KeyboardInterrupt:
                raise asyncio.CancelledError from None

            normalized = answer.strip().lower()
            if normalized in _APPROVE:
                self._console.info(f"[approval] {definition.name} approved")
                return ApprovalDecision(
                    approved=True, reason="approved in terminal"
                )
            if normalized in _DENY:
                self._console.info(f"[approval] {definition.name} denied")
                return ApprovalDecision(
                    approved=False, reason="denied in terminal"
                )
            self._console.info("Please answer y/yes to approve or n/no to deny.")


async def _read_approval_line(console: Console) -> str:
    """Read one answer while also honoring process-level cancellation."""
    read_task = asyncio.create_task(_read_line_safely(console))
    cancel_task = asyncio.create_task(console.cancel_requested.wait())
    try:
        done, _ = await asyncio.wait(
            {read_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
    except asyncio.CancelledError:
        read_task.cancel()
        cancel_task.cancel()
        await asyncio.gather(read_task, cancel_task, return_exceptions=True)
        raise

    if cancel_task in done and not read_task.done():
        read_task.cancel()
        cancel_task.cancel()
        await asyncio.gather(read_task, cancel_task, return_exceptions=True)
        raise asyncio.CancelledError

    cancel_task.cancel()
    await asyncio.gather(cancel_task, return_exceptions=True)
    try:
        return await read_task
    except _ApprovalInterrupted as error:
        raise asyncio.CancelledError from error


async def _read_line_safely(console: Console) -> str:
    """Keep KeyboardInterrupt inside the read task, not the event-loop task.

    prompt_toolkit can raise ``KeyboardInterrupt`` from its async prompt. A
    ``BaseException`` escaping a task would terminate the loop before the
    approval coroutine can translate it into cancellation, so this wrapper
    converts it into a normal exception at the task boundary.
    """
    try:
        return await console.read_line(
            "approve? [y/n] ", state=ConsoleState.AWAITING_APPROVAL
        )
    except KeyboardInterrupt as error:
        raise _ApprovalInterrupted from error
