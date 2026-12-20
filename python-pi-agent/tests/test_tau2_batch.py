"""Contract tests for pending-order updates against the pinned retail checkout."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation/domains"))
from tau2_retail import official_runner as runner  # noqa: E402
from tau2_retail.dataset import FIX105, FIXED_V2, environment_for  # noqa: E402

TOOL = "modify_pending_order_items"


@unittest.skipUnless(os.environ.get("TAU2_REPO"), "requires local tau2 checkout")
class BatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        factory, loader, types = runner._load_official_tau2(Path(os.environ["TAU2_REPO"]))
        cls.factory = staticmethod(factory)
        cls.tasks = {int(t.id): t for t in loader(None)}
        cls.types = types

    def environment(self, number):
        return environment_for(self.factory, self.tasks[number], FIXED_V2)()

    def arguments(self, number):
        action, = [a for a in self.tasks[number].evaluation_criteria.actions if a.name == TOOL]
        return dict(action.arguments)

    def apply(self, env, args):
        return env.make_tool_call(tool_name=TOOL, requestor="assistant", **args)

    def test_five_batches_match_catalog_and_settle_once(self):
        for number, delta in ((20, 71.96), (21, 41.92), (36, -36.13), (37, -36.13), (100, 68.92)):
            with self.subTest(task=number):
                env = self.environment(number)
                db = env.tools.db
                args = self.arguments(number)
                source = db.orders[args["order_id"]].model_copy(deep=True)
                pairs = dict(zip(args["item_ids"], args["new_item_ids"], strict=True))
                order = self.apply(env, args)
                self.assertEqual(order.status, "pending (item modified)")
                self.assertEqual(len(order.payment_history), len(source.payment_history) + 1)
                for old, new in zip(source.items, order.items, strict=True):
                    if old.item_id not in pairs:
                        self.assertEqual(new, old)
                        continue
                    sku = db.products[old.product_id].variants[pairs[old.item_id]]
                    self.assertEqual((new.item_id, new.price, new.options), (sku.item_id, sku.price, sku.options))
                payment = order.payment_history[-1]
                self.assertEqual(payment.amount, abs(delta))
                self.assertEqual(payment.transaction_type, "payment" if delta > 0 else "refund")
                if number in {36, 37}:
                    self.assertEqual(round(sum(i.price for i in order.items), 2), 1130.85)
                if number == 21:
                    self.assertEqual(db.users[order.user_id].payment_methods[payment.payment_method_id].balance, 44.08)
                reverse = self.environment(number)
                self.apply(reverse, {**args, "item_ids": args["item_ids"][::-1],
                                     "new_item_ids": args["new_item_ids"][::-1]})
                self.assertEqual(reverse.get_db_hash(), env.get_db_hash())
                with self.assertRaises(ValueError):
                    self.apply(env, args)
                self.assertEqual(reverse.get_db_hash(), env.get_db_hash())

    def test_schema_write_classification_and_single_item_are_unchanged(self):
        original, fixed = self.factory(), self.environment(64)
        self.assertEqual([t.openai_schema for t in fixed.get_tools()],
                         [t.openai_schema for t in original.get_tools()])
        self.assertEqual(fixed.tools.tool_type(TOOL), self.types.WRITE)
        args = self.arguments(64)
        self.assertEqual(self.apply(fixed, args), self.apply(original, args))
        self.assertEqual(fixed.get_db_hash(), original.get_db_hash())

    def test_versioned_gold_and_runtime_agree_without_modifying_legacy_tools(self):
        selected = [self.tasks[21], self.tasks[105]]
        v2, report = runner._preflight(selected, self.factory, self.types, FIXED_V2)
        self.assertEqual(report["gold_write_error_tasks"], [])
        self.assertEqual(report["dataset"], FIXED_V2)
        self.assertIn("tool_patch", report)
        live = self.environment(21)
        self.apply(live, self.arguments(21))
        self.assertEqual(live.get_db_hash(), v2["21"].db_hash)
        v1, _ = runner._preflight(selected, self.factory, self.types, FIX105)
        self.assertNotEqual(v1["21"].db_hash, v2["21"].db_hash)
        self.assertEqual(v1["105"].db_hash, v2["105"].db_hash)

    def test_rejection_leaves_order_and_gift_card_untouched(self):
        env = self.environment(21)
        args = self.arguments(21)
        db = env.tools.db
        order = db.orders[args["order_id"]]
        card = db.users[order.user_id].payment_methods[args["payment_method_id"]]
        before = env.get_db_hash()
        for change in (
            {"item_ids": [], "new_item_ids": []},
            {"new_item_ids": args["new_item_ids"][:1]},
            {"item_ids": [args["item_ids"][0]] * 2, "new_item_ids": [args["new_item_ids"][0]] * 2},
            {"new_item_ids": args["new_item_ids"][::-1]},
            {"new_item_ids": [args["new_item_ids"][0], "missing"]},
            {"payment_method_id": "missing"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.apply(env, {**args, **change})
            self.assertEqual(env.get_db_hash(), before)
        card.balance = 41.91
        before = env.get_db_hash()
        with self.assertRaisesRegex(ValueError, "Insufficient"):
            self.apply(env, args)
        self.assertEqual(env.get_db_hash(), before)
        card.balance = 41.92
        shoe = next(i for i in order.items if i.item_id == args["item_ids"][0])
        sku = db.products[shoe.product_id].variants[args["new_item_ids"][0]]
        sku.available = False
        before = env.get_db_hash()
        with self.assertRaisesRegex(ValueError, "available"):
            self.apply(env, args)
        self.assertEqual(env.get_db_hash(), before)
        sku.available = True
        self.apply(env, args)
        self.assertEqual(card.balance, 0)

    def test_duplicates_and_overlapping_ids_use_original_slots(self):
        for duplicate in (False, True):
            hashes = []
            for reverse in (False, True):
                env = self.environment(21)
                args = self.arguments(21)
                db = env.tools.db
                order = db.orders[args["order_id"]]
                shoe = next(i for i in order.items if i.item_id == args["item_ids"][0])
                variants = db.products[shoe.product_id].variants
                first, second = [v for v in variants.values() if v.available and v.item_id != shoe.item_id][:2]
                extra = shoe.model_copy(deep=True)
                if not duplicate:
                    extra.item_id, extra.price, extra.options = first.item_id, first.price, dict(first.options)
                order.items = [shoe, extra]
                pairs = [(shoe.item_id, first.item_id), (extra.item_id, second.item_id)]
                if reverse:
                    pairs.reverse()
                args.update(item_ids=[old for old, _ in pairs], new_item_ids=[new for _, new in pairs])
                updated = self.apply(env, args)
                expected = [first.item_id, second.item_id]
                self.assertEqual([i.item_id for i in updated.items], sorted(expected) if duplicate else expected)
                for i in updated.items:
                    self.assertEqual(i.options, variants[i.item_id].options)
                    self.assertEqual(i.price, variants[i.item_id].price)
                hashes.append(env.get_db_hash())
            self.assertEqual(hashes[0], hashes[1])
