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
from .contracts import PARSER_V1, AcceptanceProfile


class GitCommandError(OSError):
    """Safe Git diagnostics without repository paths, argv or command output."""

    def __init__(self, command: str, exit_code: int, *, truncated: bool = False):
        self.command = command
        self.exit_code = exit_code
        self.truncated = truncated
        super().__init__(
            f"git {command} failed (exit {exit_code}, truncated={truncated})"
        )


class PatchApplyError(GitCommandError):
    """Git rejected the patch during preflight or indexed application."""


def minimal_environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC"}
    }


async def _git(root: Path, *args: str, stdin: bytes | None = None) -> str:
    # Do not inherit GIT_DIR, index overrides, hooks, credentials or global filters.
    env = minimal_environment()
    env.update(TEMP=str(root), TMP=str(root), TMPDIR=str(root))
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
        if (
            args[0] == "apply"
            and ("--check" in args or "--index" in args)
            and (
                result.code == 1
                or (
                    "--index" in args
                    and result.code == 128
                    and any(
                        label in result.stderr
                        for label in (
                            "corrupt patch",
                            "No valid patches",
                            "unrecognized input",
                            "patch fragment without header",
                            "invalid path",
                            "patch with only garbage",
                        )
                    )
                )
            )
            and not result.truncated
        ):
            raise PatchApplyError(args[0], result.code)
        raise GitCommandError(args[0], result.code, truncated=result.truncated)
    return result.stdout


@dataclass(frozen=True, slots=True)
class ParserWorkspace:
    """Trusted, single-owner fixture. Tests are optionally visible, always immutable."""

    root: Path
    base_commit: str
    limits: WorkspaceReadLimits = WorkspaceReadLimits(max_file_bytes=65536)
    multi_file: bool = False
    expose_tests: bool = True

    @property
    def source(self) -> str:
        return "src/parser.py" if self.multi_file else "parser.py"

    @property
    def suite(self) -> tuple[str, ...]:
        return PARSER_V1.files if self.multi_file else ()

    async def snapshot(
        self, root: Path, patch: str = "", *, profile: AcceptanceProfile | None = None
    ) -> None:
        """Materialize committed files, never a copy of the builder's working tree."""
        await _git(root, "init", "--quiet", "--template=")
        files = profile.files if profile is not None else self.suite
        for name in (self.source, *files):
            dest = root / name
            dest.parent.mkdir(exist_ok=True)
            data = await _git(self.root, "show", f"{self.base_commit}:{name}")
            dest.write_bytes(data.encode("utf-8"))
        if patch:
            patch_bytes = patch.encode("utf-8")
            await _git(
                root, "apply", "--check", "--whitespace=nowarn", "-", stdin=patch_bytes
            )
            await _git(root, "apply", "--whitespace=nowarn", "-", stdin=patch_bytes)

    def _read(self, name: str) -> bytes:
        if name != self.source and not (self.expose_tests and name in self.suite):
            raise WorkspaceFileError("permission_denied")
        path = self.root / name
        if path.is_symlink() or path.parent.resolve() != path.parent.absolute():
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
        if request.path != self.source:
            raise WorkspaceFileError("permission_denied")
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
            pending.replace(self.root / self.source)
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
            ".",
        )

    async def check_patch(self, patch: bytes) -> None:
        """Check applicability against the unchanged index, without changing any files."""
        await _git(self.root, "apply", "--cached", "--check", "-", stdin=patch)


@asynccontextmanager
async def temporary_parser_repo(
    *, multi_file: bool = False, expose_tests: bool = True
) -> AsyncIterator[ParserWorkspace]:
    """Create the same base commit on every run, then release all files on exit."""
    with TemporaryDirectory(prefix="repair-") as tmp:
        root = Path(tmp).resolve()
        await _git(root, "init", "--quiet", "--template=", "--object-format=sha1")
        if multi_file:
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "tests/test_parser.py").write_bytes(
                b"import unittest\nfrom parser import normalize\n\n"
                b"class ParserTests(unittest.TestCase):\n"
                b"    def test_none_input(self):\n"
                b"        self.assertEqual(normalize(None), '')\n"
            )
            (root / "tests/test_regression.py").write_bytes(
                b"import unittest\nfrom parser import normalize\n\n"
                b"class RegressionTests(unittest.TestCase):\n"
                b"    def test_strip(self):\n"
                b"        self.assertEqual(normalize(' abc '), 'abc')\n"
                b"    def test_empty(self):\n"
                b"        self.assertEqual(normalize(''), '')\n"
            )
        (root / ("src/parser.py" if multi_file else "parser.py")).write_bytes(
            b"def normalize(value):\n    return value.strip()\n"
        )
        await _git(root, "add", "--", ".")
        await _git(root, "commit", "--quiet", "-m", "fixture: initial parser")
        base = (await _git(root, "rev-parse", "HEAD")).strip()
        yield ParserWorkspace(
            root, base, multi_file=multi_file, expose_tests=expose_tests
        )
