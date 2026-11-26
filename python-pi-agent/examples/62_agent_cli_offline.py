"""Run the real Agent CLI offline with FakeProvider and scripted input.

This example imports the installed CLI application, not a second chat loop:

* two-round chat keeps durable history;
* the coding profile reaches an explicitly supplied tool and asks for approval;
* a provider failure ends the run but chat keeps accepting input.

It writes configuration and session data under a temporary directory, uses no
network or paid model, and is safe to run from any working directory.
"""

from __future__ import annotations

import io
import tempfile
from pathlib import Path

from pi_agent_py.api import (
    Finish,
    ProviderError,
    TextDelta,
    ToolCall,
    ToolDefinition,
    ToolOutput,
)
from pi_agent_py.cli import CliServices, ScriptedLineReader, run_cli
from pi_agent_py.testing import FakeProvider, FakeTool

_CONFIG = (
    "version: 1\n"
    "provider:\n"
    "  name: deepseek\n"
    "  model: offline-demo\n"
    "  api_key_env: PI_AGENT_OFFLINE_KEY\n"
)


def _run(root: Path, argv: list[str], **services: object) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    selected = CliServices(
        stdout=stdout,
        stderr=stderr,
        force_interactive=True,
        install_signal_handlers=False,
        **services,
    )
    code = run_cli(argv, services=selected)
    return code, stdout.getvalue(), stderr.getvalue()


def _show(title: str, code: int, stdout: str, stderr: str) -> None:
    print(f"\n=== {title} ===")
    print(f"exit code: {code}")
    print("stdout:")
    print(stdout.rstrip() or "<empty>")
    print("stderr:")
    print(stderr.rstrip() or "<empty>")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="pi-agent-cli-demo-") as directory:
        root = Path(directory)
        config = root / "agent.yaml"
        config.write_text(_CONFIG, encoding="utf-8")
        data = root / "data"

        two_round = FakeProvider(
            [
                [TextDelta("first answer"), Finish()],
                [TextDelta("second answer"), Finish()],
            ]
        )
        code, stdout, stderr = _run(
            root,
            [
                "chat",
                "--config",
                str(config),
                "--data-dir",
                str(data),
            ],
            provider=two_round,
            line_reader=ScriptedLineReader(
                ["first question", "second question", "/exit"]
            ),
        )
        _show("two-round chat", code, stdout, stderr)
        second_request = [message.content for message in two_round.requests[1]]
        assert "first answer" in second_request, "history was not preserved"
        assert stdout.count("assistant>") == 2, "streamed answers were duplicated"

        tool = FakeTool(
            ToolDefinition(
                "read",
                "Read a file from an explicit fake workspace",
                {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                side_effects="read",
                requires_approval=True,
            ),
            output=ToolOutput("demo file contents"),
        )
        tool_provider = FakeProvider(
            [
                [ToolCall("call-1", "read", {"path": "demo.txt"}), Finish("tool_calls")],
                [TextDelta("tool result accepted"), Finish()],
            ]
        )
        code, stdout, stderr = _run(
            root,
            [
                "chat",
                "--config",
                str(config),
                "--data-dir",
                str(data),
                "--profile",
                "coding",
            ],
            provider=tool_provider,
            tools=(tool,),
            line_reader=ScriptedLineReader(["read demo.txt", "y", "/exit"]),
        )
        _show("approval + tool lifecycle", code, stdout, stderr)
        assert tool.calls == [{"path": "demo.txt"}], "tool was not executed once"
        assert "[approval] read approved" in stderr
        assert "[tool] read finished: success" in stderr

        failing = FakeProvider(
            [
                [ProviderError("offline provider failure")],
                [TextDelta("recovered once"), Finish()],
            ]
        )
        code, stdout, stderr = _run(
            root,
            [
                "chat",
                "--config",
                str(config),
                "--data-dir",
                str(data),
            ],
            provider=failing,
            line_reader=ScriptedLineReader(["fail now", "try again", "/exit"]),
        )
        _show("failure path keeps chat alive", code, stdout, stderr)
        assert code == 0
        assert "run failed" in stderr
        assert "recovered once" in stdout

        run_provider = FakeProvider([[TextDelta("clean final answer"), Finish()]])
        code, stdout, stderr = _run(
            root,
            [
                "run",
                "--config",
                str(config),
                "--data-dir",
                str(data),
                "answer only",
            ],
            provider=run_provider,
        )
        _show("run mode: final answer only on stdout", code, stdout, stderr)
        assert stdout == "clean final answer\n"

        print("\nall offline CLI scenarios passed; no model or network was called")


if __name__ == "__main__":
    main()