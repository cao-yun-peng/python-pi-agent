"""Focused tests for CLI rendering, input state, and immediate approval."""

from __future__ import annotations

import asyncio
import io
import unittest

from pi_agent_py.api import (
    AgentEvent,
    AgentResult,
    ApprovalDecision,
    Message,
    ToolCall,
    ToolDefinition,
    ToolExecutionContext,
)
from pi_agent_py.cli.approval import ConsoleApprovalPolicy
from pi_agent_py.cli.console import (
    Console,
    ConsoleState,
    PromptToolkitLineReader,
    RunRenderer,
    ScriptedLineReader,
    summarize_arguments,
)
from pi_agent_py.cli.errors import CliUsageError


def _result(content: str) -> AgentResult:
    message = Message(role="assistant", content=content)
    return AgentResult(message=message, messages=(message,), finish_reason="stop")


def _console(
    reader: object | None = None,
) -> tuple[Console, io.StringIO, io.StringIO]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    console = Console(
        stdout=stdout,
        stderr=stderr,
        reader=reader or ScriptedLineReader([]),  # type: ignore[arg-type]
    )
    return console, stdout, stderr


def _context(
    *,
    name: str = "read",
    arguments: dict[str, object] | None = None,
    requires_approval: bool = True,
    side_effects: str = "read",
) -> ToolExecutionContext:
    definition = ToolDefinition(
        name,
        "Read a test file",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "api_key": {"type": "string"},
            },
        },
        side_effects=side_effects,  # type: ignore[arg-type]
        requires_approval=requires_approval,
    )
    return ToolExecutionContext(
        call=ToolCall("call-1", name, arguments or {}),  # type: ignore[arg-type]
        definition=definition,
        request_number=1,
        call_index=1,
        session_id="demo",
        run_id="run-1",
        turn_id="run-1:turn:1",
    )


class ArgumentSummaryTests(unittest.TestCase):
    def test_redacts_sensitive_and_unknown_schema_values(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "api_key": {"type": "string"},
            },
        }
        summary = summarize_arguments(
            {
                "path": "a.txt",
                "api_key": "sk-do-not-print",
                "unknown_field": "private",
            },
            schema,
        )
        self.assertIn('path="a.txt"', summary)
        self.assertIn("api_key=<redacted>", summary)
        self.assertIn("unknown_field=<not in schema; value hidden>", summary)
        self.assertNotIn("sk-do-not-print", summary)
        self.assertNotIn("private", summary)

    def test_hides_nested_values_and_truncates_strings(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "items": {"type": "array"},
                "options": {"type": "object"},
            },
        }
        summary = summarize_arguments(
            {
                "path": "x" * 200,
                "items": [1, 2, 3],
                "options": {"a": 1},
            },
            schema,
        )
        self.assertIn("<list len=3>", summary)
        self.assertIn("<object keys=1>", summary)
        self.assertIn("...", summary)
        self.assertNotIn("x" * 90, summary)

    def test_limits_number_of_displayed_arguments(self) -> None:
        properties = {f"k{i}": {"type": "string"} for i in range(10)}
        summary = summarize_arguments(
            {f"k{i}": "v" for i in range(10)},
            {"type": "object", "properties": properties},
        )
        self.assertIn("more", summary)
        self.assertIn("k7=", summary)
        self.assertNotIn("k8=", summary)


class RendererTests(unittest.TestCase):
    def test_final_answer_is_compared_only_with_its_model_turn(self) -> None:
        console, stdout, stderr = _console()
        renderer = RunRenderer(console, stream_text=True)
        renderer.render(AgentEvent("model_request_started", "live"))
        renderer.render(AgentEvent("text_delta", "live", {"text": "Inspecting."}))
        renderer.render(AgentEvent("tool_execution_started", "capability", {"tool_name": "read"}))
        renderer.render(AgentEvent("model_request_started", "live"))
        renderer.render(AgentEvent("text_delta", "live", {"text": "Final answer"}))
        renderer.finalize(_result("Final answer"), 0)
        self.assertEqual(stdout.getvalue(), "assistant> Inspecting.\nassistant> Final answer\n")
        self.assertNotIn("differed", stderr.getvalue())

    def test_streams_once_and_does_not_repeat_the_committed_answer(self) -> None:
        console, stdout, stderr = _console()
        renderer = RunRenderer(console, stream_text=True)
        renderer.render(AgentEvent("text_delta", "live", {"text": "hello"}))
        renderer.render(AgentEvent("text_delta", "live", {"text": " world"}))
        renderer.finalize(_result("hello world"), 0)
        self.assertEqual(stdout.getvalue(), "assistant> hello world\n")
        self.assertEqual(stderr.getvalue(), "")

    def test_no_deltas_still_prints_the_committed_answer(self) -> None:
        console, stdout, _ = _console()
        renderer = RunRenderer(console, stream_text=True)
        renderer.finalize(_result("authoritative"), 0)
        self.assertEqual(stdout.getvalue(), "assistant> authoritative\n")

    def test_event_gap_reports_and_prints_the_committed_answer(self) -> None:
        console, stdout, stderr = _console()
        renderer = RunRenderer(console, stream_text=True)
        renderer.render(AgentEvent("text_delta", "live", {"text": "partial"}))
        renderer.finalize(_result("complete answer"), 3)
        self.assertIn("assistant> complete answer\n", stdout.getvalue())
        self.assertIn("3 event(s) were dropped", stderr.getvalue())

    def test_run_mode_ignores_text_and_buffers_output(self) -> None:
        console, stdout, _ = _console()
        renderer = RunRenderer(console, stream_text=False)
        renderer.render(AgentEvent("text_delta", "live", {"text": "secret"}))
        renderer.finalize(_result("secret"), 0)
        self.assertEqual(stdout.getvalue(), "")

    def test_tool_lifecycle_is_distinguishable(self) -> None:
        console, _, stderr = _console()
        renderer = RunRenderer(console, stream_text=False)
        renderer.render(
            AgentEvent(
                "tool_execution_started",
                "capability",
                {"tool_name": "read"},
            )
        )
        renderer.render(
            AgentEvent(
                "tool_execution_finished",
                "capability",
                {"tool_name": "read", "outcome": "success", "duration_ms": 12.0},
            )
        )
        renderer.render(
            AgentEvent(
                "tool_execution_denied",
                "capability",
                {"tool_name": "bash"},
            )
        )
        text = stderr.getvalue()
        self.assertIn("[tool] read started", text)
        self.assertIn("[tool] read finished: success", text)
        self.assertIn("[tool] bash denied", text)

    def test_approval_denial_is_visible_in_run_mode(self) -> None:
        console, _, stderr = _console()
        renderer = RunRenderer(
            console, stream_text=False, show_approval_decisions=True
        )
        renderer.render(
            AgentEvent(
                "tool_approval_decided",
                "capability",
                {
                    "tool_name": "read",
                    "approved": False,
                    "reason": "denied in terminal",
                },
            )
        )
        self.assertIn("was not approved: denied in terminal", stderr.getvalue())


class ConsoleStateTests(unittest.IsolatedAsyncioTestCase):
    async def test_state_is_scoped_and_eof_requests_exit(self) -> None:
        console, _, _ = _console()
        self.assertEqual(console.state, ConsoleState.IDLE)
        with self.assertRaises(EOFError):
            await console.read_line("you> ")
        self.assertTrue(console.exit_requested)
        self.assertEqual(console.state, ConsoleState.IDLE)

    async def test_approval_state_is_restored_after_read(self) -> None:
        console, _, _ = _console(ScriptedLineReader(["y"]))
        self.assertEqual(
            await console.read_line(
                "approve? ", state=ConsoleState.AWAITING_APPROVAL
            ),
            "y",
        )
        self.assertEqual(console.state, ConsoleState.IDLE)

    def test_missing_prompt_toolkit_has_an_actionable_error(self) -> None:
        from unittest.mock import patch

        with patch(
            "pi_agent_py.cli.console.importlib.import_module",
            side_effect=ImportError,
        ):
            with self.assertRaises(CliUsageError) as raised:
                PromptToolkitLineReader()
        self.assertIn("pi-agent-py[cli]", str(raised.exception))


class ApprovalPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_operation_is_shown_completely_before_approval(self) -> None:
        path = "x" * 150 + "IMPORTANT_TAIL"
        console, _, stderr = _console(ScriptedLineReader(["y"]))
        decision = await ConsoleApprovalPolicy(console).review(
            _context(arguments={"path": path})
        )
        self.assertTrue(decision.approved)
        self.assertIn(path, stderr.getvalue())

    async def test_unreviewable_arguments_are_denied_without_reading_yes(self) -> None:
        for arguments in (
            {"path": "x" * 17000},
            {"unknown": "hidden action"},
            {"path": {"nested": "action"}},
        ):
            with self.subTest(arguments_type=type(arguments.get("path"))):
                reader = ScriptedLineReader(["y"])
                console, _, stderr = _console(reader)
                decision = await ConsoleApprovalPolicy(console).review(
                    _context(arguments=arguments)
                )
                self.assertFalse(decision.approved)
                self.assertEqual(reader.prompts, [])
                self.assertIn("cannot fully display", stderr.getvalue())

    async def test_approves_only_explicit_yes(self) -> None:
        console, stdout, stderr = _console(ScriptedLineReader(["  YES  "]))
        policy = ConsoleApprovalPolicy(console)
        decision = await policy.review(_context())
        self.assertEqual(decision, ApprovalDecision(True, "approved in terminal"))
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("[approval] tool=read", stderr.getvalue())

    async def test_denies_no_and_empty_input(self) -> None:
        for answer in ("n", "NO", ""):
            with self.subTest(answer=answer):
                console, _, stderr = _console(ScriptedLineReader([answer]))
                policy = ConsoleApprovalPolicy(console)
                decision = await policy.review(_context())
                self.assertFalse(decision.approved)
                self.assertIn("[approval] read denied", stderr.getvalue())

    async def test_reasks_unknown_input(self) -> None:
        console, _, stderr = _console(ScriptedLineReader(["maybe", "yes"]))
        policy = ConsoleApprovalPolicy(console)
        decision = await policy.review(_context())
        self.assertTrue(decision.approved)
        self.assertIn("Please answer", stderr.getvalue())

    async def test_eof_cancels_the_run_and_requests_exit(self) -> None:
        console, _, _ = _console(ScriptedLineReader([]))
        policy = ConsoleApprovalPolicy(console)
        with self.assertRaises(asyncio.CancelledError):
            await policy.review(_context())
        self.assertTrue(console.exit_requested)

    async def test_keyboard_interrupt_cancels_without_exiting(self) -> None:
        class InterruptReader:
            async def read_line(self, prompt: str) -> str:
                raise KeyboardInterrupt

        console, _, _ = _console(InterruptReader())
        policy = ConsoleApprovalPolicy(console)
        with self.assertRaises(asyncio.CancelledError):
            await policy.review(_context())
        self.assertFalse(console.exit_requested)

    async def test_cancel_event_interrupts_a_pending_approval(self) -> None:
        class BlockingReader:
            def __init__(self) -> None:
                self.started = asyncio.Event()

            async def read_line(self, prompt: str) -> str:
                self.started.set()
                await asyncio.Event().wait()
                return "y"

        reader = BlockingReader()
        console, _, _ = _console(reader)
        policy = ConsoleApprovalPolicy(console)
        review = asyncio.create_task(policy.review(_context()))
        await reader.started.wait()
        console.cancel_requested.set()
        with self.assertRaises(asyncio.CancelledError):
            await review

    async def test_sensitive_argument_is_never_rendered(self) -> None:
        console, _, stderr = _console(ScriptedLineReader(["y"]))
        policy = ConsoleApprovalPolicy(console)
        await policy.review(
            _context(arguments={"path": "a.txt", "api_key": "sk-not-in-output"})
        )
        text = stderr.getvalue()
        self.assertIn("api_key=<redacted>", text)
        self.assertNotIn("sk-not-in-output", text)
