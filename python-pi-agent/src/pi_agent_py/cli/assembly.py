"""Application assembly for the CLI: config -> Profile -> Store -> Runtime.

The CLI imports only the stable application surface. It does not read runtime
private fields, commit durable messages itself, schedule tools, or create a
second loop. Session files and sidecar locks are CLI-owned resources around the
existing JSONL store and Runtime lifecycle.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from ..api import (
    AgentProfile,
    AgentRuntime,
    AgentRuntimeBuilder,
    ApprovalPolicy,
    CapabilityCatalog,
    EventFilter,
    EventSubscription,
    JsonlSessionStore,
    ModelProvider,
    ProviderCatalog,
    RuntimeSession,
    Tool,
    coding_profile,
    default_capability_catalog,
    default_provider_catalog,
    load_app_config,
    parse_app_config,
)
from .errors import CliConfigurationError, CliStorageError
from .sessions import (
    SessionFileLock,
    SessionPaths,
    create_new_session_file,
    prepare_session_paths,
    require_existing_session_file,
)

ProfileName = Literal["assistant", "coding"]
CommandName = Literal["check", "chat", "run"]


@dataclass(frozen=True, slots=True)
class CliOptions:
    """Typed command options parsed once at the CLI boundary."""

    command: CommandName
    config: Path
    env_file: Path | None
    data_dir: Path
    session: str | None
    profile: ProfileName
    prompt: str | None = None


@dataclass(frozen=True, slots=True)
class CliOverrides:
    """Explicit offline/embedding seam; never used by the installed command."""

    provider: ModelProvider | None = None
    tools: tuple[Tool, ...] | None = None
    provider_catalog: ProviderCatalog | None = None
    capability_catalog: CapabilityCatalog | None = None


@dataclass(slots=True)
class OpenedApplication:
    """One leased Session plus the CLI-owned lock and Runtime resources."""

    session_id: str
    data_dir: Path
    paths: SessionPaths
    runtime: AgentRuntime
    session: RuntimeSession
    lock: SessionFileLock
    secret: str | None = None
    recovery_events: EventSubscription | None = None
    _closed: bool = field(default=False, repr=False)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        failures: list[tuple[str, BaseException]] = []
        if self.recovery_events is not None:
            await self.recovery_events.aclose()
        try:
            await self.session.close()
        except asyncio.CancelledError as error:
            failures.append(("session", error))
        except BaseException as error:
            failures.append(("session", error))
        try:
            await self.runtime.aclose()
        except asyncio.CancelledError as error:
            failures.append(("runtime", error))
        except BaseException as error:
            failures.append(("runtime", error))
        try:
            self.lock.release()
        except asyncio.CancelledError as error:
            failures.append(("lock", error))
        except BaseException as error:
            failures.append(("lock", error))

        cancelled = next(
            (
                error
                for _, error in failures
                if isinstance(error, asyncio.CancelledError)
            ),
            None,
        )
        if cancelled is not None:
            raise cancelled
        if failures:
            detail = "; ".join(
                f"{stage}: {type(error).__name__}: {error}"
                for stage, error in failures
            )
            raise CliStorageError(f"CLI close failed ({detail})")


def validate_profile_choice(
    name: ProfileName,
    capabilities: tuple[object, ...],
    tools: tuple[Tool, ...] | None,
) -> AgentProfile:
    """Select the product profile without silently enabling or dropping tools."""
    if name == "assistant":
        if capabilities:
            names = ", ".join(
                str(getattr(item, "name", type(item).__name__))
                for item in capabilities
            )
            raise CliConfigurationError(
                "configuration selects capabilities "
                f"({names}); the assistant profile has no tools. "
                "Use --profile coding to load them explicitly."
            )
        if tools:
            raise CliConfigurationError(
                "the assistant profile has no tools; use --profile coding "
                "for an explicit tool list"
            )
        return AgentProfile(name="assistant")
    return coding_profile()


def redact_secret(text: str, secret: str | None) -> str:
    """Remove a known configured credential from a user-facing diagnostic."""
    if secret:
        text = text.replace(secret, "********")
    return " ".join(text.split())


async def open_application(
    options: CliOptions,
    *,
    approval_policy: ApprovalPolicy,
    overrides: CliOverrides = CliOverrides(),
) -> OpenedApplication:
    """Acquire the lock, assemble the Runtime, and open the Session lease."""
    paths = prepare_session_paths(options.data_dir, options.session)
    lock = SessionFileLock(paths.lock_file)
    lock.acquire()

    runtime: AgentRuntime | None = None
    session: RuntimeSession | None = None
    recovery_events: EventSubscription | None = None
    provider_catalog = overrides.provider_catalog or default_provider_catalog()
    capability_catalog = (
        overrides.capability_catalog or default_capability_catalog()
    )
    try:
        if not paths.is_new:
            require_existing_session_file(paths)

        spec = parse_app_config(
            options.config,
            provider_catalog=provider_catalog,
            capability_catalog=capability_catalog,
        )
        profile = validate_profile_choice(
            options.profile, spec.capabilities, overrides.tools
        )

        secret: str | None = None
        if overrides.provider is None:
            loaded = load_app_config(
                options.config,
                env_path=options.env_file,
                provider_catalog=provider_catalog,
                capability_catalog=capability_catalog,
            )
            secret = _configured_secret(loaded.provider_config)
            builder = AgentRuntimeBuilder.from_loaded_config(
                loaded,
                provider_catalog=provider_catalog,
                capability_catalog=capability_catalog,
            )
        else:
            if spec.capabilities:
                names = ", ".join(item.name for item in spec.capabilities)
                raise CliConfigurationError(
                    "an injected provider cannot be combined with configured "
                    f"capabilities ({names}); pass explicit tools through the "
                    "embedding override instead"
                )
            builder = AgentRuntimeBuilder().with_provider(overrides.provider)
            if overrides.tools is not None:
                builder.with_tools(overrides.tools)

        builder.with_profile(profile)
        store = JsonlSessionStore(paths.session_file)
        snapshot = await store.load(paths.session_id) if not paths.is_new else None
        builder.with_session_store(store)
        builder.with_approval_policy(approval_policy)
        runtime = await builder.build()

        if paths.is_new:
            create_new_session_file(paths)
        if snapshot is not None and snapshot.pending_controls:
            # Subscribe before open_session can launch restored background work.
            recovery_events = runtime.event_hub.subscribe(EventFilter(
                session_id=paths.session_id,
                kinds=frozenset({"message_committed", "run_failed", "run_cancelled"}),
            ))
        session = await runtime.open_session(paths.session_id)
        return OpenedApplication(
            session_id=paths.session_id,
            data_dir=paths.data_dir,
            paths=paths,
            runtime=runtime,
            session=session,
            lock=lock,
            secret=secret,
            recovery_events=recovery_events,
        )
    except BaseException as error:
        if recovery_events is not None:
            await recovery_events.aclose()
        failures = await _rollback(session, runtime, lock)
        for failure in failures:
            error.add_note(
                f"rollback {type(failure).__name__}: {failure}"
            )
        raise


async def _rollback(
    session: RuntimeSession | None,
    runtime: AgentRuntime | None,
    lock: SessionFileLock,
) -> list[BaseException]:
    failures: list[BaseException] = []
    if session is not None:
        try:
            await session.close()
        except BaseException as error:
            failures.append(error)
    if runtime is not None:
        try:
            await runtime.aclose()
        except BaseException as error:
            failures.append(error)
    try:
        lock.release()
    except BaseException as error:
        failures.append(error)
    return failures


def _configured_secret(provider_config: object) -> str | None:
    for name in ("api_key", "bearer_token"):
        value = getattr(provider_config, name, None)
        if isinstance(value, str) and value:
            return value
    return None
