"""Unified evaluation YAML configuration, context variants, and request rate limiting."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from types import MappingProxyType
from typing import Literal

import yaml

from ...context.compaction import ModelCompactionStrategy, TokenThresholdCompactionPolicy
from ...context.observation_masking import CacheEconomicsPolicy, ObservationMaskingContextStrategy
from ...context.strategies import FullHistoryContextStrategy, TokenBudgetContextStrategy
from ...domain import Message, ModelStreamEvent, ProviderRequestContext, TokenUsage, ToolDefinition
from ...observability.events import make_agent_event
from ...ports import CompactionPolicy, ContextStrategy, EventSink, ModelDispatchHook, ModelProvider, ProviderCandidate
from ...providers.runtime import DefaultRetryPolicy, FullJitterBackoff, ResilientModelRuntime
from ..configuration import ProviderResilienceSettings

ContextMode = Literal["full", "token_budget", "auto_compaction", "observation_masking"]
BudgetPlacement = Literal["tail_inline", "late_only_tail"]
_DEFAULT_TOKEN_BUDGET = 24_000


@dataclass(frozen=True, slots=True)
class ModelConfig:
    """Reference to an application provider YAML config and optional model override."""

    config_path: str = "agent.yaml"
    env_path: str | None = None
    model_name: str | None = None

    def __post_init__(self) -> None:
        for name in ("config_path", "env_path", "model_name"):
            value = getattr(self, name)
            if value is None and name != "config_path":
                continue
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

    def record(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BudgetConfig:
    """Per-task budget and optional evaluation toggles. Retries come from app YAML resilience."""

    max_requests: int = 40
    timeout_seconds: float = 1200.0
    min_request_interval_seconds: float = 0.0
    verification_timeout_seconds: float = 60.0
    enable_verify: bool = False
    gold_preflight: bool = False

    def __post_init__(self) -> None:
        if type(self.max_requests) is not int or self.max_requests < 1:
            raise ValueError("max_requests must be a positive integer")
        for name in ("timeout_seconds", "verification_timeout_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")
        interval = self.min_request_interval_seconds
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval < 0:
            raise ValueError("min_request_interval_seconds must be a non-negative finite number")
        for name in ("enable_verify", "gold_preflight"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be a bool")

    def record(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ContextConfig:
    """Context strategy / ablation settings (also serves as EvaluationVariant)."""

    name: str = "default"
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
            raise ValueError("context name must be a non-empty string")
        if self.feedback_placement not in ("tail_inline", "late_only_tail"):
            raise ValueError("unsupported feedback_placement")
        if self.context_mode not in ("full", "token_budget", "auto_compaction", "observation_masking"):
            raise ValueError("unsupported context_mode")
        optional = ("token_budget", "mask_expected_steps", "mask_force_fold_tokens", "compaction_token_threshold")
        for name in (*optional, "mask_keep_recent_turns", "mask_stride", "compaction_keep_recent_turns"):
            value = getattr(self, name)
            if value is None and name in optional:
                continue
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if type(self.mask_min_content_chars) is not int or self.mask_min_content_chars < 0:
            raise ValueError("mask_min_content_chars must be a non-negative integer")
        if self.mask_cache_read_ratio is not None and (
            isinstance(self.mask_cache_read_ratio, bool)
            or not isinstance(self.mask_cache_read_ratio, (int, float))
            or not math.isfinite(self.mask_cache_read_ratio)
            or not 0 < self.mask_cache_read_ratio <= 1
        ):
            raise ValueError("mask_cache_read_ratio must be a finite number in (0, 1]")
        if self.mask_cache_read_ratio is not None and self.context_mode != "observation_masking":
            raise ValueError("mask_cache_read_ratio requires observation_masking mode")
        if type(self.enable_ptc) is not bool:
            raise ValueError("enable_ptc must be a bool")

    @property
    def uses_compaction(self) -> bool:
        return self.context_mode == "auto_compaction"

    def context_strategy(self) -> ContextStrategy:
        if self.context_mode == "full":
            return FullHistoryContextStrategy()
        if self.context_mode == "token_budget":
            return TokenBudgetContextStrategy(token_budget=self.token_budget or _DEFAULT_TOKEN_BUDGET)
        if self.context_mode == "auto_compaction":
            return FullHistoryContextStrategy()
        if self.context_mode == "observation_masking":
            cache_policy = (
                CacheEconomicsPolicy(
                    cache_read_ratio=self.mask_cache_read_ratio,
                    expected_total_steps=self.mask_expected_steps or 30,
                    force_fold_above_tokens=self.mask_force_fold_tokens or _DEFAULT_TOKEN_BUDGET,
                )
                if self.mask_cache_read_ratio is not None
                else None
            )
            return ObservationMaskingContextStrategy(
                keep_recent_turns=self.mask_keep_recent_turns,
                min_content_chars=self.mask_min_content_chars,
                mask_stride=self.mask_stride,
                cache_economics=cache_policy,
            )
        raise ValueError(f"unsupported context_mode: {self.context_mode}")

    def compaction_policy(self) -> CompactionPolicy:
        return TokenThresholdCompactionPolicy(
            token_threshold=self.compaction_token_threshold or _DEFAULT_TOKEN_BUDGET,
            keep_recent_turns=self.compaction_keep_recent_turns,
        )

    def compaction_strategy(self, provider: ModelProvider) -> ModelCompactionStrategy:
        return ModelCompactionStrategy(provider)

    def record(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, data: Mapping[str, object]) -> ContextConfig:
        if data.keys() - {item.name for item in fields(cls)}:
            raise ValueError("unknown context setting")
        return cls(**dict(data))  # type: ignore[arg-type]

    @classmethod
    def from_json(cls, path: str | Path) -> ContextConfig:
        raw: object = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("variant JSON must be an object")
        return cls.from_mapping(raw)


# Named presets for controlled ablations
EVALUATION_VARIANTS: Mapping[str, ContextConfig] = MappingProxyType({
    v.name: v
    for v in (
        ContextConfig("g0_baseline", feedback_placement="tail_inline", context_mode="full"),
        ContextConfig("g1_cache_friendly", feedback_placement="late_only_tail", context_mode="full"),
        ContextConfig("g2_sliding_budget", feedback_placement="late_only_tail", context_mode="token_budget", token_budget=_DEFAULT_TOKEN_BUDGET),
        ContextConfig("g3_auto_compaction", feedback_placement="late_only_tail", context_mode="auto_compaction", compaction_token_threshold=_DEFAULT_TOKEN_BUDGET),
        ContextConfig("g4_observation_masking", feedback_placement="late_only_tail", context_mode="observation_masking"),
        ContextConfig("g5_mask_stride_1", feedback_placement="late_only_tail", context_mode="observation_masking", mask_stride=1),
        ContextConfig("g6_cache_aware_masking", feedback_placement="late_only_tail", context_mode="observation_masking", mask_stride=1, mask_cache_read_ratio=0.02, mask_expected_steps=30, mask_force_fold_tokens=_DEFAULT_TOKEN_BUDGET),
        ContextConfig("g_ptc_read_batch", feedback_placement="late_only_tail", context_mode="full", enable_ptc=True),
    )
})


def resolve_variant(name: str | None = None, path: str | Path | None = None) -> ContextConfig | None:
    if name is not None and path is not None:
        raise ValueError("choose --variant or --variant-file, not both")
    if name is not None:
        if name not in EVALUATION_VARIANTS:
            raise ValueError(f"unknown evaluation variant: {name}")
        return EVALUATION_VARIANTS[name]
    if path is not None:
        return ContextConfig.from_json(path)
    return None


@dataclass(frozen=True, slots=True)
class RepairEvalConfig:
    """Optional runner settings, independent of context strategy and batch identity."""

    max_rework_rounds: int = 2
    require_self_verify: bool = True
    enable_fresh_verifier: bool = False
    verifier_max_requests: int = 4

    def __post_init__(self) -> None:
        if type(self.max_rework_rounds) is not int or self.max_rework_rounds < 0:
            raise ValueError("max_rework_rounds must be a non-negative integer")
        if type(self.verifier_max_requests) is not int or self.verifier_max_requests < 1:
            raise ValueError("verifier_max_requests must be a positive integer")
        if type(self.require_self_verify) is not bool or type(self.enable_fresh_verifier) is not bool:
            raise ValueError("repair verification flags must be booleans")

    def record(self) -> dict[str, object]:
        return asdict(self)


REPAIR_VARIANTS: Mapping[str, RepairEvalConfig] = MappingProxyType({
    "r1_gate_only": RepairEvalConfig(),
    "r2_fresh_verifier": RepairEvalConfig(enable_fresh_verifier=True),
})


@dataclass(frozen=True, slots=True)
class EvalConfig:
    """Evaluation settings with an optional repair runner configuration."""

    model: ModelConfig = field(default_factory=ModelConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    repair: RepairEvalConfig | None = None

    @classmethod
    def from_yaml(cls, path: str | Path) -> EvalConfig:
        file_path = Path(path)
        raw: object = yaml.safe_load(file_path.read_text(encoding="utf-8"))
        if raw is None:
            raw = {}
        if not isinstance(raw, dict) or raw.keys() - {"model", "budget", "context", "repair"}:
            raise ValueError("expected evaluation YAML with model, budget, context and optional repair sections")
        repair_raw = raw.get("repair")
        if repair_raw is not None and (
            not isinstance(repair_raw, dict) or repair_raw.keys() - {item.name for item in fields(RepairEvalConfig)}
        ):
            raise ValueError("invalid repair settings")
        model_raw = raw.get("model", {})
        budget_raw = raw.get("budget", {})
        if not isinstance(model_raw, dict) or model_raw.keys() - {item.name for item in fields(ModelConfig)}:
            raise ValueError("invalid model settings")
        if not isinstance(budget_raw, dict) or budget_raw.keys() - {item.name for item in fields(BudgetConfig)}:
            raise ValueError("invalid budget settings")
        for key in ("config_path", "env_path"):
            value = model_raw.get(key)
            if isinstance(value, str) and value.strip() and not Path(value).is_absolute():
                model_raw[key] = str((file_path.parent / value).resolve())
        context_raw = raw.get("context", {})
        if isinstance(context_raw, str):
            context = resolve_variant(name=context_raw) or ContextConfig()
        elif isinstance(context_raw, dict):
            preset = context_raw.get("preset")
            if "preset" in context_raw and (not isinstance(preset, str) or not preset):
                raise ValueError("preset must be a non-empty name")
            base = resolve_variant(name=preset) if preset else ContextConfig()
            assert base is not None
            merged = {**base.record(), **{k: v for k, v in context_raw.items() if k != "preset"}}
            context = ContextConfig.from_mapping(merged)
        else:
            raise ValueError("context section must be a preset name or mapping")
        return cls(
            model=ModelConfig(**model_raw),
            budget=BudgetConfig(**budget_raw),
            context=context,
            repair=RepairEvalConfig(**repair_raw) if repair_raw is not None else None,
        )

    def record(self) -> dict[str, object]:
        return {
            "model": self.model.record(),
            "budget": self.budget.record(),
            "context": self.context.record(),
            **({"repair": self.repair.record()} if self.repair is not None else {}),
        }


def parse_recipe_policy(data: Mapping[str, object]) -> tuple[BudgetConfig, ProviderResilienceSettings]:
    """Translate the frozen SWE-bench recipe JSON without dropping retry or gold controls."""
    values = dict(data)
    attempts = values.pop("retry_attempts", 3)
    retry_values = {
        "enabled": True,
        "max_attempts_per_provider": attempts,
        "max_total_attempts": attempts,
        "base_delay_seconds": values.pop("retry_base_seconds", 30),
        "max_delay_seconds": values.pop("retry_max_seconds", 60),
        "max_elapsed_seconds": values.pop("retry_elapsed_seconds", 180),
    }
    retry = ProviderResilienceSettings(**retry_values)  # type: ignore[arg-type]
    if values.keys() - {"max_requests", "timeout_seconds", "min_request_interval_seconds", "verification_timeout_seconds"}:
        raise ValueError("unknown evaluation policy fields")
    values.setdefault("min_request_interval_seconds", 30)
    return BudgetConfig(enable_verify=True, gold_preflight=True, **values), retry  # type: ignore[arg-type]


def with_resilience(candidate: ProviderCandidate, settings: ProviderResilienceSettings) -> ModelProvider:
    if not settings.enabled:
        return candidate.provider
    return ResilientModelRuntime(
        (candidate,),
        retry_policy=DefaultRetryPolicy(max_attempts_per_provider=settings.max_attempts_per_provider),
        backoff=FullJitterBackoff(
            base_delay_seconds=settings.base_delay_seconds, max_delay_seconds=settings.max_delay_seconds
        ),
        max_total_attempts=settings.max_total_attempts,
        max_elapsed_seconds=settings.max_elapsed_seconds,
    )


class SharedRequestLimiter:
    """Optional cross-task rate limiter shared across a batch."""

    def __init__(
        self,
        interval: float = 0.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.interval = max(0.0, float(interval))
        self._clock, self._sleep = clock, sleep
        self._lock = asyncio.Lock()
        self._last: float | None = None
        self.waited_seconds = 0.0

    async def acquire(self) -> None:
        if self.interval <= 0:
            return
        async with self._lock:
            if self._last is not None:
                delay = self.interval - (self._clock() - self._last)
                if delay > 0:
                    waiting = self._clock()
                    try:
                        await self._sleep(delay)
                    finally:
                        self.waited_seconds += max(0.0, self._clock() - waiting)
            self._last = self._clock()


class CompactionBilling:
    """Emit model_usage events for compaction summary calls so cost is never hidden."""

    def __init__(
        self, provider: ModelProvider, sink: EventSink, *, source: str = "evaluation-compaction"
    ) -> None:
        self._provider, self._sink, self._source = provider, sink, source

    def bind_dispatch(self, hook: ModelDispatchHook) -> CompactionBilling:
        from ...providers.dispatch import bind_model_dispatch
        return CompactionBilling(
            bind_model_dispatch(self._provider, hook), self._sink, source=self._source
        )

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition] = (),
        *,
        context: ProviderRequestContext,
    ) -> AsyncIterator[ModelStreamEvent]:
        usage: TokenUsage | None = None
        try:
            async for event in self._provider.stream(messages, tools, context=context):
                if isinstance(event, TokenUsage):
                    usage = event
                yield event
        finally:
            if usage is not None:
                self._sink.emit(make_agent_event(
                    "model_usage",
                    "live",
                    source=self._source,
                    payload={**asdict(usage), "request_id": context.request_id},
                    session_id=context.session_id,
                    run_id=context.run_id,
                    turn_id=context.turn_id,
                    request_id=context.request_id,
                    span_id=context.request_id,
                ))
