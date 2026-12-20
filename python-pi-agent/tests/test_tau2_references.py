"""Offline regression tests for the three revised retail references."""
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
from tau2_retail.dataset import FIXED_V2  # noqa: E402
from tau2_retail.prompts import OfficialTaskPrompts  # noqa: E402
from tau2_retail.references import reference_tasks  # noqa: E402

VERSION = "retail_en_114_fixed_v3"


def say(text):
    return [TextDelta(text), Finish("stop")]


@unittest.skipUnless(os.environ.get("TAU2_REPO"), "requires local tau2 checkout")
class ReferenceTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        factory, loader, types = runner._load_official_tau2(Path(os.environ["TAU2_REPO"]))
        cls.factory = staticmethod(factory)
        cls.types = types
        cls.tasks = {int(t.id): t for t in loader(None) if int(t.id) in {52, 61, 64}}
        selected = list(cls.tasks.values())
        cls.legacy, _ = runner._preflight(selected, factory, types, FIXED_V2)
        cls.gold, cls.report = runner._preflight(selected, factory, types, VERSION)

    def test_repaired_references_and_isolation(self):
        self.assertEqual(self.report["issues"], [])
        self.assertEqual(self.report["nonempty_assertions"], 1)
        self.assertTrue(self.legacy["64"].write_error)
        self.assertEqual(self.gold["64"].db_hash, self.legacy["64"].db_hash)
        self.assertEqual(len(self.tasks[64].evaluation_criteria.actions), 8)
        self.assertFalse(self.tasks[52].evaluation_criteria.nl_assertions)
        self.assertEqual(self.gold["52"].db_hash, self.factory().get_db_hash())
        self.assertFalse(self.gold["52"].matches(self.legacy["52"].db_hash))
        self.assertEqual(self.report["accepted_state_counts"], {"52": 1, "61": 3, "64": 2})

    def test_catalog_choices_and_negative_controls(self):
        for n, allowed, rejected in (
            (61, ["8555936349", "1646531091", "6077640618"], ["6452271382", "4063058357"]),
            (64, ["6700049080", "6117189161"], ["5925362855", "7523669277"]),
        ):
            a = self.tasks[n].evaluation_criteria.actions[-1]
            gold = self.gold[str(n)]
            for sku in allowed + rejected:
                with self.subTest(task=n, sku=sku):
                    env = self.factory()
                    self.assertFalse(gold.matches(env.get_db_hash()))
                    order = env.make_tool_call(tool_name=a.name, **{**a.arguments, "new_item_ids": [sku]})
                    self.assertEqual(gold.matches(env.get_db_hash()), sku in allowed)
                    order.payment_history[-1].amount += 1
                    self.assertFalse(gold.matches(env.get_db_hash()))
            if n == 61:
                env = self.factory()
                db = env.tools.db
                user = db.users[db.orders[a.arguments["order_id"]].user_id]
                card = next(p.id for p in user.payment_methods.values() if p.source == "gift_card")
                env.make_tool_call(tool_name=a.name, **{**a.arguments, "payment_method_id": card})
                self.assertFalse(gold.matches(env.get_db_hash()))

    def test_candidate_selection_uses_stock_and_fails_closed_on_drift(self):
        db = self.factory().tools.db
        db.products["9924732112"].variants["6077640618"].available = False
        self.assertEqual(len(reference_tasks(self.tasks[61], db)), 2)
        db.products["3377618313"].variants["1586641416"].available = True
        with self.assertRaisesRegex(ValueError, "canonical"):
            reference_tasks(self.tasks[64], db)
        db.products["8940227892"].variants["4326528037"].options["storage"] = "SD card"
        with self.assertRaisesRegex(ValueError, "compatible"):
            reference_tasks(self.tasks[52], db)
        changed = self.tasks[61].model_copy(deep=True)
        changed.evaluation_criteria.actions.pop()
        with self.assertRaisesRegex(ValueError, "review"):
            reference_tasks(changed, db)

    async def trial(self, number, replies, *, cached=True):
        task = self.tasks[number]
        p = FakeProvider(replies)
        return await runner.run_official_retail_task(
            task=task, get_environment=self.factory, dataset=VERSION, tool_type_enum=self.types,
            user_provider=p, agent_provider=p, arm="t0_single", gold=self.gold[str(number)] if cached else None,
            price=ModelPrice(Decimal(0), Decimal(0), Decimal(0)),
            prompts=OfficialTaskPrompts("customer", "persona", "agent"),
        )

    async def test_no_exchange_requires_customer_explanation(self):
        assertion, = self.gold["52"].reference_task.evaluation_criteria.nl_assertions
        for passed, reply in ((True, "No higher zoom keeps both 24MP and SD. No exchange submitted."),
                              (False, "Done. Your exchange has been submitted.")):
            verdict = {"results": [{"expectedOutcome": assertion, "metExpectation": passed,
                                    "reasoning": "scripted explanation check"}]}
            result = await self.trial(52, [say("I need better zoom."), say(reply),
                                           say("###STOP###"), say(json.dumps(verdict))])
            self.assertTrue(result.db_matched)
            self.assertEqual(result.nl_assertion_matched, passed)
            self.assertEqual(result.resolved, passed)

    async def test_wrong_exchange_fails_even_if_the_judge_accepts_the_explanation(self):
        a = self.tasks[52].evaluation_criteria.actions[-1]
        assertion, = self.gold["52"].reference_task.evaluation_criteria.nl_assertions
        verdict = {"results": [{"expectedOutcome": assertion, "metExpectation": True,
                                "reasoning": "scripted positive"}]}
        result = await self.trial(52, [
            say("Please keep 24MP and SD."), [ToolCall("bad", a.name, a.arguments), Finish("tool_calls")],
            say("No equivalent upgrade is available."), say("###STOP###"), say(json.dumps(verdict)),
        ])
        self.assertTrue(result.nl_assertion_matched)
        self.assertFalse(result.db_matched)
        self.assertFalse(result.resolved)

    async def test_alternate_state_reaches_main_score(self):
        for n, sku in ((61, "6077640618"), (64, "6117189161")):
            a = self.tasks[n].evaluation_criteria.actions[-1]
            result = await self.trial(n, [
                say("Yes, use PayPal."), [ToolCall("write", a.name, {**a.arguments, "new_item_ids": [sku]}),
                                           Finish("tool_calls")],
                say("Your order has been updated."), say("###STOP###"),
            ], cached=n == 61)
            self.assertTrue(result.resolved)
            self.assertTrue(result.db_matched)
            self.assertTrue(result.alternative_match)
            self.assertFalse(result.ghost_resolution)
