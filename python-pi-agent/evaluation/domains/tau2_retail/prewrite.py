"""Retail-only approval policy. No access to task instructions, grading or reference actions."""

from __future__ import annotations

import asyncio
from typing import Any

from pi_agent_py.api import (
    AgentLoopLimitError,
    ApprovalDecision,
    InMemorySessionStore,
    ModelPrice,
    ModelProtocolError,
    ModelProvider,
    ProviderError,
    ToolExecutionContext,
)
from tau2_retail.common import RetailBudgetExceededError
from tau2_retail.shared_prefix import SharedPrefix
from tau2_retail.traces import TrialTrace
from tau2_retail.verifier import verify
from tau2_retail.write_checks import (
    EXCHANGE,
    MODIFY,
    InvalidWrite,
    Verdict,
    facts_for,
    peer_pending,
    promises_later_change,
)


class StructuredPrewriteApproval:
    def __init__(
        self,
        *,
        env: Any,
        agent_store: InMemorySessionStore,
        dialogue: list[str],
        provider: ModelProvider,
        price: ModelPrice,
        trace: TrialTrace | None,
        prefix: SharedPrefix | None,
    ) -> None:
        self.env, self.agent_store, self.dialogue = env, agent_store, dialogue
        self.provider, self.price, self.trace, self.prefix = provider, price, trace, prefix
        self.records: list[dict[str, Any]] = []
        self.failure: Exception | None = None
        self.waiting_at: dict[tuple[str, str], int] = {}
        self.pending: set[tuple[str, str]] = set()
        self.price_holds: set[tuple[str, str]] = set()
        self.input_tokens = self.output_tokens = self.cached_tokens = 0
        self.conservative_cost = self.cache_aware_cost = 0.0

    async def _verify(
        self, details: dict[str, Any], ctx: ToolExecutionContext, fresh_after: int, require_price: bool
    ) -> Verdict:
        if fresh_after == len(self.dialogue):
            return Verdict("NEED_CONFIRMATION", "Ask the customer before resubmitting.")
        if ctx.session_id is None:
            raise InvalidWrite("Cannot verify customer identity without a session.")
        events = await self.agent_store.read_events(ctx.session_id)
        authenticated = {
            m.content.strip()
            for event in events
            if (m := event.message) is not None
            and m.role == "tool"
            and not m.is_error
            and m.tool_name in ("find_user_id_by_email", "find_user_id_by_name_zip")
        }
        facts = facts_for(self.env.tools.db, ctx.call, authenticated)
        if "order_units" in facts:
            facts["unresolved_peer"] = peer_pending(ctx.call, self.pending)
        if ctx.call.name in (MODIFY, EXCHANGE):
            order = self.env.tools.db.orders[ctx.call.arguments["order_id"]]
            if promises_later_change(ctx.call, self.dialogue, len(order.items)):
                return Verdict(
                    "BLOCK",
                    "This is a one-time operation. You promised a later change on the "
                    "same order. Correct that promise and confirm all items before resubmitting.",
                )
        review = await verify(
            ctx.call,
            facts,
            self.dialogue,
            self.env.policy,
            role=f"verifier-{len(self.records)}",
            provider=self.provider,
            price=self.price,
            trace=self.trace,
            fresh_after=fresh_after,
            require_price=require_price,
        )
        details.update(review.diagnostics)
        diag = review.usage
        self.input_tokens += diag.input_tokens
        self.output_tokens += diag.output_tokens
        self.cached_tokens += diag.cached_input_tokens
        self.conservative_cost += diag.conservative_cost or 0.0
        self.cache_aware_cost += diag.cache_aware_cost or 0.0
        return review.verdict

    async def review(self, context: ToolExecutionContext) -> ApprovalDecision:
        if self.failure:
            raise self.failure
        if context.definition.side_effects != "write":
            return ApprovalDecision(True, "No database write")
        details: dict[str, Any] = {}
        call = context.call
        target = (call.name, str(call.arguments.get("order_id") or call.arguments.get("user_id")))
        try:
            before = self.env.get_db_hash()
            if self.prefix:
                self.prefix.split(call, before, self.dialogue)
            if self.trace:
                self.trace.phase = "prewrite"
            try:
                async with asyncio.timeout(60):
                    verdict = await self._verify(
                        details, context, self.waiting_at.get(target, 0), target in self.price_holds
                    )
            except InvalidWrite as err:
                verdict = Verdict("BLOCK", str(err))
            except RetailBudgetExceededError:
                raise
            except (TimeoutError, ProviderError, ModelProtocolError, AgentLoopLimitError):
                verdict = Verdict("INCONCLUSIVE", "Verification unavailable. Do not claim success.")
            finally:
                if self.trace:
                    self.trace.phase = "conversation"
            if self.env.get_db_hash() != before:
                raise RuntimeError("Database changed during pre-write review")
        except Exception as exc:
            # The runtime safely denies approval exceptions. Invalidate the pair as well.
            self.failure = exc
            raise

        allowed = verdict.decision == "ALLOW"
        if allowed:
            self.pending.discard(target)
        else:
            self.pending.add(target)
        if verdict.decision == "NEED_CONFIRMATION":
            self.waiting_at[target] = len(self.dialogue)
        if verdict.requires_price:
            self.price_holds.add(target)
        record = dict(
            call_id=call.id,
            tool_name=call.name,
            decision=verdict.decision,
            approved=allowed,
            db_before=before,
            reason=verdict.reason,
            **details,
        )
        if verdict.evidence_status:
            record["evidence_status"] = verdict.evidence_status
        self.records.append(record)
        if self.trace:
            self.trace.events.append(
                {"role": "agent", "phase": "prewrite", "kind": "prewrite_verdict", **record}
            )
        feedback = None if allowed else f"{verdict.decision}: No write executed. {verdict.reason}"
        return ApprovalDecision(allowed, verdict.decision, denial_message=feedback)
