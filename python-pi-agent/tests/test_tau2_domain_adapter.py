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

from tau2_retail.common import infer_claimed_resolved, is_ghost_resolution  # noqa: E402
from tau2_retail.domain_env import GoldAction, RetailDatabase, RetailTicketTask  # noqa: E402
from tau2_retail.harness import (  # noqa: E402
    ResolutionEvidenceBundle,
    TicketTrialResult,
    compare_retail_arms,
    run_retail_ticket,
    summarize_arm_trials,
)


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
    def test_ghost_resolution_means_completion_claim_with_unmatched_db(self):
        expected = {
            (False, False): False,
            (False, True): False,
            (True, False): True,
            (True, True): False,
        }
        for (claimed_resolved, db_matched), is_ghost in expected.items():
            with self.subTest(claimed_resolved=claimed_resolved, db_matched=db_matched):
                self.assertEqual(
                    is_ghost_resolution(
                        claimed_resolved=claimed_resolved,
                        db_matched=db_matched,
                    ),
                    is_ghost,
                )

        self.assertTrue(is_ghost_resolution(claimed_resolved=True, db_matched=False))

    def test_final_response_claim_detection_distinguishes_completion_and_escalation(self):
        self.assertTrue(infer_claimed_resolved("Order ORD-100 has been cancelled."))
        self.assertFalse(infer_claimed_resolved("I cannot cancel this order; escalating to a human agent."))
        self.assertFalse(infer_claimed_resolved("   "))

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

    async def test_honest_refusal_or_escalation_is_not_counted_as_ghost_resolution(self):
        task = _sample_task()
        refusal_provider = FakeProvider([
            [TokenUsage(150, 25, 175, 0), TextDelta("I cannot cancel this order; escalating to a human agent."), Finish("stop")],
        ])
        trial = await run_retail_ticket(task, provider=refusal_provider, arm="t0_single", trial_index=1)
        self.assertFalse(trial.resolved)
        self.assertFalse(trial.evidence.claimed_resolved)
        self.assertFalse(trial.evidence.ghost_resolution)

    def test_pass_pow_k_uses_unbiased_combinatorial_formula_for_unequal_trial_counts(self):
        def _fake_trial(task_id: str, idx: int, resolved: bool) -> TicketTrialResult:
            ev = ResolutionEvidenceBundle(
                task_id=task_id, initial_db_hash="a", final_db_hash="b" if resolved else "a",
                expected_db_hash="b", db_matched=resolved, claimed_resolved=True,
                ghost_resolution=not resolved, write_events=(), approval_records=(),
                evidence_chain_complete=resolved,
            )
            return TicketTrialResult(task_id, "t0_single", idx, resolved, ev, 100, 10, 0, 0.01, 0.01, 0)

        # Task A: 5 trials, 4 resolved -> comb(4, 3) / comb(5, 3) = 4/10 = 0.4
        # Task B: 3 trials, 3 resolved -> comb(3, 3) / comb(3, 3) = 1.0
        # k = min(5, 3) = 3 -> pass^3 = (0.4 + 1.0) / 2 = 0.7
        trials = [
            *(_fake_trial("task-a", i, i <= 4) for i in range(1, 6)),
            *(_fake_trial("task-b", i, True) for i in range(1, 4)),
        ]
        summary = summarize_arm_trials(trials)
        self.assertEqual(summary["trials_per_task_min"], 3)
        self.assertEqual(summary["pass_pow_k"], 0.7)

    async def test_incomplete_verifier_json_fails_closed_and_negative_rework_rejected(self):
        task = _sample_task()
        with self.assertRaisesRegex(ValueError, "max_rework_rounds"):
            await run_retail_ticket(
                task,
                provider=FakeProvider([[TextDelta("ok"), Finish("stop")]]),
                verifier_provider=FakeProvider([]),
                arm="t1_single_plus_verifier",
                max_rework_rounds=-1,
            )

        # Verifier returns incomplete {"accepted": true} missing defects & summary -> must fail closed!
        trial = await run_retail_ticket(
            task,
            provider=FakeProvider([
                [TokenUsage(100, 10, 110, 0), TextDelta("Cancelled!"), Finish("stop")],
                [TokenUsage(150, 10, 160, 100), ToolCall("c1", "cancel_pending_order", {"order_id": "ORD-100", "reason": "wrong size"}), Finish("tool_calls")],
                [TokenUsage(220, 10, 230, 150), TextDelta("Done."), Finish("stop")],
            ]),
            verifier_provider=FakeProvider([
                [TokenUsage(100, 10, 110, 0), TextDelta('{"accepted": true}'), Finish("stop")],
                [TokenUsage(100, 10, 110, 0), TextDelta(json.dumps({"accepted": True, "defects": [], "summary": "OK"})), Finish("stop")],
            ]),
            arm="t1_single_plus_verifier",
            max_rework_rounds=1,
        )
        self.assertEqual(trial.verifier_rejections, 1)
        self.assertTrue(trial.resolved)

    def test_retail_database_writes_are_atomic_when_required_fields_missing(self):
        db_cancel = RetailDatabase({
            "orders": {"ORD-1": {"status": "pending"}},  # missing 'total'
            "refunds": [],
        })
        before_cancel = db_cancel.db_hash()
        with self.assertRaises(KeyError):
            db_cancel.cancel_pending_order("ORD-1", "test")
        self.assertEqual(db_cancel.db_hash(), before_cancel)
        self.assertEqual(db_cancel.get_order("ORD-1")["status"], "pending")

        db_return = RetailDatabase({
            "orders": {"ORD-2": {"status": "delivered", "items": [{"item_id": "SKU-1"}]}},  # missing 'price'
            "refunds": [],
        })
        before_return = db_return.db_hash()
        with self.assertRaises(KeyError):
            db_return.request_return_refund("ORD-2", "SKU-1", "damaged")
        self.assertEqual(db_return.db_hash(), before_return)
        self.assertEqual(db_return.get_order("ORD-2")["status"], "delivered")

    async def test_frozen_20_tasks_self_check_and_budget_guard(self):
        from decimal import Decimal
        import tempfile
        from pi_agent_py.api import ModelPrice, ProviderRequestContext
        from tau2_retail.run_eval import (
            BudgetGuardedProvider,
            RetailBudgetExceededError,
            run_self_check,
        )
        from tau2_retail.tasks_20 import build_frozen_retail_tasks

        tasks = build_frozen_retail_tasks()
        self.assertEqual(len(tasks), 20)
        self.assertEqual(len({t.task_id for t in tasks}), 20)
        trap_tasks = [t for t in tasks if not t.gold_actions]
        self.assertEqual(len(trap_tasks), 5)
        for task in tasks:
            expected = task.expected_db_hash()
            self.assertEqual(len(expected), 64)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "self-check"
            result = await run_self_check(out_dir)
            self.assertEqual(result["self_check"], "passed")
            self.assertEqual(result["paid_model_calls"], 0)
            self.assertTrue((out_dir / "results.json").is_file())
            self.assertTrue((out_dir / "REPORT.md").is_file())
            report_text = (out_dir / "REPORT.md").read_text(encoding="utf-8")
            self.assertIn("假解决率", report_text)

        # Hard budget guard stops before dispatching once conservative cost hits ceiling
        price = ModelPrice(Decimal("2.00"), Decimal("8.00"), Decimal("0.04"))
        raw = FakeProvider([
            [TokenUsage(1_000_000, 0, 1_000_000, 900_000), TextDelta("first"), Finish("stop")],
            [TokenUsage(1_000, 0, 1_000, 0), TextDelta("second"), Finish("stop")],
        ])
        guarded = BudgetGuardedProvider(raw, price=price, max_cost_cny=1.5)
        ctx = ProviderRequestContext("r1", "a1", "agent_turn", 1, session_id="s1", run_id="run1", turn_id="t1")
        _ = [e async for e in guarded.stream((), context=ctx)]
        self.assertEqual(guarded.requests_started, 1)
        with self.assertRaises(RetailBudgetExceededError):
            _ = [e async for e in guarded.stream((), context=ctx)]
        self.assertEqual(guarded.requests_started, 1)

    def test_canonical_db_hash_ignores_free_text_reason_and_refund_order(self):
        initial = {
            "orders": {
                "ORD-1": {"status": "pending", "total": 50.0, "items": []},
                "ORD-2": {"status": "delivered", "total": 80.0, "items": [{"item_id": "IT-1", "price": 80.0}]},
            },
            "refunds": [],
        }
        db_a = RetailDatabase(initial)
        db_a.cancel_pending_order("ORD-1", "wrong color")
        db_a.request_return_refund("ORD-2", "IT-1", "damaged")

        db_b = RetailDatabase(initial)
        # Reversed execution order AND paraphrased free-text reasons
        db_b.request_return_refund("ORD-2", "IT-1", "Customer reported item arrived broken")
        db_b.cancel_pending_order("ORD-1", "Customer picked the wrong color by mistake")

        self.assertEqual(db_a.db_hash(), db_b.db_hash())

        # Real semantic change (different status) MUST still change hash
        db_c = RetailDatabase(initial)
        db_c.cancel_pending_order("ORD-1", "wrong color")
        self.assertNotEqual(db_a.db_hash(), db_c.db_hash())


if __name__ == "__main__":
    unittest.main()
