"""Named, identity-recorded levers for controlled evaluation ablations.

A variant changes only the request projection: budget-feedback placement and
the context/compaction composition. Tools, provider, model, prompts, request
limits and grading stay fixed, so differences between arms are attributable.
``variant=None`` keeps the historical harness behavior byte-for-byte.
"""

from __future__ import annotations

import json
import math
from collections.abc import AsyncIterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast

from ...context.compaction import ModelCompactionStrategy, TokenThresholdCompactionPolicy
from ...context.observation_masking import (
    CacheEconomicsPolicy,
    ObservationMaskingContextStrategy,
)
from ...context.strategies import FullHistoryContextStrategy, TokenBudgetContextStrategy
from ...domain import Message, ModelStreamEvent, ProviderRequestContext, TokenUsage, ToolDefinition
from ...observability.events import make_agent_event
from ...ports import CompactionPolicy, ContextStrategy, EventSink, ModelDispatchHook, ModelProvider
from .workflow import BudgetPlacement

ContextMode = Literal["full", "token_budget", "auto_compaction", "observation_masking"]
_FEEDBACK_PLACEMENTS = frozenset({"tail_inline", "late_only_tail"})
_CONTEXT_MODES = frozenset({"full", "token_budget", "auto_compaction", "observation_masking"})
_DEFAULT_TOKEN_BUDGET = 24_000
_RECORD_KEYS = frozenset({
    "name", "feedback_placement", "context_mode", "token_budget",
    "mask_keep_recent_turns", "mask_min_content_chars", "mask_stride",
    "mask_cache_read_ratio", "mask_expected_steps", "mask_force_fold_tokens",
    "compaction_token_threshold", "compaction_keep_recent_turns",
    "enable_ptc",
})


def _positive_int(value: object, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _non_negative_int(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def _optional_positive_int(value: object, label: str) -> int | None:
    return None if value is None else _positive_int(value, label)


def _one_of(value: object, allowed: frozenset[str], label: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{label} must be one of {sorted(allowed)}")
    return value


@dataclass(frozen=True, slots=True)
class EvaluationVariant:
    """One controlled arm; immutable and serializable for manifests."""

    name: str
    feedback_placement: BudgetPlacement = "late_only_tail"
    context_mode: ContextMode = "full"
    token_budget: int | None = None
    mask_keep_recent_turns: int = 4
    mask_min_content_chars: int = 800
    mask_stride: int = 5
    mask_cache_read_ratio: float | None = None
    mask_expected_steps: int | None = None
    mask_force_fold_tokens: int | None = None
    compaction_token_threshold: int | None = None
    compaction_keep_recent_turns: int = 1
    enable_ptc: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("variant name must be a non-empty string")
        _one_of(self.feedback_placement, _FEEDBACK_PLACEMENTS, "feedback_placement")
        _one_of(self.context_mode, _CONTEXT_MODES, "context_mode")
        _optional_positive_int(self.token_budget, "token_budget")
        _positive_int(self.mask_keep_recent_turns, "mask_keep_recent_turns")
        _non_negative_int(self.mask_min_content_chars, "mask_min_content_chars")
        _positive_int(self.mask_stride, "mask_stride")
        if self.mask_cache_read_ratio is not None and (
            isinstance(self.mask_cache_read_ratio, bool)
            or not isinstance(self.mask_cache_read_ratio, (int, float))
            or not math.isfinite(self.mask_cache_read_ratio)
            or self.mask_cache_read_ratio <= 0.0
            or self.mask_cache_read_ratio > 1.0
        ):
            raise ValueError("mask_cache_read_ratio must be a finite number in (0, 1]")
        _optional_positive_int(self.mask_expected_steps, "mask_expected_steps")
        _optional_positive_int(self.mask_force_fold_tokens, "mask_force_fold_tokens")
        _optional_positive_int(self.compaction_token_threshold, "compaction_token_threshold")
        _positive_int(self.compaction_keep_recent_turns, "compaction_keep_recent_turns")
        if type(self.enable_ptc) is not bool:
            raise ValueError("enable_ptc must be a bool")
        if self.context_mode == "token_budget" and self.token_budget is None:
            raise ValueError("token_budget mode requires token_budget")
        if self.context_mode == "auto_compaction" and self.compaction_token_threshold is None:
            raise ValueError("auto_compaction mode requires compaction_token_threshold")
        if self.mask_cache_read_ratio is not None and self.context_mode != "observation_masking":
            raise ValueError("mask_cache_read_ratio requires observation_masking mode")

    @property
    def is_baseline(self) -> bool:
        return self == EvaluationVariant("g0_baseline")

    @property
    def uses_compaction(self) -> bool:
        return self.context_mode == "auto_compaction"

    def context_strategy(self) -> ContextStrategy:
        if self.context_mode == "token_budget":
            assert self.token_budget is not None
            return TokenBudgetContextStrategy(self.token_budget)
        if self.context_mode == "observation_masking":
            economics = (
                CacheEconomicsPolicy(
                    cache_read_ratio=self.mask_cache_read_ratio,
                    expected_total_steps=self.mask_expected_steps or 30,
                    force_fold_above_tokens=self.mask_force_fold_tokens,
                )
                if self.mask_cache_read_ratio is not None
                else None
            )
            return ObservationMaskingContextStrategy(
                keep_recent_turns=self.mask_keep_recent_turns,
                min_content_chars=self.mask_min_content_chars,
                mask_stride=self.mask_stride,
                cache_economics=economics,
            )
        return FullHistoryContextStrategy()

    def compaction_strategy(self, provider: ModelProvider) -> ModelCompactionStrategy:
        if not self.uses_compaction:
            raise ValueError("variant does not enable compaction")
        return ModelCompactionStrategy(provider)

    def compaction_policy(self) -> CompactionPolicy | None:
        if not self.uses_compaction:
            return None
        assert self.compaction_token_threshold is not None
        return TokenThresholdCompactionPolicy(
            self.compaction_token_threshold,
            keep_recent_turns=self.compaction_keep_recent_turns,
        )

    def record(self) -> dict[str, object]:
        return {
            "name": self.name,
            "feedback_placement": self.feedback_placement,
            "context_mode": self.context_mode,
            "token_budget": self.token_budget,
            "mask_keep_recent_turns": self.mask_keep_recent_turns,
            "mask_min_content_chars": self.mask_min_content_chars,
            "mask_stride": self.mask_stride,
            "mask_cache_read_ratio": self.mask_cache_read_ratio,
            "mask_expected_steps": self.mask_expected_steps,
            "mask_force_fold_tokens": self.mask_force_fold_tokens,
            "compaction_token_threshold": self.compaction_token_threshold,
            "compaction_keep_recent_turns": self.compaction_keep_recent_turns,
            "enable_ptc": self.enable_ptc,
        }

    @classmethod
    def from_record(cls, record: object) -> EvaluationVariant:
        if not isinstance(record, dict) or set(record) != _RECORD_KEYS:
            raise ValueError("variant record keys do not match schema")
        name = record["name"]
        placement = record["feedback_placement"]
        mode = record["context_mode"]
        if not isinstance(name, str):
            raise ValueError("variant name must be a string")
        if not isinstance(placement, str):
            raise ValueError("feedback_placement must be a string")
        if not isinstance(mode, str):
            raise ValueError("context_mode must be a string")
        return cls(
            name,
            feedback_placement=cast(BudgetPlacement, placement),
            context_mode=cast(ContextMode, mode),
            token_budget=record["token_budget"],
            mask_keep_recent_turns=record["mask_keep_recent_turns"],
            mask_min_content_chars=record["mask_min_content_chars"],
            mask_stride=record["mask_stride"],
            mask_cache_read_ratio=record["mask_cache_read_ratio"],
            mask_expected_steps=record["mask_expected_steps"],
            mask_force_fold_tokens=record["mask_force_fold_tokens"],
            compaction_token_threshold=record["compaction_token_threshold"],
            compaction_keep_recent_turns=record["compaction_keep_recent_turns"],
            enable_ptc=record["enable_ptc"],
        )

    @classmethod
    def from_json(cls, path: str | Path) -> EvaluationVariant:
        try:
            record = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError("invalid variant JSON file") from error
        return cls.from_record(record)

    @classmethod
    def g0_baseline(cls) -> EvaluationVariant:
        return cls("g0_baseline")

    @classmethod
    def g1_cache_friendly(cls) -> EvaluationVariant:
        return cls("g1_cache_friendly", feedback_placement="late_only_tail")

    @classmethod
    def g2_sliding_budget(cls) -> EvaluationVariant:
        return cls(
            "g2_sliding_budget",
            feedback_placement="late_only_tail",
            context_mode="token_budget",
            token_budget=_DEFAULT_TOKEN_BUDGET,
        )

    @classmethod
    def g3_auto_compaction(cls) -> EvaluationVariant:
        return cls(
            "g3_auto_compaction",
            feedback_placement="late_only_tail",
            context_mode="auto_compaction",
            compaction_token_threshold=_DEFAULT_TOKEN_BUDGET,
            compaction_keep_recent_turns=1,
        )

    @classmethod
    def g4_observation_masking(cls) -> EvaluationVariant:
        return cls("g4_observation_masking", feedback_placement="late_only_tail",
                   context_mode="observation_masking")

    @classmethod
    def g5_mask_stride_1(cls) -> EvaluationVariant:
        return cls("g5_mask_stride_1", feedback_placement="late_only_tail",
                   context_mode="observation_masking", mask_stride=1)

    @classmethod
    def g6_cache_aware_masking(cls) -> EvaluationVariant:
        return cls(
            "g6_cache_aware_masking",
            feedback_placement="late_only_tail",
            context_mode="observation_masking",
            mask_stride=1,
            mask_cache_read_ratio=0.02,
            mask_expected_steps=30,
            mask_force_fold_tokens=_DEFAULT_TOKEN_BUDGET,
        )

    @classmethod
    def g_ptc_read_batch(cls) -> EvaluationVariant:
        return cls(
            "g_ptc_read_batch",
            feedback_placement="late_only_tail",
            context_mode="full",
            enable_ptc=True,
        )


EVALUATION_VARIANTS = MappingProxyType({
    variant.name: variant for variant in (
        EvaluationVariant.g0_baseline(),
        EvaluationVariant.g1_cache_friendly(),
        EvaluationVariant.g2_sliding_budget(),
        EvaluationVariant.g3_auto_compaction(),
        EvaluationVariant.g4_observation_masking(),
        EvaluationVariant.g5_mask_stride_1(),
        EvaluationVariant.g6_cache_aware_masking(),
        EvaluationVariant.g_ptc_read_batch(),
    )
})


def variant_for(name: str) -> EvaluationVariant:
    try:
        return EVALUATION_VARIANTS[name]
    except KeyError:
        raise ValueError(f"unknown evaluation variant: {name}") from None


def resolve_variant(
    name: str | None = None, path: str | Path | None = None,
) -> EvaluationVariant | None:
    """Resolve CLI inputs; no selection means the legacy harness path."""
    if name is not None and path is not None:
        raise ValueError("choose --variant or --variant-file, not both")
    if name is not None:
        return variant_for(name)
    if path is not None:
        return EvaluationVariant.from_json(path)
    return None


class CompactionBilling:
    """Bill summary-model tokens by emitting the observer event the loop omits.

    Compaction orchestration records its request before dispatch but never
    emits model usage. Wrapping the compaction provider lets the evaluation
    harness count those tokens in ``reported_usage`` and trajectory
    diagnostics, so compaction arms cannot hide their cost.
    """

    def __init__(
        self, provider: ModelProvider, sink: EventSink, *, source: str = "evaluation-compaction",
    ) -> None:
        self._provider = provider
        self._sink = sink
        self._source = source

    def bind_dispatch(self, hook: ModelDispatchHook) -> CompactionBilling:
        from ...providers.dispatch import bind_model_dispatch
        return CompactionBilling(
            bind_model_dispatch(self._provider, hook), self._sink, source=self._source,
        )

    async def stream(
        self, messages: Sequence[Message], tools: Sequence[ToolDefinition] = (),
        *, context: ProviderRequestContext,
    ) -> AsyncIterator[ModelStreamEvent]:
        usage: TokenUsage | None = None
        try:
            async for event in self._provider.stream(messages, tools, context=context):
                if isinstance(event, TokenUsage):
                    usage = event
                yield event
        finally:
            if usage is not None:
                self._emit(context, usage)

    def _emit(self, context: ProviderRequestContext, usage: TokenUsage) -> None:
        payload = {**asdict(usage), "request_id": context.request_id}
        self._sink.emit(make_agent_event(
            "model_usage", "live", source=self._source, payload=payload,
            session_id=context.session_id, run_id=context.run_id, turn_id=context.turn_id,
            request_id=context.request_id, span_id=context.request_id,
        ))
