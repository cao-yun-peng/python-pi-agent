"""Offline tests for Slice 1B multi-topology loading, summaries, and XSS-safe HTML."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import unittest
from pathlib import Path
from uuid import uuid4

from pi_agent_py.api import (
    ConfigurationError,
    EventProvenance,
    EventRedactionPolicy,
    FileModelRequestStore,
    JsonlSessionStore,
    Message,
    ModelRequestTarget,
    ProviderRequestContext,
    RecordedModelRequest,
    SessionEventContext,
    SessionStorageError,
    ToolCall,
    serialize_agent_event,
)
from pi_agent_py.application.inspection import (
    format_inspection_summary,
    load_case_trajectory_inspection,
    load_cli_session_inspection,
    load_files_trajectory_inspection,
    render_inspection_html,
)
from pi_agent_py.observability.events import make_agent_event

_SCRATCH_ROOT = Path(__file__).resolve().parents[1] / ".tmp_test_app_inspection"


def tearDownModule() -> None:
    shutil.rmtree(_SCRATCH_ROOT, ignore_errors=True)


def _target() -> ModelRequestTarget:
    return ModelRequestTarget(
        provider="fake",
        model="fake-coder",
        parameters={"temperature": 0, "api_secret": "top-secret-value"},
    )


def _ctx(
    session_id: str,
    run_id: str,
    request_number: int,
    *,
    request_id: str,
    attempt: int = 1,
    attempt_id: str | None = None,
) -> ProviderRequestContext:
    return ProviderRequestContext(
        request_id=request_id,
        attempt_id=attempt_id or f"{request_id}-a{attempt}",
        purpose="agent_turn",
        request_number=request_number,
        attempt=attempt,
        session_id=session_id,
        run_id=run_id,
        turn_id=f"{run_id}:turn:{request_number}",
    )


class MultiTopologyLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = _SCRATCH_ROOT / uuid4().hex
        self._dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_explicit_files_auto_selects_single_session_and_rejects_ambiguous_multi_session(self) -> None:
        session_file = self._dir / "multi.jsonl"
        store = JsonlSessionStore(session_file)

        async def setup_and_verify() -> None:
            await store.append(
                "s-one",
                0,
                (Message("user", "hi"), Message("assistant", "hello")),
                event_context=SessionEventContext(
                    run_id="r1",
                    turn_id="r1:turn:1",
                    provenance=EventProvenance("model"),
                ),
            )
            single = await load_files_trajectory_inspection(session_file=session_file)
            self.assertEqual(single.topology, "explicit_files")
            self.assertEqual(single.inspection.session_id, "s-one")
            self.assertEqual(single.inspection.diagnostics.total_turns, 1)

            await store.append("s-two", 0, (Message("user", "second"),))
            with self.assertRaises(ConfigurationError):
                await load_files_trajectory_inspection(session_file=session_file)

            selected = await load_files_trajectory_inspection(
                session_file=session_file,
                session_id="s-one",
            )
            self.assertEqual(selected.inspection.session_id, "s-one")

            with self.assertRaises(ConfigurationError):
                await load_files_trajectory_inspection()

        asyncio.run(setup_and_verify())

    def test_cli_session_loader_ignores_advisory_lock_and_rejects_traversal(self) -> None:
        sessions_dir = self._dir / "sessions"
        sessions_dir.mkdir(parents=True)
        session_file = sessions_dir / "chat_01.jsonl"
        # An active or stale sidecar lock must NOT block read-only inspection.
        lock_file = sessions_dir / "chat_01.lock"
        lock_file.write_text("locked", encoding="utf-8")

        async def exercise() -> None:
            store = JsonlSessionStore(session_file)
            await store.append(
                "chat_01",
                0,
                (Message("user", "ping"), Message("assistant", "pong")),
                event_context=SessionEventContext(run_id="r1", turn_id="r1:turn:1"),
            )
            loaded = await load_cli_session_inspection(self._dir, "chat_01")
            self.assertEqual(loaded.topology, "cli_session")
            self.assertEqual(loaded.inspection.session_id, "chat_01")
            self.assertEqual(loaded.inspection.diagnostics.total_turns, 1)
            self.assertTrue(lock_file.is_file())

            for invalid_id in ("", "../escape", "bad/slash", ".hidden"):
                with self.assertRaises(ConfigurationError):
                    await load_cli_session_inspection(self._dir, invalid_id)

            with self.assertRaises(SessionStorageError):
                await load_cli_session_inspection(self._dir, "missing_session")

        asyncio.run(exercise())

    def test_single_segment_case_merges_resilience_attempts_without_double_counting(self) -> None:
        case_dir = self._dir / "single-case"
        case_dir.mkdir()
        inst_id = "pytest-dev__pytest-5227"

        async def exercise() -> None:
            store = JsonlSessionStore(case_dir / "session.jsonl")
            sys_m = Message("system", "sys")
            u_m = Message("user", "fix bug")
            a_m = Message("assistant", "fixed")
            await store.append(inst_id, 0, (sys_m,))
            await store.append(
                inst_id,
                1,
                (u_m, a_m),
                event_context=SessionEventContext(run_id="r1", turn_id="r1:turn:1"),
            )
            await FileModelRequestStore(case_dir / "requests").record(
                RecordedModelRequest(
                    context=_ctx(inst_id, "r1", 1, request_id="req-1", attempt=1, attempt_id="outer-a0"),
                    target=_target(),
                    messages=(sys_m, u_m),
                )
            )
            # Also create physical-requests with 2 retry attempts; resilience-trace has the 2 attempts.
            phys_store = FileModelRequestStore(case_dir / "physical-requests")
            await phys_store.record(
                RecordedModelRequest(
                    context=_ctx(inst_id, "r1", 1, request_id="req-1", attempt=1, attempt_id="phys-a1"),
                    target=_target(),
                    messages=(sys_m, u_m),
                )
            )
            await phys_store.record(
                RecordedModelRequest(
                    context=_ctx(inst_id, "r1", 1, request_id="req-1", attempt=2, attempt_id="phys-a2"),
                    target=_target(),
                    messages=(sys_m, u_m),
                )
            )
            (case_dir / "trace.jsonl").write_text(
                serialize_agent_event(
                    make_agent_event(
                        "model_usage",
                        "live",
                        source="agent",
                        session_id=inst_id,
                        run_id="r1",
                        turn_id="r1:turn:1",
                        request_id="req-1",
                        payload={"input_tokens": 900, "output_tokens": 45, "total_tokens": 945, "cached_input_tokens": 300},
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            (case_dir / "resilience-trace.jsonl").write_text(
                "\n".join(
                    [
                        serialize_agent_event(
                            make_agent_event(
                                "provider_attempt_started",
                                "capability",
                                source="resilient_runtime",
                                session_id=inst_id,
                                run_id="r1",
                                turn_id="r1:turn:1",
                                request_id="req-1",
                                attempt_id="phys-a1",
                            )
                        ),
                        serialize_agent_event(
                            make_agent_event(
                                "provider_attempt_started",
                                "capability",
                                source="resilient_runtime",
                                session_id=inst_id,
                                run_id="r1",
                                turn_id="r1:turn:1",
                                request_id="req-1",
                                attempt_id="phys-a2",
                            )
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (case_dir / "report.json").write_text(
                json.dumps(
                    {
                        "instance_id": inst_id,
                        "status": "completed",
                        "resolved": True,
                        "verification": {"status": "red_green", "current_patch_verified": True},
                        "untrusted_extra_blob": "ignored",
                    }
                ),
                encoding="utf-8",
            )

            loaded = await load_case_trajectory_inspection(case_dir)
            self.assertEqual(loaded.topology, "single_segment_case")
            self.assertEqual(loaded.source_label, inst_id)
            self.assertEqual(loaded.inspection.turns[0].physical_attempts, 2)
            self.assertEqual(loaded.case_metadata["resolved"], True)
            self.assertEqual(loaded.case_metadata["verification_status"], "red_green")
            self.assertNotIn("untrusted_extra_blob", loaded.case_metadata)

        asyncio.run(exercise())

    def test_multi_segment_case_merges_requests_and_traces_across_resumed_segments(self) -> None:
        case_dir = self._dir / "formal-case"
        seg1 = case_dir / "segments" / "segment-0001"
        seg2 = case_dir / "segments" / "segment-0002"
        seg1.mkdir(parents=True)
        seg2.mkdir(parents=True)
        inst_id = "sphinx-doc__sphinx-8282"

        async def exercise() -> None:
            sys_m = Message("system", "sys")
            u1 = Message("user", "initial problem")
            a1 = Message(
                "assistant",
                "",
                tool_calls=(ToolCall("c1", "read", {"path": "sphinx/ext.py"}),),
            )
            t1 = Message("tool", "file body", tool_call_id="c1", tool_name="read")

            # Segment 1 writes Turn 1 then times out.
            s1_store = JsonlSessionStore(seg1 / "session.jsonl")
            await s1_store.append(inst_id, 0, (sys_m,))
            await s1_store.append(
                inst_id,
                1,
                (u1, a1, t1),
                event_context=SessionEventContext(run_id="run-seg1", turn_id="run-seg1:turn:1"),
            )
            await FileModelRequestStore(seg1 / "requests").record(
                RecordedModelRequest(
                    context=_ctx(inst_id, "run-seg1", 1, request_id="req-seg1-1"),
                    target=_target(),
                    messages=(sys_m, u1),
                )
            )
            (seg1 / "trace.jsonl").write_text(
                serialize_agent_event(
                    make_agent_event(
                        "model_usage",
                        "live",
                        source="agent",
                        session_id=inst_id,
                        run_id="run-seg1",
                        turn_id="run-seg1:turn:1",
                        request_id="req-seg1-1",
                        payload={"input_tokens": 1000, "output_tokens": 60, "total_tokens": 1060, "cached_input_tokens": 250},
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            (seg1 / "report.json").write_text(
                json.dumps({"instance_id": inst_id, "status": "timeout"}),
                encoding="utf-8",
            )

            # Segment 2 copies session.jsonl from segment 1 and continues in run-seg2.
            shutil.copyfile(seg1 / "session.jsonl", seg2 / "session.jsonl")
            s2_store = JsonlSessionStore(seg2 / "session.jsonl")
            u2 = Message("user", "Continue from restored workspace.")
            a2 = Message("assistant", "Completed fix.")
            await s2_store.append(
                inst_id,
                4,
                (u2, a2),
                event_context=SessionEventContext(run_id="run-seg2", turn_id="run-seg2:turn:1"),
            )
            await FileModelRequestStore(seg2 / "requests").record(
                RecordedModelRequest(
                    context=_ctx(inst_id, "run-seg2", 1, request_id="req-seg2-1"),
                    target=_target(),
                    messages=(sys_m, u1, a1, t1, u2),
                )
            )
            (seg2 / "trace.jsonl").write_text(
                serialize_agent_event(
                    make_agent_event(
                        "model_usage",
                        "live",
                        source="agent",
                        session_id=inst_id,
                        run_id="run-seg2",
                        turn_id="run-seg2:turn:1",
                        request_id="req-seg2-1",
                        payload={"input_tokens": 2200, "output_tokens": 80, "total_tokens": 2280, "cached_input_tokens": 1000},
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            (case_dir / "case.json").write_text(
                json.dumps({"identity": {"task": {"instance_id": inst_id}}}),
                encoding="utf-8",
            )
            (case_dir / "report.json").write_text(
                json.dumps({"instance_id": inst_id, "status": "completed", "resolved": True, "segments": 2}),
                encoding="utf-8",
            )

            loaded = await load_case_trajectory_inspection(case_dir)
            self.assertEqual(loaded.topology, "multi_segment_case")
            self.assertEqual(loaded.segment_count, 2)
            self.assertEqual(len(loaded.inspection.turns), 2)
            self.assertEqual(
                [t.request_id for t in loaded.inspection.turns],
                ["req-seg1-1", "req-seg2-1"],
            )
            self.assertEqual(loaded.inspection.diagnostics.input_tokens, 3200)
            self.assertEqual(loaded.inspection.diagnostics.cached_input_tokens, 1250)

            summary = format_inspection_summary(loaded)
            self.assertIn("topology=multi_segment_case, segments=2", summary)
            self.assertIn("resolved=True", summary)
            self.assertIn("input=3,200", summary)

        asyncio.run(exercise())


class HtmlRenderingSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = _SCRATCH_ROOT / uuid4().hex
        self._dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_html_escapes_adversarial_script_breakout_enforces_csp_and_roundtrips_json(self) -> None:
        adversarial_prompt = (
            "Untrusted issue: </script><script>window.__xss = 1;</script>"
            "<img src=x onerror=alert('xss')> & line\u2028sep\u2029end __PAGE_TITLE__"
        )
        adversarial_title = "Inspector </title><script>alert(1)</script> __SAFE_JSON_PAYLOAD__"
        session_file = self._dir / "xss.jsonl"

        async def prepare() -> str:
            store = JsonlSessionStore(session_file)
            await store.append(
                "xss-sess",
                0,
                (
                    Message("user", adversarial_prompt),
                    Message("assistant", "Handled safely: <b>not html</b>"),
                ),
                event_context=SessionEventContext(run_id="r1", turn_id="r1:turn:1"),
            )
            loaded = await load_files_trajectory_inspection(
                session_file=session_file,
                redaction=EventRedactionPolicy(
                    redact_message_content=False,
                    redact_thinking=False,
                    redact_tool_arguments=False,
                    redact_structured_content=False,
                    redact_sensitive_keys=True,
                ),
            )
            return render_inspection_html(loaded, title=adversarial_title)

        rendered = asyncio.run(prepare())

        # 1. Strict offline CSP must be present.
        self.assertIn(
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:;",
            rendered,
        )
        # 2. Zero external network links (only the standard W3C SVG XML namespace URI is allowed).
        urls = set(re.findall(r"https?://[^\s\"')>]+", rendered))
        self.assertEqual(urls, {"http://www.w3.org/2000/svg"})

        # 3. Adversarial tags must never break out into raw <script> or </title> elements.
        self.assertNotIn("</script><script>", rendered)
        self.assertNotIn("<img src=x", rendered)
        self.assertNotIn("innerHTML", rendered)
        self.assertEqual(len(re.findall(r"<script\b", rendered, flags=re.IGNORECASE)), 2)
        self.assertEqual(len(re.findall(r"</script>", rendered, flags=re.IGNORECASE)), 2)

        # 4. Placeholder collision must not expand payload inside <title>.
        title_match = re.search(r"<title>(.*?)</title>", rendered, flags=re.DOTALL)
        self.assertIsNotNone(title_match)
        assert title_match is not None
        self.assertIn("__SAFE_JSON_PAYLOAD__", title_match.group(1))
        self.assertNotIn("<script>", title_match.group(1))

        # 5. Embedded JSON data block parses back to the exact original adversarial text.
        payload_match = re.search(
            r'<script id="pi-inspection-payload" type="application/json">(.*?)</script>',
            rendered,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(payload_match)
        assert payload_match is not None
        raw_json_block = payload_match.group(1)
        self.assertNotIn("\u2028", raw_json_block)
        self.assertNotIn("\u2029", raw_json_block)
        parsed = json.loads(raw_json_block)
        restored_prompt = parsed["turns"][0]["canonical_messages"][0]["content"]
        self.assertEqual(restored_prompt, adversarial_prompt)

        # 6. Inline UI script must not contain raw newlines inside JS double-quoted strings
        # (regression guard against non-raw Python template strings expanding "\n").
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", rendered, flags=re.DOTALL)
        self.assertEqual(len(scripts), 2)
        ui_script = scripts[1]
        self.assertNotIn('"\n...', ui_script)
        self.assertNotIn('join("\n")', ui_script)


if __name__ == "__main__":
    unittest.main()
