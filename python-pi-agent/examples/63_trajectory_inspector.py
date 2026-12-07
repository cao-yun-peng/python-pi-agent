"""Offline demonstration of `pi-agent-py inspect` and Time-Travel HTML reports.

Run without arguments for a self-cleaning temporary verification, or pass
``--output .tmp/inspector-demo`` to keep ``inspect.html`` and ``diagnostics.json``
on disk so you can open the interactive Time-Travel Inspector in a browser:

    python examples/63_trajectory_inspector.py --output ../.tmp/inspector-demo
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import tempfile
from pathlib import Path

from pi_agent_py.api import (
    AgentComponents,
    AgentSession,
    CompactionComponents,
    ContextPlan,
    DeclaredSideEffectGate,
    EditTool,
    FileModelRequestStore,
    Finish,
    InMemoryEventSink,
    JsonlSessionStore,
    Message,
    Middleware,
    ModelCompactionStrategy,
    ModelRequestTarget,
    ProviderRequestContext,
    ReadTool,
    RecordingModelProvider,
    StaticApprovalPolicy,
    TextDelta,
    ThinkingDelta,
    TokenUsage,
    ToolCall,
    serialize_agent_event,
)
from pi_agent_py.cli import CliServices, run_cli
from pi_agent_py.testing import FakeProvider, InMemoryWorkspaceFiles


class _DynamicHeadReminderHook:
    """Deliberately injects a changing message at index 1 to demonstrate prefix breaks."""

    async def prepare(
        self,
        context: ProviderRequestContext,
        plan: ContextPlan,
    ) -> ContextPlan:
        reminder = Message(
            "system",
            f"[Dynamic turn telemetry] request_number={context.request_number}",
        )
        return ContextPlan(
            messages=(plan.messages[0], reminder, *plan.messages[1:]),
            source_message_count=plan.source_message_count,
            omitted_message_count=plan.omitted_message_count,
            token_budget=plan.token_budget,
            estimated_tokens=plan.estimated_tokens,
        )


async def _generate_sample_case(case_dir: Path) -> None:
    case_dir.mkdir(parents=True, exist_ok=True)
    files = InMemoryWorkspaceFiles(
        {
            "src/parser.py": b"def parse(text: str) -> list[str]:\n    return text.split(',')\n",
            "src/tokens.py": b"WHITESPACE = ' \\t\\n'\nDELIMITERS = ',;'\n",
        },
        allow_write=True,
    )
    read_tool = ReadTool(files)
    edit_tool = EditTool(files, requires_approval=False)

    request_store = FileModelRequestStore(case_dir / "requests")
    target = ModelRequestTarget("fake", "offline-coder-v1", {"temperature": 0})

    # Scripted 3-run trajectory with durable compaction between Run 2 and Run 3:
    # - Run 1 (Turns 1-2): reads src/parser.py and src/tokens.py, then summarizes findings
    # - Run 2 (Turns 3-5): stale-version edit failure on src/parser.py, then valid edit
    # - Compaction (keep_recent_turns=1): compacts Run 1 (where src/tokens.py was read!)
    # - Run 3 (Turns 6-7): legitimate re-read of edited src/parser.py + post-trim forgetting re-read of untouched src/tokens.py
    main_provider = FakeProvider(
        [
            [
                ThinkingDelta("Let's read both source files first."),
                ToolCall("c1", "read", {"path": "src/parser.py", "offset": 1, "limit": 50}),
                ToolCall("c2", "read", {"path": "src/tokens.py", "offset": 1, "limit": 50}),
                TokenUsage(input_tokens=600, output_tokens=65, total_tokens=665, cached_input_tokens=200),
                Finish("tool_calls"),
            ],
            [
                TextDelta("Inspected src/parser.py and src/tokens.py; ready to patch."),
                TokenUsage(input_tokens=940, output_tokens=25, total_tokens=965, cached_input_tokens=200),
                Finish("stop"),
            ],
            [
                ThinkingDelta("Try editing parser.py with a stale hash to trigger friction."),
                ToolCall(
                    "c3",
                    "edit",
                    {
                        "path": "src/parser.py",
                        "old_text": "return text.split(',')",
                        "new_text": "return [part.strip() for part in text.split(',')]",
                        "expected_version": "sha256:" + ("0" * 64),
                    },
                ),
                TokenUsage(input_tokens=1150, output_tokens=70, total_tokens=1220, cached_input_tokens=200),
                Finish("tool_calls"),
            ],
            [
                ThinkingDelta("Apply the exact replacement without stale version mismatch."),
                ToolCall(
                    "c4",
                    "edit",
                    {
                        "path": "src/parser.py",
                        "old_text": "return text.split(',')",
                        "new_text": "return [part.strip() for part in text.split(',')]",
                    },
                ),
                TokenUsage(input_tokens=1520, output_tokens=60, total_tokens=1580, cached_input_tokens=200),
                Finish("tool_calls"),
            ],
            [
                TextDelta("Initial whitespace stripping edit applied."),
                TokenUsage(input_tokens=1840, output_tokens=25, total_tokens=1865, cached_input_tokens=200),
                Finish("stop"),
            ],
            [
                ThinkingDelta("After compaction, verify parser.py and re-check tokens.py."),
                ToolCall("c5", "read", {"path": "src/parser.py", "offset": 1, "limit": 50}),
                ToolCall("c6", "read", {"path": "src/tokens.py", "offset": 1, "limit": 50}),
                TokenUsage(input_tokens=920, output_tokens=55, total_tokens=975, cached_input_tokens=200),
                Finish("tool_calls"),
            ],
            [
                TextDelta("Confirmed parser.py strips whitespace cleanly."),
                TokenUsage(input_tokens=1260, output_tokens=30, total_tokens=1290, cached_input_tokens=200),
                Finish("stop"),
            ],
        ]
    )
    compaction_provider = FakeProvider(
        [
            [
                TextDelta("Summary: Updated src/parser.py to strip comma-separated items."),
                TokenUsage(input_tokens=1700, output_tokens=40, total_tokens=1740, cached_input_tokens=0),
                Finish("stop"),
            ]
        ]
    )

    recorded_main = RecordingModelProvider(main_provider, request_store, target)
    recorded_compaction = RecordingModelProvider(compaction_provider, request_store, target)
    sink = InMemoryEventSink()
    session_store = JsonlSessionStore(case_dir / "session.jsonl")

    components = AgentComponents(
        provider=recorded_main,
        tools=(read_tool, edit_tool),
        approval_policy=StaticApprovalPolicy(True),
        execution_gate=DeclaredSideEffectGate(
            allowed_side_effects=("none", "read", "write"),
            allowed_tools=("read", "edit"),
        ),
        middleware=(Middleware("head-telemetry", provider_request=_DynamicHeadReminderHook()),),
        compaction=CompactionComponents(
            strategy=ModelCompactionStrategy(recorded_compaction),
        ),
        system_prompt="You are a careful Python refactoring assistant.",
    )

    session = AgentSession("demo__parser-strip-001", session_store, components, event_sink=sink)
    await session.run("Inspect src/parser.py and src/tokens.py before refactoring.")
    await session.run("Strip whitespace around comma-separated tokens in src/parser.py.")
    await session.compact(keep_recent_turns=1)
    await session.run("Double-check the updated parser behavior and confirm.")

    (case_dir / "trace.jsonl").write_text(
        "".join(serialize_agent_event(ev) + "\n" for ev in sink.events),
        encoding="utf-8",
    )
    (case_dir / "report.json").write_text(
        json.dumps(
            {
                "instance_id": "demo__parser-strip-001",
                "status": "completed",
                "resolved": True,
                "verification": {"status": "red_green", "current_patch_verified": True},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def run_demo(output_root: Path) -> tuple[int, str, Path, Path]:
    """Generate offline artifacts and run `pi-agent-py inspect` end-to-end."""
    case_dir = output_root / "case"
    html_path = output_root / "inspect.html"
    json_path = output_root / "diagnostics.json"

    asyncio.run(_generate_sample_case(case_dir))

    stdout = io.StringIO()
    stderr = io.StringIO()
    exit_code = run_cli(
        [
            "inspect",
            "--case-dir",
            str(case_dir),
            "--html",
            str(html_path),
            "--json",
            str(json_path),
        ],
        services=CliServices(
            stdout=stdout,
            stderr=stderr,
            install_signal_handlers=False,
        ),
    )
    if exit_code != 0:
        raise RuntimeError(f"inspect failed ({exit_code}): {stderr.getvalue()}")
    return exit_code, stdout.getvalue(), html_path, json_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="optional output directory to keep inspect.html and diagnostics.json",
    )
    args = parser.parse_args()

    if args.output is not None:
        target_dir = args.output.expanduser().resolve()
        if target_dir.exists():
            raise SystemExit(f"refusing to overwrite existing output directory: {target_dir}")
        target_dir.mkdir(parents=True, exist_ok=False)
        _, summary, html_path, json_path = run_demo(target_dir)
        print(summary, end="")
        print(f"HTML report: {html_path}")
        print(f"JSON report: {json_path}")
        return 0

    with tempfile.TemporaryDirectory(prefix="pi-agent-inspect-demo-") as temp_dir:
        _, summary, html_path, json_path = run_demo(Path(temp_dir))
        print(summary, end="")
        assert html_path.is_file() and json_path.is_file()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
