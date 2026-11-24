"""Borrow a task environment, checkpoint patches and guard model dispatch."""
from collections.abc import AsyncIterator, Sequence
import asyncio
import hashlib
from pathlib import Path

from ...domain import Message, ModelStreamEvent, ProviderRequestContext, ShellExecRequest, ShellExecSpec, ShellRunResult, ToolDefinition
from ...errors import SandboxUnavailableError
from ...ports import ModelDispatchHook, ModelProvider
from ...providers.dispatch import bind_model_dispatch
from .tasks import CodingTask, RestorableTaskEnvironment, TaskEnvironment, TaskEnvironmentHealth


class TaskEnvironmentLostError(SandboxUnavailableError):
    """The workspace cannot execute more tools or authorize model requests."""


class ManagedTaskEnvironment:
    """Checkpoint before/after commands; a saved patch is only last-known state."""

    def __init__(self, environment: TaskEnvironment, output: Path) -> None:
        self._environment, self._output = environment, output
        self._lost = False
        self.last_patch_sha256: str | None = None
        self._checkpoint_lock = asyncio.Lock()

    def ensure_available(self) -> None:
        if isinstance(self._environment, TaskEnvironmentHealth):
            try:
                self._environment.ensure_available()
            except SandboxUnavailableError:
                self._lost = True
        if self._lost:
            raise TaskEnvironmentLostError('task workspace unavailable; stop this run')

    def invalidate(self) -> None:
        self._lost = True

    async def start(self, task: CodingTask) -> str:
        image = await self._environment.start(task)
        await self.export_patch()
        return image

    def resolve(self, request: ShellExecRequest) -> ShellExecSpec:
        self.ensure_available()
        return self._environment.resolve(request)

    async def export_patch(self) -> str:
        async with self._checkpoint_lock:
            return await self._export_patch()

    async def _export_patch(self) -> str:
        self.ensure_available()
        try:
            patch = await self._environment.export_patch()
        except SandboxUnavailableError as error:
            self._lost = True
            raise TaskEnvironmentLostError('task workspace unavailable; stop this run') from error
        pending = self._output / 'last-known.patch.diff.pending'
        pending.write_bytes(patch.encode('utf-8'))
        pending.replace(self._output / 'last-known.patch.diff')
        self.last_patch_sha256 = hashlib.sha256(patch.encode()).hexdigest()
        return patch

    async def execute(self, spec: ShellExecSpec) -> ShellRunResult:
        await self.export_patch()
        try:
            result = await self._environment.execute(spec)
        except (SandboxUnavailableError, TimeoutError) as error:
            self._lost = True
            raise TaskEnvironmentLostError('task workspace execution failed; stop this run') from error
        await self.export_patch()
        return result

    async def restore_patch(self, patch: str) -> None:
        if not isinstance(self._environment, RestorableTaskEnvironment):
            raise ValueError('task environment cannot restore patches')
        await self._environment.restore_patch(patch)
        await self.export_patch()

    async def close(self) -> None:
        await self._environment.close()


class WorkspaceProvider:
    """Check workspace authority immediately before physical provider I/O."""

    def __init__(self, provider: ModelProvider, environment: ManagedTaskEnvironment) -> None:
        self._provider, self._environment = provider, environment

    def bind_dispatch(self, hook: ModelDispatchHook) -> 'WorkspaceProvider':
        return WorkspaceProvider(bind_model_dispatch(self._provider, hook), self._environment)

    async def stream(self, messages: Sequence[Message], tools: Sequence[ToolDefinition] = (),
                     *, context: ProviderRequestContext) -> AsyncIterator[ModelStreamEvent]:
        self._environment.ensure_available()
        async for event in self._provider.stream(messages, tools, context=context):
            yield event
