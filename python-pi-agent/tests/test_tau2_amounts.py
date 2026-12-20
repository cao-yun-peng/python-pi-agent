"""Offline controls for retail amounts."""
from decimal import Decimal
import json
from pathlib import Path
import sys
import unittest

from pi_agent_py.api import ToolCall

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation/domains"))
from tau2_retail.write_checks import EXCHANGE, MODIFY, RETURN, assess, quoted_charge  # noqa: E402


def proof(qty=1, proposal=3, consent=4):
    refs = dict(intent="D2", proposal=f"D{proposal}", consent=f"D{consent}", policy="P1", details=f"D{proposal}")
    checks = {k: dict(source=v, ok=True, basis="fixture") for k, v in refs.items()}
    checks["disclosure"] = dict(source=f"D{proposal}", ok=False, basis="no warning")
    return json.dumps(dict(decision="ALLOW", original_requested_quantity=qty, confirmed_quantity=qty,
                           checks=checks, units=[["a", "write"]] * qty, conflict="none", quote_scope="none"))


def check(line, signed, name=EXCHANGE, **kwargs):
    dialogue = ["Agent: Hi", "Customer: Change it", "Agent: " + line, "Customer: Yes"]
    return assess(proof(), ToolCall("call", name, {"item_ids": ["a"]}), dialogue, "policy",
                  facts={"net_charge": signed}, **kwargs)


class AmountTests(unittest.TestCase):
    def test_another_orders_zero_difference_is_not_a_return_quote(self):
        call = ToolCall("r", RETURN, {"order_id": "#W1234567", "item_ids": ["a"]})
        for refund, hold, expected in [
            ("", False, "ALLOW"), ("", True, "NEED_CONFIRMATION"),
            ("Refund: $25", True, "ALLOW"), ("Refund: $24", False, "NEED_CONFIRMATION"),
        ]:
            summary = ("Agent: The exchange has no price difference.\n"
                       f"**Return for order #W1234567** {refund}\n"
                       "**Exchange for order #W7654321** no price difference.")
            lines = ["Agent: Hi", "Customer: Return and exchange", summary, "Customer: Yes"]
            v = assess(proof(), call, lines, "policy", facts={"net_charge": -25}, require_price=hold)
            self.assertEqual(v.decision, expected)

    def test_refund_disambiguates_unsigned_difference_only(self):
        refund = "\n- **Refund:** $17.99 to the original card"
        corrected = "The verified price difference is **$17.99**, not $18.00." + refund
        self.assertEqual(check(corrected, -17.99, MODIFY, require_price=True).decision, "ALLOW")
        for phrase in ("You pay $17.99", "Total difference: +$17.99", "Price difference: $18",
                       "Price difference: $17.99 (customer pays)"):
            self.assertEqual(check(phrase + refund, -17.99, MODIFY).decision, "NEED_CONFIRMATION")

    def test_extra_disclosure_cannot_hide_or_waive_a_known_price_error(self):
        obj = json.loads(proof(2))
        obj["decision"] = "BLOCK"
        obj["checks"]["proposal"]["ok"] = False
        obj["checks"]["disclosure"]["source"] = "D2"
        call = ToolCall("call", EXCHANGE, {"item_ids": ["a", "a"]})
        for net, expected in [(21.1, "NEED_CONFIRMATION"), (27.1, "INCONCLUSIVE")]:
            lines = ["Agent: Hi", "Customer: Exchange both", "Agent: Total difference: +$27.10", "Customer: Yes"]
            verdict = assess(json.dumps(obj), call, lines, "policy", facts={"net_charge": net})
            self.assertEqual(verdict.decision, expected)
            if net == 21.1:
                self.assertTrue(verdict.requires_price)
                self.assertIn("$21.10", verdict.reason)

    def test_real_world_formats(self):
        for line, amount in [
            ("**Price difference:** $51.05 − $46.85 = **$4.20** (you'll need to pay this amount)", "4.20"),
            ("Price difference: $51.05 - $46.85 = $4.20", "4.20"),
            ("Refund: $153.23 - $135.24 = $17.99", "-17.99"),
            ("Price difference: $153.23 − $135.24 = $17.99 back to you", "-17.99"),
            ("Total difference: $6.32 + $14.78 = +$21.10, gift card balance $30", "21.10"),
            ("Refund: $18.00 to your card", "-18.00"),
            ("Refund: $17.99\n- Payment: gift card", "-17.99"),
            ("No additional charge. Refund: $17.99.", "-17.99"),
            ("Total difference: $21.10\n- Balance: $30", "21.10"),
            ("Price difference: $46.85 - $51.05 = -$4.20", "-4.20"),
            ("Price difference: $17.99 refund to your original payment method", "-17.99"),
            ("You'll receive a $17.99 refund.", "-17.99"),
            ("Total refund: $1,320.15", "-1320.15"),
            ("Total difference: -$17.99", "-17.99"),
            ("No price difference. Card balance $30.", "0"),
            ("Total difference: $0.00", "0"),
            ("No additional charge.", "0"),
        ]:
            with self.subTest(line=line):
                self.assertEqual(quoted_charge("Agent: " + line), Decimal(amount))
                self.assertEqual(check(line, float(amount)).decision, "ALLOW")

    def test_wrong_amount_direction_and_zero(self):
        for name, text, expected, feedback in [
            (MODIFY, "Refund: $18.00", -17.99, "$17.99"),
            (RETURN, "Total refund: $35.00", -36, "$36.00"),
            (EXCHANGE, "Total difference: +$27.10", 21.1, "$21.10"),
            (MODIFY, "Refund: $4.20", 4.2, "$4.20"),
            (EXCHANGE, "Total difference: +$4.20", -4.2, "$4.20"),
            (EXCHANGE, "No price difference", 4.2, "$4.20"),
            (EXCHANGE, "Total difference: $4.20", 0, "$0.00"),
            (MODIFY, "Refund: $4.20", 0, "$0.00"),
            (EXCHANGE, "Total difference: $0.00", -4.20, "$4.20"),
            (MODIFY, "No price difference. Refund: $17.99", -17.99, "$17.99"),
            (MODIFY, "You pay $17.99 refund", -17.99, "$17.99"),
        ]:
            with self.subTest(text=text, expected=expected):
                result = check(text, expected, name)
                self.assertEqual(result.decision, "NEED_CONFIRMATION")
                self.assertTrue(result.requires_price)
                self.assertIn(feedback, result.reason)
                if expected < 0:
                    self.assertIn("refund", result.reason.lower())

    def test_price_hold_never_clears_with_unrelated_amount(self):
        for amount in (0, -17.99, 4.20):
            self.assertEqual(check("Card balance $30. Proceed?", amount, require_price=True).decision,
                             "NEED_CONFIRMATION")
        for text in ("Gift card balance: $21.10", "Order total: $18", "Items $18 and $35",
                     "Price difference: $51.05 -", "Total difference: $18.555"):
            self.assertIsNone(quoted_charge("Agent: " + text))
        self.assertIsNone(quoted_charge("Customer: Refund: $18.00"))

    def test_arithmetic_error_cannot_pass_or_treat_operand_as_quote(self):
        for text in ("Price difference: $51.05 - $46.85 = $5.20", "Price difference: $51.05 - $45.85 = $4.20",
                     "Total difference: $6.32 + $14.78 = $27.10", "Refund: $18.00. Refund: $17.99."):
            with self.subTest(text=text):
                v = check(text, -17.99 if text.startswith("Refund") else 4.20)
                self.assertEqual(v.decision, "NEED_CONFIRMATION")
                self.assertNotIn("quoted $51.05", v.reason)
