"""Offline tests for the observation-masking context strategy and its prefix stability."""

from __future__ import annotations

import unittest

from pi_agent_py.api import (
    ContextPlan,
    DurableSessionEvent,
    Message,
    ModelRequestTarget,
    ObservationMaskingContextStrategy,
    ProviderRequestContext,
    RecordedModelRequest,
    ToolCall,
    build_trajectory_inspection,
)

PAYLOAD = "PAYLOAD-MARKER-" + "x" * 1_000


def _history(steps: int, *, error_steps: tuple[int, ...] = (), tool_name: str = "read"):
    messages = [Message("system", "sys"), Message("user", "task")]
    for index in range(steps):
        call_id = f"c{index}"
        messages.append(
            Message(
                "assistant",
                "",
                tool_calls=(ToolCall(call_id, tool_name, {"path": f"f{index}.py"}),),
            )
        )
        messages.append(
            Message(
                "tool",
                PAYLOAD,
                tool_call_id=call_id,
                tool_name=tool_name,
                is_error=index in error_steps,
                structured_content={
                    "path": f"f{index}.py",
                    "sha256": f"sha{index}",
                    "total_lines": 12,
                },
            )
        )
    return tuple(messages)


def _folded_steps(messages) -> set[int]:
    folded: set[int] = set()
    step = -1
    for message in messages:
        if message.role == "assistant":
            step += 1
        elif message.role == "tool" and message.content.startswith("[elided observation]"):
            folded.add(step)
    return folded


def _context(request_number: int) -> ProviderRequestContext:
    return ProviderRequestContext(
        request_id=f"req-{request_number}",
        attempt_id=f"req-{request_number}-a1",
        purpose="agent_turn",
        request_number=request_number,
        attempt=1,
        session_id="s1",
        run_id="r1",
        turn_id=f"r1:turn:{request_number}",
    )


def _target() -> ModelRequestTarget:
    return ModelRequestTarget(provider="fake", model="scripted")


class ObservationMaskingTests(unittest.IsolatedAsyncioTestCase):
    async def test_folds_only_old_large_successful_foldable_results(self):
        strategy = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=2
        )
        history = _history(5, error_steps=(1,))
        plan = await strategy.prepare(history)

        self.assertIsInstance(plan, ContextPlan)
        self.assertEqual(plan.source_message_count, len(history))
        self.assertEqual(len(plan.messages), len(history))
        self.assertEqual(plan.omitted_message_count, 0)
        # Steps 0..3 exceed the fold frontier; step 4 stays recent.
        self.assertEqual(_folded_steps(plan.messages), {0, 2, 3})
        # The errored observation is never folded and retains its bytes.
        tool_by_id = {
            message.tool_call_id: message
            for message in plan.messages
            if message.role == "tool"
        }
        self.assertEqual(tool_by_id["c1"].content, PAYLOAD)
        self.assertEqual(tool_by_id["c4"].content, PAYLOAD)
        placeholder = tool_by_id["c0"].content
        self.assertIn('"tool": "read"', placeholder)
        self.assertIn("f0.py", placeholder)
        self.assertIn("sha0", placeholder)
        self.assertNotIn("PAYLOAD-MARKER", placeholder)
        # Assistant thinking and tool call arguments are untouched.
        self.assertEqual(
            plan.messages[4].tool_calls[0].arguments, {"path": "f1.py"}
        )

    async def test_recent_and_non_foldable_outputs_are_preserved(self):
        strategy = ObservationMaskingContextStrategy(
            keep_recent_turns=2, min_content_chars=100, mask_stride=1
        )
        history = _history(4)
        plan = await strategy.prepare(history)
        self.assertEqual(_folded_steps(plan.messages), {0, 1})

        edit_strategy = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=1
        )
        edit_plan = await edit_strategy.prepare(_history(4, tool_name="edit"))
        self.assertEqual(_folded_steps(edit_plan.messages), set())

    async def test_mask_stride_quantizes_the_fold_frontier(self):
        strategy = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=3
        )
        observed = {}
        for steps in (2, 3, 4, 5, 6, 7):
            plan = await strategy.prepare(_history(steps))
            observed[steps] = _folded_steps(plan.messages)
        self.assertEqual(observed[2], set())
        self.assertEqual(observed[3], set())
        self.assertEqual(observed[4], {0, 1, 2})
        self.assertEqual(observed[5], {0, 1, 2})
        self.assertEqual(observed[6], {0, 1, 2})
        self.assertEqual(observed[7], {0, 1, 2, 3, 4, 5})

    async def test_consecutive_requests_share_the_folded_prefix(self):
        strategy = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=3
        )
        five = _history(5)
        six = _history(6)
        plan_five = await strategy.prepare(five)
        plan_six = await strategy.prepare(six)
        # Same frontier: the shorter projection is a byte-for-byte prefix.
        self.assertEqual(plan_six.messages[: len(plan_five.messages)], plan_five.messages)

    async def test_bash_is_not_folded_by_default(self):
        strategy = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=1
        )
        plan = await strategy.prepare(_history(4, tool_name="bash"))
        self.assertEqual(_folded_steps(plan.messages), set())

    async def test_explicit_bash_folding_requires_clean_read_only_metadata(self):
        strategy = ObservationMaskingContextStrategy(
            keep_recent_turns=1,
            min_content_chars=100,
            mask_stride=1,
            foldable_tools=("bash",),
        )
        cases = [
            # Step 0: clean read-only bash -> foldable
            {
                "exit_code": 0,
                "signal": None,
                "timed_out": False,
                "cancelled": False,
                "sandbox": {"mode": "read-only", "denied": False, "runner_failed": False},
            },
            # Step 1: workspace-write bash -> unsafe to fold
            {
                "exit_code": 0,
                "signal": None,
                "timed_out": False,
                "cancelled": False,
                "sandbox": {"mode": "workspace-write", "denied": False, "runner_failed": False},
            },
            # Step 2: non-zero exit with is_error=False -> must preserve failure evidence
            {
                "exit_code": 1,
                "signal": None,
                "timed_out": False,
                "cancelled": False,
                "sandbox": {"mode": "read-only", "denied": False, "runner_failed": False},
            },
            # Step 3: timed out with is_error=False -> must preserve timeout & partial side-effect warning
            {
                "exit_code": None,
                "signal": None,
                "timed_out": True,
                "cancelled": False,
                "sandbox": {"mode": "read-only", "denied": False, "runner_failed": False},
            },
            # Step 4: killed by signal -> must preserve
            {
                "exit_code": None,
                "signal": 9,
                "timed_out": False,
                "cancelled": False,
                "sandbox": {"mode": "read-only", "denied": False, "runner_failed": False},
            },
            # Step 5: cancelled -> must preserve
            {
                "exit_code": 0,
                "signal": None,
                "timed_out": False,
                "cancelled": True,
                "sandbox": {"mode": "read-only", "denied": False, "runner_failed": False},
            },
            # Step 6: sandbox denied -> must preserve
            {
                "exit_code": 0,
                "signal": None,
                "timed_out": False,
                "cancelled": False,
                "sandbox": {"mode": "read-only", "denied": True, "runner_failed": False},
            },
            # Step 7: recent turn (kept unmasked regardless)
            {
                "exit_code": 0,
                "signal": None,
                "timed_out": False,
                "cancelled": False,
                "sandbox": {"mode": "read-only", "denied": False, "runner_failed": False},
            },
        ]
        messages = [Message("system", "sys"), Message("user", "task")]
        for index, structured in enumerate(cases):
            call_id = f"b{index}"
            messages.append(
                Message(
                    "assistant",
                    "",
                    tool_calls=(ToolCall(call_id, "bash", {"command": f"cmd-{index}"}),),
                )
            )
            messages.append(
                Message(
                    "tool",
                    PAYLOAD,
                    tool_call_id=call_id,
                    tool_name="bash",
                    is_error=False,
                    structured_content=structured,
                )
            )

        plan = await strategy.prepare(tuple(messages))
        self.assertEqual(_folded_steps(plan.messages), {0})
        tool_by_id = {
            msg.tool_call_id: msg for msg in plan.messages if msg.role == "tool"
        }
        placeholder = tool_by_id["b0"].content
        self.assertIn('"exit_code": 0', placeholder)
        self.assertIn('"timed_out": false', placeholder)
        self.assertIn('"cancelled": false', placeholder)
        for unmasked_id in ("b1", "b2", "b3", "b4", "b5", "b6", "b7"):
            self.assertEqual(tool_by_id[unmasked_id].content, PAYLOAD)


class ObservationMaskingInspectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_prefix_is_stable_within_a_mask_stride(self):
        strategy = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=2
        )
        turns = 5
        system = Message("system", "sys")
        user = Message("user", "task")
        messages = [system, user]
        events = [
            DurableSessionEvent("s1", 1, "message_committed", message=system),
            DurableSessionEvent(
                "s1", 2, "message_committed", message=user,
                run_id="r1", turn_id="r1:turn:1",
            ),
        ]
        requests = []
        sequence = 2
        for index in range(turns):
            plan = await strategy.prepare(tuple(messages))
            requests.append(
                RecordedModelRequest(
                    context=_context(index + 1),
                    target=_target(),
                    messages=plan.messages,
                )
            )
            call_id = f"c{index}"
            assistant = Message(
                "assistant",
                "",
                tool_calls=(ToolCall(call_id, "read", {"path": f"f{index}.py"}),),
            )
            tool = Message(
                "tool",
                PAYLOAD,
                tool_call_id=call_id,
                tool_name="read",
                structured_content={"path": f"f{index}.py"},
            )
            for message in (assistant, tool):
                sequence += 1
                events.append(
                    DurableSessionEvent(
                        "s1", sequence, "message_committed", message=message,
                        run_id="r1", turn_id=f"r1:turn:{index + 1}",
                    )
                )
            messages.extend((assistant, tool))

        inspection = build_trajectory_inspection(
            "s1", tuple(events), requests=tuple(requests)
        )
        self.assertEqual(len(inspection.turns), turns)
        # Turn 4 crosses the stride frontier; turn 5 shares turn 4's prefix.
        self.assertTrue(inspection.turns[3].prefix_changed)
        self.assertEqual(inspection.turns[3].prefix_change_reason, "observation_masking")
        self.assertEqual(inspection.turns[3].omitted_history_count, 0)
        self.assertEqual(inspection.turns[3].injected_messages_count, 0)
        self.assertEqual(inspection.turns[3].folded_message_count, 2)
        self.assertEqual(inspection.turns[3].folded_request_indices, (3, 5))
        self.assertFalse(inspection.turns[4].prefix_changed)
        self.assertEqual(inspection.turns[4].prefix_preserved_ratio, 1.0)
        self.assertEqual(inspection.turns[4].omitted_history_count, 0)
        self.assertEqual(inspection.turns[4].folded_message_count, 2)

    async def test_folding_does_not_mark_trim_or_post_trim_duplicate_read(self):
        strategy = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=2
        )
        system = Message("system", "sys")
        user = Message("user", "task")
        messages = [system, user]
        events = [
            DurableSessionEvent("s1", 1, "message_committed", message=system),
            DurableSessionEvent(
                "s1", 2, "message_committed", message=user,
                run_id="r1", turn_id="r1:turn:1",
            ),
        ]
        requests = []
        sequence = 2
        # Turn 5 re-reads f0.py after turn 4 folds turns 1..2.
        read_paths = ("f0.py", "f1.py", "f2.py", "f3.py", "f0.py")
        for index, path in enumerate(read_paths):
            plan = await strategy.prepare(tuple(messages))
            requests.append(
                RecordedModelRequest(
                    context=_context(index + 1),
                    target=_target(),
                    messages=plan.messages,
                )
            )
            call_id = f"c{index}"
            assistant = Message(
                "assistant",
                "",
                tool_calls=(ToolCall(call_id, "read", {"path": path, "offset": 1, "limit": 20}),),
            )
            tool = Message(
                "tool",
                PAYLOAD,
                tool_call_id=call_id,
                tool_name="read",
                structured_content={"path": path, "offset": 1, "returned_lines": 20},
            )
            for message in (assistant, tool):
                sequence += 1
                events.append(
                    DurableSessionEvent(
                        "s1", sequence, "message_committed", message=message,
                        run_id="r1", turn_id=f"r1:turn:{index + 1}",
                    )
                )
            messages.extend((assistant, tool))

        inspection = build_trajectory_inspection(
            "s1", tuple(events), requests=tuple(requests)
        )
        self.assertEqual(inspection.turns[3].prefix_change_reason, "observation_masking")
        self.assertEqual(inspection.turns[3].omitted_history_count, 0)
        self.assertEqual(inspection.diagnostics.prefix_breaks_by_reason, {"observation_masking": 1})
        self.assertEqual(inspection.diagnostics.duplicate_read_count, 1)
        self.assertEqual(inspection.diagnostics.post_trim_duplicate_read_count, 0)
        reread_call = inspection.turns[4].tool_executions[0]
        self.assertTrue(reread_call.duplicate_read)
        self.assertFalse(reread_call.post_trim_duplicate_read)

    async def test_folding_combined_with_tail_decoration_is_not_counted_as_trim(self):
        strategy = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=2
        )
        system = Message("system", "sys")
        user = Message("user", "task")
        messages = [system, user]
        events = [
            DurableSessionEvent("s1", 1, "message_committed", message=system),
            DurableSessionEvent(
                "s1", 2, "message_committed", message=user,
                run_id="r1", turn_id="r1:turn:1",
            ),
        ]
        requests = []
        sequence = 2
        for index in range(4):
            plan = await strategy.prepare(tuple(messages))
            req_msgs = plan.messages
            if index == 3:
                last = req_msgs[-1]
                req_msgs = req_msgs[:-1] + (
                    Message(
                        last.role,
                        last.content + "\n\n[Evaluation feedback: wrap up]",
                        tool_call_id=last.tool_call_id,
                        tool_name=last.tool_name,
                        is_error=last.is_error,
                        structured_content=last.structured_content,
                    ),
                )
            requests.append(
                RecordedModelRequest(
                    context=_context(index + 1),
                    target=_target(),
                    messages=req_msgs,
                )
            )
            call_id = f"c{index}"
            assistant = Message(
                "assistant",
                "",
                tool_calls=(ToolCall(call_id, "read", {"path": f"f{index}.py"}),),
            )
            tool = Message(
                "tool",
                PAYLOAD,
                tool_call_id=call_id,
                tool_name="read",
                structured_content={"path": f"f{index}.py"},
            )
            for message in (assistant, tool):
                sequence += 1
                events.append(
                    DurableSessionEvent(
                        "s1", sequence, "message_committed", message=message,
                        run_id="r1", turn_id=f"r1:turn:{index + 1}",
                    )
                )
            messages.extend((assistant, tool))

        inspection = build_trajectory_inspection(
            "s1", tuple(events), requests=tuple(requests)
        )
        self.assertEqual(inspection.turns[3].omitted_history_count, 0)
        self.assertEqual(inspection.turns[3].folded_message_count, 2)
        self.assertEqual(inspection.turns[3].injected_messages_count, 1)
        self.assertEqual(inspection.turns[3].prefix_change_reason, "observation_masking")


class CacheEconomicsMaskingTests(unittest.IsolatedAsyncioTestCase):
    async def test_evaluate_fold_economics_across_discount_tiers(self):
        from decimal import Decimal
        from pi_agent_py.context.observation_masking import (
            CacheEconomicsPolicy,
            evaluate_fold_economics,
        )

        # 1x no discount: zero break cost -> folds whenever remaining turns > 0.
        no_disc = CacheEconomicsPolicy.from_prices(
            input_price=Decimal("2"), cached_input_price=Decimal("2"), expected_total_steps=20,
        )
        d1 = evaluate_fold_economics(
            no_disc, freed_tokens=500, invalidated_suffix_tokens=5_000,
            total_history_tokens=6_000, step_count=5,
        )
        self.assertTrue(d1.should_fold)
        self.assertEqual(d1.reason, "net_positive")
        self.assertEqual(d1.break_cost_units, 0.0)

        # 50x discount (ratio=0.02): break cost dominates when freed << suffix.
        high_disc = CacheEconomicsPolicy.from_prices(
            input_price=Decimal("2"), cached_input_price=Decimal("0.04"),
            expected_total_steps=20, force_fold_above_tokens=15_000,
        )
        d2 = evaluate_fold_economics(
            high_disc, freed_tokens=500, invalidated_suffix_tokens=5_000,
            total_history_tokens=6_000, step_count=10,
        )
        self.assertFalse(d2.should_fold)
        self.assertEqual(d2.reason, "cache_protected")
        self.assertGreater(d2.break_cost_units, d2.expected_savings_units)

        # Hard ceiling overrides cache protection to prevent context overflow.
        d3 = evaluate_fold_economics(
            high_disc, freed_tokens=500, invalidated_suffix_tokens=5_000,
            total_history_tokens=16_000, step_count=10,
        )
        self.assertTrue(d3.should_fold)
        self.assertEqual(d3.reason, "hard_ceiling")

        # Zero freed tokens never folds.
        d4 = evaluate_fold_economics(
            no_disc, freed_tokens=0, invalidated_suffix_tokens=0,
            total_history_tokens=6_000, step_count=5,
        )
        self.assertFalse(d4.should_fold)
        self.assertEqual(d4.reason, "no_savings")

    async def test_strategy_protects_prefix_at_50x_and_folds_at_1x_or_ceiling(self):
        from pi_agent_py.context.observation_masking import CacheEconomicsPolicy

        # At 50x discount (0.02) and near horizon, strategy protects prefix instead of rolling-folding.
        protected = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=1,
            cache_economics=CacheEconomicsPolicy(
                cache_read_ratio=0.02, expected_total_steps=10, force_fold_above_tokens=50_000,
            ),
        )
        p4 = await protected.prepare(_history(4))
        p5 = await protected.prepare(_history(5))
        self.assertEqual(_folded_steps(p4.messages), set())
        self.assertEqual(_folded_steps(p5.messages), set())
        self.assertEqual(p5.messages[: len(p4.messages)], p4.messages)
        assert protected.last_decision is not None
        self.assertEqual(protected.last_decision.reason, "cache_protected")

        # Same history at 1x (no cache discount) folds immediately.
        eager = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=1,
            cache_economics=CacheEconomicsPolicy(
                cache_read_ratio=1.0, expected_total_steps=10,
            ),
        )
        e4 = await eager.prepare(_history(4))
        self.assertEqual(_folded_steps(e4.messages), {0, 1, 2})
        assert eager.last_decision is not None
        self.assertEqual(eager.last_decision.reason, "net_positive")

        # Same history at 50x with tight hard ceiling forces fold.
        capped = ObservationMaskingContextStrategy(
            keep_recent_turns=1, min_content_chars=100, mask_stride=1,
            cache_economics=CacheEconomicsPolicy(
                cache_read_ratio=0.02, expected_total_steps=10, force_fold_above_tokens=500,
            ),
        )
        c4 = await capped.prepare(_history(4))
        self.assertEqual(_folded_steps(c4.messages), {0, 1, 2})
        assert capped.last_decision is not None
        self.assertEqual(capped.last_decision.reason, "hard_ceiling")

    def test_invalid_cache_economics_policy_rejected(self):
        from pi_agent_py.context.observation_masking import CacheEconomicsPolicy

        with self.assertRaises(ValueError):
            CacheEconomicsPolicy(cache_read_ratio=0.0)
        with self.assertRaises(ValueError):
            CacheEconomicsPolicy(cache_read_ratio=1.5)
        with self.assertRaises(ValueError):
            CacheEconomicsPolicy.from_prices(input_price=2.0, cached_input_price=3.0)


if __name__ == "__main__":
    unittest.main()
