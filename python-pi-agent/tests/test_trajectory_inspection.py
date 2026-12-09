"""Deterministic offline tests for Slice 1A trajectory alignment and diagnostics."""

from __future__ import annotations

import asyncio
import json
import shutil
import unittest
from pathlib import Path
from uuid import uuid4

from pi_agent_py.api import (
    AgentComponents,
    AgentEvent,
    AgentEventEnvelope,
    AgentSession,
    ContextPlan,
    DeclaredSideEffectGate,
    DurableSessionEvent,
    EventProvenance,
    EventRedactionPolicy,
    Finish,
    InMemoryEventSink,
    InMemoryModelRequestStore,
    InMemorySessionStore,
    JsonlSessionStore,
    Message,
    Middleware,
    ModelRequestTarget,
    ProviderRequestContext,
    RecordedModelRequest,
    RecordingModelProvider,
    SessionCompaction,
    SessionReplayError,
    StaticApprovalPolicy,
    TextDelta,
    TokenBudgetContextStrategy,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    ToolOutput,
    serialize_agent_event,
)
from pi_agent_py.observability.events import deserialize_agent_event, make_agent_event
from pi_agent_py.observability.inspection import build_trajectory_inspection
from pi_agent_py.testing import FakeProvider, FakeTool

_SCRATCH_ROOT = Path(__file__).resolve().parents[1] / ".tmp_test_inspection"


def tearDownModule() -> None:
    shutil.rmtree(_SCRATCH_ROOT, ignore_errors=True)


def _req_context(
    run_id: str,
    request_number: int,
    *,
    request_id: str | None = None,
    attempt: int = 1,
    attempt_id: str | None = None,
    purpose: str = "agent_turn",
    session_id: str = "sess-1",
) -> ProviderRequestContext:
    rid = request_id or f"req-{run_id}-{request_number}"
    aid = attempt_id or f"{rid}-att-{attempt}"
    return ProviderRequestContext(
        request_id=rid,
        attempt_id=aid,
        purpose=purpose,  # type: ignore[arg-type]
        request_number=request_number,
        attempt=attempt,
        session_id=session_id,
        run_id=run_id,
        turn_id=f"{run_id}:turn:{request_number}",
    )


def _target() -> ModelRequestTarget:
    return ModelRequestTarget(
        provider="fake",
        model="fake-v1",
        parameters={"temperature": 0, "api_key": "should-redact-when-enabled"},
    )


class EventDeserializationTests(unittest.TestCase):
    def test_round_trip_preserves_observer_event_fields(self) -> None:
        original = AgentEvent(
            kind="model_usage",
            channel="live",
            payload={
                "input_tokens": 1200,
                "output_tokens": 80,
                "total_tokens": 1280,
                "cached_input_tokens": 512,
            },
            envelope=AgentEventEnvelope(
                event_id="evt-123",
                occurred_at=1700000000.5,
                source="agent",
                session_id="sess-1",
                run_id="run-1",
                turn_id="run-1:turn:1",
                request_id="req-1",
                attempt_id="att-1",
                span_id="span-1",
                parent_span_id="parent-1",
                duration_ms=42.5,
                durable_event_id="sess-1:3",
                metadata={"profile": "coding"},
            ),
        )
        encoded = serialize_agent_event(original)
        restored = deserialize_agent_event(encoded, line_number=7)
        self.assertEqual(restored.kind, original.kind)
        self.assertEqual(restored.channel, original.channel)
        self.assertEqual(dict(restored.payload), dict(original.payload))
        self.assertEqual(restored.envelope, original.envelope)

    def test_rejects_malformed_duplicate_nonfinite_and_unknown_schema_records(self) -> None:
        valid = json.loads(
            serialize_agent_event(
                make_agent_event("run_started", "live", source="agent", session_id="s1")
            )
        )
        bad_lines = [
            "",
            "   ",
            "{not-json",
            '{"a": 1, "a": 2}',
            json.dumps({**valid, "schema_version": 99}),
            json.dumps({**valid, "schema_version": True}),
            json.dumps({**valid, "channel": "unknown_channel"}),
            json.dumps({**valid, "kind": "not_a_real_event_kind"}),
            json.dumps({**valid, "duration_ms": -1.0}),
            json.dumps({**valid, "extra_field": 1}),
            serialize_agent_event(
                make_agent_event("run_started", "live", source="agent")
            ).replace('"duration_ms":null', '"duration_ms":NaN'),
        ]
        for line in bad_lines:
            with self.subTest(line=line[:48]):
                with self.assertRaises(SessionReplayError):
                    deserialize_agent_event(line, line_number=1)


class SessionStoreListIdsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = _SCRATCH_ROOT / uuid4().hex
        self._dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_memory_and_jsonl_list_session_ids_in_first_appearance_order(self) -> None:
        jsonl_path = self._dir / "sessions.jsonl"
        jsonl_store = JsonlSessionStore(jsonl_path)
        mem_store = InMemorySessionStore()

        async def exercise() -> None:
            for store in (mem_store, jsonl_store):
                self.assertEqual(await store.list_session_ids(), ())
                await store.append("beta", 0, (Message("user", "hello beta"),))
                await store.append("alpha", 0, (Message("user", "hello alpha"),))
                await store.append("beta", 1, (Message("assistant", "reply beta"),))
                await store.fork("beta", "beta-fork", at_version=1)
                self.assertEqual(
                    await store.list_session_ids(),
                    ("beta", "alpha", "beta-fork"),
                )

        asyncio.run(exercise())

    def test_jsonl_list_session_ids_rejects_corrupted_file(self) -> None:
        jsonl_path = self._dir / "corrupt.jsonl"
        jsonl_path.write_text("{corrupt-line}\n", encoding="utf-8")
        store = JsonlSessionStore(jsonl_path)
        with self.assertRaises(SessionReplayError):
            asyncio.run(store.list_session_ids())


class TrajectoryInspectionPureTests(unittest.TestCase):
    def test_orders_shuffled_requests_merges_retries_and_separates_compaction(self) -> None:
        sys_msg = Message("system", "You are a coding agent.")
        u1 = Message("user", "Fix bug in a.py")
        a1 = Message(
            "assistant",
            "",
            tool_calls=(ToolCall("c1", "read", {"path": "a.py", "start_line": 1, "end_line": 50}),),
        )
        t1 = Message(
            "tool",
            '{"path":"a.py","total_lines":40}',
            tool_call_id="c1",
            tool_name="read",
            structured_content={"path": "a.py", "total_lines": 40},
        )
        summary = Message("user", "[Conversation summary]\nRead a.py.")
        compaction = SessionCompaction(
            replace_start=1,
            replaced_message_count=3,
            summary_message=summary,
        )
        a2 = Message("assistant", "All done.")

        events = (
            DurableSessionEvent("s1", 1, "message_committed", message=sys_msg),
            DurableSessionEvent(
                "s1", 2, "message_committed", message=u1, run_id="r1", turn_id="r1:turn:1"
            ),
            DurableSessionEvent(
                "s1", 3, "message_committed", message=a1, run_id="r1", turn_id="r1:turn:1"
            ),
            DurableSessionEvent(
                "s1", 4, "message_committed", message=t1, run_id="r1", turn_id="r1:turn:1"
            ),
            DurableSessionEvent(
                "s1", 5, "context_compacted", compaction=compaction, run_id="r1", turn_id="r1:turn:2"
            ),
            DurableSessionEvent(
                "s1", 6, "message_committed", message=a2, run_id="r1", turn_id="r1:turn:2"
            ),
        )

        req_turn2_att2 = RecordedModelRequest(
            context=_req_context("r1", 2, request_id="req-2", attempt=2, session_id="s1"),
            target=_target(),
            messages=(sys_msg, summary),
        )
        req_turn2_att1 = RecordedModelRequest(
            context=_req_context("r1", 2, request_id="req-2", attempt=1, session_id="s1"),
            target=_target(),
            messages=(sys_msg, summary),
        )
        req_compaction = RecordedModelRequest(
            context=_req_context(
                "r1", 2, request_id="req-comp", attempt=1, purpose="compaction", session_id="s1"
            ),
            target=_target(),
            messages=(Message("system", "Summarize"), u1, a1, t1),
        )
        req_turn1 = RecordedModelRequest(
            context=_req_context("r1", 1, request_id="req-1", attempt=1, session_id="s1"),
            target=_target(),
            messages=(sys_msg, u1),
        )

        observer_events = (
            make_agent_event(
                "model_usage",
                "live",
                source="agent",
                session_id="s1",
                run_id="r1",
                turn_id="r1:turn:1",
                request_id="req-1",
                payload={"input_tokens": 1000, "output_tokens": 50, "total_tokens": 1050, "cached_input_tokens": 200},
            ),
            make_agent_event(
                "model_usage",
                "live",
                source="agent_session",
                session_id="s1",
                run_id="r1",
                turn_id="r1:turn:2",
                request_id="req-comp",
                payload={"input_tokens": 1200, "output_tokens": 100, "total_tokens": 1300, "cached_input_tokens": 0},
            ),
            make_agent_event(
                "model_usage",
                "live",
                source="agent",
                session_id="s1",
                run_id="r1",
                turn_id="r1:turn:2",
                request_id="req-2",
                payload={"input_tokens": 400, "output_tokens": 30, "total_tokens": 430, "cached_input_tokens": 200},
            ),
        )

        # Pass requests deliberately out of chronological and attempt order.
        inspection = build_trajectory_inspection(
            "s1",
            events,
            requests=(req_turn2_att2, req_compaction, req_turn1, req_turn2_att1),
            observer_events=observer_events,
        )

        self.assertEqual(len(inspection.turns), 2)
        self.assertEqual(len(inspection.compaction_requests), 1)
        self.assertEqual(inspection.compaction_requests[0].request_id, "req-comp")
        self.assertIsNotNone(inspection.compaction_requests[0].usage)

        turn1, turn2 = inspection.turns
        self.assertEqual(turn1.request_id, "req-1")
        self.assertEqual(turn1.prefix_change_reason, "initial")
        self.assertFalse(turn1.prefix_changed)

        self.assertEqual(turn2.request_id, "req-2")
        self.assertEqual(turn2.physical_attempts, 2)
        self.assertIsNotNone(turn2.compaction_before_turn)
        self.assertTrue(turn2.prefix_changed)
        self.assertEqual(turn2.prefix_change_reason, "compaction")
        self.assertEqual(turn2.prefix_divergence_index, 1)

        diag = inspection.diagnostics
        self.assertEqual(diag.compaction_events, 1)
        self.assertEqual(diag.compaction_requests, 1)
        # Total input includes Turn 1 (1000) + Compaction (1200) + Turn 2 (400) = 2600.
        self.assertEqual(diag.input_tokens, 2600)
        self.assertEqual(diag.output_tokens, 180)
        self.assertEqual(diag.cached_input_tokens, 400)
        # Turn growth compares Turn 2 (400) / Turn 1 (1000) = 0.4, peak turn input = 1000.
        self.assertEqual(diag.peak_input_tokens, 1000)
        self.assertAlmostEqual(diag.input_growth_ratio or 0.0, 0.4)
        self.assertEqual(diag.prefix_break_turns, (2,))
        self.assertEqual(dict(diag.prefix_breaks_by_reason), {"compaction": 1})

    def test_places_uncommitted_cancelled_request_before_followup_run(self) -> None:
        sys_msg = Message("system", "sys")
        u1 = Message("user", "run 1")
        a1 = Message(
            "assistant",
            "",
            tool_calls=(ToolCall("c1", "read", {"path": "x.py"}),),
        )
        t1 = Message("tool", "ok", tool_call_id="c1", tool_name="read")
        u2 = Message("user", "run 2 follow up")
        a2 = Message("assistant", "done run 2")

        events = (
            DurableSessionEvent("s1", 1, "message_committed", message=sys_msg),
            DurableSessionEvent("s1", 2, "message_committed", message=u1, run_id="r1", turn_id="r1:turn:1"),
            DurableSessionEvent("s1", 3, "message_committed", message=a1, run_id="r1", turn_id="r1:turn:1"),
            DurableSessionEvent("s1", 4, "message_committed", message=t1, run_id="r1", turn_id="r1:turn:1"),
            DurableSessionEvent("s1", 5, "message_committed", message=u2, run_id="r2", turn_id="r2:turn:1"),
            DurableSessionEvent("s1", 6, "message_committed", message=a2, run_id="r2", turn_id="r2:turn:1"),
        )
        # r1:turn:2 was recorded before cancellation, so no durable assistant event exists for it.
        dangling_r1_t2 = RecordedModelRequest(
            context=_req_context("r1", 2, request_id="req-r1-2", session_id="s1"),
            target=_target(),
            messages=(sys_msg, u1, a1, t1),
        )
        req_r1_t1 = RecordedModelRequest(
            context=_req_context("r1", 1, request_id="req-r1-1", session_id="s1"),
            target=_target(),
            messages=(sys_msg, u1),
        )
        req_r2_t1 = RecordedModelRequest(
            context=_req_context("r2", 1, request_id="req-r2-1", session_id="s1"),
            target=_target(),
            messages=(sys_msg, u1, a1, t1, u2),
        )

        inspection = build_trajectory_inspection(
            "s1",
            events,
            requests=(req_r2_t1, dangling_r1_t2, req_r1_t1),
        )
        self.assertEqual(
            [(t.run_id, t.request_number, t.status) for t in inspection.turns],
            [
                ("r1", 1, "committed"),
                ("r1", 2, "uncommitted_request"),
                ("r2", 1, "committed"),
            ],
        )
        self.assertEqual(inspection.turns[1].canonical_version_before, 4)
        self.assertEqual(inspection.turns[1].canonical_messages, (sys_msg, u1, a1, t1))
        self.assertEqual(inspection.diagnostics.committed_turns, 2)
        self.assertEqual(inspection.diagnostics.uncommitted_turns, 1)

    def test_detects_head_vs_tail_dynamic_injection_and_window_trim(self) -> None:
        sys_msg = Message("system", "sys")
        u1 = Message("user", "task")
        a1 = Message("assistant", "", tool_calls=(ToolCall("c1", "ls", {}),))
        t1 = Message("tool", "a.py", tool_call_id="c1", tool_name="ls")
        a2 = Message("assistant", "done")

        events = (
            DurableSessionEvent("s1", 1, "message_committed", message=sys_msg),
            DurableSessionEvent("s1", 2, "message_committed", message=u1, run_id="r1", turn_id="r1:turn:1"),
            DurableSessionEvent("s1", 3, "message_committed", message=a1, run_id="r1", turn_id="r1:turn:1"),
            DurableSessionEvent("s1", 4, "message_committed", message=t1, run_id="r1", turn_id="r1:turn:1"),
            DurableSessionEvent("s1", 5, "message_committed", message=a2, run_id="r1", turn_id="r1:turn:2"),
        )

        # Case A: Head injection at index 1 (like BudgetFeedback inserting right after system prompt).
        head_r1 = RecordedModelRequest(
            context=_req_context("r1", 1, request_id="h1", session_id="s1"),
            target=_target(),
            messages=(sys_msg, Message("system", "budget remaining: 39"), u1),
        )
        head_r2 = RecordedModelRequest(
            context=_req_context("r1", 2, request_id="h2", session_id="s1"),
            target=_target(),
            messages=(sys_msg, Message("system", "budget remaining: 38"), u1, a1, t1),
        )
        head_insp = build_trajectory_inspection("s1", events, requests=(head_r1, head_r2))
        self.assertEqual(head_insp.turns[1].injected_request_indices, (1,))
        self.assertTrue(head_insp.turns[1].prefix_changed)
        self.assertEqual(head_insp.turns[1].prefix_change_reason, "dynamic_injection")
        self.assertEqual(head_insp.turns[1].prefix_divergence_index, 1)
        self.assertAlmostEqual(head_insp.turns[1].prefix_preserved_ratio, 1 / 3)

        # Case B: Tail injection (preserving the historical prefix).
        tail_r1 = RecordedModelRequest(
            context=_req_context("r1", 1, request_id="t1", session_id="s1"),
            target=_target(),
            messages=(sys_msg, u1, Message("system", "budget remaining: 39")),
        )
        tail_r2 = RecordedModelRequest(
            context=_req_context("r1", 2, request_id="t2", session_id="s1"),
            target=_target(),
            messages=(sys_msg, u1, a1, t1, Message("system", "budget remaining: 38")),
        )
        tail_insp = build_trajectory_inspection("s1", events, requests=(tail_r1, tail_r2))
        self.assertEqual(tail_insp.turns[1].prefix_change_reason, "dynamic_injection")
        self.assertEqual(tail_insp.turns[1].prefix_divergence_index, 2)
        self.assertAlmostEqual(tail_insp.turns[1].prefix_preserved_ratio, 2 / 3)

        # Case C: Sliding window trim omitting (a1, t1) or earlier turn.
        u2 = Message("user", "next question")
        a3 = Message("assistant", "next answer")
        trim_events = (
            *events,
            DurableSessionEvent("s1", 6, "message_committed", message=u2, run_id="r2", turn_id="r2:turn:1"),
            DurableSessionEvent("s1", 7, "message_committed", message=a3, run_id="r2", turn_id="r2:turn:1"),
        )
        full_r1 = RecordedModelRequest(
            context=_req_context("r1", 1, request_id="w1", session_id="s1"),
            target=_target(),
            messages=(sys_msg, u1),
        )
        full_r2 = RecordedModelRequest(
            context=_req_context("r1", 2, request_id="w2", session_id="s1"),
            target=_target(),
            messages=(sys_msg, u1, a1, t1),
        )
        trimmed_r3 = RecordedModelRequest(
            context=_req_context("r2", 1, request_id="w3", session_id="s1"),
            target=_target(),
            messages=(sys_msg, u2),
        )
        trim_insp = build_trajectory_inspection(
            "s1", trim_events, requests=(full_r1, full_r2, trimmed_r3)
        )
        self.assertEqual(trim_insp.turns[2].omitted_history_count, 4)
        self.assertEqual(trim_insp.turns[2].omitted_canonical_indices, (1, 2, 3, 4))
        self.assertEqual(trim_insp.turns[2].prefix_change_reason, "context_window_trim")

    def test_distinguishes_forgetting_reread_from_post_edit_reread_and_classifies_friction(self) -> None:
        sys_msg = Message("system", "sys")
        u1 = Message("user", "fix app.py")

        # Turn 1: read app.py (1..100) + read helper.py (1..80) + grep "TODO"
        a1 = Message(
            "assistant",
            "",
            tool_calls=(
                ToolCall("c1", "read", {"path": "/testbed/app.py", "start_line": 1, "end_line": 100}),
                ToolCall("c2", "read", {"path": "helper.py", "offset": 1, "limit": 80}),
                ToolCall("c3", "grep", {"path": ".", "pattern": "TODO"}),
            ),
        )
        t1_c1 = Message("tool", "code", tool_call_id="c1", tool_name="read", structured_content={"path": "app.py", "total_lines": 200})
        t1_c2 = Message("tool", "helper", tool_call_id="c2", tool_name="read", structured_content={"path": "helper.py", "offset": 1, "returned_lines": 80})
        t1_c3 = Message("tool", "match", tool_call_id="c3", tool_name="grep")

        # Turn 2: redundant read of app.py (10..95 -> >80% overlap), redundant grep "TODO", failed stale edit, failed syntax edit
        a2 = Message(
            "assistant",
            "",
            tool_calls=(
                ToolCall("c4", "read", {"path": "app.py", "start_line": 10, "end_line": 95}),
                ToolCall("c5", "grep", {"path": ".", "pattern": "TODO"}),
                ToolCall("c6", "edit", {"path": "app.py", "old_text": "a", "new_text": "b", "expected_sha256": "bad"}),
                ToolCall("c7", "edit", {"path": "app.py", "old_text": "a", "new_text": "def :", "expected_sha256": "ok"}),
            ),
        )
        t2_c4 = Message("tool", "code", tool_call_id="c4", tool_name="read")
        t2_c5 = Message("tool", "match", tool_call_id="c5", tool_name="grep")
        t2_c6 = Message(
            "tool",
            '{"error":"ValueError","details":"stale file version; read the file again"}',
            tool_call_id="c6",
            tool_name="edit",
            is_error=True,
            structured_content={"error": "ValueError", "details": "stale file version; read the file again"},
        )
        t2_c7 = Message(
            "tool",
            '{"error":"ValueError","details":"SyntaxError: invalid syntax"}',
            tool_call_id="c7",
            tool_name="edit",
            is_error=True,
            structured_content={"error": "ValueError", "details": "SyntaxError: invalid syntax"},
        )

        # Turn 3: successful edit on app.py + timed-out verify
        a3 = Message(
            "assistant",
            "",
            tool_calls=(
                ToolCall("c8", "edit", {"path": "app.py", "old_text": "a", "new_text": "b", "expected_sha256": "ok"}),
                ToolCall("c9", "verify", {"script": "assert True"}),
            ),
        )
        t3_c8 = Message("tool", '{"path":"app.py"}', tool_call_id="c8", tool_name="edit")
        t3_c9 = Message(
            "tool",
            "Verification did not complete.",
            tool_call_id="c9",
            tool_name="verify",
            is_error=True,
            structured_content={"status": "timeout", "timed_out": True, "accepted": False},
        )

        # Turn 4 (after compaction!): legitimate re-read of edited app.py + legitimate re-grep "TODO",
        # PLUS post-trim forgetting re-read of untouched helper.py, PLUS accepted verify!
        comp = SessionCompaction(
            replace_start=1,
            replaced_message_count=5,
            summary_message=Message("user", "[Summary] working on app.py"),
        )
        a4 = Message(
            "assistant",
            "",
            tool_calls=(
                ToolCall("c10", "read", {"path": "app.py", "start_line": 1, "end_line": 100}),
                ToolCall("c11", "grep", {"path": ".", "pattern": "TODO"}),
                ToolCall("c12", "read", {"path": "helper.py", "offset": 1, "limit": 80}),
                ToolCall("c13", "verify", {"script": "assert 1 == 1"}),
            ),
        )
        t4_c10 = Message("tool", "updated code", tool_call_id="c10", tool_name="read")
        t4_c11 = Message("tool", "no match", tool_call_id="c11", tool_name="grep")
        t4_c12 = Message("tool", "helper", tool_call_id="c12", tool_name="read", structured_content={"path": "helper.py", "offset": 1, "returned_lines": 80})
        t4_c13 = Message("tool", "verified", tool_call_id="c13", tool_name="verify", structured_content={"accepted": True})

        # Turn 5: final answer
        a5 = Message("assistant", "Patch verified and ready.")

        seq = 0
        raw_items: list[tuple[str, str, Message | None, SessionCompaction | None]] = [
            ("message_committed", "", sys_msg, None),
            ("message_committed", "r1:turn:1", u1, None),
            ("message_committed", "r1:turn:1", a1, None),
            ("message_committed", "r1:turn:1", t1_c1, None),
            ("message_committed", "r1:turn:1", t1_c2, None),
            ("message_committed", "r1:turn:1", t1_c3, None),
            ("message_committed", "r1:turn:2", a2, None),
            ("message_committed", "r1:turn:2", t2_c4, None),
            ("message_committed", "r1:turn:2", t2_c5, None),
            ("message_committed", "r1:turn:2", t2_c6, None),
            ("message_committed", "r1:turn:2", t2_c7, None),
            ("message_committed", "r1:turn:3", a3, None),
            ("message_committed", "r1:turn:3", t3_c8, None),
            ("message_committed", "r1:turn:3", t3_c9, None),
            ("context_compacted", "r1:turn:4", None, comp),
            ("message_committed", "r1:turn:4", a4, None),
            ("message_committed", "r1:turn:4", t4_c10, None),
            ("message_committed", "r1:turn:4", t4_c11, None),
            ("message_committed", "r1:turn:4", t4_c12, None),
            ("message_committed", "r1:turn:4", t4_c13, None),
            ("message_committed", "r1:turn:5", a5, None),
        ]
        events_list: list[DurableSessionEvent] = []
        for kind, tid, msg, cmp_obj in raw_items:
            seq += 1
            events_list.append(
                DurableSessionEvent(
                    "s1",
                    seq,
                    kind,  # type: ignore[arg-type]
                    message=msg,
                    compaction=cmp_obj,
                    run_id="r1" if tid else None,
                    turn_id=tid or None,
                    provenance=EventProvenance(source="runtime"),
                )
            )

        inspection = build_trajectory_inspection("s1", events_list)
        diag = inspection.diagnostics

        # c4 (pre-trim duplicate) and c12 (post-trim duplicate); c10 after edit is NOT duplicate!
        self.assertEqual(diag.duplicate_read_count, 2)
        self.assertEqual(diag.post_trim_duplicate_read_count, 1)
        self.assertTrue(inspection.turns[1].tool_executions[0].duplicate_read)
        self.assertFalse(inspection.turns[1].tool_executions[0].post_trim_duplicate_read)
        self.assertFalse(inspection.turns[3].tool_executions[0].duplicate_read)
        self.assertTrue(inspection.turns[3].tool_executions[2].duplicate_read)
        self.assertTrue(inspection.turns[3].tool_executions[2].post_trim_duplicate_read)

        # c5 is duplicate grep; c11 after edit on Turn 3 is NOT duplicate!
        self.assertEqual(diag.duplicate_search_count, 1)
        self.assertTrue(inspection.turns[1].tool_executions[1].duplicate_search)
        self.assertFalse(inspection.turns[3].tool_executions[1].duplicate_search)

        # Edit failures and timeout recovery + tail convergence
        self.assertEqual(diag.edit_attempts, 3)
        self.assertEqual(
            dict(diag.edit_failures_by_reason),
            {"stale_version": 1, "syntax_error": 1},
        )
        self.assertEqual(diag.tool_timeout_count, 1)
        self.assertEqual(diag.recovered_timeout_count, 1)
        # Total turns = 5; last successful edit = Turn 3 -> 2 turns after; accepted verify = Turn 4 -> 1 turn after.
        self.assertEqual(diag.turns_after_last_edit, 2)
        self.assertEqual(diag.turns_after_first_accepted_verify, 1)


class TrajectoryInspectionRuntimeIntegrationTests(unittest.TestCase):
    def test_aligns_live_agent_session_with_middleware_and_redaction(self) -> None:
        session_store = InMemorySessionStore()
        request_store = InMemoryModelRequestStore()
        event_sink = InMemoryEventSink()

        read_def = ToolDefinition(
            "read",
            "Read file",
            {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            side_effects="read",
        )
        fake_read = FakeTool(
            read_def,
            output=ToolOutput(
                "line 1\n",
                structured_content={"path": "main.py", "offset": 1, "returned_lines": 20},
            ),
        )
        fake_provider = FakeProvider(
            [
                [
                    ToolCall("call-1", "read", {"path": "main.py"}),
                    TokenUsage(input_tokens=300, output_tokens=20, total_tokens=320, cached_input_tokens=100),
                    Finish("tool_calls"),
                ],
                [
                    ToolCall("call-2", "read", {"path": "main.py"}),
                    TokenUsage(input_tokens=500, output_tokens=25, total_tokens=525, cached_input_tokens=100),
                    Finish("tool_calls"),
                ],
                [
                    TextDelta("Finished inspection."),
                    TokenUsage(input_tokens=700, output_tokens=15, total_tokens=715, cached_input_tokens=100),
                    Finish("stop"),
                ],
            ]
        )
        recorder = RecordingModelProvider(
            fake_provider,
            request_store,
            ModelRequestTarget("fake", "fake-model", {"api_token": "secret-123"}),
        )

        class _HeadFeedbackHook:
            async def prepare(
                self,
                context: ProviderRequestContext,
                plan: ContextPlan,
            ) -> ContextPlan:
                reminder = Message("system", f"turn={context.request_number}")
                return ContextPlan(
                    messages=(plan.messages[0], reminder, *plan.messages[1:]),
                    source_message_count=plan.source_message_count,
                    omitted_message_count=plan.omitted_message_count,
                    token_budget=plan.token_budget,
                    estimated_tokens=plan.estimated_tokens,
                )

        components = AgentComponents(
            provider=recorder,
            tools=(fake_read,),
            context_strategy=TokenBudgetContextStrategy(token_budget=10_000),
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(allowed_side_effects=("none", "read")),
            middleware=(Middleware("head-feedback", provider_request=_HeadFeedbackHook()),),
            system_prompt="System prompt.",
        )

        async def run_scenario() -> None:
            session = AgentSession("live-sess", session_store, components, event_sink=event_sink)
            await session.run("Inspect main.py")

        asyncio.run(run_scenario())

        durable_events = asyncio.run(session_store.read_events("live-sess"))
        recorded_requests = asyncio.run(request_store.read_requests("live-sess"))
        serialized_trace = [serialize_agent_event(ev) for ev in event_sink.events]
        decoded_trace = [
            deserialize_agent_event(line, line_number=i + 1)
            for i, line in enumerate(serialized_trace)
        ]

        redacted_inspection = build_trajectory_inspection(
            "live-sess",
            durable_events,
            requests=recorded_requests,
            observer_events=decoded_trace,
            redaction=EventRedactionPolicy(replacement="[REDACTED]"),
        )

        # Diagnostics are computed prior to redaction, so duplicate read & prefix breaks stay exact!
        self.assertEqual(redacted_inspection.diagnostics.total_turns, 3)
        self.assertEqual(redacted_inspection.diagnostics.duplicate_read_count, 1)
        self.assertEqual(redacted_inspection.diagnostics.prefix_break_turns, (2, 3))
        self.assertEqual(
            dict(redacted_inspection.diagnostics.prefix_breaks_by_reason),
            {"dynamic_injection": 2},
        )
        self.assertEqual(redacted_inspection.diagnostics.input_tokens, 1500)

        # Exported dictionary contains no raw message content or secret parameters.
        exported = json.dumps(redacted_inspection.to_dict())
        self.assertNotIn("secret-123", exported)
        self.assertNotIn("Finished inspection.", exported)
        self.assertIn("[REDACTED]", exported)

        # Dual-basis cost accounting and prefix-break recomputed token attribution.
        from decimal import Decimal
        from pi_agent_py.observability.usage import ModelPrice

        priced = build_trajectory_inspection(
            "live-sess",
            durable_events,
            requests=recorded_requests,
            observer_events=decoded_trace,
            price=ModelPrice(Decimal("2"), Decimal("8"), Decimal("0.04")),
        )
        self.assertGreater(priced.diagnostics.prefix_break_recomputed_input_tokens, 0)
        self.assertEqual(
            priced.diagnostics.prefix_break_recomputed_tokens_by_reason.get("dynamic_injection"),
            priced.diagnostics.prefix_break_recomputed_input_tokens,
        )
        self.assertIsNotNone(priced.diagnostics.conservative_cost)
        self.assertIsNotNone(priced.diagnostics.cache_aware_cost)
        assert priced.diagnostics.conservative_cost is not None
        assert priced.diagnostics.cache_aware_cost is not None
        self.assertLessEqual(priced.diagnostics.cache_aware_cost, priced.diagnostics.conservative_cost)


if __name__ == "__main__":
    unittest.main()
