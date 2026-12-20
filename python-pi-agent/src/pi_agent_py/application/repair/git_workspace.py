"""Single-owner Git fixture for offline repair. Never opens a user's checkout."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from ...domain import (
    WorkspaceReadLimits,
    WorkspaceReadRequest,
    WorkspaceReadResult,
    WorkspaceMutationResult,
    WorkspaceWriteRequest,
    WorkspaceEditRequest,
)
from ...errors import WorkspaceFileError
from ...tools.workspace._file_ops import OperationError, prepare_mutation
from ...tools.workspace.sandbox_backend import project_workspace_text
from ..evaluation.docker import run_command


async def _git(root: Path, *args: str, stdin: bytes | None = None) -> str:
    # Do not inherit GIT_DIR, index overrides, hooks, credentials or global filters.
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATHEXT", "COMSPEC"}
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_DATE="2000-01-01T00:00:00+0000",
        GIT_COMMITTER_DATE="2000-01-01T00:00:00+0000",
    )
    command = (
        "git",
        "-C",
        str(root),
        "-c",
        "core.autocrlf=false",
        "-c",
        "core.filemode=false",
        "-c",
        "user.name=Offline",
        "-c",
        "user.email=offline@example.invalid",
        *args,
    )
    result = await run_command(command, 15, stdin=stdin, env=env)
    if result.code or result.truncated:
        raise RuntimeError(
            f"fixture git {args[0]} failed or truncated (exit {result.code})"
        )
    return result.stdout


@dataclass(frozen=True, slots=True)
class ParserWorkspace:
    """Trusted temporary fixture only. One existing file, no shell or create tool."""

    root: Path
    base_commit: str
    limits: WorkspaceReadLimits = WorkspaceReadLimits(max_file_bytes=65536)

    def _read(self, name: str) -> bytes:
        if name != "parser.py":
            raise WorkspaceFileError("permission_denied")
        path = self.root / name
        if path.is_symlink():
            raise WorkspaceFileError("symlink_denied")
        if not path.is_file() or path.stat().st_nlink != 1:
            raise WorkspaceFileError("not_file")
        with path.open("rb") as source:
            data = source.read(self.limits.max_file_bytes + 1)
        if len(data) > self.limits.max_file_bytes:
            raise WorkspaceFileError("too_large")
        return data

    async def read_text(self, request: WorkspaceReadRequest) -> WorkspaceReadResult:
        try:
            return project_workspace_text(
                request, self._read(request.path), self.limits
            )
        except OSError as exc:
            raise WorkspaceFileError("unavailable") from exc

    async def write_text(
        self, request: WorkspaceWriteRequest
    ) -> WorkspaceMutationResult:
        raise WorkspaceFileError("permission_denied")

    async def edit_text(self, request: WorkspaceEditRequest) -> WorkspaceMutationResult:
        # No await between version check and atomic replace in this single-owner fixture.
        if not request.expected_version:
            raise WorkspaceFileError("conflict")
        try:
            updated, meta = prepare_mutation(
                "edit",
                request.path,
                self._read(request.path),
                request.new_text,
                request.old_text,
                request.expected_version,
                self.limits.max_file_bytes,
                8192,
            )
            pending = self.root / ".parser.pending"
            with pending.open("xb") as output:
                output.write(updated)
            pending.replace(self.root / "parser.py")
        except OperationError as exc:
            raise WorkspaceFileError(exc.code) from exc
        except OSError as exc:
            raise WorkspaceFileError("unavailable") from exc
        return WorkspaceMutationResult(
            request.path,
            str(meta["version"]),
            len(updated),
            False,
            str(meta["diff"]),
            bool(meta["diff_truncated"]),
        )

    async def export_patch(self) -> str:
        return await _git(
            self.root,
            "diff",
            "--binary",
            "--no-ext-diff",
            "--no-textconv",
            self.base_commit,
            "--",
            "parser.py",
        )

    async def check_patch(self, patch: bytes) -> None:
        """Check applicability against the unchanged index, without changing any files."""
        await _git(self.root, "apply", "--cached", "--check", "-", stdin=patch)


@asynccontextmanager
async def temporary_parser_repo() -> AsyncIterator[ParserWorkspace]:
    """Create the same base commit on every run, then release all files on exit."""
    with TemporaryDirectory(prefix="repair-") as tmp:
        root = Path(tmp)
        await _git(root, "init", "--quiet", "--template=", "--object-format=sha1")
        (root / "parser.py").write_bytes(
            b"def normalize(value):\n    return value.strip()\n"
        )
        await _git(root, "add", "--", "parser.py")
        await _git(root, "commit", "--quiet", "-m", "fixture: initial parser")
        base = (await _git(root, "rev-parse", "HEAD")).strip()
        yield ParserWorkspace(root, base)
