"""Offline deterministic tests for Fresh-Context Verifier and Default-FAIL contract."""

from __future__ import annotations

import asyncio
import json
import unittest

from pi_agent_py.api import (
    AgentComponents,
    AgentSession,
    DeclaredSideEffectGate,
    Finish,
    FunctionTool,
    InMemorySessionStore,
    StaticApprovalPolicy,
    TextDelta,
    ToolDefinition,
    ToolOutput,
)
from pi_agent_py.application.supervision.verification import (
    FreshContextVerifier,
    check_patch_review_ready,
    parse_verifier_verdict,
    run_with_fresh_verifier,
)
from pi_agent_py.testing import FakeProvider


def _make_tools():
    async def _noop(args, ctx):
        del args, ctx
        return ToolOutput("ok")

    read_tool = FunctionTool(
        ToolDefinition(
            name="read",
            description="Read file",
            input_schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            side_effects="read",
        ),
        _noop,
    )
    write_tool = FunctionTool(
        ToolDefinition(
            name="edit",
            description="Edit file",
            input_schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            side_effects="write",
        ),
        _noop,
    )
    return read_tool, write_tool


class FreshVerifierTests(unittest.IsolatedAsyncioTestCase):
    def test_patch_hygiene_detects_empty_debug_leftovers_and_temp_files(self):
        self.assertFalse(check_patch_review_ready("   ").review_ready)

        dirty = (
            "diff --git a/parser.py b/parser.py\n"
            "+++ b/parser.py\n"
            "+    breakpoint()\n"
            "+    print('DEBUG value')\n"
            "+++ b/tmp_repro.py\n"
            "+assert True\n"
        )
        hygiene = check_patch_review_ready(dirty)
        self.assertFalse(hygiene.review_ready)
        self.assertGreaterEqual(len(hygiene.issues), 3)

        clean = (
            "diff --git a/parser.py b/parser.py\n"
            "--- a/parser.py\n"
            "+++ b/parser.py\n"
            "+    if value is None:\n"
            "+        return ''\n"
        )
        self.assertTrue(check_patch_review_ready(clean).review_ready)

    def test_parse_verifier_verdict_fails_closed_on_malformed_or_dirty_patch(self):
        bad = parse_verifier_verdict("Looks good to me!")
        self.assertFalse(bad.accepted)
        self.assertFalse(bad.review_ready)

        # Even if model says accepted=True, deterministic hygiene failure overrides to False.
        hygiene = check_patch_review_ready("+++ b/a.py\n+breakpoint()\n")
        overridden = parse_verifier_verdict(
            json.dumps({"accepted": True, "review_ready": True, "defects": [], "summary": "LGTM"}),
            hygiene=hygiene,
        )
        self.assertFalse(overridden.accepted)
        self.assertFalse(overridden.review_ready)
        self.assertTrue(any("breakpoint" in d for d in overridden.defects))

    async def test_verifier_uses_fresh_context_and_read_only_tools(self):
        read_tool, write_tool = _make_tools()
        verifier_provider = FakeProvider([
            [
                TextDelta(json.dumps({
                    "accepted": True,
                    "review_ready": True,
                    "defects": [],
                    "summary": "Clean fix verified.",
                })),
                Finish("stop"),
            ]
        ])
        parent_components = AgentComponents(
            provider=verifier_provider,
            tools=(read_tool, write_tool),
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(
                allowed_side_effects=("read", "write"),
                allowed_tools=("read", "edit"),
            ),
            system_prompt="Parent secret prompt: BUILDER_INTERNAL_EXCUSE",
        )
        verifier = FreshContextVerifier(parent_components, allowed_read_tools=("read",), max_steps=3)
        verdict = await verifier.verify(
            task_description="Fix None handling in parser.py",
            patch="diff --git a/parser.py b/parser.py\n+++ b/parser.py\n+return ''\n",
            deterministic_evidence="pytest: 5 passed",
        )
        self.assertTrue(verdict.accepted)
        self.assertEqual(len(verifier_provider.requests), 1)
        # Verifier never sees parent prompt or write tools
        sent_text = "\n".join(m.content for m in verifier_provider.requests[0])
        self.assertNotIn("BUILDER_INTERNAL_EXCUSE", sent_text)
        self.assertEqual([t.name for t in verifier_provider.requested_tools[0]], ["read"])

    async def test_default_fail_rework_loop_rejects_dirty_patch_then_accepts_clean_rework(self):
        read_tool, write_tool = _make_tools()
        builder_provider = FakeProvider([
            [TextDelta("All done on first try!"), Finish("stop")],
            [TextDelta("Removed breakpoint and fixed edge case."), Finish("stop")],
        ])
        verifier_provider = FakeProvider([
            [
                TextDelta(json.dumps({
                    "accepted": False,
                    "review_ready": False,
                    "defects": ["leftover breakpoint() call in diff"],
                    "summary": "Debug statement left in patch.",
                })),
                Finish("stop"),
            ],
            [
                TextDelta(json.dumps({
                    "accepted": True,
                    "review_ready": True,
                    "defects": [],
                    "summary": "Clean patch accepted.",
                })),
                Finish("stop"),
            ],
        ])
        builder_components = AgentComponents(
            provider=builder_provider,
            tools=(read_tool, write_tool),
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read", "write")),
            system_prompt="Builder prompt.",
        )
        verifier = FreshContextVerifier(
            builder_components.replace(provider=verifier_provider),
            allowed_read_tools=("read",),
            max_steps=2,
        )
        patches = [
            "diff --git a/p.py b/p.py\n+++ b/p.py\n+breakpoint()\n+return ''\n",
            "diff --git a/p.py b/p.py\n+++ b/p.py\n+return ''\n",
        ]
        idx = 0

        async def _collect_patch() -> str:
            nonlocal idx
            p = patches[idx]
            idx += 1
            return p

        session = AgentSession("builder-1", InMemorySessionStore(), builder_components)
        outcome = await run_with_fresh_verifier(
            session,
            task_description="Fix None handling.",
            verifier=verifier,
            collect_patch=_collect_patch,
            max_rework_rounds=2,
        )
        self.assertTrue(outcome.accepted)
        self.assertEqual(outcome.rework_rounds_used, 1)
        self.assertEqual(len(outcome.verdicts), 2)
        self.assertFalse(outcome.verdicts[0].accepted)
        self.assertTrue(outcome.verdicts[1].accepted)

    async def test_verifier_cancellation_propagates(self):
        class CancellingProvider:
            async def stream(self, messages, tools=(), *, context):
                if False:
                    yield Finish()
                raise asyncio.CancelledError()

        read_tool, _ = _make_tools()
        components = AgentComponents(
            provider=CancellingProvider(),
            tools=(read_tool,),
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read",)),
        )
        verifier = FreshContextVerifier(components, allowed_read_tools=("read",))
        with self.assertRaises(asyncio.CancelledError):
            await verifier.verify(
                task_description="Fix bug",
                patch="+++ b/a.py\n+x = 1\n",
            )


if __name__ == "__main__":
    unittest.main()
