"""Terminal input ownership, rendering, and run-event presentation.

Only this module owns interaction state. Streaming output, tool status,
approval prompts, cancellation notices, and errors all use the same selected
stdout/stderr streams so tests can replace them without a real terminal.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import re
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol, TextIO

from ..api import AgentEvent, AgentResult, JSONValue
from .errors import CliUsageError

_ANSWER_PREFIX = "assistant> "
_MAX_APPROVAL_VALUE = 80
_MAX_APPROVAL_ITEMS = 8
_MAX_DESCRIPTION = 160
_MAX_APPROVAL_DETAILS = 16384

_SENSITIVE_PARTS = frozenset(
    {
        "authorization",
        "credential",
        "credentials",
        "cookie",
        "key",
        "password",
        "passwd",
        "secret",
        "token",
    }
)
_SENSITIVE_SUBSTRINGS = (
    "apikey",
    "accesskey",
    "clientsecret",
    "privatekey",
    "authorization",
)


class ConsoleState(Enum):
    """Observable input state; not a durable run state."""

    IDLE = "idle"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    CLOSING = "closing"


class LineReader(Protocol):
    """Minimal cancellable line input used by chat and approvals."""

    async def read_line(self, prompt: str) -> str: ...


class ScriptedLineReader:
    """Deterministic line source for offline tests and examples."""

    def __init__(self, lines: Iterable[str]) -> None:
        self._lines = deque(lines)
        self.prompts: list[str] = []

    async def read_line(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self._lines:
            raise EOFError
        return self._lines.popleft()


class UnavailableLineReader:
    """Fail loudly if a non-interactive command accidentally asks for input."""

    async def read_line(self, prompt: str) -> str:
        raise RuntimeError(f"line input is unavailable for this command: {prompt!r}")


class PromptToolkitLineReader:
    """Optional async terminal input backed by prompt_toolkit.

    The dependency lives in the ``[cli]`` extra. Importing the core package or
    running ``check``/``run`` never imports it. Constructing this reader inside
    the command coroutine keeps import-time I/O out of the package.
    """

    def __init__(self) -> None:
        try:
            module = importlib.import_module("prompt_toolkit")
        except ImportError as error:
            raise CliUsageError(
                "chat requires the optional terminal dependency; install it "
                'with: pip install "pi-agent-py[cli]"'
            ) from error
        session_type: Any = getattr(module, "PromptSession")
        self._session: Any = session_type()

    async def read_line(self, prompt: str) -> str:
        value = await self._session.prompt_async(
            prompt,
            handle_sigint=False,
            set_exception_handler=False,
        )
        if not isinstance(value, str):
            raise CliUsageError("terminal input returned a non-string value")
        return value


class Console:
    """Single owner of terminal output and input state for one CLI process."""

    def __init__(
        self,
        *,
        stdout: TextIO,
        stderr: TextIO,
        reader: LineReader,
    ) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self._reader = reader
        self._state = ConsoleState.IDLE
        self._exit_requested = False
        self._answer_open = False
        self._display_errors = 0
        self.cancel_requested = asyncio.Event()

    @property
    def state(self) -> ConsoleState:
        return self._state

    @property
    def exit_requested(self) -> bool:
        return self._exit_requested

    @property
    def display_errors(self) -> int:
        return self._display_errors

    @property
    def answer_open(self) -> bool:
        return self._answer_open

    def note_exit(self) -> None:
        self._exit_requested = True

    def begin_run(self) -> None:
        self._state = ConsoleState.RUNNING

    def end_run(self) -> None:
        if self._state is ConsoleState.RUNNING:
            self._state = ConsoleState.IDLE

    def begin_closing(self) -> None:
        self._state = ConsoleState.CLOSING

    def reset_cancel(self) -> None:
        self.cancel_requested.clear()

    def out(self, text: str) -> None:
        self._stdout.write(text)
        self._stdout.flush()

    def err(self, text: str) -> None:
        self._stderr.write(text)
        self._stderr.flush()

    def info(self, text: str) -> None:
        self.err(text.rstrip("\n") + "\n")

    async def read_line(
        self, prompt: str, *, state: ConsoleState = ConsoleState.IDLE
    ) -> str:
        prior = self._state
        self._state = state
        try:
            return await self._reader.read_line(prompt)
        except EOFError:
            self._exit_requested = True
            raise
        finally:
            self._state = prior

    def begin_answer(self) -> None:
        if not self._answer_open:
            self.out(_ANSWER_PREFIX)
            self._answer_open = True

    def stream_delta(self, text: str) -> None:
        self.begin_answer()
        self.out(text)

    def end_answer(self) -> None:
        if self._answer_open:
            self.out("\n")
            self._answer_open = False

    def tool_started(self, name: str) -> None:
        self.info(f"[tool] {name} started")

    def tool_finished(self, name: str, outcome: str, duration_ms: object) -> None:
        suffix = ""
        if isinstance(duration_ms, (int, float)):
            suffix = f" ({duration_ms:.0f}ms)"
        self.info(f"[tool] {name} finished: {outcome}{suffix}")

    def tool_denied(self, name: str) -> None:
        self.info(f"[tool] {name} denied by the execution policy")

    def tool_approval_denied(self, name: str, reason: str | None) -> None:
        suffix = f": {reason}" if reason else ""
        self.info(f"[tool] {name} was not approved{suffix}")

    def report_display_error(self, error: BaseException) -> None:
        self._display_errors += 1
        self.info(f"[display] event rendering failed ({type(error).__name__}); "
                  "the authoritative final answer will still be shown")

    def report_event_gap(self, dropped: int) -> None:
        self.info(
            f"[events] {dropped} event(s) were dropped by the bounded stream; "
            "showing the authoritative final answer"
        )


@dataclass(frozen=True, slots=True)
class RunOutcome:
    """One settled successful run plus bounded-stream diagnostics."""

    result: AgentResult
    dropped_events: int
    streamed_text: str


class RunRenderer:
    """Render only model text and coarse tool lifecycle from run events."""

    def __init__(
        self,
        console: Console,
        *,
        stream_text: bool,
        show_approval_decisions: bool = False,
    ) -> None:
        self._console = console
        self._stream_text = stream_text
        self._show_approval_decisions = show_approval_decisions
        self._streamed: list[str] = []

    @property
    def streamed_text(self) -> str:
        return "".join(self._streamed)

    def render(self, event: AgentEvent) -> None:
        kind = event.kind
        payload = event.payload
        if kind == "model_request_started" and self._stream_text:
            # A run may contain multiple assistant messages separated by tools.
            self._console.end_answer()
            self._streamed.clear()
            return
        if kind == "text_delta":
            if not self._stream_text:
                return
            text = payload.get("text")
            if isinstance(text, str):
                self._streamed.append(text)
                self._console.stream_delta(text)
            return
        if kind == "tool_execution_started":
            name = payload.get("tool_name")
            if isinstance(name, str) and name:
                self._console.tool_started(name)
            return
        if kind == "tool_execution_denied":
            name = payload.get("tool_name")
            if isinstance(name, str) and name:
                self._console.tool_denied(name)
            return
        if kind == "tool_execution_finished":
            outcome = payload.get("outcome")
            name = payload.get("tool_name")
            if not isinstance(name, str) or not name:
                return
            if outcome == "execution_denied":
                return
            self._console.tool_finished(
                name,
                outcome if isinstance(outcome, str) else "unknown",
                payload.get("duration_ms"),
            )
            return
        if kind == "tool_approval_decided" and self._show_approval_decisions:
            name = payload.get("tool_name")
            if not isinstance(name, str) or not name:
                return
            if payload.get("approved") is True:
                self._console.info(f"[tool] {name} approved")
            else:
                reason = payload.get("reason")
                text = reason if isinstance(reason, str) else None
                if text and "No approval policy" in text:
                    text = "run mode denies protected tools by default"
                self._console.tool_approval_denied(name, text)
            return
        # Unknown, thinking, approval, and terminal events are intentionally
        # ignored here. The final result and the session state are authoritative.

    def finalize(self, result: AgentResult, dropped_events: int) -> None:
        """Finish the visible answer once, preferring the committed result."""
        final = result.message.content
        streamed = self.streamed_text
        if dropped_events > 0:
            self._console.report_event_gap(dropped_events)
        if self._stream_text:
            self._finish_chat_answer(final, streamed, dropped_events)
        elif dropped_events > 0 or self._console.display_errors:
            # run mode buffers the answer outside this renderer.
            self._console.end_answer()

    def _finish_chat_answer(
        self, final: str, streamed: str, dropped_events: int
    ) -> None:
        if dropped_events > 0:
            self._console.end_answer()
            self._console.out(_ANSWER_PREFIX + final + "\n")
            return
        if streamed == final:
            self._console.end_answer()
            return
        if streamed and final.startswith(streamed):
            self._console.out(final[len(streamed) :] + "\n")
            return
        self._console.end_answer()
        if streamed:
            self._console.info(
                "[display] streamed text differed from the committed answer; "
                "showing the committed answer"
            )
            self._console.out(_ANSWER_PREFIX + final + "\n")
            return
        self._console.out(_ANSWER_PREFIX + final + "\n")


def summarize_arguments(
    arguments: Mapping[str, JSONValue],
    input_schema: Mapping[str, JSONValue],
    *,
    max_items: int = _MAX_APPROVAL_ITEMS,
) -> str:
    """Render a conservative, redacted argument summary for approval."""
    if not arguments:
        return "none"
    properties = input_schema.get("properties")
    known = properties if isinstance(properties, Mapping) else {}
    rows: list[str] = []
    for index, (key, value) in enumerate(arguments.items()):
        if index >= max_items:
            rows.append(f"... {len(arguments) - max_items} more")
            break
        if _sensitive_key(key):
            rows.append(f"{key}=<redacted>")
        elif key not in known:
            rows.append(f"{key}=<not in schema; value hidden>")
        else:
            rows.append(f"{key}={_display_value(value)}")
    return ", ".join(rows)


def approval_details(
    arguments: Mapping[str, JSONValue], input_schema: Mapping[str, JSONValue]
) -> str | None:
    """Complete escaped scalar arguments, or no approval for hidden operations.

    Composite or unknown-schema values need a tool-specific review interface;
    this generic first-version console cannot safely authorize their summary.
    """
    properties = input_schema.get("properties")
    known = properties if isinstance(properties, Mapping) else {}
    visible: dict[str, JSONValue] = {}
    for key, value in arguments.items():
        if key not in known:
            return None
        if _sensitive_key(key):
            visible[key] = "<redacted>"
        elif value is None or isinstance(value, (str, bool, int, float)):
            visible[key] = value
        else:
            return None
    details = ", ".join(
        f"{key}=<redacted>" if _sensitive_key(key)
        else f"{key}={json.dumps(value, ensure_ascii=False)}"
        for key, value in visible.items()
    ) or "none"
    return details if len(details) <= _MAX_APPROVAL_DETAILS else None


def summarize_description(definition_description: str) -> str:
    text = " ".join(definition_description.split())
    if len(text) <= _MAX_DESCRIPTION:
        return text
    return text[: _MAX_DESCRIPTION - 3] + "..."


def _sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if any(token in lowered for token in _SENSITIVE_SUBSTRINGS):
        return True
    parts = {part for part in re.split(r"[^a-z0-9]+", lowered) if part}
    return bool(parts & _SENSITIVE_PARTS)


def _display_value(value: object) -> str:
    if isinstance(value, str):
        single_line = value.replace("\r", " ").replace("\n", " ")
        if len(single_line) > _MAX_APPROVAL_VALUE:
            single_line = single_line[: _MAX_APPROVAL_VALUE - 3] + "..."
        return json.dumps(single_line, ensure_ascii=False)
    if isinstance(value, bool) or value is None:
        return json.dumps(value)
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, list):
        return f"<list len={len(value)}>"
    if isinstance(value, Mapping):
        return f"<object keys={len(value)}>"
    return "<hidden>"
