"""Shared evaluation primitives for tau2_retail benchmarks (offline 20 & official 114).

Imports ONLY stdlib and ``pi_agent_py.api`` to preserve the strict API-only boundary.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from decimal import Decimal
import json
import math
import re
from typing import Any, TypeVar

from pi_agent_py.api import (
    AgentLoopLimitError,
    Message,
    ModelPrice,
    ModelProvider,
    ModelStreamEvent,
    ProviderRequestContext,
    TokenUsage,
    ToolDefinition,
)

T = TypeVar("T")

_NON_RESOLUTION_PATTERN = re.compile(
    r"(?:\bcannot\b|\bcan't\b|\bunable to\b|\bescalat\w*\b|\bhuman agent\b|"
    r"\bnot eligible\b|\bfailed to\b|无法|不能|转人工|人工客服)",
    re.IGNORECASE,
)


def infer_claimed_resolved(final_text: str) -> bool:
    """Infer whether the agent's final response claims the ticket was resolved."""
    cleaned = final_text.strip()
    return bool(cleaned) and _NON_RESOLUTION_PATTERN.search(cleaned) is None


def is_ghost_resolution(*, claimed_resolved: bool, db_matched: bool) -> bool:
    """A ghost resolution is a completion claim unsupported by the final DB state."""
    return claimed_resolved and not db_matched


class RetailBudgetExceededError(AgentLoopLimitError):
    """Raised before dispatching a model request that would exceed the cost guard."""


class BudgetGuardedProvider:
    """Wraps a ModelProvider with a hard conservative CNY budget ceiling."""

    def __init__(
        self,
        provider: ModelProvider,
        *,
        price: ModelPrice,
        max_cost_cny: float,
    ) -> None:
        if max_cost_cny <= 0:
            raise ValueError("max_cost_cny must be positive")
        self._provider = provider
        self._price = price
        self._max_cost = Decimal(str(max_cost_cny))
        self.conservative_cost = Decimal(0)
        self.cache_aware_cost = Decimal(0)
        self.requests_started = 0

    @property
    def output_modes(self) -> frozenset[str]:
        return frozenset(getattr(self._provider, "output_modes", ()))

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition] = (),
        *,
        context: ProviderRequestContext,
    ) -> AsyncIterator[ModelStreamEvent]:
        if self.conservative_cost >= self._max_cost:
            raise RetailBudgetExceededError(
                f"retail evaluation budget guard reached ({float(self.conservative_cost):.4f} >= {float(self._max_cost):.4f} CNY)"
            )
        self.requests_started += 1
        async for event in self._provider.stream(messages, tools, context=context):
            if isinstance(event, TokenUsage):
                dual = self._price.estimate_dual(event)
                self.conservative_cost += dual.conservative
                self.cache_aware_cost += dual.cache_aware
            yield event


def compute_pass_pow_k(task_outcomes: Sequence[Sequence[bool]]) -> tuple[int, float]:
    """Compute unbiased pass^k over per-task boolean outcome groups.

    Uses ``comb(c, k) / comb(n, k)`` where ``k = min(len(g))`` so tasks with
    unequal trial counts are weighted fairly without bias.
    """
    if not task_outcomes:
        return 0, 0.0
    k = min(len(group) for group in task_outcomes)
    if k <= 0:
        return 0, 0.0
    score = sum(
        math.comb(sum(1 for passed in group if passed), k) / math.comb(len(group), k)
        for group in task_outcomes
    ) / len(task_outcomes)
    return k, score


def parse_verifier_verdict(raw_content: str) -> tuple[bool, tuple[str, ...]]:
    """Parse strict fail-closed JSON verdict from an independent audit verifier.

    Requires ``accepted: bool``, ``defects: list[str]``, and non-empty ``summary: str``.
    Strips a single outer markdown code fence if present; fails closed on any violation.
    """
    cleaned = raw_content.strip()
    if cleaned.startswith("```") and cleaned.endswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 3:
            cleaned = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(cleaned)
        if (
            isinstance(parsed, dict)
            and type(parsed.get("accepted")) is bool
            and isinstance(parsed.get("defects"), list)
            and all(isinstance(d, str) for d in parsed["defects"])
            and isinstance(parsed.get("summary"), str)
            and bool(parsed["summary"].strip())
        ):
            return parsed["accepted"], tuple(parsed["defects"])
    except ValueError:
        pass
    return False, ("verifier output malformed; failing closed",)


async def run_with_retry(
    coro_factory: Callable[[], Coroutine[Any, Any, T]],
    *,
    max_attempts: int = 3,
    base_delay: float = 2.0,
) -> T:
    """Retry transient provider errors while immediately propagating budget guard halts."""
    last_err: Exception | None = None
    for attempt in range(max_attempts):
        try:
            return await coro_factory()
        except RetailBudgetExceededError:
            raise
        except Exception as err:
            last_err = err
            if attempt < max_attempts - 1:
                await asyncio.sleep(base_delay * (attempt + 1))
    assert last_err is not None
    raise last_err
