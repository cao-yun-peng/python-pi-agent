"""Offline deterministic tests for τ²-bench style retail adapter & API-only boundary."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
import unittest

from pi_agent_py.api import Finish, TextDelta, TokenUsage, ToolCall
from pi_agent_py.testing import FakeProvider

_DOMAIN_ROOT = Path(__file__).resolve().parents[1] / "evaluation" / "domains"
if str(_DOMAIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_DOMAIN_ROOT))

from tau2_retail.domain_env import GoldAction, RetailTicketTask  # noqa: E402
from tau2_retail.harness import compare_retail_arms, run_retail_ticket  # noqa: E402


def _sample_task() -> RetailTicketTask:
    return RetailTicketTask(
        task_id="retail-cancel-001",
        user_instruction="Please cancel my pending order ORD-100 because I ordered the wrong size.",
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


class Tau2DomainAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_tau2_adapter_imports_strictly_only_pi_agent_py_api(self):
        pkg_dir = _DOMAIN_ROOT / "tau2_retail"
        violations: list[str] = []
        for py_file in sorted(pkg_dir.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("pi_agent_py") and alias.name != "pi_agent_py.api":
                            violations.append(f"{py_file.name}:{node.lineno} -> {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod.startswith("pi_agent_py") and mod != "pi_agent_py.api":
                        violations.append(f"{py_file.name}:{node.lineno} -> {mod}")
        self.assertEqual(violations, [], f"internal pi_agent_py imports forbidden: {violations}")

    async def test_ghost_resolution_is_detected_and_auditable_evidence_reconciled(self):
        task = _sample_task()

        # Ghost resolution: agent claims cancelled without calling write tool.
        ghost_provider = FakeProvider([
            [TokenUsage(200, 30, 230, 0), TextDelta("Your order ORD-100 is cancelled!"), Finish("stop")],
        ])
        ghost_trial = await run_retail_ticket(task, provider=ghost_provider, arm="t0_single", trial_index=1)
        self.assertFalse(ghost_trial.resolved)
        self.assertTrue(ghost_trial.evidence.ghost_resolution)
        self.assertFalse(ghost_trial.evidence.evidence_chain_complete)
        self.assertEqual(ghost_trial.evidence.write_events, ())

        # Valid resolution: reads order, calls cancel_pending_order with approval.
        valid_provider = FakeProvider([
            [TokenUsage(200, 20, 220, 0), ToolCall("c1", "get_order_details", {"order_id": "ORD-100"}), Finish("tool_calls")],
            [TokenUsage(320, 25, 345, 200), ToolCall("c2", "cancel_pending_order", {"order_id": "ORD-100", "reason": "wrong size"}), Finish("tool_calls")],
            [TokenUsage(450, 20, 470, 320), TextDelta("Order ORD-100 has been cancelled and refunded."), Finish("stop")],
        ])
        valid_trial = await run_retail_ticket(task, provider=valid_provider, arm="t0_single", trial_index=2)
        self.assertTrue(valid_trial.resolved)
        self.assertFalse(valid_trial.evidence.ghost_resolution)
        self.assertTrue(valid_trial.evidence.evidence_chain_complete)
        self.assertEqual(len(valid_trial.evidence.write_events), 1)
        self.assertEqual(valid_trial.evidence.write_events[0]["tool_name"], "cancel_pending_order")
        self.assertTrue(any(r["call_id"] == "c2" and r["approved"] is True for r in valid_trial.evidence.approval_records))

    async def test_t0_vs_t1_controlled_comparison_and_pass_pow_k(self):
        task = _sample_task()

        # t0_single: trial 1 succeeds, trial 2 produces ghost resolution -> pass@1=0.5, pass^2=0.0
        t0_p1 = FakeProvider([
            [TokenUsage(200, 20, 220, 0), ToolCall("c1", "cancel_pending_order", {"order_id": "ORD-100", "reason": "wrong size"}), Finish("tool_calls")],
            [TokenUsage(320, 20, 340, 200), TextDelta("Cancelled."), Finish("stop")],
        ])
        t0_p2 = FakeProvider([
            [TokenUsage(200, 20, 220, 0), TextDelta("Cancelled!"), Finish("stop")],
        ])
        t0_trials = [
            await run_retail_ticket(task, provider=t0_p1, arm="t0_single", trial_index=1),
            await run_retail_ticket(task, provider=t0_p2, arm="t0_single", trial_index=2),
        ]

        # t1_single_plus_verifier: trial 2 ghost resolution is caught by fresh verifier -> rework succeeds!
        t1_p1 = FakeProvider([
            [TokenUsage(200, 20, 220, 0), ToolCall("c1", "cancel_pending_order", {"order_id": "ORD-100", "reason": "wrong size"}), Finish("tool_calls")],
            [TokenUsage(320, 20, 340, 200), TextDelta("Cancelled."), Finish("stop")],
        ])
        t1_v1 = FakeProvider([
            [TokenUsage(180, 20, 200, 0), TextDelta(json.dumps({"accepted": True, "defects": [], "summary": "Verified."})), Finish("stop")],
        ])
        t1_p2 = FakeProvider([
            [TokenUsage(200, 20, 220, 0), TextDelta("Cancelled!"), Finish("stop")],
            [TokenUsage(300, 20, 320, 200), ToolCall("c2", "cancel_pending_order", {"order_id": "ORD-100", "reason": "wrong size"}), Finish("tool_calls")],
            [TokenUsage(420, 20, 440, 300), TextDelta("Actually cancelled now."), Finish("stop")],
        ])
        t1_v2 = FakeProvider([
            [TokenUsage(180, 20, 200, 0), TextDelta(json.dumps({"accepted": False, "defects": ["ORD-100 is still pending in DB"], "summary": "Ghost resolution."})), Finish("stop")],
            [TokenUsage(190, 20, 210, 0), TextDelta(json.dumps({"accepted": True, "defects": [], "summary": "Verified cancelled."})), Finish("stop")],
        ])
        t1_trials = [
            await run_retail_ticket(task, provider=t1_p1, verifier_provider=t1_v1, arm="t1_single_plus_verifier", trial_index=1),
            await run_retail_ticket(task, provider=t1_p2, verifier_provider=t1_v2, arm="t1_single_plus_verifier", trial_index=2),
        ]

        report = compare_retail_arms(t0_trials, t1_trials)
        self.assertEqual(report["t0_single"]["pass_at_1"], 0.5)
        self.assertEqual(report["t0_single"]["pass_pow_k"], 0.0)
        self.assertEqual(report["t0_single"]["ghost_resolution_rate"], 0.5)
        self.assertEqual(report["t1_single_plus_verifier"]["pass_at_1"], 1.0)
        self.assertEqual(report["t1_single_plus_verifier"]["pass_pow_k"], 1.0)
        self.assertEqual(report["t1_single_plus_verifier"]["ghost_resolution_rate"], 0.0)
        self.assertGreater(report["coordination_overhead_pct"], 0.0)


if __name__ == "__main__":
    unittest.main()
