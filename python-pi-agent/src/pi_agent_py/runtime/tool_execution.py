"""Single-call tool policy and execution; no transcript or task ownership.

The executor captures contracts once per Agent and borrows its policies.
Run identities and supervision are passed per invocation, including concurrent
calls. Only the caller may commit returned outputs to durable history.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from uuid import uuid4

from .invocation import ExecutionScope
from .middleware import _MiddlewareChain
from .tool_scheduler import PreparedToolCall, RejectedToolCall, ToolEntry
from ..domain import (
    ApprovalDecision,
    EventChannel,
    EventKind,
    JSONObject,
    JSONValue,
    SessionEventContext,
    ToolCall,
    ToolDefinition,
    ToolExecutionContext,
    ToolOutput,
    ToolResultContext,
)
from ..errors import (
    AgentError,
    InternalError,
    LeaseLostError,
    SandboxError,
    SandboxTimeoutError,
    ToolExecutionDeniedError,
    ToolValidationError,
)
from ..observability.events import make_agent_event
from ..observability._session_events import _duration_ms
from ..ports import (
    ApprovalPolicy,
    EventSink,
    InvocationBindableTool,
    SchemaValidator,
    Tool,
    ToolExecutionGate,
    ToolInvocationScope,
)


@dataclass(frozen=True, slots=True)
class _BoundTool:
    """An Agent-owned contract delegating to the original live implementation."""

    definition: ToolDefinition
    implementation: Tool

    def bind_invocation(self, scope: ToolInvocationScope) -> Tool:
        if not isinstance(self.implementation, InvocationBindableTool):
            return self
        bound = self.implementation.bind_invocation(scope)
        if bound.definition != self.definition:
            raise InternalError("invocation binding cannot change the tool contract")
        return _BoundTool(self.definition, bound)

    async def execute(
        self,
        arguments: JSONObject,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        return await self.implementation.execute(arguments, context)


class ToolCallExecutor:
    """Borrowed policies and captured tools, independent of loop/session state."""

    def __init__(
        self,
        tools: Sequence[Tool],
        *,
        schema_validator: SchemaValidator,
        approval_policy: ApprovalPolicy,
        execution_gate: ToolExecutionGate,
        middleware: _MiddlewareChain,
        event_sink: EventSink,
        session_id: str | None,
    ) -> None:
        tool_entries = tuple(
            _BoundTool(deepcopy(tool.definition), tool) for tool in tools
        )
        counts = Counter(tool.definition.name for tool in tool_entries)
        duplicates = sorted(name for name, count in counts.items() if count > 1)
        if duplicates:
            raise ValueError("duplicate tool names: " + ", ".join(duplicates))
        self._tools = {tool.definition.name: tool for tool in tool_entries}
        self.definitions = tuple(tool.definition for tool in tool_entries)
        self._schema_validator = schema_validator
        self._approval_policy = approval_policy
        self._execution_gate = execution_gate
        self._middleware = middleware
        self._event_sink = event_sink
        self._session_id = session_id

    async def prepare(
        self,
        call: ToolCall,
        request_number: int,
        call_index: int,
        *,
        identity: SessionEventContext,
        scope: ExecutionScope,
    ) -> ToolEntry:
        """Validate and approve one call without executing or committing it."""
        scope.ensure_active()
        tool = self._tools.get(call.name)
        if tool is None:
            self._emit(
                identity,
                "tool_resolution_failed",
                "capability",
                tool_call_id=call.id,
                tool_name=call.name,
            )
            return RejectedToolCall(
                call,
                ToolOutput(
                    content=f'Tool "{call.name}" is not available.',
                    is_error=True,
                ),
            )

        try:
            validate: Callable[[Mapping[str, JSONValue], JSONObject], object] = (
                self._schema_validator.validate
            )
            validation_result = validate(
                deepcopy(tool.definition.input_schema), deepcopy(call.arguments)
            )
            if validation_result is not None:
                if inspect.iscoroutine(validation_result):
                    validation_result.close()
                raise TypeError("schema validator must return None synchronously")
        except ToolValidationError as error:
            self._emit(
                identity,
                "tool_validation_failed",
                "capability",
                tool_call_id=call.id,
                tool_name=call.name,
                violations=error.violations,
            )
            return RejectedToolCall(
                call,
                ToolOutput(
                    content=f"Tool arguments are invalid: {error}",
                    is_error=True,
                ),
            )
        except AgentError:
            raise
        except Exception as error:
            raise InternalError("tool schema validator failed") from error

        context = _tool_execution_context(
            call,
            tool.definition,
            request_number=request_number,
            call_index=call_index,
            session_id=self._session_id,
            run_id=identity.run_id,
            turn_id=identity.turn_id,
        )
        if tool.definition.requires_approval:
            decision = await self._review_tool_call(context)
            if not decision.approved:
                return RejectedToolCall(
                    call,
                    ToolOutput(
                        content="Tool call was denied by the approval policy.",
                        is_error=True,
                    ),
                )
            context = _tool_execution_context(
                call,
                tool.definition,
                request_number=request_number,
                call_index=call_index,
                session_id=self._session_id,
                approval=decision,
                run_id=identity.run_id,
                turn_id=identity.turn_id,
            )

        return PreparedToolCall(
            call,
            tool,
            context,
            tool.definition.side_effects in ("none", "read"),
        )

    async def execute(
        self,
        entry: PreparedToolCall,
        *,
        scope: ExecutionScope,
    ) -> ToolOutput:
        """Execute and transform an approved call under borrowed supervision."""
        execution = deepcopy(entry.context)
        output, outcome = await self._run_tool(entry.tool, entry.context, scope=scope)
        return await self._middleware.transform(
            ToolResultContext(
                execution,
                outcome,
                execution.run_id,
                execution.turn_id,
            ),
            output,
        )

    async def _review_tool_call(
        self,
        context: ToolExecutionContext,
    ) -> ApprovalDecision:
        call = context.call
        definition = context.definition
        self._emit(
            context,
            "tool_approval_requested",
            "capability",
            tool_call_id=call.id,
            tool_name=call.name,
            side_effects=definition.side_effects,
            request_number=context.request_number,
            call_index=context.call_index,
            session_id=context.session_id,
        )
        try:
            decision = await self._approval_policy.review(context)
            if not isinstance(decision, ApprovalDecision):
                raise TypeError("approval policy did not return ApprovalDecision")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._emit(
                context,
                "tool_approval_decided",
                "capability",
                tool_call_id=call.id,
                tool_name=call.name,
                approved=False,
                policy_error=type(error).__name__,
                request_number=context.request_number,
                call_index=context.call_index,
                session_id=context.session_id,
            )
            return ApprovalDecision(
                approved=False,
                reason="Approval policy failed closed.",
            )

        self._emit(
            context,
            "tool_approval_decided",
            "capability",
            tool_call_id=call.id,
            tool_name=call.name,
            approved=decision.approved,
            reason=decision.reason,
            request_number=context.request_number,
            call_index=context.call_index,
            session_id=context.session_id,
        )
        return decision

    async def _run_tool(
        self,
        tool: Tool,
        context: ToolExecutionContext,
        *,
        scope: ExecutionScope,
    ) -> tuple[ToolOutput, str]:
        scope.ensure_active()
        call = context.call
        span_id = uuid4().hex
        context = replace(context, span_id=span_id)
        started_at = time.perf_counter()
        self._emit(
            context,
            "tool_execution_started",
            "capability",
            span_id=span_id,
            tool_call_id=call.id,
            tool_name=call.name,
            request_number=context.request_number,
            call_index=context.call_index,
            session_id=context.session_id,
        )
        outcome = "success"
        try:
            if isinstance(tool, _BoundTool):
                tool = tool.bind_invocation(scope)
            timeout = context.definition.timeout_seconds
            if timeout is None:
                output = await self._execution_gate.execute(
                    tool,
                    call.arguments,
                    context,
                )
            else:
                async with asyncio.timeout(timeout):
                    output = await self._execution_gate.execute(
                        tool,
                        call.arguments,
                        context,
                    )
            if not isinstance(output, ToolOutput):
                raise TypeError("tool did not return ToolOutput")
            if output.is_error:
                outcome = "error"
        except asyncio.CancelledError:
            self._emit(
                context,
                "tool_execution_finished",
                "capability",
                span_id=span_id,
                duration_ms=_duration_ms(started_at),
                tool_call_id=call.id,
                tool_name=call.name,
                outcome="cancelled",
                request_number=context.request_number,
                call_index=context.call_index,
                session_id=context.session_id,
            )
            raise
        except LeaseLostError:
            self._emit(
                context,
                "tool_execution_finished",
                "capability",
                span_id=span_id,
                tool_call_id=call.id,
                tool_name=call.name,
                outcome="cancelled",
                duration_ms=_duration_ms(started_at),
                request_number=context.request_number,
                call_index=context.call_index,
                session_id=context.session_id,
            )
            raise
        except TimeoutError:
            outcome = "timeout"
            output = ToolOutput(
                content=(
                    "Tool execution exceeded its timeout. "
                    "The outcome may be unknown; do not retry automatically."
                ),
                is_error=True,
            )
        except ToolExecutionDeniedError as error:
            outcome = "execution_denied"
            self._emit(
                context,
                "tool_execution_denied",
                "capability",
                parent_span_id=span_id,
                tool_call_id=call.id,
                tool_name=call.name,
                side_effects=context.definition.side_effects,
                gate=type(self._execution_gate).__name__,
                error=type(error).__name__,
                request_number=context.request_number,
                call_index=context.call_index,
                session_id=context.session_id,
            )
            output = ToolOutput(
                content="Tool execution was blocked by the execution policy.",
                is_error=True,
            )
        except SandboxTimeoutError as error:
            outcome = "sandbox_timeout"
            output = ToolOutput(
                content=f"Sandbox execution timed out ({type(error).__name__}).",
                is_error=True,
            )
        except SandboxError as error:
            outcome = "sandbox_error"
            output = ToolOutput(
                content=f"Sandbox execution failed ({type(error).__name__}).",
                is_error=True,
            )
        except Exception as error:
            outcome = "error"
            output = ToolOutput(
                content=f"Tool execution failed ({type(error).__name__}).",
                is_error=True,
            )

        self._emit(
            context,
            "tool_execution_finished",
            "capability",
            span_id=span_id,
            duration_ms=_duration_ms(started_at),
            tool_call_id=call.id,
            tool_name=call.name,
            outcome=outcome,
            request_number=context.request_number,
            call_index=context.call_index,
            session_id=context.session_id,
        )
        return output, outcome

    def _emit(
        self,
        identity: SessionEventContext | ToolExecutionContext,
        kind: EventKind,
        channel: EventChannel,
        *,
        session_id: str | None = None,
        span_id: str | None = None,
        parent_span_id: str | None = None,
        duration_ms: float | None = None,
        **payload: object,
    ) -> None:
        self._event_sink.emit(
            make_agent_event(
                kind,
                channel,
                source="agent",
                payload=payload,
                session_id=session_id or self._session_id,
                run_id=identity.run_id,
                turn_id=identity.turn_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
                duration_ms=duration_ms,
            )
        )


def _tool_execution_context(
    call: ToolCall,
    definition: ToolDefinition,
    *,
    request_number: int,
    call_index: int,
    session_id: str | None,
    approval: ApprovalDecision | None = None,
    run_id: str | None = None,
    turn_id: str | None = None,
) -> ToolExecutionContext:
    """Snapshot mutable JSON so policy and tool code cannot alter the transcript."""
    return ToolExecutionContext(
        call=deepcopy(call),
        definition=deepcopy(definition),
        request_number=request_number,
        call_index=call_index,
        session_id=session_id,
        approval=approval,
        run_id=run_id,
        turn_id=turn_id,
    )
