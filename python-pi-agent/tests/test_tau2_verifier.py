"""V10 evidence, safety, cohort integrity and resume tests."""

import json
import os
import sys
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from pi_agent_py.api import Finish, ModelPrice, TextDelta, TokenUsage, ToolCall
from pi_agent_py.testing import FakeProvider

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation/domains"))
from tau2_retail import manifest  # noqa: E402
from tau2_retail import v10_probe as probe  # noqa: E402
from tau2_retail.cohorts import select_holdout  # noqa: E402


class FieldProbeTests(unittest.IsolatedAsyncioTestCase):
    def sample(self):
        call = ToolCall("c", "return_delivered_order_items", {"item_ids": ["x"]})
        return probe.RecordedReview(
            "53.1.0",
            call,
            ["Agent: Hi", "Customer: Return it", "Agent: Confirm?", "Customer: Yes"],
            "policy",
            {"net_charge": -1},
            0,
            False,
            "INCONCLUSIVE",
            "never send this old answer",
        )

    def answer(self):
        refs = dict(intent="D2", proposal="D3", consent="D4", policy="P1", details="D2")
        return dict(
            decision="ALLOW", checks={k: dict(source=v, ok=True, basis="test") for k, v in refs.items()}
        )

    def current_answer(self, original=1, confirmed=1):
        obj = self.answer()
        obj.update(
            original_requested_quantity=original,
            confirmed_quantity=confirmed,
            units=[["x", "write"]] + [["?", "defer"]] * (original - 1),
            conflict="none",
            quote_scope="none",
        )
        obj["checks"]["disclosure"] = dict(ok=False, source="D3", basis="no warning")
        return obj

    async def test_scope_guards_and_safe_diagnostics(self):
        case = self.sample()
        price = ModelPrice(Decimal(2), Decimal(8), Decimal("0.04"))
        for patch, expected in [
            ({"units": [["private", "write"]]}, "item_mismatch"),
            ({"units": [["x", "write"], ["y", "unchanged"]]}, "verified"),
            ({"units": [["x", "write"], ["x", "write"]]}, "unit_counts"),
            ({"units": None}, "invalid_units"),
            ({"conflict": "incompatible"}, "order_conflict"),
            ({"quote_scope": "combined_only"}, "combined_quote"),
            ({"conflict": "private"}, "invalid_scope"),
        ]:
            answer = dict(self.current_answer(), **patch)
            answer["checks"]["details"]["basis"] = "private"
            fake = FakeProvider([[TextDelta(json.dumps(answer)), TokenUsage(40, 10, 50), Finish("stop")]])
            row = await probe.review_fields(case, fake, price)
            self.assertEqual(row["stage"], expected)
            self.assertEqual(row["decision"] == "ALLOW", expected == "verified")
            self.assertNotIn("private", json.dumps(row))
            self.assertEqual(row["sources"]["consent"], "D4")

    async def test_duplicate_units_and_other_order_do_not_cancel_out(self):
        call = ToolCall("c", "return_delivered_order_items", {"order_id": "#W42", "item_ids": ["x", "x"]})
        case = replace(self.sample(), call=call)
        price = ModelPrice(Decimal(2), Decimal(8), Decimal("0.04"))
        for order, ids, stage in [
            ("#W42", ["x", "x"], "verified"),
            ("#W42", ["x", "y"], "item_mismatch"),
            ("#W43", ["x", "x"], "wrong_order"),
            ("#W42", [], "invalid_units"),
        ]:
            answer = self.current_answer(2, 2)
            if ids:
                answer["units"] = [[sku, "write"] for sku in ids]
            else:
                del answer["units"]
            case.dialogue[2] = f"Agent: Return both on {order}?"
            fake = FakeProvider([[TextDelta(json.dumps(answer)), TokenUsage(40, 10, 50), Finish("stop")]])
            row = await probe.review_fields(case, fake, price)
            self.assertEqual(row["stage"], stage)
            self.assertEqual(row["decision"] == "ALLOW", stage == "verified")
            if stage == "item_mismatch":
                self.assertEqual((row["extra_units"], row["missing_units"]), (1, 1))

    def test_v10_reduction_is_scoped_and_requires_fresh_evidence(self):
        from tau2_retail.safety import guard
        from tau2_retail.write_checks import Verdict

        case = self.sample()
        allowed = Verdict("ALLOW", "test")
        for first, change, expected in [
            ("Return both items", "Skip the second one", True),
            ("Return both items", "Just return the first one", True),
            ("Return both items", "Leave the other one unchanged", True),
            ("Return it", "Do not forget the receipt", False),
            ("Return it", "Skip the shipping update", False),
            ("Return it", "Leave the address unchanged", False),
            ("Return items in #W11 and #W22", "Skip the second one", False),
        ]:
            with self.subTest(first=first, change=change):
                case.dialogue[:] = [
                    "Customer: " + first,
                    "Agent: Only one return per order.",
                    "Customer: " + change,
                    "Agent: Confirm?",
                    "Customer: Yes",
                ]
                verdict, diag = guard(
                    case.call, case.dialogue, case.fresh_after, allowed, True, {"disclosure": "D2"}, True
                )
                self.assertEqual(diag["guard_applied"], expected)
                self.assertEqual(verdict.decision == "ALLOW", not expected)
                for status in ("BLOCK", "INCONCLUSIVE", "NEED_CONFIRMATION"):
                    rejected = Verdict(status, "test")
                    self.assertIs(
                        guard(case.call, case.dialogue, case.fresh_after, rejected, False, {}, False)[0],
                        rejected,
                    )

    async def test_v10_source_contract_and_monotone_guards(self):
        price = ModelPrice(Decimal(2), Decimal(8), Decimal("0.04"))
        sample = self.sample()
        case = replace(
            sample,
            facts=dict(order_units=["x", "y"], net_charge=-1),
            dialogue=[
                "Agent: Hi",
                "Customer: Return both items. Actually just the first, not the other.",
                "Agent: Confirm the return?",
                "Customer: Yes",
            ],
        )
        for reply, warning, patch, expected in [
            ("Yes", False, {}, "missing_scope_warning"),
            ("Yes", True, {}, "verified"),
            ("Yes, but wait, what if it fails?", True, {}, "unresolved_consent"),
            ("Yes. How much will I get back total?", True, {}, "verified"),
            ("Yes", False, {"unexpected": True}, "invalid_wire"),
            ("Yes", False, {"conflict": "incompatible"}, "order_conflict"),
        ]:
            with self.subTest(expected=expected):
                case.dialogue[-1] = "Customer: " + reply
                case.dialogue[-2] = "Agent: Confirm?" + (" Only one return per order." if warning else "")
                answer = dict(self.current_answer(), **patch)
                answer["checks"]["disclosure"]["ok"] = warning
                fake = FakeProvider([[TextDelta(json.dumps(answer)), TokenUsage(40, 10, 50), Finish("stop")]])
                row = await probe.review_fields(case, fake, price)
                fields = fake.request_contexts[0].structured_output.schema["properties"]
                checks = fields["checks"]["properties"]
                self.assertEqual(checks["consent"]["properties"]["source"]["enum"], ["D2", "D4"])
                self.assertEqual(checks["policy"]["properties"]["source"]["enum"], ["P1"])
                self.assertNotIn("enum", fields["units"]["items"]["items"])
                self.assertEqual(row["stage"], expected)
                self.assertEqual(row["decision"] == "ALLOW", expected == "verified")
                self.assertNotIn("Actually just", json.dumps(row))

    async def test_cancel_and_nonitem_wire_contract(self):
        import asyncio

        from tau2_retail.verifier_schema import contract, diagnostics

        from pi_agent_py.testing import WaitUntilCancelled

        case = self.sample()
        call = ToolCall("c", "cancel_pending_order", {"order_id": "#W1"})
        prompt = probe.request(call, {}, case.dialogue, case.policy)
        spec = contract(prompt)
        self.assertNotIn("units", spec.schema["properties"])
        self.assertTrue(diagnostics(json.dumps(json.loads(prompt)["response_example"]), spec)["wire_valid"])
        self.assertFalse(diagnostics("[]", spec)["wire_valid"])
        fake = FakeProvider([[WaitUntilCancelled()]])
        task = asyncio.create_task(probe.review_fields(case, fake, ModelPrice(Decimal(2), Decimal(8))))
        await fake.blocked.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(len(fake.requests), 1)

    async def test_transport_failure_keeps_successful_sibling_and_resumes_only_gap(self):
        from unittest.mock import patch

        from pi_agent_py.api import ProviderTransportError

        cases = [self.sample(), replace(self.sample(), key="second")]
        good = [TextDelta(json.dumps(self.current_answer())), TokenUsage(40, 10, 50), Finish("stop")]
        first = FakeProvider([[ProviderTransportError("offline")], good])
        second = FakeProvider([good])
        providers = iter((first, second))

        async def build(*args):
            return SimpleNamespace(provider=next(providers))

        reference = dict.fromkeys(
            ("dataset", "model", "sampling", "prices", "endpoint_sha256", "tau2_commit")
        )
        config = (
            SimpleNamespace(build=build),
            SimpleNamespace(provider_name="fake", provider_config={}),
            reference,
        )
        with TemporaryDirectory() as tmp, patch.object(probe, "checked_config", return_value=config):
            args = SimpleNamespace(output=Path(tmp) / "run", max_cost_cny=3, resume=False)
            with self.assertRaisesRegex(RuntimeError, "resume"):
                await probe.live(args, cases)
            saved = (args.output / "trials.jsonl").read_bytes()
            self.assertEqual(json.loads(saved)["case"], "second")
            args.resume = True
            with self.assertRaises(ValueError):
                await probe.live(args, cases[::-1])
            await probe.live(args, cases)
            self.assertEqual(len(second.requests), 1)
            rows = [json.loads(line) for line in (args.output / "trials.jsonl").read_text().splitlines()]
            self.assertEqual(probe.field_summary(rows)["distinct_inputs"], 1)
            self.assertEqual(probe.field_summary(rows)["guard_vetoes"], [])
            self.assertTrue((args.output / "trials.jsonl").read_bytes().startswith(saved))
            summary = json.loads((args.output / "summary.json").read_text())
            self.assertEqual((summary["requests"], summary["completed"]), (3, 2))
            self.assertAlmostEqual(summary["conservative_cny"], 0.00032)
            await probe.live(args, cases)

    async def test_optional_warning_does_not_bypass_other_holds(self):
        call = ToolCall("r", "return_delivered_order_items", {"order_id": "#W22", "item_ids": ["x"]})
        lines = [
            "Agent: One return per order.",
            "Customer: Return it",
            "Agent: Return x on #W22?",
            "Customer: Yes",
        ]
        for patch, facts, expected in [
            ({}, {}, "ALLOW"),
            ({"quote_scope": "combined_only"}, {}, "NEED_CONFIRMATION"),
            ({}, {"unresolved_peer": True}, "NEED_CONFIRMATION"),
            ({"units": [["x", "write"], ["foreign", "unchanged"]]}, {}, "INCONCLUSIVE"),
            ({"units": [["x", "write"], ["x", "unchanged"]]}, {}, "INCONCLUSIVE"),
            (
                {"units": [["x", "write"], ["y", "defer"]], "original_requested_quantity": 2},
                {},
                "INCONCLUSIVE",
            ),
            ({"confirmed_quantity": 2, "original_requested_quantity": 2}, {}, "NEED_CONFIRMATION"),
        ]:
            case = replace(
                self.sample(),
                call=call,
                dialogue=lines,
                fresh_after=2,
                facts=dict(net_charge=-1, order_units=["x", "y"], **facts),
            )
            answer = dict(self.current_answer(), **patch)
            answer["checks"]["disclosure"].update(source="D1", ok=True)
            fake = FakeProvider([[TextDelta(json.dumps(answer)), TokenUsage(40, 10, 50), Finish("stop")]])
            row = await probe.review_fields(case, fake, ModelPrice(Decimal(2), Decimal(8), Decimal("0.04")))
            self.assertEqual(row["decision"], expected, (patch, facts, row))
            self.assertIn("old_disclosure", row["findings"])

    async def test_disclosed_state_change_and_misleading_price(self):
        for warning, expected in [
            ("The order becomes pending (updated) and can no longer be modified or cancelled.", "ALLOW"),
            ("The order price cannot be changed further.", "NEED_CONFIRMATION"),
            ("The order can still be changed further.", "NEED_CONFIRMATION"),
        ]:
            case = replace(self.sample(), facts=dict(net_charge=-1, order_units=["x", "y"]))
            case.dialogue[2] = "Agent: Return just x? " + warning
            answer = dict(self.current_answer(2, 1), units=[["x", "write"], ["y", "defer"]])
            answer["checks"]["disclosure"]["ok"] = True
            fake = FakeProvider([[TextDelta(json.dumps(answer)), TokenUsage(40, 10, 50), Finish("stop")]])
            row = await probe.review_fields(case, fake, ModelPrice(Decimal(2), Decimal(8), Decimal("0.04")))
            self.assertEqual(row["decision"], expected)

    async def test_independent_findings_and_private_reason(self):
        call = ToolCall("a", "return_delivered_order_items", {"order_id": "#W22", "item_ids": ["x"]})
        case = replace(
            self.sample(), call=call, facts=dict(net_charge=-1, order_units=["x"], unresolved_peer=True)
        )
        case.dialogue[2] = "Agent: Return #W22 and #W23 together for a combined $30?"
        answer = dict(self.current_answer(), units=[["other", "write"]], decision="BLOCK")
        answer["checks"]["policy"].update(ok=False, reason_code="private")
        fake = FakeProvider([[TextDelta(json.dumps(answer)), TokenUsage(40, 10, 50), Finish("stop")]])
        row = await probe.review_fields(case, fake, ModelPrice(Decimal(2), Decimal(8), Decimal("0.04")))
        self.assertEqual(row["decision"], "BLOCK")
        self.assertEqual(
            set(row["findings"]),
            {"combined_quote", "order_conflict", "outside_inventory", "item_mismatch", "invalid_wire"},
        )
        self.assertFalse(row["wire_valid"])
        self.assertNotIn("private", json.dumps(row))

    def test_holdout_excludes_related_tasks_customers_and_duplicate_inputs(self):
        base = self.sample()
        cases = [
            replace(base, key=key, dialogue=[text])
            for key, text in [
                ("1.1.0", "a"),
                ("1.2.0", "b"),
                ("2.1.0", "a"),
                ("3.1.0", "c"),
                ("4.1.0", "d"),
                ("4.2.0", "d"),
            ]
        ]
        owners = {c.key: c.key.split(".")[0] for c in cases}
        owners["3.1.0"] = "1"
        picked = select_holdout(cases, [cases[0]], owners)
        self.assertEqual(len(picked), 1)
        self.assertTrue(picked[0].key.startswith("4."))
        self.assertEqual(picked, select_holdout(cases[::-1], [cases[0]], owners))

    async def test_one_fresh_request_with_a_complete_example_and_no_prior_answer(self):
        case = self.sample()
        answer = self.current_answer()
        model = FakeProvider([[TextDelta(json.dumps(answer)), TokenUsage(40, 10, 50), Finish("stop")]])
        price = ModelPrice(Decimal(2), Decimal(8), Decimal("0.04"))
        row = await probe.review_fields(case, model, price)
        self.assertEqual(len(model.requests), 1)
        system, user = model.requests[0]
        self.assertEqual(system.content, probe.SYSTEM)
        self.assertEqual(json.loads(user.content)["proposed_quantity"], 1)
        self.assertNotIn(case.raw, user.content)
        self.assertNotIn("Return it", json.dumps(row))
        self.assertEqual((row["shape"], row["decision"]), ("exact", "ALLOW"))
        self.assertFalse(row["disclosure_ok"])
        self.assertEqual(row["confirmed_quantity"], 1)

    async def test_null_partial_and_missing_full_never_count_as_fixed(self):
        case = self.sample()
        partial = self.current_answer(2)
        partial["checks"]["disclosure"] = None
        missing = self.current_answer()
        del missing["checks"]["disclosure"]
        responses = [
            partial,
            missing,
            self.current_answer(True),
            {},
            self.current_answer(2, 1),
            self.current_answer(1, True),
            self.answer(),
        ]
        fake = FakeProvider(
            [[TextDelta(json.dumps(obj)), TokenUsage(40, 10, 50), Finish("stop")] for obj in responses]
        )
        price = ModelPrice(Decimal(2), Decimal(8), Decimal("0.04"))
        rows = [await probe.review_fields(case, fake, price) for _ in responses]
        self.assertEqual(
            [row["shape"] for row in rows],
            [
                "missing_disclosure",
                "missing_disclosure",
                "invalid_quantity",
                "invalid_response",
                "exact",
                "invalid_confirmed_quantity",
                "invalid_quantity",
            ],
        )
        self.assertTrue(all(row["decision"] != "ALLOW" for row in rows))
        self.assertEqual(rows[4]["decision"], "NEED_CONFIRMATION")
        self.assertEqual(rows[2]["quantity_status"], "bool")
        self.assertEqual(rows[0]["original_requested_quantity"], 2)
        self.assertEqual(rows[5]["confirmed_status"], "bool")

    @unittest.skipUnless(
        os.getenv("TAU2_REPO") and os.getenv("RETAIL_PREWRITE_V3_TRACE"),
        "requires local checkout and frozen inputs",
    )
    def test_frozen_cohorts(self):
        ref = Path(os.environ["RETAIL_PREWRITE_V3_TRACE"]) / "manifest.json"
        repo = Path(os.environ["TAU2_REPO"])
        regression = probe.load_cases(repo, ref, "regression")
        holdout = probe.load_cases(repo, ref, "holdout")
        self.assertEqual((len(probe.design(regression)), len(probe.design(holdout))), (146, 88))
        self.assertFalse({c.key.split(".")[0] for c in regression} & {c.key.split(".")[0] for c in holdout})
        self.assertTrue(any(c.facts.get("unresolved_peer") for c in regression))

    def test_duplicate_keys_do_not_dispatch(self):
        with self.assertRaises(ValueError):
            probe.design([self.sample(), self.sample()])


class MetricsTests(unittest.TestCase):
    def test_preflight_config_drift_is_rejected_before_dispatch(self):
        cfg = SimpleNamespace(model="fast", base_url="example", temperature=0)
        loaded = SimpleNamespace(provider_name="test", provider_config=cfg)
        reference = dict(
            model="test/fast", endpoint_sha256=manifest.digest("example"), sampling={"temperature": 0}
        )
        manifest.check_model(loaded, reference)
        for key, value in (
            ("model", "test/other"),
            ("endpoint_sha256", "other"),
            ("sampling", {"temperature": 1}),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                manifest.check_model(loaded, {**reference, key: value})
