"""SWE-bench task model and isolated Docker task environment."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from pathlib import PurePosixPath
from typing import Literal, Protocol, runtime_checkable
from uuid import uuid4

from ...domain import (
    ShellCollectedOutput,
    ShellExecRequest,
    ShellExecSpec,
    ShellRunResult,
    ShellSandboxInfo,
)
from ...errors import SandboxUnavailableError
from ...ports import ShellExecutor


async def join_cleanup(task: asyncio.Task[None]) -> None:
    """Join owned cleanup even if its caller receives repeated cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError()


# Executed by the image's python3, outside the untrusted shell's process group.
COMMAND_SUPERVISOR = r'''
import json, os, selectors, signal, subprocess, sys, time
args = json.loads(sys.argv[1])
deadline = time.monotonic() + args['timeout_seconds']
environment = dict(os.environ, PI_AGENT_EXECUTION_DEADLINE=str(deadline))
process = subprocess.Popen(['/bin/bash', '-lc', args['command']],
    start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment)
selector = selectors.DefaultSelector()
buffers = {'stdout': bytearray(), 'stderr': bytearray()}
truncated = {'stdout': False, 'stderr': False}
limit = 65536
for name, stream in (('stdout', process.stdout), ('stderr', process.stderr)):
    os.set_blocking(stream.fileno(), False)
    selector.register(stream, selectors.EVENT_READ, name)
timed_out, cleanup_complete = False, True
kill_at = None
drain_until = None
def stop(sig):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass
try:
    while True:
        now = time.monotonic()
        if not timed_out and now >= deadline:
            timed_out = True
            stop(signal.SIGTERM)
            kill_at = now + 0.5
        if kill_at is not None and now >= kill_at:
            stop(signal.SIGKILL)
            kill_at = None
            drain_until = now + 2
        for key, _ in selector.select(0.05):
            data = os.read(key.fileobj.fileno(), 65536)
            if not data:
                selector.unregister(key.fileobj)
                key.fileobj.close()
                continue
            output = buffers[key.data]
            output.extend(data)
            if len(output) > limit:
                del output[:-limit]
                truncated[key.data] = True
        if process.poll() is not None and not selector.get_map():
            break
        if drain_until is not None and time.monotonic() >= drain_until:
            cleanup_complete = False
            break
finally:
    stop(signal.SIGKILL)
    for key in list(selector.get_map().values()):
        key.fileobj.close()
    selector.close()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        cleanup_complete = False
print(json.dumps({'exit_code': process.returncode, 'timed_out': timed_out,
    'cleanup_complete': cleanup_complete,
    'stdout': bytes(buffers['stdout']).decode('utf-8', errors='replace'),
    'stderr': bytes(buffers['stderr']).decode('utf-8', errors='replace'),
    'stdout_truncated': truncated['stdout'], 'stderr_truncated': truncated['stderr']}), flush=True)
'''


def default_swebench_image(instance_id: str) -> str:
    """Derive standard SWE-bench x86_64 Docker image name when dataset omits it."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+-[0-9]+", instance_id):
        raise ValueError("invalid SWE-bench instance_id")
    compat = instance_id.replace("__", "_1776_")
    return f"docker.io/swebench/sweb.eval.x86_64.{compat}:latest".lower()


@dataclass(frozen=True)
class CodingTask:
    instance_id: str
    repo: str
    base_commit: str
    problem_statement: str
    image: str

    def __post_init__(self) -> None:
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", self.instance_id)
                or self.instance_id.endswith(".")):
            raise ValueError("invalid instance_id")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repo):
            raise ValueError("invalid repository")
        if not re.fullmatch(r"[a-f0-9]{40}", self.base_commit):
            raise ValueError("base_commit must be a full commit hash")
        if not self.problem_statement.strip():
            raise ValueError("problem_statement is required")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@-]*", self.image):
            raise ValueError("invalid Docker image reference")

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> CodingTask:
        """Allowlist task inputs; gold/test patches never enter this value."""
        required = ("instance_id", "repo", "base_commit", "problem_statement")
        values = [row.get(name) for name in required]
        if any(not isinstance(value, str) for value in values):
            raise ValueError("task fields must be strings")
        instance_id, repo, base_commit, problem_statement = (str(v) for v in values)
        raw_image = row.get("image") or row.get("image_name") or row.get("docker_image")
        image = str(raw_image) if isinstance(raw_image, str) and raw_image else default_swebench_image(instance_id)
        return cls(instance_id, repo, base_commit, problem_statement, image)


class TaskEnvironment(ShellExecutor, Protocol):
    """Own one task filesystem; shell commands share files, not shell state."""

    async def start(self, task: CodingTask) -> str: ...
    async def export_patch(self) -> str: ...
    async def close(self) -> None: ...


@runtime_checkable
class TaskEnvironmentHealth(Protocol):
    def ensure_available(self) -> None: ...


@runtime_checkable
class PatchRestorableEnvironment(Protocol):
    async def restore_patch(self, patch: str) -> None: ...


@dataclass(frozen=True)
class CommandResult:
    code: int
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False


class CommandRunner(Protocol):
    async def __call__(
        self, argv: tuple[str, ...], timeout: float, *, stdin: bytes | None = None
    ) -> CommandResult: ...


async def run_command(
    argv: tuple[str, ...], timeout: float, *, stdin: bytes | None = None,
    env: Mapping[str, str] | None = None,
) -> CommandResult:
    """Bound memory while draining both streams; kill and reap on interruption."""
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        )
    except OSError as error:
        raise SandboxUnavailableError("evaluation command could not start") from error

    async def read(stream: asyncio.StreamReader | None) -> tuple[str, bool]:
        assert stream is not None
        data = bytearray()
        truncated = False
        while block := await stream.read(65536):
            remaining = max(0, 5_000_000 - len(data))
            data.extend(block[:remaining])
            truncated |= len(block) > remaining
        return data.decode("utf-8", errors="replace"), truncated

    try:
        async with asyncio.timeout(timeout):
            async with asyncio.TaskGroup() as group:
                out = group.create_task(read(process.stdout))
                err = group.create_task(read(process.stderr))
                if stdin is not None:
                    assert process.stdin is not None
                    try:
                        process.stdin.write(stdin)
                        await process.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        process.stdin.close()
                await process.wait()
        stdout, out_cut = out.result()
        stderr, err_cut = err.result()
        return CommandResult(process.returncode or 0, stdout, stderr, out_cut or err_cut)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.communicate()
        raise


_BASE_HISTORY = r'''
import pathlib, shutil, subprocess, tempfile
root = pathlib.Path('/testbed')
original = root / '.git'
if not original.is_dir() or original.is_symlink():
    raise RuntimeError('expected an owned Git directory')
with tempfile.TemporaryDirectory(prefix='pi-eval-history-') as temporary:
    clone = pathlib.Path(temporary) / 'base'
    subprocess.run(['git', 'clone', '--no-local', '--no-checkout', '--single-branch',
                    '--no-tags', '--depth', '1', 'file:///testbed', str(clone)], check=True)
    shutil.rmtree(original)
    shutil.move(str(clone / '.git'), str(original))
    subprocess.run(['git', '-C', str(root), 'remote', 'remove', 'origin'], check=True)
    subprocess.run(['git', '-C', str(root), 'reset', '--mixed', 'HEAD'], check=True)
    count = subprocess.check_output(['git', '-C', str(root), 'rev-list', '--all', '--count']).strip()
    if count != b'1':
        raise RuntimeError('task history was not restricted')
'''


class DockerTaskEnvironment:
    """No host mounts, sockets, credentials or network; writable task container."""

    def __init__(
        self,
        *,
        runner: CommandRunner = run_command,
        history: Literal["base-only", "full"] = "base-only",
    ) -> None:
        if history not in {"base-only", "full"}:
            raise ValueError("unsupported task history policy")
        self.history = history
        self._runner = runner
        self._name = "pi-eval-" + uuid4().hex
        self._owned = False
        self._ready = False
        self._base_commit = ""
        self._close_task: asyncio.Task[None] | None = None

    async def _checked(self, argv: tuple[str, ...], timeout: float = 120) -> CommandResult:
        result = await self._runner(argv, timeout)
        if result.code:
            raise SandboxUnavailableError("Docker evaluation operation failed; check local image/daemon")
        return result

    async def start(self, task: CodingTask) -> str:
        if self._owned:
            raise RuntimeError("task environment is single-use")
        image = await self._checked(("docker", "image", "inspect", "--format", "{{.Id}}", task.image))
        image_id = image.stdout.strip()
        if not image_id.startswith("sha256:"):
            raise SandboxUnavailableError("Docker did not return an immutable image identity")
        self._owned = True
        try:
            await self._checked((
                "docker", "create", "--init", "--name", self._name, "--pull", "never",
                "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--memory", "4g", "--cpus", "2", "--pids-limit", "512",
                "--workdir", "/testbed", "--entrypoint", "/bin/sleep", image_id, "infinity",
            ))
            await self._checked(("docker", "start", self._name))
            await self._checked(("docker", "exec", "-w", "/testbed", self._name,
                                 "git", "reset", "--hard", task.base_commit))
            await self._checked(("docker", "exec", "-w", "/testbed", self._name,
                                 "git", "clean", "-fd"))
            if self.history == "base-only":
                await self._checked(("docker", "exec", "-w", "/testbed", self._name,
                                     "python3", "-c", _BASE_HISTORY))
            self._ready = True
            self._base_commit = task.base_commit
            return image_id
        except BaseException:
            await self.close()
            raise

    def resolve(self, request: ShellExecRequest) -> ShellExecSpec:
        path = PurePosixPath(request.workdir or ".")
        if ".." in path.parts or "\\" in str(path):
            raise ValueError("workdir must stay inside /testbed")
        if path.is_absolute():
            if not path.is_relative_to("/testbed"):
                raise ValueError("workdir must stay inside /testbed")
            path = path.relative_to("/testbed")
        timeout = request.timeout_seconds if request.timeout_seconds is not None else 120
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("command timeout must be positive and finite")
        return ShellExecSpec(request.command, str(PurePosixPath("/testbed") / path), min(timeout, 600))

    def ensure_available(self) -> None:
        if not self._ready:
            raise SandboxUnavailableError("task environment is not ready")

    async def execute(self, spec: ShellExecSpec) -> ShellRunResult:
        if not self._ready:
            raise SandboxUnavailableError("task environment is not ready")
        path = PurePosixPath(spec.workdir)
        if not path.is_relative_to("/testbed") or ".." in path.parts:
            raise ValueError("workdir must stay inside /testbed")
        try:
            result = await self._runner((
                "docker", "exec", "-w", spec.workdir, self._name, "python3", "-c", COMMAND_SUPERVISOR,
                json.dumps({
                    "command": "source /opt/miniconda3/bin/activate && conda activate testbed &&\n" + spec.command,
                    "timeout_seconds": spec.timeout_seconds,
                }),
            ), spec.timeout_seconds + 10)
            if result.code or result.truncated:
                raise SandboxUnavailableError("command supervisor failed or returned truncated output")
            try:
                record = json.loads(result.stdout)
                if (
                    not isinstance(record, dict)
                    or record.get("cleanup_complete") is not True
                    or type(record.get("exit_code")) is not int
                    or any(type(record.get(k)) is not bool for k in ("timed_out", "stdout_truncated", "stderr_truncated"))
                    or any(not isinstance(record.get(k), str) for k in ("stdout", "stderr"))
                ):
                    raise ValueError("invalid supervisor result")
            except (ValueError, TypeError) as error:
                raise SandboxUnavailableError("command cleanup could not be confirmed") from error
        except BaseException:
            await self.close()
            raise
        return ShellRunResult(
            record["exit_code"] if record["exit_code"] >= 0 else None,
            {9: "SIGKILL", 15: "SIGTERM"}.get(-record["exit_code"], f"SIG{-record['exit_code']}")
            if record["exit_code"] < 0
            else None,
            record["timed_out"],
            False,
            spec.timeout_seconds,
            ShellCollectedOutput(record["stdout"], record["stdout_truncated"]),
            ShellCollectedOutput(record["stderr"], record["stderr_truncated"]),
            ShellSandboxInfo("workspace-write", enforcement="partial"),
        )

    async def export_patch(self) -> str:
        if not self._ready:
            raise SandboxUnavailableError("cannot export an invalidated task environment")
        result = await self._checked((
            "docker", "exec", "-w", "/testbed", self._name, "/bin/bash", "-lc",
            f"git add -N -- . && git diff --binary {self._base_commit}",
        ))
        if result.truncated:
            raise SandboxUnavailableError("patch exceeded capture budget; refusing partial prediction")
        return result.stdout

    async def restore_patch(self, patch: str) -> None:
        """Apply a patch to the base tree (used by optional verify containers)."""
        if not self._ready:
            raise SandboxUnavailableError("task environment is not ready")
        if not patch.strip():
            return
        result = await self._runner(
            ("docker", "exec", "-i", "-w", "/testbed", self._name, "git", "apply", "--binary", "-"),
            120,
            stdin=patch.encode("utf-8"),
        )
        if result.code:
            raise SandboxUnavailableError("patch did not apply")

    async def close(self) -> None:
        self._ready = False
        if self._owned:
            async def remove() -> None:
                result = await self._runner(("docker", "rm", "--force", self._name), 30)
                if result.code and "No such container" not in result.stderr:
                    raise SandboxUnavailableError("evaluation container cleanup failed")
                self._owned = False
            if self._close_task is None or self._close_task.done():
                self._close_task = asyncio.create_task(remove())
            await join_cleanup(self._close_task)
