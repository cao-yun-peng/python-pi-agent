"""Offline demonstration of prefix-cache hygiene and dual-basis cost accounting.

Compares two deterministic 5-turn trajectories with identical canonical history
and token growth:

1. ``legacy_head_injection``: simulates the removed ``after_system`` bug where a
   mutable budget reminder is inserted at ``messages[1]`` on every turn, leaving
   only the 1,024-token system+schema prefix cached (high recomputation).
2. ``late_only_tail``: uses the current ``BudgetFeedback(placement="late_only_tail")``
   so exploration turns preserve 100% of the prefix and reuse prior KV cache.

Evaluates both trajectories with ``build_trajectory_inspection(..., price=...)``
across 1x, 10x, and 50x cache-discount tiers without any network or paid API call.

Run directly:

    python examples/65_cache_aware_cost_and_masking_curve.py
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json

from pi_agent_py.application.evaluation.workflow import BudgetFeedback
from pi_agent_py.domain import (
    ContextPlan,
    DurableSessionEvent,
    Message,
    ModelRequestTarget,
    ProviderRequestContext,
    RecordedModelRequest,
    ToolCall,
)
from pi_agent_py.observability.events import make_agent_event
from pi_agent_py.observability.inspection import build_trajectory_inspection
from pi_agent_py.observability.usage import ModelPrice


def _ctx(turn_number: int, *, session_id: str) -> ProviderRequestContext:
    return ProviderRequestContext(
        request_id=f"{session_id}:req:{turn_number}",
        attempt_id=f"{session_id}:att:{turn_number}",
        purpose="agent_turn",
        request_number=turn_number,
        session_id=session_id,
        run_id="run-1",
        turn_id=f"run-1:turn:{turn_number}",
    )


def _canonical_fixture(session_id: str) -> tuple[tuple[DurableSessionEvent, ...], list[tuple[Message, ...]]]:
    system = Message("system", "You are a disciplined coding agent.")
    user = Message("user", "Fix the failing regression in parser.py.")
    events: list[DurableSessionEvent] = [
        DurableSessionEvent(session_id, 1, "message_committed", message=system),
        DurableSessionEvent(
            session_id, 2, "message_committed", message=user,
            run_id="run-1", turn_id="run-1:turn:1",
        ),
    ]
    history: list[Message] = [system, user]
    snapshots: list[tuple[Message, ...]] = [tuple(history)]
    seq = 2

    for turn in range(1, 5):
        call_id = f"c{turn}"
        assistant = Message(
            "assistant", "",
            tool_calls=(ToolCall(call_id, "read", {"path": f"mod_{turn}.py"}),),
        )
        tool = Message(
            "tool", f"# contents of mod_{turn}.py\n" + ("x = 1\n" * 40),
            tool_call_id=call_id, tool_name="read",
        )
        seq += 1
        events.append(DurableSessionEvent(
            session_id, seq, "message_committed", message=assistant,
            run_id="run-1", turn_id=f"run-1:turn:{turn}",
        ))
        seq += 1
        events.append(DurableSessionEvent(
            session_id, seq, "message_committed", message=tool,
            run_id="run-1", turn_id=f"run-1:turn:{turn}",
        ))
        history.extend((assistant, tool))
        snapshots.append(tuple(history))

    seq += 1
    events.append(DurableSessionEvent(
        session_id, seq, "message_committed",
        message=Message("assistant", "Fixed and verified."),
        run_id="run-1", turn_id="run-1:turn:5",
    ))
    return tuple(events), snapshots


def _usage_events(
    session_id: str,
    per_turn_input: tuple[int, ...],
    per_turn_cached: tuple[int, ...],
    per_turn_output: tuple[int, ...],
) -> tuple:
    out = []
    for idx, (inp, cached, out_tok) in enumerate(
        zip(per_turn_input, per_turn_cached, per_turn_output, strict=True), start=1
    ):
        ctx = _ctx(idx, session_id=session_id)
        out.append(make_agent_event(
            "model_usage",
            "live",
            payload={
                "input_tokens": inp,
                "output_tokens": out_tok,
                "total_tokens": inp + out_tok,
                "cached_input_tokens": cached,
            },
            source="model",
            session_id=session_id,
            run_id=ctx.run_id,
            turn_id=ctx.turn_id,
            request_id=ctx.request_id,
        ))
    return tuple(out)


async def run_demo() -> dict[str, object]:
    # Verify removed legacy placement fails fast.
    rejected_after_system = False
    try:
        BudgetFeedback(20, 1000, placement="after_system")  # type: ignore[arg-type]
    except ValueError:
        rejected_after_system = True
    assert rejected_after_system, "after_system placement must be rejected"

    target = ModelRequestTarget("fake", "deepseek-v4-flash")
    # 5 turns of realistic growing context (in tokens).
    inputs = (4_000, 12_000, 22_000, 34_000, 48_000)
    outputs = (500, 600, 700, 800, 900)

    # 1) Legacy head injection: only 1,024 tokens cached on turns 2..5.
    legacy_events, legacy_snaps = _canonical_fixture("legacy-head")
    legacy_requests = tuple(
        RecordedModelRequest(
            _ctx(idx, session_id="legacy-head"),
            target,
            (snap[0], Message("system", f"remaining_seconds={600 - idx * 10}"), *snap[1:]),
        )
        for idx, snap in enumerate(legacy_snaps, start=1)
    )
    legacy_observer = _usage_events(
        "legacy-head", inputs, (0, 1_024, 1_024, 1_024, 1_024), outputs,
    )

    # 2) Current late_only_tail: turns 1..5 stay silent during exploration (max_requests=20),
    #    preserving 100% of the previous turn's prefix.
    tail_events, tail_snaps = _canonical_fixture("tail-clean")
    feedback = BudgetFeedback(20, 1_000, clock=lambda: 0.0, placement="late_only_tail")
    tail_requests = []
    for idx, snap in enumerate(tail_snaps, start=1):
        ctx = _ctx(idx, session_id="tail-clean")
        projected = await feedback.prepare(ctx, ContextPlan(snap, len(snap)))
        tail_requests.append(RecordedModelRequest(ctx, target, projected.messages))
    tail_observer = _usage_events(
        "tail-clean", inputs, (0, 4_000, 12_000, 22_000, 34_000), outputs,
    )

    tiers = {
        "1x_no_discount": ModelPrice(Decimal("2.00"), Decimal("8.00"), Decimal("2.00")),
        "10x_discount": ModelPrice(Decimal("2.00"), Decimal("8.00"), Decimal("0.20")),
        "50x_discount_bailian_busy": ModelPrice(Decimal("2.00"), Decimal("8.00"), Decimal("0.04")),
    }

    comparison: dict[str, object] = {
        "after_system_rejected": rejected_after_system,
        "tiers": {},
    }
    tier_results: dict[str, object] = {}
    for tier_name, price in tiers.items():
        legacy_insp = build_trajectory_inspection(
            "legacy-head", legacy_events,
            requests=legacy_requests, observer_events=legacy_observer, price=price,
        )
        tail_insp = build_trajectory_inspection(
            "tail-clean", tail_events,
            requests=tuple(tail_requests), observer_events=tail_observer, price=price,
        )
        l_diag = legacy_insp.diagnostics
        t_diag = tail_insp.diagnostics
        assert l_diag.cache_aware_cost is not None and t_diag.cache_aware_cost is not None
        savings_pct = round((1.0 - t_diag.cache_aware_cost / l_diag.cache_aware_cost) * 100, 1)
        tier_results[tier_name] = {
            "legacy_head_injection": {
                "cache_hit_ratio": round(l_diag.cache_hit_ratio, 4),
                "prefix_breaks_by_reason": dict(l_diag.prefix_breaks_by_reason),
                "prefix_break_recomputed_input_tokens": l_diag.prefix_break_recomputed_input_tokens,
                "conservative_cost": l_diag.conservative_cost,
                "cache_aware_cost": l_diag.cache_aware_cost,
            },
            "late_only_tail": {
                "cache_hit_ratio": round(t_diag.cache_hit_ratio, 4),
                "prefix_breaks_by_reason": dict(t_diag.prefix_breaks_by_reason),
                "prefix_break_recomputed_input_tokens": t_diag.prefix_break_recomputed_input_tokens,
                "conservative_cost": t_diag.conservative_cost,
                "cache_aware_cost": t_diag.cache_aware_cost,
            },
            "cache_aware_cost_savings_pct": savings_pct,
        }
    comparison["tiers"] = tier_results
    return comparison


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_demo()), ensure_ascii=False, indent=2))
