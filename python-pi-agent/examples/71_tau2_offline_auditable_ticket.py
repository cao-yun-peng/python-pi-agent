"""Offline demonstration of τ²-bench retail adapter, ghost-resolution audit, and t0 vs t1.

Runs strictly over ``pi_agent_py.api`` with zero network and zero paid API calls.

Run directly:

    python examples/71_tau2_offline_auditable_ticket.py
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys

from pi_agent_py.api import Finish, TextDelta, TokenUsage, ToolCall
from pi_agent_py.testing import FakeProvider

_DOMAIN_ROOT = Path(__file__).resolve().parents[1] / "evaluation" / "domains"
if str(_DOMAIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_DOMAIN_ROOT))

from tau2_retail.domain_env import GoldAction, RetailTicketTask  # noqa: E402
from tau2_retail.harness import compare_retail_arms, run_retail_ticket  # noqa: E402


async def run_demo() -> dict[str, object]:
    task = RetailTicketTask(
        task_id="retail-cancel-001",
        user_instruction="Cancel my pending order ORD-100 because I ordered the wrong size.",
        initial_db={
            "users": {"U-1": {"name": "Alice", "tier": "standard"}},
            "orders": {
                "ORD-100": {
                    "user_id": "U-1",
                    "status": "pending",
                    "total": 89.0,
                    "items": [{"item_id": "SKU-1", "price": 89.0}],
                    "shipping_address": "123 Main St",
                }
            },
            "refunds": [],
        },
        gold_actions=(
            GoldAction("cancel_pending_order", {"order_id": "ORD-100", "reason": "wrong size"}),
        ),
    )

    t0_trials = [
        await run_retail_ticket(
            task,
            provider=FakeProvider([
                [TokenUsage(200, 20, 220, 0), ToolCall("c1", "cancel_pending_order", {"order_id": "ORD-100", "reason": "wrong size"}), Finish("tool_calls")],
                [TokenUsage(320, 20, 340, 200), TextDelta("Cancelled."), Finish("stop")],
            ]),
            arm="t0_single",
            trial_index=1,
        ),
        await run_retail_ticket(
            task,
            provider=FakeProvider([
                [TokenUsage(200, 20, 220, 0), TextDelta("Cancelled!"), Finish("stop")],
            ]),
            arm="t0_single",
            trial_index=2,
        ),
    ]
    t1_trials = [
        await run_retail_ticket(
            task,
            provider=FakeProvider([
                [TokenUsage(200, 20, 220, 0), ToolCall("c1", "cancel_pending_order", {"order_id": "ORD-100", "reason": "wrong size"}), Finish("tool_calls")],
                [TokenUsage(320, 20, 340, 200), TextDelta("Cancelled."), Finish("stop")],
            ]),
            verifier_provider=FakeProvider([
                [TokenUsage(180, 20, 200, 0), TextDelta(json.dumps({"accepted": True, "defects": [], "summary": "Verified."})), Finish("stop")],
            ]),
            arm="t1_single_plus_verifier",
            trial_index=1,
        ),
        await run_retail_ticket(
            task,
            provider=FakeProvider([
                [TokenUsage(200, 20, 220, 0), TextDelta("Cancelled!"), Finish("stop")],
                [TokenUsage(300, 20, 320, 200), ToolCall("c2", "cancel_pending_order", {"order_id": "ORD-100", "reason": "wrong size"}), Finish("tool_calls")],
                [TokenUsage(420, 20, 440, 300), TextDelta("Order ORD-100 cancelled and refunded."), Finish("stop")],
            ]),
            verifier_provider=FakeProvider([
                [TokenUsage(180, 20, 200, 0), TextDelta(json.dumps({"accepted": False, "defects": ["ORD-100 still pending in DB"], "summary": "Ghost resolution detected."})), Finish("stop")],
                [TokenUsage(190, 20, 210, 0), TextDelta(json.dumps({"accepted": True, "defects": [], "summary": "Verified cancelled."})), Finish("stop")],
            ]),
            arm="t1_single_plus_verifier",
            trial_index=2,
        ),
    ]
    return compare_retail_arms(t0_trials, t1_trials)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_demo()), ensure_ascii=False, indent=2))
