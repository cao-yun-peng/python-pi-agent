"""CLI session identity, file paths, and process-scoped sidecar locking.

The CLI uses one JSONL file per session under ``<data-dir>/sessions``. It never
changes the core session-ID contract; the stricter pattern is a CLI boundary
rule that keeps user input from escaping the selected data directory.

A sidecar ``<id>.lock`` file is created with ``O_CREAT | O_EXCL``. This is an
advisory CLI protocol, not a general multi-writer guarantee for JSONL. A hard
process termination can leave a lock behind; the CLI reports it and never
deletes it based on PID or age, because those heuristics are unsafe.
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .errors import CliStorageError, CliUsageError

_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_MAX_NEW_ID_ATTEMPTS = 128


def validate_session_id(value: str) -> str:
    """Return a CLI-safe session ID or raise a usage error."""
    if not isinstance(value, str) or _SESSION_ID.fullmatch(value) is None:
        raise CliUsageError(
            "session id must match [A-Za-z0-9][A-Za-z0-9_-]{0,63}"
        )
    return value


@dataclass(frozen=True, slots=True)
class SessionPaths:
    """Resolved, contained paths for one CLI session."""

    session_id: str
    data_dir: Path
    sessions_dir: Path
    session_file: Path
    lock_file: Path
    is_new: bool


def prepare_session_paths(
    data_dir: Path, requested_session_id: str | None
) -> SessionPaths:
    """Resolve the data directory and choose a contained session file."""
    try:
        absolute_data_dir = data_dir.expanduser().resolve()
        sessions_dir = (absolute_data_dir / "sessions").resolve()
        sessions_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise CliStorageError(
            f"cannot prepare data directory: {data_dir}"
        ) from error
    if not sessions_dir.is_dir():
        raise CliStorageError(f"session path is not a directory: {sessions_dir}")

    if requested_session_id is None:
        session_id = _unique_new_session_id(sessions_dir)
        is_new = True
    else:
        session_id = validate_session_id(requested_session_id)
        is_new = False

    session_file = sessions_dir / f"{session_id}.jsonl"
    lock_file = sessions_dir / f"{session_id}.lock"
    if session_file.parent != sessions_dir or lock_file.parent != sessions_dir:
        raise CliUsageError("session path must stay inside the data directory")
    return SessionPaths(
        session_id=session_id,
        data_dir=absolute_data_dir,
        sessions_dir=sessions_dir,
        session_file=session_file,
        lock_file=lock_file,
        is_new=is_new,
    )


def _unique_new_session_id(sessions_dir: Path) -> str:
    for _ in range(_MAX_NEW_ID_ATTEMPTS):
        candidate = uuid.uuid4().hex
        if not (sessions_dir / f"{candidate}.jsonl").exists() and not (
            sessions_dir / f"{candidate}.lock"
        ).exists():
            return candidate
    raise CliStorageError("could not allocate a unique session id")


def create_new_session_file(paths: SessionPaths) -> None:
    """Create an empty JSONL file without ever truncating an existing one."""
    try:
        descriptor = os.open(
            paths.session_file,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
    except FileExistsError as error:
        raise CliUsageError(
            f"session {paths.session_id!r} already exists; omit --session to "
            "create a new session"
        ) from error
    except OSError as error:
        raise CliStorageError(
            f"cannot create session file: {paths.session_file}"
        ) from error
    os.close(descriptor)


def require_existing_session_file(paths: SessionPaths) -> None:
    """Fail explicitly when an explicitly selected session does not exist."""
    try:
        if not paths.session_file.is_file():
            raise CliUsageError(
                f"session {paths.session_id!r} does not exist: "
                f"{paths.session_file}"
            )
        resolved = paths.session_file.resolve()
    except OSError as error:
        raise CliStorageError(
            f"cannot inspect session file: {paths.session_file}"
        ) from error
    if resolved.parent != paths.sessions_dir:
        raise CliStorageError("session file resolved outside the data directory")


class SessionFileLock:
    """Exclusive CLI ownership of one session, implemented with a sidecar file."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._owned = False

    @property
    def path(self) -> Path:
        return self._path

    @property
    def owned(self) -> bool:
        return self._owned

    def acquire(self) -> None:
        if self._owned:
            raise RuntimeError("session lock is already owned by this instance")
        try:
            descriptor = os.open(
                self._path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
        except FileExistsError as error:
            raise CliStorageError(
                "session is already in use by another CLI process "
                f"(lock file: {self._path}). If no CLI is running, confirm "
                "that process exited and delete the lock file manually; the "
                "CLI never removes a lock based on PID or age."
            ) from error
        except OSError as error:
            raise CliStorageError(
                f"cannot acquire session lock: {self._path}"
            ) from error

        self._owned = True
        try:
            payload = (
                f"pid={os.getpid()}\n"
                f"started_at={datetime.now(timezone.utc).isoformat(timespec='seconds')}\n"
            )
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as error:
            self._owned = False
            try:
                self._path.unlink(missing_ok=True)
            except OSError:
                pass
            raise CliStorageError(
                f"cannot write session lock: {self._path}"
            ) from error

    def release(self) -> None:
        if not self._owned:
            return
        self._owned = False
        try:
            self._path.unlink(missing_ok=True)
        except OSError as error:
            raise CliStorageError(
                f"cannot release session lock: {self._path}"
            ) from error