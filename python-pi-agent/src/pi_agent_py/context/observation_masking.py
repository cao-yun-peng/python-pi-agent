"""Request-only folding of stale, large, successful read-only tool output."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal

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


FoldDecisionReason = Literal[
    "no_savings",
    "hard_ceiling",
    "net_positive",
    "cache_protected",
]


@dataclass(frozen=True, slots=True)
class CacheEconomicsPolicy:
    """Price-ratio and horizon policy deciding when advancing a fold frontier pays off.

    ``cache_read_ratio`` is ``cached_input_price / input_price`` in ``(0, 1]``:
    ``1.0`` means no cache discount, ``0.1`` is a 10x discount, and ``0.02`` is
    a 50x discount. Advancing the fold frontier invalidates the KV cache for the
    suffix after the earliest folded message (paying ``1 - ratio`` per token once)
    in exchange for saving ``ratio`` per freed token on each remaining turn.
    """

    cache_read_ratio: float
    expected_total_steps: int = 30
    force_fold_above_tokens: int | None = None
    chars_per_token: int = 4

    def __post_init__(self) -> None:
        if (
            isinstance(self.cache_read_ratio, bool)
            or not isinstance(self.cache_read_ratio, (int, float))
            or not math.isfinite(self.cache_read_ratio)
            or self.cache_read_ratio <= 0.0
            or self.cache_read_ratio > 1.0
        ):
            raise ValueError("cache_read_ratio must be a finite number in (0, 1]")
        if type(self.expected_total_steps) is not int or self.expected_total_steps <= 0:
            raise ValueError("expected_total_steps must be a positive integer")
        if self.force_fold_above_tokens is not None and (
            type(self.force_fold_above_tokens) is not int or self.force_fold_above_tokens <= 0
        ):
            raise ValueError("force_fold_above_tokens must be a positive integer")
        if type(self.chars_per_token) is not int or self.chars_per_token <= 0:
            raise ValueError("chars_per_token must be a positive integer")

    @classmethod
    def from_prices(
        cls,
        *,
        input_price: float | Decimal,
        cached_input_price: float | Decimal,
        expected_total_steps: int = 30,
        force_fold_above_tokens: int | None = None,
        chars_per_token: int = 4,
    ) -> CacheEconomicsPolicy:
        inp = float(input_price)
        cached = float(cached_input_price)
        if not math.isfinite(inp) or inp <= 0.0:
            raise ValueError("input_price must be positive and finite")
        if not math.isfinite(cached) or cached <= 0.0 or cached > inp:
            raise ValueError("cached_input_price must be in (0, input_price]")
        return cls(
            cache_read_ratio=cached / inp,
            expected_total_steps=expected_total_steps,
            force_fold_above_tokens=force_fold_above_tokens,
            chars_per_token=chars_per_token,
        )


@dataclass(frozen=True, slots=True)
class FoldEconomicsDecision:
    """Pure, inspectable result of evaluating whether to advance the fold frontier."""

    should_fold: bool
    reason: FoldDecisionReason
    freed_tokens: int
    invalidated_suffix_tokens: int
    remaining_turns: int
    expected_savings_units: float
    break_cost_units: float


def evaluate_fold_economics(
    policy: CacheEconomicsPolicy,
    *,
    freed_tokens: int,
    invalidated_suffix_tokens: int,
    total_history_tokens: int,
    step_count: int,
) -> FoldEconomicsDecision:
    """Decide whether advancing the fold frontier is economically net-positive."""
    remaining_turns = max(0, policy.expected_total_steps - step_count)
    expected_savings = freed_tokens * remaining_turns * policy.cache_read_ratio
    break_cost = invalidated_suffix_tokens * (1.0 - policy.cache_read_ratio)

    if freed_tokens <= 0:
        return FoldEconomicsDecision(
            should_fold=False,
            reason="no_savings",
            freed_tokens=0,
            invalidated_suffix_tokens=0,
            remaining_turns=remaining_turns,
            expected_savings_units=0.0,
            break_cost_units=0.0,
        )
    if (
        policy.force_fold_above_tokens is not None
        and total_history_tokens >= policy.force_fold_above_tokens
    ):
        return FoldEconomicsDecision(
            should_fold=True,
            reason="hard_ceiling",
            freed_tokens=freed_tokens,
            invalidated_suffix_tokens=invalidated_suffix_tokens,
            remaining_turns=remaining_turns,
            expected_savings_units=expected_savings,
            break_cost_units=break_cost,
        )
    if expected_savings > break_cost:
        return FoldEconomicsDecision(
            should_fold=True,
            reason="net_positive",
            freed_tokens=freed_tokens,
            invalidated_suffix_tokens=invalidated_suffix_tokens,
            remaining_turns=remaining_turns,
            expected_savings_units=expected_savings,
            break_cost_units=break_cost,
        )
    return FoldEconomicsDecision(
        should_fold=False,
        reason="cache_protected",
        freed_tokens=freed_tokens,
        invalidated_suffix_tokens=invalidated_suffix_tokens,
        remaining_turns=remaining_turns,
        expected_savings_units=expected_savings,
        break_cost_units=break_cost,
    )


def _estimate_message_tokens(message: Message, chars_per_token: int) -> int:
    chars = len(message.content)
    if message.thinking:
        chars += len(message.thinking)
    return max(1, (chars + chars_per_token - 1) // chars_per_token)


class ObservationMaskingContextStrategy:
    """Fold old, large, successful read-only tool output into a short placeholder.

    Only the model-visible projection changes; the durable session keeps the
    original bytes. Assistant thinking, tool call arguments, error results and
    the most recent steps are always preserved. The fold frontier is quantized
    by ``mask_stride`` so consecutive requests share an identical prefix, which
    keeps provider prefix caches warm. When ``cache_economics`` is supplied,
    frontier advances are additionally gated by cache-discount economics.
    """

    def __init__(
        self,
        *,
        keep_recent_turns: int = 4,
        min_content_chars: int = 800,
        mask_stride: int = 5,
        foldable_tools: Iterable[str] = _DEFAULT_FOLDABLE_TOOLS,
        cache_economics: CacheEconomicsPolicy | None = None,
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
        if cache_economics is not None and not isinstance(cache_economics, CacheEconomicsPolicy):
            raise TypeError("cache_economics must be a CacheEconomicsPolicy or None")
        self._keep_recent_turns = keep_recent_turns
        self._min_content_chars = min_content_chars
        self._mask_stride = mask_stride
        self._foldable_tools = tools
        self._cache_economics = cache_economics
        self._committed_boundary = 0
        self._last_decision: FoldEconomicsDecision | None = None

    @property
    def last_decision(self) -> FoldEconomicsDecision | None:
        return self._last_decision

    async def prepare(self, messages: Sequence[Message]) -> ContextPlan:
        history = tuple(messages)
        steps = _step_assignment(history)
        step_count = (max(steps) + 1) if steps else 0
        candidate = _fold_boundary(
            step_count, self._keep_recent_turns, self._mask_stride
        )
        if self._cache_economics is None:
            boundary = candidate
        else:
            if step_count < self._committed_boundary:
                self._committed_boundary = 0
            if candidate > self._committed_boundary:
                boundary = self._select_economic_boundary(
                    history, steps, step_count, candidate, self._cache_economics
                )
            else:
                boundary = self._committed_boundary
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

    def _select_economic_boundary(
        self,
        history: tuple[Message, ...],
        steps: list[int],
        step_count: int,
        candidate: int,
        policy: CacheEconomicsPolicy,
    ) -> int:
        prev = self._committed_boundary
        cpt = policy.chars_per_token
        total_current_tokens = 0
        freed_tokens = 0
        first_changed_index: int | None = None
        candidate_tokens: list[int] = []

        for index, message in enumerate(history):
            step = steps[index]
            was_folded = self._should_fold(message, step, prev)
            will_fold = self._should_fold(message, step, candidate)
            current_msg = replace(message, content=_placeholder(message)) if was_folded else message
            cand_msg = replace(message, content=_placeholder(message)) if will_fold else message
            cur_tok = _estimate_message_tokens(current_msg, cpt)
            cand_tok = _estimate_message_tokens(cand_msg, cpt)
            total_current_tokens += cur_tok
            candidate_tokens.append(cand_tok)
            if will_fold and not was_folded:
                if first_changed_index is None:
                    first_changed_index = index
                freed_tokens += max(0, cur_tok - cand_tok)

        invalidated_suffix_tokens = (
            sum(candidate_tokens[first_changed_index:])
            if first_changed_index is not None
            else 0
        )
        decision = evaluate_fold_economics(
            policy,
            freed_tokens=freed_tokens,
            invalidated_suffix_tokens=invalidated_suffix_tokens,
            total_history_tokens=total_current_tokens,
            step_count=step_count,
        )
        self._last_decision = decision
        if decision.should_fold:
            self._committed_boundary = candidate
        return self._committed_boundary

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
