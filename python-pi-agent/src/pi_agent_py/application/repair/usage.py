"""One usage ledger per repair run, split by logical role."""

from collections import Counter
from collections.abc import AsyncIterator, Sequence
from dataclasses import asdict, dataclass, replace
from decimal import Decimal

from ...domain import (
    Message,
    ModelStreamEvent,
    ProviderRequestContext,
    TokenUsage,
    ToolDefinition,
)
from ...observability.events import make_agent_event
from ...observability.usage import PricingTable, UsageLedger
from ...ports import ModelDispatchHook, ModelProvider
from ...providers.dispatch import bind_model_dispatch


class RepairUsage:
    def __init__(
        self, model: str, *, pricing: PricingTable | None = None, offline: bool = False
    ):
        self.model = model
        self.offline = offline
        self.ledger = UsageLedger(pricing, default_model=model)
        self.calls: Counter[str] = Counter()
        self.reports: Counter[str] = Counter()

    def summary(self) -> dict[str, object]:
        roles = {}
        cost = Decimal(0)
        complete = True
        for role in ("builder", "verifier", "compaction"):
            summary = self.ledger.for_session(role)
            missing = (
                self.calls[role] != self.reports[role] or summary.unpriced_requests > 0
            )
            complete &= not missing
            amount = summary.estimated_cost_usd or Decimal(0)
            cost += amount
            roles[role] = {
                "requests": self.calls[role],
                "tokens": asdict(summary.usage) if summary.usage else None,
                "estimated_cost_usd": "0"
                if self.offline
                else None
                if missing
                else str(amount),
            }
        return {
            "model": self.model,
            "roles": roles,
            "estimated_cost_usd": "0"
            if self.offline
            else str(cost)
            if complete
            else None,
        }


@dataclass(frozen=True)
class _CountDispatch:
    hook: ModelDispatchHook
    usage: RepairUsage
    role: str

    async def before_dispatch(self, context: ProviderRequestContext) -> None:
        await self.hook.before_dispatch(context)
        self.usage.calls[
            "compaction" if context.purpose == "compaction" else self.role
        ] += 1


@dataclass(frozen=True)
class MeteredProvider:
    provider: ModelProvider
    usage: RepairUsage
    role: str

    counted: bool = False

    def bind_dispatch(self, hook: ModelDispatchHook) -> "MeteredProvider":
        bound = hook if self.counted else _CountDispatch(hook, self.usage, self.role)
        return replace(
            self, provider=bind_model_dispatch(self.provider, bound), counted=True
        )

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition] = (),
        *,
        context: ProviderRequestContext,
    ) -> AsyncIterator[ModelStreamEvent]:
        role = "compaction" if context.purpose == "compaction" else self.role
        if not self.counted:
            self.usage.calls[role] += 1
        reported = None
        try:
            async for event in self.provider.stream(messages, tools, context=context):
                if isinstance(event, TokenUsage):
                    reported = event
                yield event
        finally:
            if reported is not None:
                self.usage.reports[role] += 1
                self.usage.ledger.emit(
                    make_agent_event(
                        "model_usage",
                        "live",
                        source="repair",
                        session_id=role,
                        run_id=context.run_id or context.request_id,
                        request_id=context.request_id,
                        payload=asdict(reported),
                    )
                )
