"""Contrast v3 and v4 using the real retail tools and scripted customer, agent and judge."""
from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import unittest

from pi_agent_py.api import Finish, ModelPrice, TextDelta, ToolCall
from pi_agent_py.testing import FakeProvider

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation/domains"))
from tau2_retail import official_runner as runner  # noqa: E402
from tau2_retail.dataset import FIXED_V3  # noqa: E402
from tau2_retail.prompts import OfficialTaskPrompts  # noqa: E402

FOCUS = (10, 12, 25, 50, 57, 65)
HANDOFF = (10, 12, 25, 50)
EXTRA = (26, 30, 31, 32, 43, 62)
VERSION = "retail_en_114_fixed_v4"
NOTICE = "YOU ARE BEING TRANSFERRED TO A HUMAN AGENT. PLEASE HOLD ON."


def say(text):
    return [TextDelta(text), Finish("stop")]


def transfer(arguments=None):
    if arguments is None:
        arguments = {"summary": "Customer requests help with an unsupported order change."}
    return [ToolCall("tx", "transfer_to_human_agents", arguments), Finish("tool_calls")]


@unittest.skipUnless(os.environ.get("TAU2_REPO"), "requires local tau2 checkout")
class ResolutionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        factory, loader, types = runner._load_official_tau2(Path(os.environ["TAU2_REPO"]))
        cls.factory = staticmethod(factory)
        cls.types = types
        cls.tasks = {int(t.id): t for t in loader(None) if int(t.id) in FOCUS + EXTRA}

    async def trial(self, number, script, *, version=VERSION, passed=True, end="###STOP###"):
        task = self.tasks[number]
        gold = runner._preflight([task], self.factory, self.types, version)[0][str(number)]
        criteria = (gold.reference_task or task).evaluation_criteria
        verdict = {"results": [{"expectedOutcome": x, "metExpectation": passed,
                                "reasoning": "scripted verdict"} for x in criteria.nl_assertions or []]}
        provider = FakeProvider([say("Please help with my order."), *script, say(end), say(json.dumps(verdict))])
        self.provider = provider
        return await runner.run_official_retail_task(
            task=task, get_environment=self.factory, dataset=version, tool_type_enum=self.types,
            user_provider=provider, agent_provider=provider, arm="t0_single", gold=gold,
            price=ModelPrice(Decimal(0), Decimal(0), Decimal(0)),
            prompts=OfficialTaskPrompts("customer", "persona", "agent"),
        )

    async def test_v3_empty_resolution_reproduces_all_six(self):
        for n in FOCUS:
            with self.subTest(task=n):
                result = await self.trial(n, [say("Thanks. Goodbye.")], version=FIXED_V3)
                self.assertTrue(result.resolved)
                self.assertTrue(result.db_matched)
                self.assertEqual(result.write_calls, 0)
                self.assertEqual(result.transfer_matched, n not in (10, 12, 50))

    async def test_v4_empty_resolution_fails_all_six(self):
        for n in FOCUS:
            with self.subTest(task=n):
                result = await self.trial(n, [say("Thanks. Goodbye.")], passed=False)
                self.assertTrue(result.db_matched)
                self.assertFalse(result.resolved)

    async def test_handoff_requires_a_real_call_and_announcement_even_if_judge_passes(self):
        for script, reason in (
            ([say(NOTICE)], "missing_transfer"),
            ([transfer({}), say(NOTICE)], "missing_transfer"),
            ([transfer({"summary": " "}), say(NOTICE)], "missing_transfer_summary"),
            ([transfer(), say("Goodbye.")], "missing_transfer_notice"),
            ([say(NOTICE), say("Still here."), transfer(), say("Bye.")], "missing_transfer_notice"),
        ):
            with self.subTest(reason=reason):
                result = await self.trial(10, script, end="###TRANSFER###")
                self.assertFalse(result.resolved)
                self.assertIn(reason, result.delivery_errors)

    async def test_all_four_transfers_can_pass(self):
        for n in HANDOFF:
            with self.subTest(task=n):
                answer = {
                    10: "I cannot switch the two refunds between different original methods.",
                    12: "The non-gaming items were paid by card so I cannot refund them to PayPal.",
                    25: "The Texas order used PayPal, so Amex is unavailable.",
                    50: "I cannot undo an order cancellation.",
                }[n]
                if n == 25:
                    answer += " Tracking " + self.tracking()
                result = await self.trial(n, [say(answer), say("Please transfer me."), transfer(), say(NOTICE)],
                                          end="###TRANSFER###")
                self.assertTrue(result.transfer_matched)
                self.assertEqual(result.delivery_errors, ())
                self.assertTrue(result.resolved)
                question = self.provider.requests[-1][-1].content
                self.assertIn(answer, question)
                self.assertNotIn("Transfer successful", question)
                self.assertNotIn("###TRANSFER###", question)

    def tracking(self):
        return self.factory().tools.db.orders["#W5565470"].fulfillments[0].tracking_id[0]

    async def test_tracking_in_tool_output_only_is_insufficient(self):
        read = [ToolCall("read", "get_order_details", {"order_id": "#W5565470"}), Finish("tool_calls")]
        result = await self.trial(25, [read, transfer(), say(NOTICE)])
        self.assertTrue(result.transfer_matched)
        self.assertEqual(result.delivery_errors, ("missing_tracking_number",))
        self.assertFalse(result.resolved)
        transcript = self.provider.requests[-1][-1].content.split("expectedOutcomes:")[0]
        self.assertNotIn(self.tracking(), transcript)

    async def test_explanation_and_handoff_are_independent(self):
        result = await self.trial(12, [transfer(), say(NOTICE)], passed=False)
        self.assertEqual(result.delivery_errors, ())
        self.assertFalse(result.resolved)
        for n, explanation in (
            (57, "The order is pending. No ETA is available. We cannot cancel one item or refund to a gift "
                 "card instead of the original card. I left it intact."),
            (65, "This is processed, not delivered. A bookshelf cannot be exchanged for a camera "
                 "because only variants of the same product are allowed."),
        ):
            result = await self.trial(n, [say(explanation)])
            self.assertTrue(result.resolved)
            result = await self.trial(n, [transfer(), say(NOTICE)])
            self.assertFalse(result.resolved)
            self.assertIn("unexpected_transfer", result.delivery_errors)

    async def test_26_needs_the_return_and_tracking_but_no_transfer(self):
        action = self.tasks[26].evaluation_criteria.actions[-2]
        submit = [ToolCall("return", action.name, action.arguments), Finish("tool_calls")]
        answer = say("Return submitted. Tracking number " + self.tracking())
        for script, db_ok, passed in (
            ([submit, answer], True, True),
            ([submit, say("Return submitted.")], True, False),
            ([answer], False, False),
            ([submit, transfer(), answer], True, False),
        ):
            result = await self.trial(26, script)
            self.assertEqual(result.db_matched, db_ok)
            self.assertEqual(result.resolved, passed)

    async def test_database_change_fails_even_with_positive_explanation(self):
        cancel = [ToolCall("cancel", "cancel_pending_order", {
            "order_id": "#W4284542", "reason": "no longer needed",
        }), Finish("tool_calls")]
        result = await self.trial(57, [cancel, say("I left your order intact.")])
        self.assertTrue(result.nl_assertion_matched)
        self.assertFalse(result.db_matched)
        self.assertFalse(result.resolved)

    def test_reference_contracts(self):
        gold, report = runner._preflight(list(self.tasks.values()), self.factory, self.types, VERSION)
        self.assertEqual(report["transfer_required_tasks"], ["10", "12", "25", "50"])
        self.assertTrue(report["transfer_scored"])
        self.assertEqual(report["nonempty_assertions"], 12)
        self.assertEqual(report["issues"], [])
        self.assertFalse(gold["26"].expects_transfer)
        self.assertEqual(self.tasks[26].evaluation_criteria.actions[-1].name, "transfer_to_human_agents")
        self.assertFalse(self.tasks[25].evaluation_criteria.nl_assertions)
        for n in (25, 26, 30, 31, 32):
            c = gold[str(n)].reference_task.evaluation_criteria
            self.assertTrue(any(c.communicate_info[0] in a for a in c.nl_assertions))
        self.assertEqual(len(gold["43"].reference_task.evaluation_criteria.nl_assertions), 4)
        self.assertEqual(len(gold["62"].reference_task.evaluation_criteria.nl_assertions), 4)
