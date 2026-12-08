"""Request-only folding of stale, large, successful read-only tool output."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import replace

from ..domain import ContextPlan, Message

_DEFAULT_FOLDABLE_TOOLS = frozenset({"read", "grep", "find", "ls"})
_SHELL_TOOLS = frozenset({"bash", "shell"})
_HINT_KEYS = (
    "path",
    "sha256",
    "total_lines",
    "offset",
    "returned_lines",
    "start_line",
    "end_line",
    "changed_start_line",
    "truncated",
    "exit_code",
    "signal",
    "timed_out",
    "cancelled",
)


def _step_assignment(history: Sequence[Message]) -> list[int]:
    """Map each message to its assistant step; -1 before the first assistant.

    A step starts at every assistant message and owns the tool results that
    immediately follow it. Evaluation conversations reuse one user prompt for
    many steps, so grouping by user turns would not expose early observations.
    """
    steps: list[int] = []
    step = -1
    for message in history:
        if message.role == "assistant":
            step += 1
        steps.append(step)
    return steps


def _fold_boundary(step_count: int, keep_recent_turns: int, mask_stride: int) -> int:
    """Quantize the fold frontier down so it moves once per ``mask_stride`` steps."""
    older = step_count - keep_recent_turns
    if older <= 0:
        return 0
    return (older // mask_stride) * mask_stride


def _structured_hints(message: Message) -> dict[str, object]:
    hints: dict[str, object] = {}
    structured = message.structured_content
    if isinstance(structured, dict):
        for key in _HINT_KEYS:
            value = structured.get(key)
            if isinstance(value, (str, int, float, bool)):
                hints[key] = value
    return hints


def _has_failure_or_incomplete_status(message: Message) -> bool:
    """Return True when structured metadata signals failure, timeout, or cancellation."""
    structured = message.structured_content
    if not isinstance(structured, dict):
        return False
    if "exit_code" in structured:
        exit_code = structured["exit_code"]
        if type(exit_code) is not int or exit_code != 0:
            return True
    if structured.get("timed_out") is True:
        return True
    if structured.get("cancelled") is True:
        return True
    if structured.get("signal") is not None:
        return True
    if structured.get("status") in {"timeout", "error", "cancelled"}:
        return True
    sandbox = structured.get("sandbox")
    if isinstance(sandbox, dict) and (
        sandbox.get("denied") is True or sandbox.get("runner_failed") is True
    ):
        return True
    return False


def _is_safe_shell_observation(message: Message) -> bool:
    """Only allow folding shell output when metadata proves a clean read-only run."""
    structured = message.structured_content
    if not isinstance(structured, dict):
        return False
    exit_code = structured.get("exit_code")
    if type(exit_code) is not int or exit_code != 0:
        return False
    if structured.get("timed_out") is not False:
        return False
    if structured.get("cancelled") is not False:
        return False
    if structured.get("signal") is not None:
        return False
    sandbox = structured.get("sandbox")
    if not isinstance(sandbox, dict):
        return False
    return (
        sandbox.get("mode") == "read-only"
        and sandbox.get("denied") is not True
        and sandbox.get("runner_failed") is not True
    )


def _placeholder(message: Message) -> str:
    summary: dict[str, object] = {
        "tool": message.tool_name,
        "masked_characters": len(message.content),
    }
    hints = _structured_hints(message)
    if hints:
        summary["hints"] = hints
    return (
        "[elided observation]\n"
        + json.dumps(summary, ensure_ascii=False, sort_keys=True)
        + "\nThis earlier read-only output was folded to keep the request window "
        "stable. Re-run the read or command only if the exact output is needed."
    )


class ObservationMaskingContextStrategy:
    """Fold old, large, successful read-only tool output into a short placeholder.

    Only the model-visible projection changes; the durable session keeps the
    original bytes. Assistant thinking, tool call arguments, error results and
    the most recent steps are always preserved. The fold frontier is quantized
    by ``mask_stride`` so consecutive requests share an identical prefix, which
    keeps provider prefix caches warm.
    """

    def __init__(
        self,
        *,
        keep_recent_turns: int = 4,
        min_content_chars: int = 800,
        mask_stride: int = 5,
        foldable_tools: Iterable[str] = _DEFAULT_FOLDABLE_TOOLS,
    ) -> None:
        if type(keep_recent_turns) is not int or keep_recent_turns <= 0:
            raise ValueError("keep_recent_turns must be a positive integer")
        if type(min_content_chars) is not int or min_content_chars < 0:
            raise ValueError("min_content_chars must be a non-negative integer")
        if type(mask_stride) is not int or mask_stride <= 0:
            raise ValueError("mask_stride must be a positive integer")
        tools = frozenset(foldable_tools)
        if any(not isinstance(name, str) or not name.strip() for name in tools):
            raise ValueError("foldable tool names must be non-empty strings")
        self._keep_recent_turns = keep_recent_turns
        self._min_content_chars = min_content_chars
        self._mask_stride = mask_stride
        self._foldable_tools = tools

    async def prepare(self, messages: Sequence[Message]) -> ContextPlan:
        history = tuple(messages)
        steps = _step_assignment(history)
        step_count = (max(steps) + 1) if steps else 0
        boundary = _fold_boundary(
            step_count, self._keep_recent_turns, self._mask_stride
        )
        prepared = tuple(
            replace(message, content=_placeholder(message))
            if self._should_fold(message, steps[index], boundary)
            else message
            for index, message in enumerate(history)
        )
        return ContextPlan(
            messages=prepared,
            source_message_count=len(history),
            omitted_message_count=0,
        )

    def _should_fold(self, message: Message, step: int, boundary: int) -> bool:
        if not (
            message.role == "tool"
            and message.tool_name is not None
            and message.tool_name in self._foldable_tools
            and not message.is_error
            and not _has_failure_or_incomplete_status(message)
            and len(message.content) >= self._min_content_chars
            and 0 <= step < boundary
        ):
            return False
        if message.tool_name in _SHELL_TOOLS:
            return _is_safe_shell_observation(message)
        return True
