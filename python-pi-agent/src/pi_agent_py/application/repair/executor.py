"""Connect a real builder session to the P0.1 repair callback."""

from hashlib import sha256
import json
from pathlib import Path
from typing import Protocol

from ...runtime.session import AgentSession
from .contracts import State
from .journal import RunEvent


class PatchSource(Protocol):
    async def export_patch(self) -> str: ...


class SessionRepairExecutor:
    """Caller owns the session and workspace. Only Git provides candidate bytes."""

    def __init__(self, session: AgentSession, workspace: PatchSource, output: Path):
        self.session = session
        self.workspace = workspace
        self.output = output
        self.attempt = 0

    async def repair(self, prompt: str) -> str:
        self.attempt += 1
        result = await self.session.run(prompt)
        # Some sessions include earlier turns. Record only this user turn.
        current = []
        for message in reversed(result.messages):
            if message.role == "user":
                break
            if message.role == "tool":
                current.append(message)
        with (self.output / "tools.jsonl").open("a", encoding="utf-8") as stream:
            for message in reversed(current):
                meta = message.structured_content
                event = {
                    "attempt": self.attempt,
                    "tool": message.tool_name,
                    "error": message.is_error,
                    "version": meta.get("version") if isinstance(meta, dict) else None,
                }
                stream.write(json.dumps(event) + "\n")
        if any(message.is_error for message in current):
            raise RuntimeError("tool failed; refusing to export an incomplete attempt")
        patch = await self.workspace.export_patch()
        with (self.output / f"attempt-{self.attempt:02}.diff").open("xb") as artifact:
            artifact.write(patch.encode("utf-8"))
        return patch

    def publish(self, result: RunEvent) -> Path:
        """Promote only the exact bytes that reached the final accepted state."""
        if result.state != State.READY_FOR_REVIEW or result.attempt != self.attempt:
            raise ValueError("no accepted candidate")
        data = (self.output / f"attempt-{result.attempt:02}.diff").read_bytes()
        if sha256(data).hexdigest() != result.patch_sha256:
            raise ValueError("candidate changed after acceptance")
        path = self.output / "patch.diff"
        with path.open("xb") as stream:
            stream.write(data)
        return path
