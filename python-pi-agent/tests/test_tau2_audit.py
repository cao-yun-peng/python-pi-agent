"""Offline checks for the retail quality audit and the isolated 105 repair."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation/domains"))
from tau2_retail import official_runner as runner  # noqa: E402
from tau2_retail.audit import audit_task  # noqa: E402
from tau2_retail.dataset import FIX105, environment_for  # noqa: E402


class DatasetTests(unittest.TestCase):
    def test_default_output_is_separate(self):
        base = runner._parse_args(["--preflight-only"])
        fixed = runner._parse_args(["--preflight-only", "--dataset", FIX105])
        self.assertEqual(base.output.name, "retail_en_114")
        self.assertEqual(fixed.output.name, FIX105)
        self.assertNotEqual(base.output, fixed.output)


@unittest.skipUnless(os.environ.get("TAU2_REPO"), "requires local tau2 checkout")
class RetailReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        factory, loader, types = runner._load_official_tau2(Path(os.environ["TAU2_REPO"]))
        cls.factory = staticmethod(factory)
        cls.types = types
        cls.tasks = {int(t.id): t for t in loader(None)}

    def test_fix_changes_only_105_and_requires_both_items(self):
        task = self.tasks[105]
        original = self.factory()
        gold = runner._compute_gold_db_hash(self.factory, task, self.types)
        self.assertTrue(gold.write_error)
        self.assertEqual(gold.db_hash, original.get_db_hash())
        fixed = environment_for(self.factory, task, FIX105)
        env = fixed()
        corrected, report = runner._preflight([task], self.factory, self.types, FIX105)
        self.assertEqual(report["gold_write_error_tasks"], [])
        self.assertNotEqual(env.get_db_hash(), corrected["105"].db_hash)
        action, = task.evaluation_criteria.actions
        order = env.make_tool_call(tool_name=action.name, requestor="assistant", **action.arguments)
        self.assertEqual(order.status, "exchange requested")
        self.assertEqual(order.exchange_items, ["7292993796"] * 2)
        self.assertEqual(order.exchange_new_items, ["3761330360", "9647374798"])
        self.assertEqual(order.exchange_price_difference, 21.10)
        self.assertEqual(env.get_db_hash(), corrected["105"].db_hash)
        self.assertEqual(self.factory().get_db_hash(), gold.db_hash)
        self.assertIs(environment_for(self.factory, self.tasks[64], FIX105), self.factory)
        with self.assertRaises(ValueError):
            environment_for(lambda: fixed(), task, FIX105)()

    def test_audit_distinguishes_content_order_and_failed_writes(self):
        initial = self.factory()
        baseline = initial.get_db_hash()

        def check(number):
            return audit_task(self.tasks[number], self.factory, self.types, initial.tools.db, baseline)

        self.assertIn("spec_conflict", check(52)["flags"])
        row = check(21)
        self.assertEqual(row["assertion_checks"], [True])
        self.assertIn("reorder", row["flags"])
        self.assertEqual(row["catalog_errors"][0]["expected"], 155.33)
        self.assertEqual(row["catalog_errors"][0]["actual"], 268.77)
        row = check(64)
        self.assertIn("alternative", row["flags"])
        self.assertNotEqual(row["gold_hash"], baseline)
        row = check(105)
        self.assertEqual(row["assertion_checks"], [False])
        partial = [p for p in row["probes"] if p["kind"] == "partial"]
        self.assertEqual(len(partial), 2)
        self.assertTrue(all(p["accepted"] and p["different_db"] for p in partial))
        self.assertEqual(initial.get_db_hash(), baseline)
