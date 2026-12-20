"""Real Git and workspace tools, no network or paid providers."""

import asyncio
import hashlib
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest

from pi_agent_py.api import (
    AgentComponents,
    AgentSession,
    DeclaredSideEffectGate,
    EditTool,
    Finish,
    InMemorySessionStore,
    StaticApprovalPolicy,
    ToolCall,
)
from pi_agent_py.testing import FakeProvider
from pi_agent_py.application.repair.executor import SessionRepairExecutor

from pi_agent_py.application.repair import State, replay
from pi_agent_py.application.repair.git_workspace import temporary_parser_repo
from pi_agent_py.domain import WorkspaceReadRequest, WorkspaceEditRequest
from pi_agent_py.errors import WorkspaceFileError

DEMO = Path(__file__).resolve().parents[1] / "examples/74_git_bug_repair.py"


class GitRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_denied_real_edit_does_not_publish(self):
        async with temporary_parser_repo() as repo:
            version = (await repo.read_text(WorkspaceReadRequest("parser.py"))).version
            provider = FakeProvider(
                [
                    [
                        ToolCall(
                            "denied",
                            "edit",
                            {
                                "path": "parser.py",
                                "old_text": "value.strip()",
                                "new_text": "value",
                                "expected_version": version,
                            },
                        ),
                        Finish("tool_calls"),
                    ],
                    [Finish("stop")],
                ]
            )
            components = AgentComponents(
                provider=provider,
                tools=(EditTool(repo),),
                approval_policy=StaticApprovalPolicy(False),
                execution_gate=DeclaredSideEffectGate(allowed_side_effects=("write",)),
            )
            session = AgentSession("denied", InMemorySessionStore(), components)
            try:
                with self.assertRaisesRegex(RuntimeError, "tool failed"):
                    await SessionRepairExecutor(session, repo, repo.root).repair("Edit")
                self.assertEqual(await repo.export_patch(), "")
                self.assertFalse((repo.root / "attempt-01.diff").exists())
                self.assertTrue(
                    json.loads((repo.root / "tools.jsonl").read_text())["error"]
                )
            finally:
                await session.close()

    async def test_two_real_edits_and_reusable_patch(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "run"
            demo = runpy.run_path(str(DEMO))["run_demo"]
            result = await demo(output)
            self.assertEqual(result.state, State.READY_FOR_REVIEW)
            self.assertEqual(result, replay(output / "workflow.jsonl"))
            first = (output / "attempt-01.diff").read_bytes()
            final = (output / "patch.diff").read_bytes()
            self.assertIn(b"+    breakpoint()", first)
            self.assertNotIn(b"breakpoint()", final)
            self.assertIn(b"+    if value is None:", final)
            self.assertEqual(final, (output / "attempt-02.diff").read_bytes())
            self.assertEqual(hashlib.sha256(final).hexdigest(), result.patch_sha256)
            events = [
                json.loads(line)
                for line in (output / "tools.jsonl").read_text().splitlines()
            ]
            self.assertEqual(
                [e["tool"] for e in events], ["read", "edit", "read", "edit"]
            )
            self.assertEqual(events[1]["version"], events[2]["version"])
            self.assertNotEqual(events[0]["version"], events[1]["version"])
            async with temporary_parser_repo() as repo:
                self.assertEqual(result.base_commit, repo.base_commit)
                await repo.check_patch(final)
            with self.assertRaises(FileExistsError):
                await demo(output)
            self.assertEqual(final, (output / "patch.diff").read_bytes())

    async def test_real_file_version_and_scope(self):
        async with temporary_parser_repo() as repo:
            root = repo.root
            self.assertEqual(await repo.export_patch(), "")
            before = await repo.read_text(WorkspaceReadRequest("parser.py"))
            request = WorkspaceEditRequest(
                "parser.py", "value.strip()", "value", before.version
            )
            result = await repo.edit_text(request)
            self.assertNotEqual(before.version, result.version)
            self.assertIn("return value\n", (root / "parser.py").read_text())
            diff = await repo.export_patch()
            self.assertIn("-    return value.strip()", diff)
            for invalid in (
                request,
                WorkspaceEditRequest("parser.py", "value", "new"),
                WorkspaceEditRequest("other.py", "x", "y", before.version),
            ):
                with self.assertRaises(WorkspaceFileError):
                    await repo.edit_text(invalid)
            with self.assertRaises(WorkspaceFileError):
                await repo.read_text(WorkspaceReadRequest(".git/config"))
            self.assertEqual(diff, await repo.export_patch())
        self.assertFalse(root.exists())

    async def test_cancel_releases_repository(self):
        started = asyncio.Event()
        paths = []

        async def work():
            async with temporary_parser_repo() as repo:
                paths.append(repo.root)
                started.set()
                await asyncio.Future()

        task = asyncio.create_task(work())
        await asyncio.wait_for(started.wait(), 30)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(paths[0].exists())
