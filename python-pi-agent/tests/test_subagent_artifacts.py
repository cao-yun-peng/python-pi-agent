"""Offline deterministic tests for Subagent Artifact Handoff."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pi_agent_py.api import (
    AgentComponents,
    AgentRuntime,
    DeclaredSideEffectGate,
    Finish,
    InMemorySessionStore,
    StaticApprovalPolicy,
    TextDelta,
    ToolCall,
)
from pi_agent_py.application.supervision.subagents import (
    ArtifactHandoffPolicy,
    FileSubagentArtifactStore,
    InMemorySubagentArtifactStore,
    ReadSubagentArtifactTool,
    RestrictedSubagentFactory,
    SubagentProfile,
    SubagentTool,
)
from pi_agent_py.testing import FakeProvider


class SubagentArtifactHandoffTests(unittest.IsolatedAsyncioTestCase):
    def test_memory_and_file_artifact_stores_enforce_ids_and_slicing(self):
        mem = InMemorySubagentArtifactStore()
        ref = mem.write("child-abc_1", "0123456789abcdef")
        self.assertEqual(ref.total_chars, 16)
        self.assertEqual(mem.read("child-abc_1", start_char=4, max_chars=6), "456789")
        with self.assertRaises(ValueError):
            mem.write("../escape", "bad")
        with self.assertRaises(KeyError):
            mem.read("missing-id")

        with tempfile.TemporaryDirectory() as tmp:
            fs = FileSubagentArtifactStore(Path(tmp) / "artifacts")
            fref = fs.write("child-fs-1", "hello world from file store")
            self.assertTrue(Path(fref.path).is_file())
            self.assertEqual(fs.read("child-fs-1", start_char=6, max_chars=5), "world")
            with self.assertRaises(ValueError):
                fs.read("../escape")

    async def test_large_subagent_output_persists_artifact_and_bounds_parent_context(self):
        large_report = "HEAD_SUMMARY: found root cause in parser.py:42.\n" + ("RAW_LOG_LINE\n" * 600)
        self.assertGreater(len(large_report), 7_000)

        store = InMemorySubagentArtifactStore()
        provider = FakeProvider([
            # Parent delegates exploration to child
            [ToolCall("d1", "subagent", {"prompt": "Explore parser"}), Finish("tool_calls")],
            # Child returns huge exploration dump
            [TextDelta(large_report), Finish("stop")],
            # Parent summarizes concisely
            [TextDelta("Root cause is in parser.py:42."), Finish("stop")],
        ])
        base_components = AgentComponents(
            provider=provider,
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(
                allowed_side_effects=("read",),
                allowed_tools=("subagent", "read_subagent_artifact"),
            ),
            system_prompt="Parent coordinator.",
        )
        factory = RestrictedSubagentFactory(
            base_components,
            profiles={"read-only": SubagentProfile()},
            max_depth=1,
            max_steps=2,
            artifact_handoff=ArtifactHandoffPolicy(store=store, max_inline_chars=300),
        )
        subagent_tool = SubagentTool(factory)
        read_artifact_tool = ReadSubagentArtifactTool(store)
        parent_components = base_components.replace(tools=(subagent_tool, read_artifact_tool))

        runtime = AgentRuntime(parent_components, InMemorySessionStore(), graceful_shutdown_seconds=0)
        async with runtime:
            result = await runtime.run("parent-1", "Investigate parser bug.")

        self.assertEqual(result.message.content, "Root cause is in parser.py:42.")
        tool_msgs = [m for m in result.messages if m.role == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        # Parent context received a bounded summary (< 900 chars instead of > 7800 chars!)
        self.assertLess(len(tool_msgs[0].content), 900)
        self.assertIn("[subagent artifact persisted]", tool_msgs[0].content)
        self.assertIn("HEAD_SUMMARY", tool_msgs[0].content)
        assert isinstance(tool_msgs[0].structured_content, dict)
        artifact_meta = tool_msgs[0].structured_content["artifact"]
        assert isinstance(artifact_meta, dict)
        artifact_id = str(artifact_meta["artifact_id"])
        # Full content is retrievable verbatim from the store
        self.assertEqual(store.read(artifact_id, start_char=0, max_chars=20_000), large_report)


if __name__ == "__main__":
    unittest.main()
