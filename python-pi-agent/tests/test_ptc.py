"""Offline deterministic tests for Programmatic Tool Calling (PTC)."""

from __future__ import annotations

import asyncio
import json
import unittest

from pi_agent_py.api import (
    AgentComponents,
    AgentSession,
    DeclaredSideEffectGate,
    Finish,
    InMemorySessionStore,
    StaticApprovalPolicy,
    TextDelta,
    TokenUsage,
    ToolCall,
)
from pi_agent_py.domain import (
    SandboxProcessResult,
    ShellCollectedOutput,
    ShellExecSpec,
    ShellRunResult,
    ToolExecutionContext,
)
from pi_agent_py.errors import SandboxTimeoutError, SandboxUnavailableError
from pi_agent_py.testing import FakeProvider
from pi_agent_py.tools.ptc import (
    InMemoryPtcExecutor,
    ProcessSandboxPtcExecutor,
    PtcLimits,
    PtcScriptTool,
    ShellPtcExecutor,
)


def _ctx(tool: PtcScriptTool, arguments: dict[str, object]) -> ToolExecutionContext:
    return ToolExecutionContext(
        call=ToolCall("call-1", tool.definition.name, arguments),
        definition=tool.definition,
        session_id="ptc-test",
        request_number=1,
        call_index=1,
    )


class PtcOfflineTests(unittest.IsolatedAsyncioTestCase):
    async def test_in_memory_ptc_batches_reads_and_aggregates_concisely(self):
        files = {
            f"pkg/mod_{i}.py": f"def fn_{i}():\n    return {i * 10}\n" + ("# pad\n" * 40)
            for i in range(6)
        }
        files["pkg/mod_4.py"] += "BUG_MARKER = 'root_cause_here'\n"
        tool = PtcScriptTool(InMemoryPtcExecutor(files))
        script = (
            "files = find_files('*.py')\n"
            "hits = grep('BUG_MARKER', '*.py')\n"
            "excerpt = read_file(hits[0]['path'], hits[0]['line'], hits[0]['line'])\n"
            "print(f'scanned={len(files)} hit={hits[0][\"path\"]}:{hits[0][\"line\"]} {excerpt}')\n"
        )
        out = await tool.execute({"script": script}, _ctx(tool, {"script": script}))
        self.assertFalse(out.is_error)
        self.assertIn("scanned=6", out.content)
        self.assertIn("pkg/mod_4.py", out.content)
        self.assertIn("root_cause_here", out.content)
        assert isinstance(out.structured_content, dict)
        self.assertEqual(out.structured_content["tool_calls_executed"], 3)
        self.assertEqual(out.structured_content["exit_code"], 0)
        self.assertFalse(out.structured_content["output_truncated"])

    async def test_policy_rejects_unsafe_imports_builtins_dunders_and_oversized_scripts(self):
        tool = PtcScriptTool(InMemoryPtcExecutor({"a.py": "x = 1\n"}), limits=PtcLimits(max_script_bytes=120))
        bad_scripts = [
            "import os\nprint(os.listdir('.'))",
            "from subprocess import run\nrun(['ls'])",
            "open('a.py', 'w').write('bad')",
            "print(().__class__.__subclasses__())",
            "eval('1+1')",
            "x = " + "1" * 200,
            "def broken(:\n",
        ]
        for script in bad_scripts:
            with self.subTest(script=script[:30]):
                out = await tool.execute({"script": script}, _ctx(tool, {"script": script}))
                self.assertTrue(out.is_error)
                self.assertIn("PTC policy rejected script", out.content)

    async def test_path_traversal_max_calls_and_output_truncation(self):
        files = {"a.py": "line1\n" * 20}
        tool = PtcScriptTool(
            InMemoryPtcExecutor(files),
            limits=PtcLimits(max_tool_calls=2, max_output_chars=40),
        )
        # Path escape rejected inside helper
        esc = "read_file('../etc/passwd')"
        out_esc = await tool.execute({"script": esc}, _ctx(tool, {"script": esc}))
        self.assertTrue(out_esc.is_error)
        self.assertIn("ValueError", out_esc.content)

        # Exceeding max_tool_calls fails cleanly
        many = "for _ in range(5): list_dir()"
        out_many = await tool.execute({"script": many}, _ctx(tool, {"script": many}))
        self.assertTrue(out_many.is_error)
        self.assertIn("exceeded max_tool_calls", out_many.content)

        # Output exceeding max_output_chars is truncated
        noisy = "print('A' * 200)"
        out_noisy = await tool.execute({"script": noisy}, _ctx(tool, {"script": noisy}))
        self.assertFalse(out_noisy.is_error)
        self.assertIn("[ptc output truncated]", out_noisy.content)
        assert isinstance(out_noisy.structured_content, dict)
        self.assertTrue(out_noisy.structured_content["output_truncated"])

    async def test_process_sandbox_executor_enforces_read_only_timeout_and_fail_closed(self):
        class FakeSandbox:
            def __init__(self, outcome):
                self.outcome = outcome
                self.requests = []

            async def run(self, request):
                self.requests.append(request)
                if isinstance(self.outcome, BaseException):
                    raise self.outcome
                return self.outcome

        payload = "_PI_PTC_RESULT_" + json.dumps({
            "output": "ok-from-sandbox", "truncated": False,
            "tool_calls_executed": 2, "exit_code": 0, "error_type": None,
        })
        ok_sb = FakeSandbox(SandboxProcessResult(0, payload + "\n", "", "full", False))
        tool = PtcScriptTool(ProcessSandboxPtcExecutor(ok_sb))
        out = await tool.execute({"script": "print('hi')"}, _ctx(tool, {"script": "print('hi')"}))
        self.assertFalse(out.is_error)
        self.assertEqual(out.content, "ok-from-sandbox")
        self.assertEqual(ok_sb.requests[0].mode, "read-only")

        # Partial enforcement fails closed
        partial_sb = FakeSandbox(SandboxProcessResult(0, payload, "", "partial", False))
        partial_tool = PtcScriptTool(ProcessSandboxPtcExecutor(partial_sb))
        with self.assertRaises(SandboxUnavailableError):
            await partial_tool.execute({"script": "print('hi')"}, _ctx(partial_tool, {"script": "print('hi')"}))

        # Timeout returns structured timed_out error
        timeout_sb = FakeSandbox(SandboxTimeoutError("timed out"))
        timeout_tool = PtcScriptTool(ProcessSandboxPtcExecutor(timeout_sb))
        t_out = await timeout_tool.execute({"script": "print('hi')"}, _ctx(timeout_tool, {"script": "print('hi')"}))
        self.assertTrue(t_out.is_error)
        assert isinstance(t_out.structured_content, dict)
        self.assertTrue(t_out.structured_content["timed_out"])

        # Cancellation propagates
        cancel_sb = FakeSandbox(asyncio.CancelledError())
        cancel_tool = PtcScriptTool(ProcessSandboxPtcExecutor(cancel_sb))
        with self.assertRaises(asyncio.CancelledError):
            await cancel_tool.execute({"script": "print('hi')"}, _ctx(cancel_tool, {"script": "print('hi')"}))

    async def test_shell_ptc_executor_handles_timeout_and_parses_result(self):
        class FakeShell:
            def __init__(self, result: ShellRunResult):
                self._result = result

            def resolve(self, request):
                return ShellExecSpec(request.command, "/testbed", request.timeout_seconds or 10.0)

            async def execute(self, spec):
                return self._result

        timed = FakeShell(ShellRunResult(None, None, True, False, 5.0, ShellCollectedOutput(""), ShellCollectedOutput("")))
        t_tool = PtcScriptTool(ShellPtcExecutor(timed))
        out = await t_tool.execute({"script": "print(1)"}, _ctx(t_tool, {"script": "print(1)"}))
        self.assertTrue(out.is_error)
        assert isinstance(out.structured_content, dict)
        self.assertTrue(out.structured_content["timed_out"])

    async def test_agent_session_runs_ptc_under_read_only_gate(self):
        tool = PtcScriptTool(InMemoryPtcExecutor({"src/app.py": "TARGET = 42\n"}))
        provider = FakeProvider([
            [
                TokenUsage(100, 20, 120, 0),
                ToolCall("c1", "ptc_run", {"script": "print(grep('TARGET')[0]['text'])"}),
                Finish("tool_calls"),
            ],
            [
                TokenUsage(140, 15, 155, 100),
                TextDelta("TARGET is 42."),
                Finish("stop"),
            ],
        ])
        components = AgentComponents(
            provider=provider,
            tools=(tool,),
            approval_policy=StaticApprovalPolicy(True),
            execution_gate=DeclaredSideEffectGate(allowed_side_effects=("read",), allowed_tools=("ptc_run",)),
            system_prompt="Use ptc_run for read-only inspection.",
        )
        session = AgentSession("ptc-e2e", InMemorySessionStore(), components)
        result = await session.run("Find TARGET")
        self.assertEqual(result.message.content, "TARGET is 42.")
        tool_msgs = [m for m in result.messages if m.role == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(tool_msgs[0].content.strip(), "TARGET = 42")


if __name__ == "__main__":
    unittest.main()
