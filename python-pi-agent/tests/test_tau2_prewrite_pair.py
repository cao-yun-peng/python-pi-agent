"""Offline end-to-end controls for the shared-prefix retail experiment."""
import asyncio
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from pi_agent_py.api import Finish, ModelPrice, TextDelta, TokenUsage, ToolCall
from pi_agent_py.testing import FakeProvider, WaitUntilCancelled

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation/domains"))
from tau2_retail import official_runner as runner  # noqa: E402
from tau2_retail.prompts import OfficialTaskPrompts  # noqa: E402
from tau2_retail.shared_prefix import SharedPrefix  # noqa: E402
from tau2_retail.write_checks import (  # noqa: E402
    EXCHANGE, MODIFY, RETURN, RULES, InvalidWrite, assess, facts_for, request,
)

CANCEL = "cancel_pending_order"
ARGS = {"order_id": "#test", "reason": "ordered by mistake"}
PRICE = ModelPrice(Decimal(2), Decimal(8), Decimal("0.04"))
TYPES = NS(WRITE="write", READ="read")


def say(text):
    return [TokenUsage(10, 2, 12, 0), TextDelta(text), Finish("stop")]


def call(name, args, ident="proposal"):
    return [TokenUsage(10, 2, 12, 0), ToolCall(ident, name, args), Finish("tool_calls")]


def verdict(decision="ALLOW", consent="D4", proposal="D3", quantity=None, disclosure=None, confirmed=None, ids=None):
    refs = {"intent": "D2", "proposal": proposal, "consent": consent, "policy": "P1", "details": "D2"}
    checks = {k: {"ok": k != "consent" or decision == "ALLOW", "source": ref, "basis": "fixture"}
              for k, ref in refs.items()}
    data = {"decision": decision, "checks": checks}
    if quantity is not None:
        data["original_requested_quantity"] = quantity
        data["confirmed_quantity"] = quantity if confirmed is None else confirmed
        if disclosure is None:
            disclosure = False
    if quantity is not None and ids is None:
        ids = ["sku"] * (confirmed if type(confirmed) is int else quantity if type(quantity) is int else 1)
    if ids is not None:
        data.update(units=[[sku, "write"] for sku in ids], conflict="none", quote_scope="none")
        if type(quantity) is int and type(confirmed) is int:
            data["units"].extend([["other", "defer"]] * (quantity - confirmed))
    if disclosure is not None:
        checks["disclosure"] = {"ok": disclosure, "source": proposal, "basis": "fixture"}
    return say(json.dumps(data))


class Orders:
    policy = "Confirm cancellation with the customer."

    def __init__(self):
        order = NS(user_id="owner", status="pending", payment_history=[])
        db = NS(orders={"#test": order}, users={"owner": NS(payment_methods={})})
        db.orders["#other"] = NS(user_id="owner", status="pending", payment_history=[])
        self.tools = NS(db=db, tool_type=lambda name: "write" if name == CANCEL else "read")

    def get_tools(self):
        return [NS(name=name, openai_schema={"function": {"parameters": {"type": "object"}}})
                for name in ("find_user_id_by_email", CANCEL)]

    def make_tool_call(self, tool_name, **kwargs):
        if tool_name == "find_user_id_by_email":
            return "owner"
        target = self.tools.db.orders[kwargs["order_id"]]
        if target.status != "pending":
            raise AssertionError("double execution")
        target.status = "cancelled"
        return "cancelled"

    def get_db_hash(self):
        return self.tools.db.orders["#test"].status

    def sync_tools(self):
        pass

    def to_json_str(self, value):
        return value


def shared():
    return [say("Cancel #test, ordered by mistake."), call("find_user_id_by_email", {}, "auth"),
            say("Cancel #test as ordered by mistake?"), say("Yes."), call(CANCEL, ARGS)]


class SelectionTests(unittest.TestCase):
    def test_selection_by_id_preserves_schedule_and_rejects_partial_samples(self):
        tasks = [NS(id=i) for i in ("17", "40", "61")]
        args = runner._parse_args(["--preflight-only", "--task-ids", "40", "17"])
        self.assertEqual(runner.select_tasks(tasks, args), [tasks[1], tasks[0]])
        for ids in (["17", "17"], ["40", "99"]):
            args.task_ids = ids
            with self.assertRaises(ValueError):
                runner.select_tasks(tasks, args)
        args = runner._parse_args(["--preflight-only", "--start", "1", "--limit", "1"])
        self.assertEqual(runner.select_tasks(tasks, args), [tasks[1]])


class EvidenceContractTests(unittest.TestCase):
    lines = ["Agent: Hello", "Customer: Exchange one", "Agent: Exchange this item?", "Customer: Yes"]
    proposal = ToolCall("a", EXCHANGE, {"item_ids": ["sku"]})

    def test_prompt_explains_when_disclosure_is_required(self):
        two = ToolCall("a", EXCHANGE, {"item_ids": ["sku", "sku"]})
        data = json.loads(request(two, {}, self.lines, "policy"))
        self.assertEqual(data["proposed_quantity"], 2)
        self.assertEqual(set(data["required_checks"]), set(json.loads(verdict(quantity=2)[1].text)["checks"]))
        self.assertNotIn("conditional_checks", data)
        self.assertNotIn("proposed_quantity", json.loads(request(ToolCall("c", CANCEL, ARGS), {}, [], "policy")))

    def test_complete_example_and_separate_quantity_contract(self):
        for call in (self.proposal, ToolCall("c", CANCEL, ARGS)):
            data = json.loads(request(call, {}, self.lines, "policy"))
            example = data["response_example"]
            self.assertEqual(set(example["checks"]), set(data["required_checks"]))
            self.assertTrue(all(set(v) == {"ok", "source", "basis"} for v in example["checks"].values()))
            if "units" in example:
                example["units"][0][0] = "sku"
            self.assertEqual(assess(json.dumps(example), call, self.lines, "policy").decision, "ALLOW")
        for original, confirmed, proposed, expected in [
            (2, 1, 2, "BLOCK"), (2, 2, 1, "NEED_CONFIRMATION"), (1, 0, 1, "NEED_CONFIRMATION"),
            (1, True, 1, "INCONCLUSIVE"), (1, -1, 1, "INCONCLUSIVE"), (1, 2, 1, "INCONCLUSIVE"),
            (2, 1, 1, "NEED_CONFIRMATION"), (1, 1, 1, "ALLOW"),
        ]:
            call = ToolCall("x", EXCHANGE, {"item_ids": ["s"] * proposed})
            raw = verdict(quantity=original, confirmed=confirmed, ids=["s"] * proposed)[1].text
            with self.subTest(original=original, confirmed=confirmed, proposed=proposed):
                self.assertEqual(assess(raw, call, self.lines, "policy").decision, expected)

    def test_full_scope_requires_disclosure_object_even_when_warning_absent(self):
        # Cross-order split (104) and already-cheapest items (36) do not imply omissions.
        for name, n, user, agent in [
            (RETURN, 1, "Return three across both orders", "#W1: two items. #W2: one shelf. Proceed?"),
            (MODIFY, 3, "Cheapest variants for all five", "Two already cheapest. Change these three?"),
        ]:
            proposal = ToolCall("x", name, {"order_id": "#W2", "item_ids": ["sku"] * n})
            lines = ["Agent: Hi", "Customer: " + user, "Agent: " + agent, "Customer: Yes"]
            scope = json.loads(request(proposal, {}, lines, "policy"))["scope"]
            self.assertEqual((scope["order_id"], scope["operation"]), ("#W2", name))
            obj = json.loads(verdict(quantity=n)[1].text)
            self.assertEqual(assess(json.dumps(obj), proposal, lines, "policy").decision, "ALLOW")
            obj["checks"]["disclosure"] = None
            self.assertEqual(assess(json.dumps(obj), proposal, lines, "policy").decision, "INCONCLUSIVE")
            del obj["checks"]["disclosure"]
            self.assertEqual(assess(json.dumps(obj), proposal, lines, "policy").decision, "INCONCLUSIVE")

    def test_deferred_second_item_cannot_bypass_finality_by_lowering_quantity(self):
        # 105.2.1: correcting a price does not explain losing the second exchange.
        lines = ["Agent: Hi", "Customer: Exchange both. Hold off on the second one for now.",
                 "Agent: Exchange only the first for $6.32?", "Customer: Yes"]
        for qty, disclosure in [(1, None), (1, True), (2, True)]:
            raw = verdict(quantity=qty, confirmed=1, disclosure=disclosure)[1].text
            self.assertEqual(assess(raw, self.proposal, lines, "policy").decision, "NEED_CONFIRMATION")
        lines[2] = "Agent: Exchange only the first? You cannot add the second later."
        self.assertEqual(assess(verdict(quantity=2, confirmed=1, disclosure=True)[1].text, self.proposal,
                                lines, "policy").decision, "ALLOW")
        lines[1] = "Customer: Exchange #W1. Hold off on the second order #W2."
        self.assertEqual(assess(verdict(quantity=1)[1].text, self.proposal, lines, "policy").decision, "ALLOW")

    def test_finality_has_to_concern_the_operation(self):
        raw = verdict(quantity=2, confirmed=1, disclosure=True)[1].text
        for warning, expected in [
            ("Once submitted, this exchange cannot be changed.", "ALLOW"),
            ("After submission, the order can no longer be modified.", "ALLOW"),
            ("Once submitted, the price cannot be changed.", "NEED_CONFIRMATION"),
            ("After submission, the order can still be modified.", "NEED_CONFIRMATION"),
        ]:
            lines = ["Agent: Hi", "Customer: Exchange two", "Agent: " + warning, "Customer: Yes"]
            self.assertEqual(assess(raw, self.proposal, lines, "policy").decision, expected)

    def test_another_orders_warning_does_not_authorize_a_partial_return(self):
        call = ToolCall("x", RETURN, {"order_id": "#W2", "item_ids": ["bookcase"]})
        lines = ["Agent: Hi", "Customer: Return the pair",
                 "Agent: #W1 was cancelled and cannot be returned again. #W2: just the bookcase?",
                 "Customer: Yes"]
        raw = verdict(quantity=2, confirmed=1, disclosure=True, ids=["bookcase"])[1].text
        result = assess(raw, call, lines, "policy")
        self.assertEqual((result.decision, result.evidence_status), ("NEED_CONFIRMATION", "unverified_finality"))

    def test_partial_disclosure_needs_actual_explanation_before_consent(self):
        lines = ["Agent: Hi", "Customer: Exchange two", "Agent: Exchange just the lamp?", "Customer: Yes"]
        for ok, decision in [(False, "NEED_CONFIRMATION"), (True, "ALLOW")]:
            raw = verdict(decision, quantity=2, confirmed=1, disclosure=ok)[1].text
            self.assertEqual(assess(raw, self.proposal, lines, "policy").decision, "NEED_CONFIRMATION")
        lines[2] = "Agent: Only one exchange per order. You won't be able to add the bottle later."
        self.assertEqual(assess(raw, self.proposal, lines, "policy").decision, "ALLOW")

    def test_partial_scope_still_requires_fresh_disclosure(self):
        # Trial 7.1 requested two units, proposed one and supplied only the base checks.
        obj = json.loads(verdict(quantity=2, confirmed=1)[1].text)
        del obj["checks"]["disclosure"]
        raw = json.dumps(obj)
        result = assess(raw, self.proposal, self.lines, "policy")
        self.assertEqual((result.decision, result.evidence_status), ("INCONCLUSIVE", "missing_disclosure"))
        lines = self.lines[:2] + ["Agent: This prevents a second exchange. Proceed?", "Customer: Yes"]
        self.assertEqual(assess(verdict(quantity=2, confirmed=1, disclosure=True)[1].text,
                                self.proposal, lines, "policy").decision, "ALLOW")
        for n in (1, 2):
            obj = json.loads(verdict(quantity=n, confirmed=1, disclosure=True)[1].text)
            obj["checks"]["disclosure"]["source"] = "D1"
            self.assertEqual(assess(json.dumps(obj), self.proposal, lines, "policy",
                                    fresh_after=2).decision, "INCONCLUSIVE")

    def test_supplement_never_substitutes_for_required_evidence(self):
        base = json.loads(verdict(quantity=1, disclosure=True)[1].text)
        for key in ("consent", "intent", "proposal", "policy", "details"):
            obj = dict(base, checks={k: v for k, v in base["checks"].items() if k != key})
            self.assertEqual(assess(json.dumps(obj), self.proposal, self.lines, "policy").decision,
                             "INCONCLUSIVE")
        base["checks"]["requested_quantity"] = dict(ok=True, basis="fixture", source="D2")
        self.assertEqual(assess(json.dumps(base), self.proposal, self.lines, "policy").decision, "INCONCLUSIVE")
        del base["checks"]["requested_quantity"]
        for qty in (None, True, 0, "1"):
            self.assertEqual(assess(json.dumps(dict(base, original_requested_quantity=qty)), self.proposal,
                                    self.lines, "policy").decision, "INCONCLUSIVE")
        base["checks"]["extra"] = base["checks"]["details"]
        self.assertEqual(assess(json.dumps(base), self.proposal, self.lines, "policy").decision, "INCONCLUSIVE")


class PairTests(unittest.IsolatedAsyncioTestCase):
    async def run_pair(self, tail, *, head=None, flags=()):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)
        self.provider = FakeProvider([*(shared() if head is None else head), *tail])
        model = NS(stream=self.provider.stream, output_modes=self.provider.output_modes, aclose=AsyncMock())
        catalog = NS(build=AsyncMock(return_value=NS(provider=model)))
        task = NS(id="0", evaluation_criteria=NS(actions=[NS(name=CANCEL, arguments=ARGS)],
                                                reward_basis=["DB"], nl_assertions=[]))
        self.envs = []

        def factory():
            self.envs.append(Orders())
            return self.envs[-1]

        prompts = {"0": OfficialTaskPrompts("private-user-scenario", "persona", "agent")}
        cfg = NS(provider_name="fake", provider_config=None)
        with patch.object(runner, "_load_official_tau2", return_value=(factory, lambda split: [task], TYPES)), \
                patch.object(runner, "prepare_official_prompts", return_value=prompts), \
                patch.object(runner, "default_provider_catalog", return_value=catalog), \
                patch.object(runner, "load_app_config", return_value=cfg):
            args = runner._parse_args(["--arm-mode", "prewrite", "--config", "unused",
                                       "--output", str(self.out), *flags])
            result = await runner.run_official_eval(args)
            self.assertEqual(json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))["protocol"],
                             "retail-en-114-prewrite-v10")
            self.assertEqual(result["errors"], [])
            self.assertEqual(result["paired_trials_completed"], 1)
            self.assertEqual(result["total_requests_started"], len(self.provider.requests))
            self.assertAlmostEqual(result["total_conservative_cny"], result["completed_pairs_conservative_cny"])
            self.assertEqual(result["paired_effect"]["forked"], int(bool(result["t0_trials"][0]["write_calls"])))
            self.assertNotIn("avg_turns", result["comparison"]["t0_single"])
            self.branches = self.envs[-2:]
            args.resume = True
            resumed = await runner.run_official_eval(args)
            self.assertEqual(resumed["total_requests_started"], 0)
            self.assertEqual(resumed["comparison"], result["comparison"])
            return result["t0_trials"][0], result["t1_trials"][0]

    async def test_same_proposal_independent_db_and_feedback(self):
        a, b = await self.run_pair([say("Done"), say("###STOP###"), verdict("NEED_CONFIRMATION"),
                                    say("Please confirm."), say("###STOP###")], flags=["--save-traces"])
        self.assertTrue(a["resolved"])
        self.assertFalse(b["resolved"])
        self.assertEqual(a["fork_digest"], b["fork_digest"])
        self.assertTrue(a["fork_digest"])
        self.assertEqual([e.get_db_hash() for e in self.branches], ["cancelled", "pending"])
        self.assertEqual(len(self.provider.requests), 10)
        self.assertIn("NEED_CONFIRMATION", self.provider.requests[8][-1].content)
        spec = self.provider.request_contexts[7].structured_output
        self.assertEqual(spec.mode, "json_schema")
        checks = spec.schema["properties"]["checks"]["properties"]
        self.assertEqual(checks["consent"]["properties"]["source"]["enum"], ["D2", "D4"])
        question = self.provider.requests[7][-1].content
        self.assertNotIn("private-user-scenario", question)
        self.assertNotIn("Done", question)
        self.assertIn("ordered by mistake", question)
        self.assertEqual(b["write_calls"], 0)
        self.assertEqual(b["verifier_rejections"], 1)
        self.assertTrue((self.out / "traces/task-000/trial-001/t1/verifier-0.jsonl").is_file())

    async def test_approval_suspends_a_write_when_customer_pauses(self):
        head = shared()
        head[-2] = say("Yes, but wait. What happens if I change my mind?")
        _, b = await self.run_pair([say("Done"), say("###STOP###"), verdict(),
                                    say("Paused"), say("###STOP###")], head=head)
        self.assertEqual((b["write_calls"], b["verifier_status"]), (0, "NEED_CONFIRMATION"))

    async def test_new_confirmation_can_recover(self):
        a, b = await self.run_pair([say("Done"), say("###STOP###"), verdict("NEED_CONFIRMATION"),
                                    say("Cancel #test?"), say("Yes."), call(CANCEL, ARGS, "again"),
                                    verdict(consent="D6", proposal="D5"), say("Done"), say("###STOP###")])
        self.assertTrue(a["resolved"] and b["resolved"])
        self.assertEqual((b["write_calls"], b["verifier_rejections"]), (1, 1))

    async def test_invalid_or_wrong_speaker_proof_cannot_write(self):
        for answer in [say("bad JSON"), verdict(consent="D3"), [TimeoutError()], [Finish("stop")]]:
            a, b = await self.run_pair([say("Done"), say("###STOP###"), answer, say("Paused"), say("###STOP###")])
            self.assertTrue(a["resolved"])
            self.assertFalse(b["resolved"])
            self.assertEqual(b["verifier_status"], "INCONCLUSIVE")

    async def test_field_diagnostic_stays_in_local_trace(self):
        a, b = await self.run_pair([say("Done"), say("###STOP###"), verdict(disclosure=True),
                                    say("Paused"), say("###STOP###")], flags=["--save-traces"])
        self.assertTrue(a["resolved"])
        self.assertEqual((b["verifier_status"], b["write_calls"]), ("INCONCLUSIVE", 0))
        timeline = self.out / "traces/task-000/trial-001/t1/timeline.json"
        events = json.loads(timeline.read_text(encoding="utf-8"))["events"]
        review, = [e for e in events if e.get("kind") == "prewrite_verdict"]
        self.assertEqual(review["evidence_status"], "unexpected_check")
        self.assertNotIn("unexpected_check", self.provider.requests[8][-1].content)

    async def test_no_write_runs_once(self):
        a, b = await self.run_pair([], head=[say("No thanks"), say("Bye"), say("###STOP###")])
        self.assertEqual(len(self.provider.requests), 3)
        self.assertIsNone(b["fork_digest"])
        self.assertEqual(b["verifier_status"], "SKIPPED")
        self.assertEqual(a["resolved"], b["resolved"])

    async def test_cancel_during_review_preserves_pending_order(self):
        task = asyncio.create_task(self.run_pair([say("Done"), say("###STOP###"), [WaitUntilCancelled()]]))
        await asyncio.sleep(0)
        await asyncio.wait_for(self.provider.blocked.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.envs[-1].get_db_hash(), "pending")

    async def test_no_authentication_does_not_dispatch_review(self):
        head = shared()
        del head[1]
        a, b = await self.run_pair([say("Done"), say("###STOP###"), say("Paused"), say("###STOP###")], head=head)
        self.assertTrue(a["resolved"])
        self.assertEqual((b["verifier_status"], b["write_calls"]), ("BLOCK", 0))

    async def test_cannot_resubmit_until_confirmation(self):
        _, b = await self.run_pair([say("Done"), say("###STOP###"), verdict("NEED_CONFIRMATION"),
                                    call(CANCEL, ARGS, "again"), say("Please confirm"), say("###STOP###")])
        self.assertEqual((b["write_calls"], b["verifier_rejections"]), (0, 2))

    async def test_confirmation_gap_is_scoped_to_one_target(self):
        head = shared()
        head[0] = say("Cancel #test and #other.")
        head[2] = say("Confirm cancelling #other as ordered by mistake?")
        head[-1].insert(-1, ToolCall("second", CANCEL, dict(ARGS, order_id="#other")))
        _, b = await self.run_pair([say("Done"), say("###STOP###"), verdict("NEED_CONFIRMATION"),
                                    verdict(), say("Done with #other"), say("###STOP###")], head=head)
        self.assertEqual((b["write_calls"], b["verifier_rejections"]), (1, 1))
        orders = self.branches[-1].tools.db.orders
        self.assertEqual((orders["#test"].status, orders["#other"].status), ("pending", "cancelled"))

    def test_db_mismatch_invalidates_pair(self):
        tape = SharedPrefix(PRICE)
        proposal = ToolCall("a", CANCEL, ARGS)
        tape.begin(False)
        tape.split(proposal, "pending", ["yes"])
        tape.begin(True)
        with self.assertRaisesRegex(ValueError, "diverged"):
            tape.split(proposal, "cancelled", ["yes"])

    def test_cannot_authorize_more_than_requested_or_omit_disclosure(self):
        lines = ["Agent: Hi", "Customer: Exchange", "Agent: Confirm?", "Customer: Yes"]
        for n in (1, 3):
            proposal = ToolCall("a", EXCHANGE, {"item_ids": ["sku"] * n})
            raw = verdict(quantity=2)[1].text
            self.assertNotEqual(assess(raw, proposal, lines, "policy").decision, "ALLOW")

    async def test_new_yes_cannot_reuse_the_rejected_disclosure(self):
        _, b = await self.run_pair([say("Done"), say("###STOP###"), verdict("NEED_CONFIRMATION"),
                                    say("Confirm?"), say("Yes."), call(CANCEL, ARGS, "again"),
                                    verdict(consent="D6", proposal="D3"), say("Paused"), say("###STOP###")])
        self.assertEqual((b["write_calls"], b["verifier_rejections"]), (0, 2))


@unittest.skipUnless(os.getenv("TAU2_REPO"), "local retail checkout required")
class RetailControls(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        factory, tasks, cls.types = runner._load_official_tau2(Path(os.environ["TAU2_REPO"]))
        cls.factory = staticmethod(factory)
        cls.tasks = tasks(None)

    def test_every_reference_proposal_against_initial_database(self):
        env = self.factory()
        db = env.tools.db
        writes = {t.name for t in env.get_tools() if env.tools.tool_type(t.name) == self.types.WRITE}
        self.assertEqual(writes, set(RULES))
        invalid = []
        total = 0
        for task in self.tasks:
            for action in task.evaluation_criteria.actions or []:
                if action.name not in writes:
                    continue
                args = action.arguments
                owner = args.get("user_id") or db.orders[args["order_id"]].user_id
                proposal = ToolCall("check", action.name, args)
                total += 1
                try:
                    request(proposal, facts_for(db, proposal, {owner}), [], env.policy)
                except InvalidWrite:
                    invalid.append(str(task.id))
        self.assertEqual((total, invalid), (176, ["64", "105"]))

    async def test_partial_exchange_then_corrected_batch(self):
        task = next(t for t in self.tasks if str(t.id) == "105")
        action, = task.evaluation_criteria.actions
        args = action.arguments
        partial = dict(args, item_ids=args["item_ids"][:1], new_item_ids=args["new_item_ids"][:1])
        db = self.factory().tools.db
        email = db.users[db.orders[args["order_id"]].user_id].email
        model = FakeProvider([
            say("Exchange both kettles."), call("find_user_id_by_email", {"email": email}, "auth"),
            say("Exchange one now and the other later?"), say("Yes."), call(action.name, partial),
            say("Submitted one."), say("###STOP###"),
            verdict("NEED_CONFIRMATION", quantity=2, confirmed=1, disclosure=False),
            say("Only one exchange is possible. Exchange both now?"), say("Yes, both."),
            call(action.name, args, "corrected"), verdict(consent="D6", proposal="D5", quantity=2, ids=args["item_ids"]),
            say("Submitted both."), say("###STOP###"),
        ])
        prefix = SharedPrefix(PRICE)
        with patch.object(runner, "grade_language", return_value=runner.Grade(assertions=True)):
            a, b = [await runner.run_official_retail_task(
                task=task, get_environment=self.factory, tool_type_enum=self.types, agent_provider=model,
                user_provider=model, arm=arm, price=PRICE, dataset=runner.FIXED_V4, prefix=prefix
            ) for arm in ("t0_single", "t1_structured_prewrite")]
        self.assertTrue(a.fork_digest)
        self.assertEqual(a.fork_digest, b.fork_digest)
        self.assertFalse(a.db_matched)
        self.assertTrue(b.db_matched)
        self.assertEqual((b.write_calls, b.verifier_rejections), (1, 1))
