"""Connect a real builder session to the P0.1 repair callback."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from typing import Protocol

from ...domain import ProviderRequestContext
from ...errors import AgentLoopLimitError
from ...observability.events import EventRedactionPolicy
from ...observability.inspection import build_trajectory_inspection
from ...ports import EventSink, ModelProvider, SessionStore
from ...providers.dispatch import bind_model_dispatch
from ...runtime.components import AgentComponents
from ...runtime.session import AgentSession
from ...storage.memory import InMemorySessionStore
from .artifacts import RepairArtifacts
from .contracts import RepairTicket, State
from .journal import RunEvent


class RepairBudgetTracker:
    """Bind the same per-ticket dispatch limit to builder and reviewer."""

    def __init__(self, ticket: RepairTicket):
        self.ticket = ticket
        self.remaining = ticket.max_model_requests
        self.exhausted = False

    @property
    def used(self) -> int:
        return self.ticket.max_model_requests - self.remaining

    def bind_builder(self, components: AgentComponents) -> AgentComponents:
        """Bind before session construction so automatic summaries share the limit."""
        compaction = components.compaction
        if compaction is not None:
            binder = getattr(compaction.strategy, "bind_dispatch", None)
            if not callable(binder):
                raise ValueError("budgeted compaction requires dispatch support")
            compaction = replace(compaction, strategy=binder(self))
        return components.replace(
            provider=self.bind(components.provider), compaction=compaction
        )

    def bind(self, provider: ModelProvider) -> ModelProvider:
        return bind_model_dispatch(provider, self)

    async def before_dispatch(self, context: ProviderRequestContext) -> None:
        if not self.remaining:
            self.exhausted = True
            raise AgentLoopLimitError("repair request budget exhausted")
        self.remaining -= 1


# Compatibility for P0.3 callers.
RepairBudget = RepairBudgetTracker


class ToolPolicyDenied(RuntimeError):
    """An unresolved permission failure must not be retried by the workflow."""


class ToolUnavailable(RuntimeError):
    """An unresolved infrastructure error makes a candidate unreliable."""


class PatchSource(Protocol):
    async def export_patch(self) -> str: ...


class SessionRepairExecutor:
    """Caller owns the session and workspace. Only Git provides candidate bytes."""

    def __init__(
        self,
        session: AgentSession,
        workspace: PatchSource,
        output: Path | RepairArtifacts,
    ):
        self.session = session
        self.workspace = workspace
        self.layout = isinstance(output, RepairArtifacts)
        self.output = output.root if isinstance(output, RepairArtifacts) else output
        self.attempt = 0

    @classmethod
    @asynccontextmanager
    async def budgeted(
        cls,
        components: AgentComponents,
        workspace: PatchSource,
        output: Path | RepairArtifacts,
        budget: RepairBudgetTracker,
        *,
        session_store: SessionStore | None = None,
        event_sink: EventSink | None = None,
    ) -> AsyncIterator["SessionRepairExecutor"]:
        """Own one session. Inject JsonlSessionStore(case_root / "session.jsonl") for inspection."""
        store = session_store if session_store is not None else InMemorySessionStore()
        session_id = "builder-" + budget.ticket.ticket_id
        session = AgentSession(
            session_id,
            store,
            budget.bind_builder(components),
            event_sink=event_sink,
        )
        try:
            yield cls(session, workspace, output)
        finally:
            await session.close()
            if isinstance(output, RepairArtifacts):
                events = await store.read_events(session_id)
                try:
                    projection = build_trajectory_inspection(
                        session_id, events, redaction=EventRedactionPolicy()
                    )
                    output.report("final/trajectory.json", projection.to_dict())
                except Exception as exc:
                    output.report_errors.append(f"trajectory: {type(exc).__name__}")

    async def repair(self, prompt: str) -> str:
        self.attempt += 1
        result = await self.session.run(prompt)
        # Some sessions include earlier turns. Record only this user turn.
        builder = self.output / "builder"
        builder.mkdir(exist_ok=True)
        turn = []
        current = []
        for message in reversed(result.messages):
            turn.append(message)
            if message.role == "user":
                break
            if message.role == "tool":
                current.append(message)
        with (builder / "session.jsonl").open("a", encoding="utf-8") as session_log:
            for entry in reversed(turn):
                session_log.write(
                    json.dumps(
                        {
                            "attempt": self.attempt,
                            "role": entry.role,
                            "tool_calls": [call.name for call in entry.tool_calls],
                            "tool": entry.tool_name,
                            "error": entry.is_error,
                        }
                    )
                    + "\n"
                )
        trace_path = (
            builder / "trace.jsonl" if self.layout else self.output / "tools.jsonl"
        )
        with trace_path.open("a", encoding="utf-8") as trace:
            for message in reversed(current):
                meta = message.structured_content
                event = {
                    "attempt": self.attempt,
                    "tool": message.tool_name,
                    "error": message.is_error,
                    "version": meta.get("version") if isinstance(meta, dict) else None,
                }
                trace.write(json.dumps(event) + "\n")
        # Only a later successful invocation of the same tool on the same path
        # can clear a fatal error. An unrelated read cannot clear a denied edit.
        paths = {
            call.id: str(call.arguments.get("path", ""))
            for entry in result.messages
            for call in entry.tool_calls
        }
        pending: dict[tuple[str | None, str], RuntimeError] = {}
        for message in reversed(current):
            key = (message.tool_name, paths.get(message.tool_call_id or "", ""))
            if not message.is_error:
                pending.pop(key, None)
                continue
            meta = message.structured_content
            code = meta.get("code") if isinstance(meta, dict) else None
            # Bash output belongs to the command, not the runtime's policy layer.
            denied = message.tool_name != "bash" and message.content.strip() in (
                "Tool call was denied by the approval policy.",
                "Tool execution was blocked by the execution policy.",
            )
            if code in ("permission_denied", "symlink_denied", "policy_denied") or denied:
                pending[key] = ToolPolicyDenied("tool failed: permission denied")
            elif code in ("unavailable", "outcome_unknown", "protocol_error"):
                pending.setdefault(
                    key, ToolUnavailable("tool failed: infrastructure unavailable")
                )
        if pending:
            raise next(
                (
                    error
                    for error in pending.values()
                    if isinstance(error, ToolPolicyDenied)
                ),
                next(iter(pending.values())),
            )
        try:
            patch = await self.workspace.export_patch()
        except OSError as exc:
            raise ToolUnavailable("patch export failed") from exc
        if self.layout:
            return patch
        with (self.output / f"attempt-{self.attempt:02}.diff").open("xb") as artifact:
            artifact.write(patch.encode("utf-8"))
        return patch

    def publish(self, result: RunEvent) -> Path:
        """Promote only the exact bytes that reached the final accepted state."""
        if result.state != State.READY_FOR_REVIEW or result.attempt != self.attempt:
            raise ValueError("no accepted candidate")
        source = (
            self.output / "final" / "patch.diff"
            if self.layout
            else self.output / f"attempt-{result.attempt:02}.diff"
        )
        data = source.read_bytes()
        if sha256(data).hexdigest() != result.patch_sha256:
            raise ValueError("candidate changed after acceptance")
        if self.layout:
            return source
        path = self.output / "patch.diff"
        with path.open("xb") as stream:
            stream.write(data)
        return path
