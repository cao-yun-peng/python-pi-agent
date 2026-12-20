"""Deterministic counterexamples for the English retail adapter."""
from __future__ import annotations

import asyncio
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest

from pi_agent_py.api import Finish, Message, ModelPrice, ProviderError, TextDelta, ToolCall
from pi_agent_py.testing import FakeProvider, WaitUntilCancelled

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation/domains"))
from tau2_retail import official_runner as runner  # noqa: E402
from tau2_retail.prompts import OfficialTaskPrompts  # noqa: E402


def say(text):
    return [TextDelta(text), Finish("stop")]


class Env:
    policy = "policy"
    tools = NS(tool_type=lambda name: "read")

    def get_tools(self):
        return [NS(name="get_order_details", openai_schema={"function": {"parameters": {
            "type": "object", "properties": {},
        }}})]

    def make_tool_call(self, **kwargs):
        return NS(status="delivered")

    def sync_tools(self):
        self.synced = True

    def to_json_str(self, result):
        assert self.synced
        return json.dumps(vars(result))

    def get_db_hash(self):
        return "unmodified"


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def run_arm(self, provider, *, limit=2, arm="t0_single"):
        return await runner.run_official_retail_task(
            task=NS(id="0", evaluation_criteria=None, agent_opener="Custom greeting"),
            get_environment=Env, tool_type_enum=NS(READ="read", WRITE="write"),
            agent_provider=provider, user_provider=provider, arm=arm, max_turns=limit,
            price=ModelPrice(Decimal(0), Decimal(0), Decimal(0)),
            prompts=OfficialTaskPrompts("customer", "persona", "agent"),
        )

    async def test_opener_structured_result_and_limit(self):
        provider = FakeProvider([say("hi"), [ToolCall("id", "get_order_details", {}), Finish("tool_calls")],
                                 say("done")])
        result = await self.run_arm(provider, limit=1)
        self.assertEqual(provider.requests[0][-1].content, "Custom greeting")
        self.assertEqual(provider.requests[1][1].content, "Custom greeting")
        self.assertEqual(json.loads(provider.requests[2][-1].content), {"status": "delivered"})
        self.assertEqual(result.termination_reason, "TURN_LIMIT")
        self.assertFalse(result.resolved)

    async def test_unverified_verdict_is_inconclusive(self):
        p = FakeProvider([say("hi"), say("done"), say("###STOP###"),
                          say('{"accepted":true,"defects":[],"summary":"verified"}')])
        result = await self.run_arm(p, arm="t1_single_plus_verifier")
        self.assertEqual(result.verifier_status, "INCONCLUSIVE")
        self.assertEqual(len(p.requests), 4)

    async def test_cancel_propagates(self):
        p = FakeProvider([[WaitUntilCancelled()]])
        task = asyncio.create_task(self.run_arm(p))
        await p.blocked.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_audit_cannot_change_an_order_after_stop(self):
        writes = []

        class Orders(Env):
            tools = NS(tool_type=lambda name: "write" if name == "cancel_order" else "read")

            def get_tools(self):
                tools = super().get_tools()
                return tools + [NS(name="cancel_order", openai_schema=tools[0].openai_schema)]

            def make_tool_call(self, **kwargs):
                if kwargs["tool_name"] == "cancel_order":
                    writes.append(True)
                return super().make_tool_call(**kwargs)

        p = FakeProvider([
            say("do not cancel"), say("okay"), say("###STOP###"),
            [ToolCall("check", "get_order_details", {}), Finish("tool_calls")],
            say('{"accepted":false,"defects":["cancel it"],"summary":"wrong"}'),
            [ToolCall("bad", "cancel_order", {}), Finish("tool_calls")], say("cannot cancel"),
            say("invalid"),
        ])
        result = await runner.run_official_retail_task(
            task=NS(id="1", evaluation_criteria=None), get_environment=Orders,
            tool_type_enum=NS(READ="read", WRITE="write"), agent_provider=p,
            user_provider=p, arm="t1_single_plus_verifier",
            price=ModelPrice(Decimal(0), Decimal(0), Decimal(0)),
            prompts=OfficialTaskPrompts("customer", "persona", "agent"),
        )
        self.assertEqual(writes, [])
        self.assertEqual(result.write_calls, 0)
        self.assertTrue(p.requests[6][-1].is_error)

    async def test_first_write_is_audited_before_customer_sees_reply(self):
        class Orders(Env):
            tools = NS(tool_type=lambda name: "write" if name == "cancel_order" else "read")

            def get_tools(self):
                tools = super().get_tools()
                return tools + [NS(name="cancel_order", openai_schema=tools[0].openai_schema)]

            def make_tool_call(self, **kwargs):
                if kwargs["tool_name"] == "cancel_order":
                    raise ValueError("already shipped")
                return super().make_tool_call(**kwargs)

            def to_json_str(self, result):
                return result if isinstance(result, str) else super().to_json_str(result)

        p = FakeProvider([
            say("cancel"), [ToolCall("write", "cancel_order", {}), Finish("tool_calls")], say("cancelled"),
            [ToolCall("check", "get_order_details", {}), Finish("tool_calls")],
            say('{"accepted":false,"defects":["shipped"],"summary":"wrong"}'),
            say("Already shipped. Would you like help?"),
            [ToolCall("check2", "get_order_details", {}), Finish("tool_calls")],
            say('{"accepted":true,"defects":[],"summary":"ok"}'),
            say("###STOP###"),
        ])
        result = await runner.run_official_retail_task(
            task=NS(id="1", evaluation_criteria=None), get_environment=Orders,
            tool_type_enum=NS(READ="read", WRITE="write"), agent_provider=p,
            user_provider=p, arm="t1_single_plus_verifier",
            price=ModelPrice(Decimal(0), Decimal(0), Decimal(0)),
            prompts=OfficialTaskPrompts("customer", "persona", "agent"),
        )
        self.assertEqual(p.requests[8][-1].content, "Already shipped. Would you like help?")
        self.assertEqual(result.verifier_status, "ACCEPTED")
        self.assertEqual(result.write_calls, 1)

    def test_preflight_preserves_reference_write_errors_without_order_data(self):
        class Broken(Env):
            tools = NS(tool_type=lambda name: "write")

            def make_tool_call(self, **kwargs):
                raise ValueError("private-order")

        task = NS(id="64", evaluation_criteria=NS(reward_basis=["DB"], actions=[
            NS(name="exchange_delivered_order_items", arguments={"id": "private-order"})
        ]))
        gold, report = runner._preflight([task], Broken, NS(WRITE="write"))
        self.assertTrue(gold["64"].write_error)
        self.assertEqual(report["gold_write_error_tasks"], ["64"])
        self.assertNotIn("private-order", json.dumps(report))

    @unittest.skipUnless(os.environ.get("TAU2_REPO"), "local Sierra semantic contracts")
    async def test_official_communication_and_invalid_assertion_answers(self):
        runner._load_official_tau2(Path(os.environ["TAU2_REPO"]))
        runner.check_judge_dependencies()
        criteria = NS(reward_basis=["COMMUNICATE"], communicate_info=["one", "two"])
        task = NS(id="fixture", evaluation_criteria=criteria)
        history = [Message("assistant", "1"), Message("tool", "private-tool", tool_call_id="id", tool_name="get_order_details")]
        price = ModelPrice(Decimal(0), Decimal(0), Decimal(0))
        p = FakeProvider([say('{"met":true,"reasoning":"paraphrase"}'),
                          say('{"met":"false","reasoning":"missing"}')])
        result = await runner.grade_language(task, history, p, price, "example")
        self.assertFalse(result.communicate)
        self.assertEqual(len(p.requests), 2)
        self.assertNotIn("private-tool", p.requests[0][-1].content)
        criteria.reward_basis = ["NL_ASSERTION"]
        criteria.nl_assertions = ["one"]
        for raw in ('{"results":[]}', '{"results":[{"expectedOutcome":"one","metExpectation":"false","reasoning":"x"}]}'):
            p = FakeProvider([say(raw)])
            result = await runner.grade_language(task, history, p, price, "example")
            self.assertEqual(result.error, "invalid_assertion_verdict")
            self.assertIsNone(result.assertions)
            self.assertIn("tool: private-tool", p.requests[0][-1].content)
        p = FakeProvider([[ProviderError("unavailable")]])
        result = await runner.grade_language(task, history, p, price, "example")
        self.assertEqual(result.error, "judge_provider_error")

    @unittest.skipUnless(os.environ.get("TAU2_REPO"), "local Sierra semantic contracts")
    async def test_semantic_grading_rejects_negated_answers(self):
        get_env, tasks, tools = runner._load_official_tau2(Path(os.environ["TAU2_REPO"]))
        selected = [t for t in tasks(None) if t.id in {"24", "62", "67", "68"}]
        self.assertEqual(len(selected), 4)
        prompts = runner.prepare_official_prompts(selected, get_env().policy)
        for t in selected:
            expected = t.evaluation_criteria.nl_assertions
            negative = "None of these is correct: " + ", ".join(t.evaluation_criteria.communicate_info)
            judged = {"results": [{"expectedOutcome": x, "metExpectation": False, "reasoning": "negated"}
                                  for x in expected]}
            p = FakeProvider([say("test question"), say(negative), say("###STOP###"), say(json.dumps(judged))])
            result = await runner.run_official_retail_task(
                task=t, get_environment=get_env, tool_type_enum=tools, agent_provider=p,
                user_provider=p, arm="t0_single", price=ModelPrice(Decimal(0), Decimal(0), Decimal(0)),
                prompts=prompts[t.id],
            )
            self.assertFalse(result.resolved)
            self.assertFalse(result.nl_assertion_matched)
            self.assertIsNone(result.communicate_matched)
            self.assertEqual(len(p.requests), 4)
            self.assertIn(negative, p.requests[-1][-1].content)
