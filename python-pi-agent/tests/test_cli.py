"""Offline end-to-end tests for the Agent CLI entry points and lifecycle."""

from __future__ import annotations

import asyncio
import io
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from downstream_capability.echo import echo_registration

from pi_agent_py.api import (
    CapabilityCatalog,
    Finish,
    ProviderCatalog,
    ProviderRegistration,
    ProviderRuntimeConfig,
    SessionStorageError,
    QueuedControl,
    JsonlSessionStore,
    TextDelta,
    ToolCall,
    ToolDefinition,
    ToolOutput,
)
from pi_agent_py.cli import CliServices, ScriptedLineReader, run_cli, run_cli_async
from pi_agent_py.cli.console import Console
from pi_agent_py.cli.entrypoint import RunCoordinator
from pi_agent_py.cli.errors import CliStorageError
from pi_agent_py.cli.sessions import (
    create_new_session_file,
    prepare_session_paths,
)
from pi_agent_py.testing import FakeProvider, FakeTool, WaitUntilCancelled

_TEST_KEY_ENV = "PI_AGENT_CLI_TEST_KEY"
_TEST_KEY = "sk-cli-secret-value-98765"


def _write_config(
    root: Path,
    *,
    provider: str = "deepseek",
    model: str = "test-model",
    capabilities: str | None = None,
) -> Path:
    body = (
        "version: 1\n"
        "provider:\n"
        f"  name: {provider}\n"
        f"  model: {model}\n"
        f"  api_key_env: {_TEST_KEY_ENV}\n"
    )
    if capabilities is not None:
        body += capabilities
    path = root / "agent.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def _capture(argv: list[str], **services: object) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    selected = CliServices(
        stdout=stdout, stderr=stderr, install_signal_handlers=False, **services
    )
    code = run_cli(argv, services=selected)
    return code, stdout.getvalue(), stderr.getvalue()


def _text_tool(
    *,
    name: str = "read",
    side_effects: str = "read",
    requires_approval: bool = True,
    block: bool = False,
    error: Exception | None = None,
) -> FakeTool:
    definition = ToolDefinition(
        name,
        "Read a test file",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
        side_effects=side_effects,  # type: ignore[arg-type]
        requires_approval=requires_approval,
    )
    return FakeTool(
        definition,
        output=ToolOutput("file body"),
        block=block,
        error=error,
    )


class CliEntrypointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name)
        self.config = _write_config(self.root)
        self.data = self.root / "data"

    def tearDown(self) -> None:
        self._directory.cleanup()

    def test_restored_approval_finishes_before_chat_reads_new_input(self) -> None:
        paths = prepare_session_paths(self.data, "demo")
        async def seed() -> None:
            await JsonlSessionStore(paths.session_file).record_control(
                "demo", 0, "control_enqueued",
                QueuedControl("pending", "follow_up", "restored", "old-run"),
            )
        asyncio.run(seed())
        tool = _text_tool()
        provider = FakeProvider([
            [ToolCall("c1", "read", {"path": "a.txt"}), Finish("tool_calls")],
            [TextDelta("restored answer"), Finish()],
        ])
        reader = ScriptedLineReader(["y", "/exit"])
        code, out, err = _capture(
            ["chat", "--config", str(self.config), "--data-dir", str(self.data),
             "--session", "demo", "--profile", "coding"],
            provider=provider, tools=(tool,), line_reader=reader, force_interactive=True,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(reader.prompts, ["approve? [y/n] ", "you> "])
        self.assertEqual(tool.calls, [{"path": "a.txt"}])
        self.assertIn("restored answer", out)
        self.assertEqual(len(provider.requests), 2)

    def test_storage_failure_stops_chat_and_returns_nonzero(self) -> None:
        provider = FakeProvider([[TextDelta("must not execute"), Finish()]])
        reader = ScriptedLineReader(["first", "second", "/exit"])
        with patch.object(JsonlSessionStore, "append", side_effect=SessionStorageError("disk failed")):
            code, out, err = _capture(
                ["chat", "--config", str(self.config), "--data-dir", str(self.data)],
                provider=provider, line_reader=reader, force_interactive=True,
            )
        self.assertEqual(code, 1, err)
        self.assertEqual(reader.prompts, ["you> "])
        self.assertEqual(provider.requests, [])
        self.assertEqual(out, "")
        self.assertIn("SessionStorageError", err)
        self.assertEqual(list((self.data / "sessions").glob("*.lock")), [])

    def test_restored_storage_failure_does_not_accept_new_input(self) -> None:
        paths = prepare_session_paths(self.data, "demo")
        async def seed() -> None:
            await JsonlSessionStore(paths.session_file).record_control(
                "demo", 0, "control_enqueued",
                QueuedControl("pending", "follow_up", "restored", "old-run"),
            )
        asyncio.run(seed())
        reader = ScriptedLineReader(["must not submit", "/exit"])
        provider = FakeProvider([])
        # Restored follow-ups deliver their prompt via control transitions.
        with patch.object(JsonlSessionStore, "record_control", side_effect=SessionStorageError("disk failed")):
            code, out, err = _capture(
                ["chat", "--config", str(self.config), "--data-dir", str(self.data),
                 "--session", "demo"],
                provider=provider, line_reader=reader, force_interactive=True,
            )
        self.assertEqual(code, 1, err)
        self.assertEqual(reader.prompts, [])
        self.assertEqual(provider.requests, [])
        self.assertEqual(out, "")
        self.assertIn("storage", err)

    def test_tool_preamble_does_not_duplicate_final_answer(self) -> None:
        provider = FakeProvider([
            [TextDelta("Inspecting."), ToolCall("c1", "read", {"path": "a.txt"}), Finish("tool_calls")],
            [TextDelta("FINAL_ANSWER"), Finish()],
        ])
        code, out, err = _capture(
            ["chat", "--config", str(self.config), "--data-dir", str(self.data),
             "--profile", "coding"],
            provider=provider, tools=(_text_tool(),),
            line_reader=ScriptedLineReader(["inspect", "y", "/exit"]), force_interactive=True,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out.count("FINAL_ANSWER"), 1)
        self.assertNotIn("differed", err)

    def test_help_and_no_subcommand_do_not_build_a_runtime(self) -> None:
        with patch(
            "pi_agent_py.application.builder.AgentRuntimeBuilder.build",
            side_effect=AssertionError("help must not build a runtime"),
        ), patch(
            "pi_agent_py.application.builder.AgentRuntimeBuilder.from_loaded_config",
            side_effect=AssertionError("help must not parse config"),
        ):
            code, out, err = _capture(["--help"])
            self.assertEqual(code, 0)
            self.assertIn("pi-agent-py", out)
            self.assertIn("check", out)
            self.assertEqual(err, "")

            code, out, err = _capture([])
            self.assertEqual(code, 2)
            self.assertEqual(out, "")
            self.assertIn("usage: pi-agent-py", err)

    def test_argument_errors_return_usage_exit_code(self) -> None:
        for argv in (
            ["run"],
            ["run", "   "],
            ["chat", "--profile", "unknown"],
            ["unknown-command"],
        ):
            with self.subTest(argv=argv):
                code, out, err = _capture(argv)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertTrue(err)

    def test_check_reports_masked_configuration_and_skips_runtime(self) -> None:
        # patch.dict clears the native environment on exit. On Windows this can
        # drop inherited empty values needed by later Git subprocesses.
        with patch.object(os, "environ", {_TEST_KEY_ENV: _TEST_KEY}):
            with patch(
                "pi_agent_py.application.builder.AgentRuntimeBuilder.build",
                side_effect=AssertionError("check must not build a runtime"),
            ):
                code, out, err = _capture(
                    ["check", "--config", str(self.config)]
                )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("provider: deepseek", out)
        self.assertIn("model: test-model", out)
        self.assertIn("credential:", out)
        self.assertIn("profile: assistant", out)
        self.assertNotIn(_TEST_KEY, out)
        self.assertNotIn(_TEST_KEY, err)

    def test_check_reports_missing_config_and_missing_key(self) -> None:
        with patch.object(os, "environ", {}):
            code, out, err = _capture(
                ["check", "--config", str(self.config)]
            )
        self.assertEqual(code, 2)
        self.assertIn("provider: deepseek", out)
        self.assertIn("configuration error", err)
        self.assertIn(_TEST_KEY_ENV, err)
        self.assertNotIn(_TEST_KEY, out + err)

        code, out, err = _capture(
            ["check", "--config", str(self.root / "missing.yaml")]
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("configuration error", err)

    def test_check_reads_an_explicit_env_file_without_implicit_search(self) -> None:
        env_file = self.root / "explicit.env"
        env_file.write_text(f"{_TEST_KEY_ENV}={_TEST_KEY}\n", encoding="utf-8")
        with patch.object(os, "environ", {}):
            code, out, err = _capture(
                [
                    "check",
                    "--config",
                    str(self.config),
                    "--env-file",
                    str(env_file),
                ]
            )
        self.assertEqual(code, 0, err)
        self.assertIn("from dotenv", out)
        self.assertNotIn(_TEST_KEY, out + err)

    def test_check_rejects_assistant_with_configured_capabilities(self) -> None:
        configured = _write_config(
            self.root,
            capabilities=(
                "capabilities:\n"
                "  bash:\n"
                "    provider: docker\n"
                "    image: fake-image\n"
                "    workspace_root: .\n"
            ),
        )
        with patch.object(os, "environ", {_TEST_KEY_ENV: _TEST_KEY}):
            code, out, err = _capture(
                ["check", "--config", str(configured)]
            )
        self.assertEqual(code, 2)
        self.assertIn("capabilities: bash", out)
        self.assertIn("Use --profile coding", err)

    def test_run_writes_only_the_complete_final_answer(self) -> None:
        provider = FakeProvider(
            [[TextDelta("hello"), TextDelta(" world"), Finish()]]
        )
        code, out, err = _capture(
            [
                "run",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "hi",
            ],
            provider=provider,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "hello world\n")
        self.assertIn("new session:", err)
        self.assertNotIn("hello", err)

    def test_run_failure_prints_no_partial_answer(self) -> None:
        from pi_agent_py.api import ProviderError

        provider = FakeProvider([[TextDelta("partial"), ProviderError("boom")]])
        code, out, err = _capture(
            [
                "run",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "fail",
            ],
            provider=provider,
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("run failed", err)
        self.assertIn("ProviderError", err)
        self.assertNotIn(_TEST_KEY, out + err)

    def test_run_close_failure_is_not_swallowed_and_hides_the_answer(self) -> None:
        provider = FakeProvider([[TextDelta("must not print"), Finish()]])
        with patch(
            "pi_agent_py.cli.assembly.OpenedApplication.close",
            side_effect=CliStorageError("close failed for test"),
        ):
            code, out, err = _capture(
                [
                    "run",
                    "--config",
                    str(self.config),
                    "--data-dir",
                    str(self.data),
                    "hi",
                ],
                provider=provider,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("close failed for test", err)

    def test_chat_close_failure_returns_nonzero(self) -> None:
        provider = FakeProvider([[TextDelta("answer"), Finish()]])
        with patch(
            "pi_agent_py.cli.assembly.OpenedApplication.close",
            side_effect=CliStorageError("close failed for test"),
        ):
            code, out, err = _capture(
                [
                    "chat",
                    "--config",
                    str(self.config),
                    "--data-dir",
                    str(self.data),
                ],
                provider=provider,
                line_reader=ScriptedLineReader(["hi", "/exit"]),
                force_interactive=True,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out, "assistant> answer\n")
        self.assertIn("close failed for test", err)

    def test_run_output_contains_no_ansi_sequence(self) -> None:
        provider = FakeProvider([[TextDelta("plain"), Finish()]])
        code, out, err = _capture(
            [
                "run",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "hi",
            ],
            provider=provider,
        )
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x1b", err)

    def test_run_denies_protected_tool_without_waiting_for_input(self) -> None:
        tool = _text_tool()
        provider = FakeProvider(
            [
                [ToolCall("call-1", "read", {"path": "a.txt"}), Finish("tool_calls")],
                [TextDelta("denial handled"), Finish()],
            ]
        )
        code, out, err = _capture(
            [
                "run",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "--profile",
                "coding",
                "read it",
            ],
            provider=provider,
            tools=(tool,),
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "denial handled\n")
        self.assertIn("was not approved", err)
        self.assertEqual(tool.calls, [])

    def test_two_round_chat_keeps_history_and_ignores_empty_or_slash(self) -> None:
        provider = FakeProvider(
            [
                [TextDelta("first answer"), Finish()],
                [TextDelta("second answer"), Finish()],
            ]
        )
        reader = ScriptedLineReader(["first", "", "/unknown", "second", "/exit"])
        code, out, err = _capture(
            [
                "chat",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
            ],
            provider=provider,
            line_reader=reader,
            force_interactive=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            out, "assistant> first answer\nassistant> second answer\n"
        )
        self.assertEqual(len(provider.requests), 2)
        second = [message.content for message in provider.requests[1]]
        self.assertIn("first", second)
        self.assertIn("first answer", second)
        self.assertIn("second", second)
        self.assertIn("Unknown command", err)

    def test_chat_tool_approval_executes_once_and_shows_status(self) -> None:
        tool = _text_tool()
        provider = FakeProvider(
            [
                [ToolCall("call-1", "read", {"path": "a.txt"}), Finish("tool_calls")],
                [TextDelta("done"), Finish()],
            ]
        )
        code, out, err = _capture(
            [
                "chat",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "--profile",
                "coding",
            ],
            provider=provider,
            tools=(tool,),
            line_reader=ScriptedLineReader(["read it", "y", "/exit"]),
            force_interactive=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "assistant> done\n")
        self.assertIn("[approval] tool=read", err)
        self.assertIn("[approval] read approved", err)
        self.assertIn("[tool] read started", err)
        self.assertIn("[tool] read finished: success", err)
        self.assertEqual(tool.calls, [{"path": "a.txt"}])

    def test_chat_help_usage_and_quit_alias_do_not_call_the_model(self) -> None:
        provider = FakeProvider([])
        code, out, err = _capture(
            [
                "chat",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
            ],
            provider=provider,
            line_reader=ScriptedLineReader(["/help", "/usage", "/quit"]),
            force_interactive=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("Commands:", err)
        self.assertIn("[usage] no model requests", err)
        self.assertEqual(provider.requests, [])

    def test_chat_empty_approval_denies_without_executing_the_tool(self) -> None:
        tool = _text_tool()
        provider = FakeProvider(
            [
                [ToolCall("call-1", "read", {"path": "a.txt"}), Finish("tool_calls")],
                [TextDelta("denial handled"), Finish()],
            ]
        )
        code, out, err = _capture(
            [
                "chat",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "--profile",
                "coding",
            ],
            provider=provider,
            tools=(tool,),
            line_reader=ScriptedLineReader(["read it", "", "/exit"]),
            force_interactive=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "assistant> denial handled\n")
        self.assertIn("[approval] read denied", err)
        self.assertEqual(tool.calls, [])

    def test_chat_tool_failure_is_reported_but_run_still_succeeds(self) -> None:
        tool = _text_tool(error=RuntimeError("private failure"))
        provider = FakeProvider(
            [
                [ToolCall("call-1", "read", {"path": "a.txt"}), Finish("tool_calls")],
                [TextDelta("continued after tool error"), Finish()],
            ]
        )
        code, out, err = _capture(
            [
                "chat",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "--profile",
                "coding",
            ],
            provider=provider,
            tools=(tool,),
            line_reader=ScriptedLineReader(["read it", "y", "/exit"]),
            force_interactive=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "assistant> continued after tool error\n")
        self.assertIn("[tool] read finished: error", err)
        self.assertNotIn("private failure", err)

    def test_chat_provider_failure_does_not_exit_the_process(self) -> None:
        from pi_agent_py.api import ProviderError

        provider = FakeProvider(
            [[ProviderError("boom")], [TextDelta("recovered"), Finish()]]
        )
        code, out, err = _capture(
            [
                "chat",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
            ],
            provider=provider,
            line_reader=ScriptedLineReader(["fail", "again", "/exit"]),
            force_interactive=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "assistant> recovered\n")
        self.assertIn("run failed", err)

    def test_event_gap_warns_and_prints_authoritative_answer_once(self) -> None:
        provider = FakeProvider([[TextDelta("x") for _ in range(12)] + [Finish()]])
        code, out, err = _capture(
            [
                "chat",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
            ],
            provider=provider,
            line_reader=ScriptedLineReader(["hi", "/exit"]),
            force_interactive=True,
            event_buffer=1,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "assistant> xxxxxxxxxxxx\n")
        self.assertIn("event(s) were dropped", err)
        self.assertIn("authoritative final answer", err)

    def test_new_session_id_is_printed_and_file_is_created(self) -> None:
        provider = FakeProvider([[TextDelta("ok"), Finish()]])
        code, out, err = _capture(
            [
                "run",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "hi",
            ],
            provider=provider,
        )
        self.assertEqual(code, 0)
        match = re.search(r"new session: ([A-Za-z0-9_-]+)", err)
        self.assertIsNotNone(match)
        assert match is not None
        session_file = self.data / "sessions" / f"{match.group(1)}.jsonl"
        self.assertTrue(session_file.is_file())
        self.assertEqual(list((self.data / "sessions").glob("*.lock")), [])

    def test_session_reopens_across_independent_runtimes(self) -> None:
        paths = prepare_session_paths(self.data, "demo")
        create_new_session_file(paths)
        provider = FakeProvider(
            [
                [TextDelta("first"), Finish()],
                [TextDelta("second"), Finish()],
            ]
        )
        for prompt, expected in (("one", "first"), ("two", "second")):
            code, out, err = _capture(
                [
                    "run",
                    "--config",
                    str(self.config),
                    "--data-dir",
                    str(self.data),
                    "--session",
                    "demo",
                    prompt,
                ],
                provider=provider,
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(out, f"{expected}\n")
        self.assertEqual(len(provider.requests), 2)
        second = [message.content for message in provider.requests[1]]
        self.assertIn("one", second)
        self.assertIn("first", second)
        self.assertIn("two", second)

    def test_explicit_missing_session_fails_without_creating_one(self) -> None:
        code, out, err = _capture(
            [
                "run",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "--session",
                "missing",
                "hi",
            ],
            provider=FakeProvider([]),
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("does not exist", err)
        self.assertFalse((self.data / "sessions" / "missing.jsonl").exists())

    def test_corrupt_log_is_rejected_and_not_overwritten(self) -> None:
        sessions = self.data / "sessions"
        sessions.mkdir(parents=True)
        corrupt = sessions / "demo.jsonl"
        corrupt.write_text("not-json\n", encoding="utf-8")
        code, out, err = _capture(
            [
                "run",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "--session",
                "demo",
                "hi",
            ],
            provider=FakeProvider([]),
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("session storage failed", err)
        self.assertEqual(corrupt.read_text(encoding="utf-8"), "not-json\n")

    def test_chat_requires_an_interactive_terminal(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        services = CliServices(
            stdout=stdout,
            stderr=stderr,
            install_signal_handlers=False,
            force_interactive=False,
        )
        code = run_cli(
            [
                "chat",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
            ],
            services=services,
        )
        self.assertEqual(code, 2)
        self.assertIn("requires an interactive terminal", stderr.getvalue())
        self.assertIn("run", stderr.getvalue())

    def test_configured_capability_is_loaded_and_still_passes_the_gate(self) -> None:
        provider = FakeProvider(
            [
                [
                    ToolCall(
                        "call-1",
                        "configured_echo",
                        {"text": "hello"},
                    ),
                    Finish("tool_calls"),
                ],
                [TextDelta("done"), Finish()],
            ]
        )
        trace: list[str] = []

        class FakeSettings:
            name = "fake"
            api_key_env = _TEST_KEY_ENV
            model = "test-model"

            def build(self, api_key: str) -> ProviderRuntimeConfig:
                del api_key
                return self

        provider_catalog = ProviderCatalog(
            (
                ProviderRegistration(
                    "fake",
                    lambda config: provider,
                    supports_tools=True,
                    parse_settings=lambda raw: FakeSettings(),
                ),
            )
        )
        capability_catalog = CapabilityCatalog((echo_registration(trace),))
        configured = _write_config(
            self.root,
            provider="fake",
            capabilities=(
                "capabilities:\n"
                "  echo:\n"
                "    prefix: configured\n"
            ),
        )
        with patch.object(os, "environ", {_TEST_KEY_ENV: _TEST_KEY}):
            code, out, err = _capture(
                [
                    "run",
                    "--config",
                    str(configured),
                    "--data-dir",
                    str(self.data),
                    "--profile",
                    "coding",
                    "hi",
                ],
                provider_catalog=provider_catalog,
                capability_catalog=capability_catalog,
            )
        self.assertEqual(code, 0)
        self.assertEqual(out, "done\n")
        self.assertIn("configured_echo denied by the execution policy", err)
        self.assertEqual(trace, ["open:configured", "close:configured"])


class CliCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_restored_run_can_be_cancelled_before_new_chat_input(self) -> None:
        paths = prepare_session_paths(self.data, "demo")
        await JsonlSessionStore(paths.session_file).record_control(
            "demo", 0, "control_enqueued",
            QueuedControl("pending", "follow_up", "restored", "old-run"),
        )
        provider = FakeProvider([[WaitUntilCancelled()]])
        reader = ScriptedLineReader(["/exit"])
        services, coordinator, _, stderr = await self._services(provider=provider, reader=reader)
        task = asyncio.create_task(run_cli_async(
            ["chat", "--config", str(self.config), "--data-dir", str(self.data),
             "--session", "demo"], services=services,
        ))
        await provider.blocked.wait()
        self.assertEqual(reader.prompts, [])
        coordinator.request_cancel()
        self.assertEqual(await task, 0, stderr.getvalue())
        self.assertEqual(reader.prompts, ["you> "])
        self.assertEqual(len(provider.requests), 1)
        self.assertEqual(list((self.data / "sessions").glob("*.lock")), [])

    async def test_cancelling_restored_run_does_not_submit_run_prompt(self) -> None:
        paths = prepare_session_paths(self.data, "demo")
        await JsonlSessionStore(paths.session_file).record_control(
            "demo", 0, "control_enqueued",
            QueuedControl("pending", "follow_up", "restored", "old-run"),
        )
        provider = FakeProvider([[WaitUntilCancelled()]])
        services, coordinator, stdout, _ = await self._services(
            provider=provider, reader=ScriptedLineReader([]),
        )
        task = asyncio.create_task(run_cli_async(
            ["run", "--config", str(self.config), "--data-dir", str(self.data),
             "--session", "demo", "must not submit"], services=services,
        ))
        await provider.blocked.wait()
        coordinator.request_cancel()
        self.assertEqual(await task, 130)
        self.assertEqual(len(provider.requests), 1)
        self.assertEqual(stdout.getvalue(), "")

    async def asyncSetUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name)
        self.config = _write_config(self.root)
        self.data = self.root / "data"

    async def asyncTearDown(self) -> None:
        self._directory.cleanup()

    async def _services(
        self,
        *,
        provider: object,
        reader: object,
        tool: FakeTool | None = None,
    ) -> tuple[CliServices, RunCoordinator, io.StringIO, io.StringIO]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        console = Console(stdout=stdout, stderr=stderr, reader=reader)  # type: ignore[arg-type]
        coordinator = RunCoordinator(console)
        services = CliServices(
            provider=provider,  # type: ignore[arg-type]
            tools=(tool,) if tool is not None else None,
            line_reader=reader,  # type: ignore[arg-type]
            stdout=stdout,
            stderr=stderr,
            force_interactive=True,
            install_signal_handlers=False,
            coordinator=coordinator,
        )
        return services, coordinator, stdout, stderr

    async def test_run_cancel_returns_130_and_releases_the_lock(self) -> None:
        provider = FakeProvider([[WaitUntilCancelled()]])
        reader = ScriptedLineReader([])
        services, coordinator, stdout, stderr = await self._services(
            provider=provider, reader=reader
        )
        task = asyncio.create_task(
            run_cli_async(
                [
                    "run",
                    "--config",
                    str(self.config),
                    "--data-dir",
                    str(self.data),
                    "wait",
                ],
                services=services,
            )
        )
        await provider.blocked.wait()
        coordinator.request_cancel()
        code = await task
        self.assertEqual(code, 130)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("run cancelled", stderr.getvalue())
        self.assertEqual(list((self.data / "sessions").glob("*.lock")), [])

    async def test_chat_cancels_a_blocking_tool_and_keeps_accepting_input(
        self,
    ) -> None:
        tool = _text_tool(block=True)
        provider = FakeProvider(
            [
                [ToolCall("call-1", "read", {"path": "a.txt"}), Finish("tool_calls")],
                [TextDelta("after cancel"), Finish()],
            ]
        )
        reader = ScriptedLineReader(["go", "y", "/exit"])
        services, coordinator, stdout, stderr = await self._services(
            provider=provider, reader=reader, tool=tool
        )
        task = asyncio.create_task(
            run_cli_async(
                [
                    "chat",
                    "--config",
                    str(self.config),
                    "--data-dir",
                    str(self.data),
                    "--profile",
                    "coding",
                ],
                services=services,
            )
        )
        await tool.blocked.wait()
        coordinator.request_cancel()
        code = await task
        self.assertEqual(code, 0)
        self.assertTrue(tool.cancelled)
        self.assertIn("Run cancelled", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(list((self.data / "sessions").glob("*.lock")), [])

    async def test_approval_cancel_executes_zero_tool_calls(self) -> None:
        class BlockingApprovalReader:
            def __init__(self) -> None:
                self.approval_started = asyncio.Event()
                self.sent_prompt = False

            async def read_line(self, prompt: str) -> str:
                if prompt.startswith("approve"):
                    self.approval_started.set()
                    await asyncio.Event().wait()
                if not self.sent_prompt:
                    self.sent_prompt = True
                    return "go"
                return "/exit"

        tool = _text_tool()
        provider = FakeProvider(
            [
                [ToolCall("call-1", "read", {"path": "a.txt"}), Finish("tool_calls")],
                [TextDelta("after"), Finish()],
            ]
        )
        reader = BlockingApprovalReader()
        services, coordinator, stdout, _ = await self._services(
            provider=provider, reader=reader, tool=tool
        )
        task = asyncio.create_task(
            run_cli_async(
                [
                    "chat",
                    "--config",
                    str(self.config),
                    "--data-dir",
                    str(self.data),
                    "--profile",
                    "coding",
                ],
                services=services,
            )
        )
        await reader.approval_started.wait()
        coordinator.request_cancel()
        code = await task
        self.assertEqual(code, 0)
        self.assertEqual(tool.calls, [])
        self.assertEqual(stdout.getvalue(), "")

    async def test_eof_during_approval_cancels_the_run_and_exits(self) -> None:
        class EofAtApprovalReader:
            def __init__(self) -> None:
                self.sent_prompt = False

            async def read_line(self, prompt: str) -> str:
                if prompt.startswith("approve"):
                    raise EOFError
                if not self.sent_prompt:
                    self.sent_prompt = True
                    return "go"
                raise EOFError

        tool = _text_tool()
        provider = FakeProvider(
            [
                [ToolCall("call-1", "read", {"path": "a.txt"}), Finish("tool_calls")],
            ]
        )
        reader = EofAtApprovalReader()
        services, _, stdout, stderr = await self._services(
            provider=provider, reader=reader, tool=tool
        )
        code = await run_cli_async(
            [
                "chat",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
                "--profile",
                "coding",
            ],
            services=services,
        )
        self.assertEqual(code, 0)
        self.assertEqual(tool.calls, [])
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Run cancelled", stderr.getvalue())

    async def test_chat_idle_keyboard_interrupt_returns_to_the_prompt(self) -> None:
        class InterruptThenExit:
            def __init__(self) -> None:
                self.count = 0

            async def read_line(self, prompt: str) -> str:
                self.count += 1
                if self.count == 1:
                    raise KeyboardInterrupt
                return "/exit"

        services, _, _, stderr = await self._services(
            provider=FakeProvider([]), reader=InterruptThenExit()
        )
        code = await run_cli_async(
            [
                "chat",
                "--config",
                str(self.config),
                "--data-dir",
                str(self.data),
            ],
            services=services,
        )
        self.assertEqual(code, 0)
        self.assertIn("Type /help", stderr.getvalue())
