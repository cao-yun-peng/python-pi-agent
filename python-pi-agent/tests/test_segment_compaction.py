"""Offline deterministic tests for state-aware segment compaction and cache gating."""

from __future__ import annotations

import asyncio
import unittest

from pi_agent_py.context.observation_masking import CacheEconomicsPolicy
from pi_agent_py.context.segment_compaction import (
    CacheAwareCompactionPolicy,
    SegmentCompactionStrategy,
    extract_working_state,
    serialize_segment_for_compaction,
)
from pi_agent_py.domain import (
    Finish,
    Message,
    ProviderRequestContext,
    TextDelta,
    ToolCall,
)
from pi_agent_py.testing import FakeProvider


def _req_ctx() -> ProviderRequestContext:
    return ProviderRequestContext("req-c", "att-c", "compaction", 1, session_id="s1")


class SegmentCompactionTests(unittest.IsolatedAsyncioTestCase):
    def test_latest_failed_verification_invalidates_prior_pass(self):
        messages = (
            Message("user", "Fix and verify parser.py"),
            Message("assistant", "", tool_calls=(ToolCall("edit1", "edit", {"path": "parser.py"}),)),
            Message("tool", "edited", tool_call_id="edit1", tool_name="edit"),
            Message("assistant", "", tool_calls=(ToolCall("verify1", "verify", {"script": "pytest"}),)),
            Message("tool", "accepted", tool_call_id="verify1", tool_name="verify",
                    structured_content={"accepted": True, "patch_sha256": "good"}),
            Message("assistant", "", tool_calls=(ToolCall("verify2", "verify", {"script": "pytest"}),)),
            Message("tool", "tests failed", tool_call_id="verify2", tool_name="verify", is_error=True),
        )

        state = extract_working_state(messages)

        self.assertFalse(state.verification_passed)
        self.assertIsNone(state.verified_patch_sha256)

    def test_pathless_tool_failures_only_prune_after_same_arguments_succeed(self):
        messages = (
            Message("user", "Run the tests"),
            Message("assistant", "", tool_calls=(ToolCall("bash1", "bash", {"command": "pytest"}),)),
            Message("tool", "ImportError", tool_call_id="bash1", tool_name="bash", is_error=True),
            Message("assistant", "", tool_calls=(ToolCall("bash2", "bash", {"command": "git status"}),)),
            Message("tool", "clean", tool_call_id="bash2", tool_name="bash"),
        )

        state = extract_working_state(messages)

        self.assertEqual(state.pruned_dead_end_call_ids, frozenset())
        self.assertEqual(len(state.unresolved_errors), 1)
        self.assertIn("ImportError", state.unresolved_errors[0])

    def test_extract_working_state_prunes_superseded_failures_and_tracks_verification(self):
        messages = (
            Message("user", "Fix parser.py"),
            Message("assistant", "", tool_calls=(ToolCall("c1", "edit", {"path": "parser.py"}),)),
            Message("tool", "stale sha256; read again\n" + ("noise\n" * 50), tool_call_id="c1", tool_name="edit", is_error=True),
            Message("assistant", "", tool_calls=(ToolCall("c2", "edit", {"path": "parser.py"}),)),
            Message("tool", "edited ok", tool_call_id="c2", tool_name="edit", is_error=False, structured_content={"path": "parser.py"}),
            Message("assistant", "", tool_calls=(ToolCall("c3", "verify", {"script": "assert True"}),)),
            Message("tool", "verified", tool_call_id="c3", tool_name="verify", is_error=False, structured_content={"accepted": True, "patch_sha256": "abc123"}),
            Message("assistant", "", tool_calls=(ToolCall("c4", "bash", {"command": "pytest"}),)),
            Message("tool", "AssertionError in test_edge", tool_call_id="c4", tool_name="bash", is_error=True),
        )
        state = extract_working_state(messages)
        self.assertEqual(state.modified_files, ("parser.py",))
        self.assertTrue(state.verification_passed)
        self.assertEqual(state.verified_patch_sha256, "abc123")
        # c1 was superseded by c2 on parser.py; c4 was never superseded
        self.assertEqual(state.pruned_dead_end_call_ids, frozenset({"c1"}))
        self.assertEqual(len(state.unresolved_errors), 1)
        self.assertIn("AssertionError in test_edge", state.unresolved_errors[0])

        serialized, _ = serialize_segment_for_compaction(messages)
        self.assertIn("## Deterministic Working State", serialized)
        self.assertIn("[dead-end failure pruned]", serialized)
        self.assertNotIn("stale sha256", serialized)
        self.assertIn("AssertionError in test_edge", serialized)

        # Subsequent edit invalidates prior verification status
        messages_after = (
            *messages,
            Message("assistant", "", tool_calls=(ToolCall("c5", "edit", {"path": "utils.py"}),)),
            Message("tool", "edited utils", tool_call_id="c5", tool_name="edit", is_error=False, structured_content={"path": "utils.py"}),
        )
        state_after = extract_working_state(messages_after)
        self.assertEqual(state_after.modified_files, ("parser.py", "utils.py"))
        self.assertFalse(state_after.verification_passed)
        self.assertIsNone(state_after.verified_patch_sha256)

    async def test_segment_compaction_strategy_preserves_working_state_and_propagates_cancel(self):
        messages = (
            Message("user", "Fix parser.py"),
            Message("assistant", "", tool_calls=(ToolCall("c1", "edit", {"path": "parser.py"}),)),
            Message("tool", "stale", tool_call_id="c1", tool_name="edit", is_error=True),
            Message("assistant", "", tool_calls=(ToolCall("c2", "edit", {"path": "parser.py"}),)),
            Message("tool", "ok", tool_call_id="c2", tool_name="edit", is_error=False),
        )
        provider = FakeProvider([[TextDelta("## Goal\nFix parser.py"), Finish("stop")]])
        strategy = SegmentCompactionStrategy(provider)
        summary = await strategy.summarize(messages, context=_req_ctx())
        self.assertIn("## Deterministic Working State", summary)
        self.assertIn("Modified files: parser.py", summary)
        self.assertIn("Superseded dead-end failures pruned: 1", summary)
        self.assertIn("## Goal\nFix parser.py", summary)
        # Summarizer input should have pruned c1
        sent = provider.requests[0][1].content
        self.assertIn("[dead-end failure pruned]", sent)

        class CancellingProvider:
            async def stream(self, msgs, tools=(), *, context):
                if False:
                    yield Finish()
                raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await SegmentCompactionStrategy(CancellingProvider()).summarize(messages, context=_req_ctx())

    def test_cache_aware_compaction_policy_protects_prefix_at_high_discount(self):
        # Two complete user turns so prepare_compaction has an older turn to compact.
        history = (
            Message("system", "rules"),
            Message("user", "turn 1"),
            Message("assistant", "a1 " + ("x" * 6_000)),
            Message("user", "turn 2"),
            Message("assistant", "a2 " + ("y" * 4_000)),
        )
        # 50x discount, near end of run (expected_total_steps=4, step_count=2 -> R=2) -> cache protected
        protected = CacheAwareCompactionPolicy(
            token_threshold=1_000,
            keep_recent_turns=1,
            estimated_summary_tokens=500,
            cache_economics=CacheEconomicsPolicy(
                cache_read_ratio=0.02,
                expected_total_steps=4,
                force_fold_above_tokens=20_000,
            ),
        )
        d_prot = protected.evaluate(history)
        self.assertFalse(d_prot.should_compact)
        assert protected.last_economics_decision is not None
        self.assertEqual(protected.last_economics_decision.reason, "cache_protected")

        # Hard ceiling overrides cache protection
        capped = CacheAwareCompactionPolicy(
            token_threshold=1_000,
            keep_recent_turns=1,
            estimated_summary_tokens=500,
            cache_economics=CacheEconomicsPolicy(
                cache_read_ratio=0.02,
                expected_total_steps=4,
                force_fold_above_tokens=2_000,
            ),
        )
        d_cap = capped.evaluate(history)
        self.assertTrue(d_cap.should_compact)
        assert capped.last_economics_decision is not None
        self.assertEqual(capped.last_economics_decision.reason, "hard_ceiling")

        # 1x (no discount) with remaining turns compacts immediately
        eager = CacheAwareCompactionPolicy(
            token_threshold=1_000,
            keep_recent_turns=1,
            estimated_summary_tokens=500,
            cache_economics=CacheEconomicsPolicy(
                cache_read_ratio=1.0,
                expected_total_steps=10,
            ),
        )
        d_eager = eager.evaluate(history)
        self.assertTrue(d_eager.should_compact)
        assert eager.last_economics_decision is not None
        self.assertEqual(eager.last_economics_decision.reason, "net_positive")


if __name__ == "__main__":
    unittest.main()
