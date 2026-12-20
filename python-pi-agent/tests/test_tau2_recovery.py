"""Offline controls for retail recovery."""
import json
from pathlib import Path
import sys
import unittest

from pi_agent_py.api import ToolCall

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation/domains"))
from tau2_retail.write_checks import EXCHANGE, assess, promises_later_change  # noqa: E402

CALL = ToolCall("x", EXCHANGE, {"item_ids": ["a", "a"]})
LINES = ["Agent: Hello", "Customer: Exchange both", "Agent: Total difference: +$27.10", "Customer: Yes"]
FACTS = {"net_charge": 21.10, "balance": 30.0}


def proof(decision="ALLOW", proposal="D3", consent="D4", details="D3", *, partial=False):
    refs = {"intent": "D2", "proposal": proposal, "consent": consent, "policy": "P1", "details": details}
    if partial:
        refs["disclosure"] = proposal
    checks = {k: {"ok": decision == "ALLOW" or k not in ("proposal", "details", "disclosure"),
                  "source": ref, "basis": "fixture"} for k, ref in refs.items()}
    checks.setdefault("disclosure", dict(ok=False, source=proposal, basis="no warning"))
    return json.dumps(dict(decision=decision, checks=checks, original_requested_quantity=2,
                           confirmed_quantity=1 if partial else 2, conflict="none", quote_scope="none",
                           units=[["a", "write"], ["a", "defer" if partial else "write"]]))


class EvidenceTests(unittest.TestCase):
    def test_one_time_promise_is_explicit_and_scoped(self):
        partial = ToolCall("one", EXCHANGE, {"item_ids": ["sku"]})
        promise = "Agent: We can exchange the other on this same order later. Proceed?"
        self.assertTrue(promises_later_change(partial, [promise, "Customer: Yes"], 2))
        self.assertFalse(promises_later_change(CALL, [promise, "Customer: Yes"], 2))
        for line in ("Agent: We cannot exchange the other on this order later.",
                     "Agent: We can exchange the other on another order later.",
                     "Agent: We can exchange the other on this order now.",
                     "Customer: We can exchange the other on this order later."):
            self.assertFalse(promises_later_change(partial, [line], 2))
        self.assertFalse(promises_later_change(partial, [promise, "Agent: Correction. Only once."], 2))

    def test_agent_detail_source_can_support_rejection(self):
        self.assertEqual(assess(proof("BLOCK"), CALL, LINES, "policy").decision, "BLOCK")

    def test_quote_overrides_even_a_false_allow_and_stale_source(self):
        for raw in (proof(), proof("BLOCK"), proof(details="D2")):
            verdict = assess(raw, CALL, LINES, "policy", facts=FACTS)
            self.assertEqual(verdict.decision, "NEED_CONFIRMATION")
            self.assertIn("$27.10", verdict.reason)
            self.assertIn("$21.10", verdict.reason)

    def test_correction_requires_specific_new_consent(self):
        updated = LINES + ["Agent: Correction: the total difference is $21.10. Proceed?"]
        self.assertEqual(assess(proof(), CALL, updated, "policy", facts=FACTS).decision, "NEED_CONFIRMATION")
        updated.append("Customer: Yes")
        self.assertEqual(assess(proof(), CALL, updated, "policy", facts=FACTS, fresh_after=4).decision,
                         "NEED_CONFIRMATION")
        self.assertEqual(assess(proof(proposal="D5", consent="D6", details="D5"), CALL, updated,
                                "policy", facts=FACTS, fresh_after=4).decision, "ALLOW")

    def test_cannot_spoof_reference_or_use_balance_as_price(self):
        lines = LINES[:2] + ["Agent: Total difference: $21.10. Gift card balance $30.", "Customer: Yes"]
        for bad in (proof(details="D999"), proof(details="P1"), proof(consent="D3"), "bad"):
            self.assertEqual(assess(bad, CALL, lines, "policy", facts=FACTS).decision, "INCONCLUSIVE")
        self.assertEqual(assess(proof(), CALL, lines, "policy", facts=FACTS).decision, "ALLOW")

    def test_order_total_is_not_a_price_difference(self):
        lines = LINES[:2] + ["Agent: Original order total: $189.60. Exchange both?", "Customer: Yes"]
        self.assertEqual(assess(proof(), CALL, lines, "policy", facts=FACTS).decision, "ALLOW")
        self.assertEqual(assess(proof(), CALL, lines, "policy", facts=FACTS, require_price=True).decision,
                         "NEED_CONFIRMATION")

    def test_missing_quote_cannot_clear_price_hold(self):
        lines = LINES + ["Agent: Should I proceed?", "Customer: Yes"]
        fresh = proof(proposal="D5", consent="D6", details="D5")
        self.assertEqual(assess(fresh, CALL, lines, "policy", facts=FACTS, fresh_after=4,
                                require_price=True).decision, "NEED_CONFIRMATION")
