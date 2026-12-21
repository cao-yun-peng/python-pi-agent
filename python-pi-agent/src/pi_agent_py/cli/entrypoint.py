"""Argument parsing, exit codes, and the three Agent CLI commands.

``main()`` is the installed ``pi-agent-py`` entry point and the module entry
point both call. It returns an integer; only the module wrapper raises
``SystemExit``. One process owns at most one asyncio event loop, and no I/O is
started at import time.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import TextIO, cast

from ..api import (
    AgentError,
    AppConfigSpec,
    ApprovalPolicy,
    CapabilityCatalog,
    ConfigurationError,
    DenyByDefaultApprovalPolicy,
    EventRedactionPolicy,
    LoadedTrajectoryInspection,
    ModelProvider,
    ProviderCatalog,
    RunHandle,
    RuntimeBuildError,
    RuntimeCloseError,
    RuntimeSession,
    SessionReplayError,
    SessionStorageError,
    TokenUsage,
    Tool,
    default_capability_catalog,
    default_provider_catalog,
    format_config_diagnostics,
    format_inspection_summary,
    load_app_config,
    load_case_trajectory_inspection,
    load_cli_session_inspection,
    load_files_trajectory_inspection,
    parse_app_config,
    render_inspection_html,
)
from .approval import ConsoleApprovalPolicy
from .assembly import (
    CliOptions,
    CliOverrides,
    CommandName,
    OpenedApplication,
    ProfileName,
    open_application,
    redact_secret,
    validate_profile_choice,
)
from .console import (
    Console,
    LineReader,
    PromptToolkitLineReader,
    RunOutcome,
    RunRenderer,
    UnavailableLineReader,
)
from .errors import CliConfigurationError, CliError, CliStorageError, CliUsageError
from .sessions import validate_session_id
from pi_agent_py.cli.repair import register_repair, repair_command

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

_CHAT_HELP = (
    "Commands: /help show help, /usage show session usage, "
    "/exit close (/quit also works).\n"
    "Plain text starts one run. Empty lines are ignored; unknown /commands "
    "show this help instead of reaching the model.\n"
    "Ctrl+C cancels the current run; during an approval it cancels the run. "
    "EOF closes the session.\n"
)


@dataclass(frozen=True, slots=True)
class CliServices:
    """Explicit seams for offline tests, examples, and embedding.

    The installed command leaves these unset. A provider/tool override is never
    combined with YAML capabilities so tests cannot accidentally bypass the
    configured capability and Gate path.
    """

    provider: ModelProvider | None = None
    tools: tuple[Tool, ...] | None = None
    provider_catalog: ProviderCatalog | None = None
    capability_catalog: CapabilityCatalog | None = None
    line_reader: LineReader | None = None
    stdout: TextIO | None = None
    stderr: TextIO | None = None
    force_interactive: bool | None = None
    install_signal_handlers: bool = True
    event_buffer: int = 256
    coordinator: RunCoordinator | None = None


def main(argv: Sequence[str] | None = None) -> int:
    """Installed console entry point; returns the process exit code."""
    return run_cli(argv)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    services: CliServices | None = None,
) -> int:
    """Run one command synchronously; safe to call from a normal script."""
    selected = services or CliServices()
    stderr = selected.stderr or sys.stderr
    try:
        return asyncio.run(run_cli_async(argv, services=selected))
    except CliError as error:
        stderr.write(f"error: {error}\n")
        stderr.flush()
        return error.exit_code
    except KeyboardInterrupt:
        stderr.write("interrupted\n")
        stderr.flush()
        return EXIT_INTERRUPTED
    except asyncio.CancelledError:
        stderr.write("interrupted\n")
        stderr.flush()
        return EXIT_INTERRUPTED


async def run_cli_async(
    argv: Sequence[str] | None = None,
    *,
    services: CliServices | None = None,
) -> int:
    """Async dispatch used by tests that need to drive cancellation."""
    selected = services or CliServices()
    stderr = selected.stderr or sys.stderr
    try:
        return await _run_cli_async_impl(argv, selected)
    except CliError as error:
        stderr.write(f"error: {error}\n")
        stderr.flush()
        return error.exit_code


@dataclass(frozen=True, slots=True)
class _InspectOptions:
    """Typed read-only trajectory inspection options parsed at the CLI boundary."""

    mode: str
    case_dir: Path | None
    data_dir: Path | None
    session_file: Path | None
    requests_dir: Path | None
    trace_files: tuple[Path, ...]
    session: str | None
    redact: bool
    html_out: Path | None
    json_out: Path | None


async def _run_cli_async_impl(
    argv: Sequence[str] | None,
    selected: CliServices,
) -> int:
    stdout = selected.stdout or sys.stdout
    stderr = selected.stderr or sys.stderr
    arguments = list(sys.argv[1:] if argv is None else argv)

    try:
        parsed = _parse_options(arguments, stdout, stderr)
    except CliUsageError as error:
        stderr.write(f"error: {error}\n")
        stderr.flush()
        return EXIT_USAGE
    if isinstance(parsed, int):
        return parsed
    if isinstance(parsed, argparse.Namespace):
        return await repair_command(parsed, stdout, stderr)
    if isinstance(parsed, _InspectOptions):
        return await _inspect_command(parsed, stdout, stderr)
    options = parsed

    if options.command == "check":
        return _check_command(options, stdout, stderr, selected)

    reader = selected.line_reader
    if options.command == "chat":
        if reader is None:
            if not _is_interactive(selected, stdout):
                stderr.write(
                    "chat requires an interactive terminal; use "
                    "`pi-agent-py run ...` for non-interactive input.\n"
                )
                stderr.flush()
                return EXIT_USAGE
            try:
                reader = PromptToolkitLineReader()
            except CliUsageError as error:
                stderr.write(f"error: {error}\n")
                stderr.flush()
                return EXIT_USAGE
        console = Console(stdout=stdout, stderr=stderr, reader=reader)
        return await _chat_command(options, console, selected)

    console = Console(
        stdout=stdout,
        stderr=stderr,
        reader=reader or UnavailableLineReader(),
    )
    return await _run_command(options, console, selected)


def _parse_options(
    arguments: list[str], stdout: TextIO, stderr: TextIO
) -> CliOptions | _InspectOptions | argparse.Namespace | int:
    parser = _build_parser()
    if not arguments:
        with redirect_stdout(stderr):
            parser.print_help()
        return EXIT_USAGE
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            namespace = parser.parse_args(arguments)
        except SystemExit as error:
            return int(error.code) if isinstance(error.code, int) else EXIT_USAGE

    command_value = namespace.command
    if command_value == "repair":
        return namespace
    if command_value == "inspect":
        return _parse_inspect_options(namespace)
    if command_value not in ("check", "chat", "run"):
        return EXIT_USAGE
    command = cast(CommandName, command_value)
    profile = cast(ProfileName, namespace.profile)
    config = _absolute_path(namespace.config)
    env_file = (
        _absolute_path(namespace.env_file)
        if namespace.env_file is not None
        else None
    )
    data_dir = (
        _absolute_path(namespace.data_dir)
        if command != "check"
        else Path.cwd()
    )
    session = namespace.session if command != "check" else None
    if session is not None:
        validate_session_id(session)
    prompt: str | None = None
    if command == "run":
        raw_prompt = namespace.prompt
        if not isinstance(raw_prompt, str) or not raw_prompt.strip():
            raise CliUsageError("run requires a non-empty prompt argument")
        prompt = raw_prompt.strip()
    return CliOptions(
        command=command,
        config=config,
        env_file=env_file,
        data_dir=data_dir,
        session=session,
        profile=profile,
        prompt=prompt,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pi-agent-py",
        description=(
            "A text Agent CLI built on the pi_agent_py public application API."
        ),
        epilog=(
            "Options follow the subcommand. By default chat/run use "
            "./agent.yaml and ./.cache/pi-agent; parent directories are never "
            "searched. The data directory can contain private session content."
        ),
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    register_repair(subcommands.add_parser("repair",help="validate, run and inspect repairs"))

    check = subcommands.add_parser(
        "check",
        help="validate configuration and credentials without calling a model",
        description=(
            "Validate YAML, profile/capability selection, and credential "
            "resolution. Does not build a Runtime, start MCP/Docker, or call a "
            "model."
        ),
    )
    _add_common_options(check)
    check.add_argument(
        "--profile",
        choices=("assistant", "coding"),
        default="assistant",
        help="product profile to validate (default: assistant)",
    )

    chat = subcommands.add_parser(
        "chat",
        help="start an interactive, streaming chat",
        description=(
            "Start an interactive chat with one JSONL session file. Requires "
            "a terminal; use run for scripts and redirected input."
        ),
    )
    _add_common_options(chat)
    _add_session_options(chat)

    run = subcommands.add_parser(
        "run",
        help="run one prompt and write only the final answer to stdout",
        description=(
            "Submit one prompt, wait for a settled result, and write only the "
            "complete final answer to stdout. Approval-required tools are "
            "denied by default instead of waiting for hidden input."
        ),
    )
    _add_common_options(run)
    _add_session_options(run)
    run.add_argument("prompt", help="non-empty prompt text")

    inspect_cmd = subcommands.add_parser(
        "inspect",
        help="inspect saved session, request, and trace artifacts offline",
        description=(
            "Read-only offline trajectory alignment and diagnostics. Never "
            "builds a Runtime, acquires a CLI session lock, starts Docker/MCP, "
            "or calls a model."
        ),
    )
    inspect_cmd.add_argument(
        "--case-dir",
        type=Path,
        default=None,
        help="single-segment evaluation task directory or multi-segment case directory",
    )
    inspect_cmd.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="CLI session data directory (defaults to ./.cache/pi-agent with --session)",
    )
    inspect_cmd.add_argument(
        "--session",
        default=None,
        metavar="ID",
        help="session ID to select (required for CLI data-dir mode or multi-session logs)",
    )
    inspect_cmd.add_argument(
        "--session-file",
        type=Path,
        default=None,
        help="explicit JSONL session event file",
    )
    inspect_cmd.add_argument(
        "--requests-dir",
        type=Path,
        default=None,
        help="explicit FileModelRequestStore directory",
    )
    inspect_cmd.add_argument(
        "--trace-file",
        type=Path,
        action="append",
        default=None,
        help="optional JSONL observer trace file (repeatable)",
    )
    inspect_cmd.add_argument(
        "--redact",
        action="store_true",
        help="redact message content, thinking, tool arguments, and sensitive keys",
    )
    inspect_cmd.add_argument(
        "--html",
        type=Path,
        default=None,
        help="write a self-contained offline HTML time-travel report to this path",
    )
    inspect_cmd.add_argument(
        "--json",
        type=Path,
        default=None,
        help="write structured JSON trajectory diagnostics and turns to this path",
    )
    return parser


def _parse_inspect_options(namespace: argparse.Namespace) -> _InspectOptions:
    case_dir = _absolute_path(namespace.case_dir) if namespace.case_dir is not None else None
    data_dir = _absolute_path(namespace.data_dir) if namespace.data_dir is not None else None
    session_file = (
        _absolute_path(namespace.session_file)
        if namespace.session_file is not None
        else None
    )
    requests_dir = (
        _absolute_path(namespace.requests_dir)
        if namespace.requests_dir is not None
        else None
    )
    trace_files = tuple(
        _absolute_path(path) for path in (namespace.trace_file or ())
    )
    raw_session: str | None = namespace.session
    if raw_session is not None and (not isinstance(raw_session, str) or not raw_session.strip()):
        raise CliUsageError("--session must be a non-empty string")
    session = raw_session.strip() if raw_session is not None else None

    if case_dir is not None:
        if any(item is not None for item in (data_dir, session_file, requests_dir)) or trace_files:
            raise CliUsageError(
                "--case-dir cannot be combined with --data-dir, --session-file, --requests-dir, or --trace-file"
            )
        mode = "case"
    elif session_file is not None or requests_dir is not None:
        if data_dir is not None:
            raise CliUsageError(
                "--data-dir cannot be combined with --session-file or --requests-dir"
            )
        mode = "files"
    else:
        if trace_files:
            raise CliUsageError(
                "--trace-file requires --session-file or --requests-dir"
            )
        if session is None:
            raise CliUsageError(
                "inspect requires --case-dir, --session-file/--requests-dir, or --session ID"
            )
        validate_session_id(session)
        data_dir = data_dir or _absolute_path(Path(".cache/pi-agent"))
        mode = "cli"

    html_out = _absolute_path(namespace.html) if namespace.html is not None else None
    json_out = _absolute_path(namespace.json) if namespace.json is not None else None
    return _InspectOptions(
        mode=mode,
        case_dir=case_dir,
        data_dir=data_dir,
        session_file=session_file,
        requests_dir=requests_dir,
        trace_files=trace_files,
        session=session,
        redact=bool(namespace.redact),
        html_out=html_out,
        json_out=json_out,
    )


async def _inspect_command(
    options: _InspectOptions,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    redaction = EventRedactionPolicy() if options.redact else None
    try:
        loaded: LoadedTrajectoryInspection
        if options.mode == "case":
            assert options.case_dir is not None
            loaded = await load_case_trajectory_inspection(
                options.case_dir,
                session_id=options.session,
                redaction=redaction,
            )
        elif options.mode == "files":
            loaded = await load_files_trajectory_inspection(
                session_file=options.session_file,
                requests_dir=options.requests_dir,
                trace_files=options.trace_files,
                session_id=options.session,
                redaction=redaction,
            )
        else:
            assert options.data_dir is not None and options.session is not None
            loaded = await load_cli_session_inspection(
                options.data_dir,
                options.session,
                redaction=redaction,
            )
    except ConfigurationError as error:
        stderr.write(f"error: {error}\n")
        stderr.flush()
        return EXIT_USAGE
    except (SessionStorageError, SessionReplayError, OSError) as error:
        stderr.write(f"error: {error}\n")
        stderr.flush()
        return EXIT_FAILURE

    try:
        if options.json_out is not None:
            options.json_out.parent.mkdir(parents=True, exist_ok=True)
            serialized_json = (
                json.dumps(loaded.to_dict(), ensure_ascii=False, indent=2, allow_nan=False)
                + "\n"
            )
            options.json_out.write_text(serialized_json, encoding="utf-8", newline="\n")
        if options.html_out is not None:
            options.html_out.parent.mkdir(parents=True, exist_ok=True)
            rendered_html = render_inspection_html(loaded)
            options.html_out.write_text(rendered_html, encoding="utf-8", newline="\n")
    except (OSError, TypeError, ValueError) as error:
        stderr.write(f"error: failed to write inspection artifact: {error}\n")
        stderr.flush()
        return EXIT_FAILURE

    stdout.write(format_inspection_summary(loaded))
    stdout.flush()
    return EXIT_OK


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("agent.yaml"),
        help="explicit YAML path, resolved from the current directory",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="optional explicit dotenv file; no implicit .env search",
    )


def _add_session_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(".cache/pi-agent"),
        help="session data directory (default: ./.cache/pi-agent)",
    )
    parser.add_argument(
        "--session",
        default=None,
        metavar="ID",
        help=(
            "open an existing session ID; omit to create a new one. "
            "IDs match [A-Za-z0-9][A-Za-z0-9_-]{0,63}"
        ),
    )
    parser.add_argument(
        "--profile",
        choices=("assistant", "coding"),
        default="assistant",
        help=(
            "assistant: no tools; coding: coding Profile plus explicitly "
            "configured capabilities (default: assistant)"
        ),
    )


def _absolute_path(value: Path) -> Path:
    return value.expanduser().resolve()


def _is_interactive(services: CliServices, stdout: TextIO) -> bool:
    if services.force_interactive is not None:
        return services.force_interactive
    return sys.stdin.isatty() and stdout.isatty()


def _check_command(
    options: CliOptions,
    stdout: TextIO,
    stderr: TextIO,
    services: CliServices,
) -> int:
    spec: AppConfigSpec | None = None
    provider_catalog = services.provider_catalog or default_provider_catalog()
    capability_catalog = (
        services.capability_catalog or default_capability_catalog()
    )
    try:
        spec = parse_app_config(
            options.config,
            provider_catalog=provider_catalog,
            capability_catalog=capability_catalog,
        )
        validate_profile_choice(options.profile, spec.capabilities, None)
        loaded = load_app_config(
            options.config,
            env_path=options.env_file,
            provider_catalog=provider_catalog,
            capability_catalog=capability_catalog,
        )
    except (ConfigurationError, CliConfigurationError) as error:
        if spec is not None:
            stdout.write(f"provider: {spec.provider.name}\n")
            stdout.write(f"model: {spec.provider.model}\n")
            stdout.write(f"config: {spec.config_path}\n")
            if spec.capabilities:
                names = ", ".join(item.name for item in spec.capabilities)
                stdout.write(f"capabilities: {names}\n")
            stdout.flush()
        stderr.write(f"configuration error: {error}\n")
        stderr.flush()
        return EXIT_USAGE
    except OSError as error:
        stderr.write(f"configuration error: {error}\n")
        stderr.flush()
        return EXIT_USAGE

    stdout.write(format_config_diagnostics(loaded) + "\n")
    stdout.write(f"profile: {options.profile}\n")
    stdout.flush()
    return EXIT_OK


async def _run_command(
    options: CliOptions, console: Console, services: CliServices
) -> int:
    coordinator = services.coordinator or RunCoordinator(console)
    overrides = CliOverrides(
        provider=services.provider,
        tools=services.tools,
        provider_catalog=services.provider_catalog,
        capability_catalog=services.capability_catalog,
    )
    app = await _open_application(
        options, DenyByDefaultApprovalPolicy(), overrides
    )
    answer: str | None = None
    usage: TokenUsage | None = None
    code = EXIT_OK
    try:
        label = "new session" if app.paths.is_new else "existing session"
        console.err(f"{label}: {app.session_id}\n")
        console.err(f"data: {app.data_dir}\n")
        renderer = RunRenderer(console, stream_text=False, show_approval_decisions=True)
        prompt = options.prompt
        if prompt is None:
            raise CliUsageError("run requires a prompt")
        try:
            with _sigint_scope(services, coordinator):
                if await _wait_for_restored_work(app, console, coordinator):
                    raise asyncio.CancelledError
                outcome = await _execute_prompt(
                    app,
                    prompt,
                    console=console,
                    coordinator=coordinator,
                    renderer=renderer,
                    event_buffer=services.event_buffer,
                )
        except asyncio.CancelledError:
            console.err("run cancelled\n")
            code = EXIT_INTERRUPTED
        except AgentError as error:
            console.err(
                "run failed: "
                + redact_secret(f"{type(error).__name__}: {error}", app.secret)
                + "\n"
            )
            code = EXIT_FAILURE
        except Exception as error:  # defensive: never print a partial answer
            console.err(f"run failed: {type(error).__name__}\n")
            code = EXIT_FAILURE
        else:
            answer = outcome.result.message.content
            usage = outcome.result.usage
            renderer.finalize(outcome.result, outcome.dropped_events)
    finally:
        console.begin_closing()
        try:
            await app.close()
        except asyncio.CancelledError:
            raise
        except CliError as error:
            console.err(f"error: {error}\n")
            if code == EXIT_OK:
                code = EXIT_FAILURE

    if code == EXIT_OK and answer is not None:
        console.out(answer + "\n")
    if usage is not None:
        console.err(_usage_line(usage) + "\n")
    return code


async def _chat_command(
    options: CliOptions, console: Console, services: CliServices
) -> int:
    coordinator = services.coordinator or RunCoordinator(console)
    overrides = CliOverrides(
        provider=services.provider,
        tools=services.tools,
        provider_catalog=services.provider_catalog,
        capability_catalog=services.capability_catalog,
    )
    app = await _open_application(
        options, ConsoleApprovalPolicy(console), overrides
    )
    code = EXIT_OK
    try:
        label = "new session" if app.paths.is_new else "existing session"
        console.err(f"{label}: {app.session_id}\n")
        console.err(f"data: {app.data_dir}\n")
        console.err("Type /help for commands, /exit to close.\n")
        with _sigint_scope(services, coordinator):
            await _wait_for_restored_work(app, console, coordinator, show_answers=True)
        while not console.exit_requested:
            try:
                line = await console.read_line("you> ")
            except EOFError:
                break
            except KeyboardInterrupt:
                console.err("\n")
                continue

            prompt = line.strip()
            if not prompt:
                continue
            if prompt.startswith("/"):
                if prompt in ("/exit", "/quit"):
                    break
                if prompt == "/help":
                    console.err(_CHAT_HELP)
                    continue
                if prompt == "/usage":
                    _print_session_usage(console, app)
                    continue
                console.err("Unknown command. Use /help, /usage, or /exit.\n")
                continue

            renderer = RunRenderer(console, stream_text=True)
            try:
                with _sigint_scope(services, coordinator):
                    outcome = await _execute_prompt(
                        app,
                        prompt,
                        console=console,
                        coordinator=coordinator,
                        renderer=renderer,
                        event_buffer=services.event_buffer,
                    )
            except asyncio.CancelledError:
                console.end_answer()
                console.err("Run cancelled.\n")
                continue
            except (SessionStorageError, SessionReplayError, CliStorageError) as error:
                console.end_answer()
                console.err(
                    "session storage failed: "
                    + redact_secret(f"{type(error).__name__}: {error}", app.secret)
                    + "\n"
                )
                code = EXIT_FAILURE
                break
            except AgentError as error:
                console.end_answer()
                console.err(
                    "run failed: "
                    + redact_secret(
                        f"{type(error).__name__}: {error}", app.secret
                    )
                    + "\n"
                )
                continue
            except Exception as error:
                console.end_answer()
                console.err(f"run failed: {type(error).__name__}\n")
                continue

            renderer.finalize(outcome.result, outcome.dropped_events)
            if outcome.result.usage is not None:
                console.err(_usage_line(outcome.result.usage) + "\n")
    finally:
        console.begin_closing()
        try:
            await app.close()
        except asyncio.CancelledError:
            raise
        except CliError as error:
            console.err(f"error: {error}\n")
            code = EXIT_FAILURE
    return code


async def _wait_for_restored_work(
    app: OpenedApplication,
    console: Console,
    coordinator: RunCoordinator,
    *,
    show_answers: bool = False,
) -> bool:
    """Let existing durable work own the terminal before accepting new input."""
    events = app.recovery_events
    if events is None:
        return False
    console.info("[recovery] completing queued work before accepting input")
    coordinator.begin()
    coordinator.bind(app.session)
    console.begin_run()
    try:
        try:
            await app.session.wait_until_idle()
        except BaseException:
            await app.session.abort()
            raise
    finally:
        await events.aclose(discard_pending=False)
        await coordinator.unbind(app.session)
        console.end_run()
    fatal = False
    cancelled = False
    async for event in events:
        if event.kind == "run_failed":
            category = event.payload.get("error_category")
            console.info(f"[recovery] run failed: {event.payload.get('error')}")
            fatal = fatal or category == "storage"
        elif event.kind == "run_cancelled":
            cancelled = True
            console.info("[recovery] Run cancelled.")
        elif show_answers and event.payload.get("role") == "assistant":
            content = event.payload.get("content")
            if isinstance(content, str) and content:
                console.out("assistant> " + content + "\n")
    if events.dropped_count:
        console.report_event_gap(events.dropped_count)
        snapshot = await app.session.snapshot()
        if show_answers and snapshot.messages:
            message = snapshot.messages[-1]
            if message.role == "assistant":
                console.out("assistant> " + message.content + "\n")
    app.recovery_events = None
    if fatal:
        raise CliStorageError("storage failed while restoring queued work")
    return cancelled


async def _open_application(
    options: CliOptions,
    approval_policy: ApprovalPolicy,
    overrides: CliOverrides,
) -> OpenedApplication:
    try:
        return await open_application(
            options,
            approval_policy=approval_policy,
            overrides=overrides,
        )
    except CliError:
        raise
    except ConfigurationError as error:
        raise CliConfigurationError(str(error)) from error
    except (SessionReplayError, SessionStorageError, RuntimeCloseError) as error:
        raise CliStorageError(f"session storage failed: {error}") from error
    except RuntimeBuildError as error:
        raise CliStorageError(f"runtime assembly failed: {error}") from error
    except AgentError as error:
        raise CliStorageError(f"runtime initialization failed: {error}") from error
    except OSError as error:
        raise CliStorageError(f"filesystem operation failed: {error}") from error
    except Exception as error:
        raise CliStorageError(
            f"initialization failed ({type(error).__name__})"
        ) from error


async def _execute_prompt(
    app: OpenedApplication,
    prompt: str,
    *,
    console: Console,
    coordinator: RunCoordinator,
    renderer: RunRenderer,
    event_buffer: int,
) -> RunOutcome:
    coordinator.begin()
    handle = await app.session.submit(prompt, max_buffer=event_buffer)
    coordinator.bind(handle)
    console.begin_run()
    consumer = asyncio.create_task(
        _consume_events(handle, renderer, console),
        name=f"cli-events:{handle.run_id}",
    )
    try:
        result = await handle.result()
    except BaseException:
        await _abort_handle(handle, console)
        raise
    finally:
        try:
            await consumer
        except asyncio.CancelledError:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        await handle.events().aclose()
        await coordinator.unbind(handle)
        console.end_run()
    return RunOutcome(
        result=result,
        dropped_events=handle.events().dropped_count,
        streamed_text=renderer.streamed_text,
    )


async def _consume_events(
    handle: RunHandle, renderer: RunRenderer, console: Console
) -> None:
    subscription = handle.events()
    try:
        async for event in subscription:
            try:
                renderer.render(event)
            except Exception as error:
                console.report_display_error(error)
                await subscription.aclose()
                break
    except asyncio.CancelledError:
        raise
    except Exception as error:
        console.report_display_error(error)


async def _abort_handle(handle: RunHandle, console: Console) -> None:
    try:
        await handle.abort()
    except asyncio.CancelledError:
        raise
    except Exception as error:
        console.err(f"[cancel] abort failed: {type(error).__name__}\n")


class RunCoordinator:
    """Route one process-level cancel request to the active RunHandle."""

    def __init__(self, console: Console) -> None:
        self._console = console
        self._handle: RunHandle | RuntimeSession | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cancel_requested = False
        self._cancel_pending = False
        self._abort_tasks: set[asyncio.Task[None]] = set()

    def begin(self) -> None:
        self._cancel_requested = False
        self._cancel_pending = False
        self._console.reset_cancel()

    def bind(self, handle: RunHandle | RuntimeSession) -> None:
        self._handle = handle
        self._loop = asyncio.get_running_loop()
        if self._cancel_pending:
            self._cancel_pending = False
            self._schedule_abort()

    async def unbind(self, handle: RunHandle | RuntimeSession) -> None:
        if self._handle is handle:
            self._handle = None
            self._loop = None
        tasks = tuple(self._abort_tasks)
        self._abort_tasks.clear()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def request_cancel(self) -> None:
        if self._cancel_requested:
            return
        self._cancel_requested = True
        self._console.cancel_requested.set()
        handle = self._handle
        loop = self._loop
        if handle is None or loop is None or loop.is_closed():
            self._cancel_pending = True
            return
        try:
            loop.call_soon_threadsafe(self._schedule_abort)
        except RuntimeError:
            return

    def _schedule_abort(self) -> None:
        handle = self._handle
        if handle is None:
            return
        task = asyncio.create_task(self._abort(handle))
        self._abort_tasks.add(task)
        task.add_done_callback(self._abort_tasks.discard)

    async def _abort(self, handle: RunHandle | RuntimeSession) -> None:
        try:
            await handle.abort()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._console.err(
                f"[cancel] abort failed: {type(error).__name__}\n"
            )


@contextmanager
def _sigint_scope(
    services: CliServices, coordinator: RunCoordinator
) -> Iterator[None]:
    """Route Ctrl+C to the active run without assuming add_signal_handler."""
    if not services.install_signal_handlers:
        yield
        return
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    try:
        previous = signal.getsignal(signal.SIGINT)
    except (ValueError, OSError):
        yield
        return

    def handler(signum: int, frame: FrameType | None) -> None:
        del signum, frame
        coordinator.request_cancel()

    try:
        signal.signal(signal.SIGINT, handler)
    except (ValueError, OSError):
        yield
        return
    try:
        yield
    finally:
        try:
            signal.signal(signal.SIGINT, previous)
        except (ValueError, OSError):
            pass


def _usage_line(usage: TokenUsage) -> str:
    suffix = ""
    if usage.cached_input_tokens is not None:
        suffix = f" cached={usage.cached_input_tokens}"
    return (
        f"[usage] input={usage.input_tokens} output={usage.output_tokens} "
        f"total={usage.total_tokens}{suffix}"
    )


def _print_session_usage(console: Console, app: OpenedApplication) -> None:
    summary = app.session.usage
    if summary.usage is None:
        console.info("[usage] no model requests in this session")
        return
    console.info(_usage_line(summary.usage))
    if summary.estimated_cost_usd is not None:
        console.info(f"[usage] estimated cost: ${summary.estimated_cost_usd}")
    if summary.unpriced_requests:
        console.info(
            f"[usage] {summary.unpriced_requests} request(s) had no configured price"
        )
