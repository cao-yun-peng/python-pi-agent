"""End-to-end offline tests for `pi-agent-py inspect` CLI command and example 63."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from pi_agent_py.api import (
    FileModelRequestStore,
    JsonlSessionStore,
    Message,
    ModelRequestTarget,
    ProviderRequestContext,
    RecordedModelRequest,
    SessionEventContext,
    serialize_agent_event,
)
from pi_agent_py.cli import CliServices, run_cli
from pi_agent_py.observability.events import make_agent_event

_REPO_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
_SCRATCH_ROOT = _REPO_PACKAGE_ROOT / ".tmp_test_cli_inspect"


def tearDownModule() -> None:
    shutil.rmtree(_SCRATCH_ROOT, ignore_errors=True)


def _capture(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = run_cli(
        argv,
        services=CliServices(
            stdout=stdout,
            stderr=stderr,
            install_signal_handlers=False,
        ),
    )
    return code, stdout.getvalue(), stderr.getvalue()


class CliInspectCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = _SCRATCH_ROOT / uuid4().hex
        self._dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_inspect_never_builds_runtime_and_validates_mutually_exclusive_flags(self) -> None:
        bad_invocations = (
            ["inspect"],
            ["inspect", "--case-dir", str(self._dir), "--session-file", str(self._dir / "s.jsonl")],
            ["inspect", "--case-dir", str(self._dir), "--data-dir", str(self._dir)],
            ["inspect", "--case-dir", str(self._dir), "--trace-file", str(self._dir / "t.jsonl")],
            ["inspect", "--data-dir", str(self._dir), "--session-file", str(self._dir / "s.jsonl")],
            ["inspect", "--trace-file", str(self._dir / "t.jsonl")],
            ["inspect", "--session", "../invalid"],
        )
        with patch(
            "pi_agent_py.application.builder.AgentRuntimeBuilder.build",
            side_effect=AssertionError("inspect must never build a runtime"),
        ):
            for argv in bad_invocations:
                with self.subTest(argv=argv):
                    code, out, err = _capture(argv)
                    self.assertEqual(code, 2)
                    self.assertEqual(out, "")
                    self.assertIn("error:", err)

    def test_inspect_cli_session_and_explicit_redacted_files(self) -> None:
        sessions_dir = self._dir / "sessions"
        sessions_dir.mkdir(parents=True)
        session_file = sessions_dir / "demo_01.jsonl"
        (sessions_dir / "demo_01.lock").write_text("active", encoding="utf-8")
        requests_dir = self._dir / "requests"
        trace_file = self._dir / "trace.jsonl"

        async def seed() -> None:
            store = JsonlSessionStore(session_file)
            u_m = Message("user", "private prompt content")
            a_m = Message("assistant", "private answer content")
            await store.append(
                "demo_01",
                0,
                (u_m, a_m),
                event_context=SessionEventContext(run_id="r1", turn_id="r1:turn:1"),
            )
            await FileModelRequestStore(requests_dir).record(
                RecordedModelRequest(
                    context=ProviderRequestContext(
                        request_id="req-1",
                        attempt_id="att-1",
                        purpose="agent_turn",
                        request_number=1,
                        session_id="demo_01",
                        run_id="r1",
                        turn_id="r1:turn:1",
                    ),
                    target=ModelRequestTarget("fake", "m1", {"api_key": "sk-secret-999"}),
                    messages=(u_m,),
                )
            )
            trace_file.write_text(
                serialize_agent_event(
                    make_agent_event(
                        "model_usage",
                        "live",
                        source="agent",
                        session_id="demo_01",
                        run_id="r1",
                        turn_id="r1:turn:1",
                        request_id="req-1",
                        payload={"input_tokens": 250, "output_tokens": 30, "total_tokens": 280, "cached_input_tokens": 100},
                    )
                )
                + "\n",
                encoding="utf-8",
            )

        asyncio.run(seed())

        # 1. CLI session mode works even while sidecar .lock is present.
        code, out, err = _capture(
            ["inspect", "--data-dir", str(self._dir), "--session", "demo_01"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Session: demo_01", out)
        self.assertIn("topology=cli_session", out)

        # 2. Explicit files mode with --redact writes HTML and JSON without leaking content or keys.
        html_out = self._dir / "out" / "report.html"
        json_out = self._dir / "out" / "report.json"
        code, out, err = _capture(
            [
                "inspect",
                "--session-file",
                str(session_file),
                "--requests-dir",
                str(requests_dir),
                "--trace-file",
                str(trace_file),
                "--redact",
                "--html",
                str(html_out),
                "--json",
                str(json_out),
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("input=250", out)
        self.assertTrue(html_out.is_file())
        self.assertTrue(json_out.is_file())

        json_text = json_out.read_text(encoding="utf-8")
        html_text = html_out.read_text(encoding="utf-8")
        for exported in (json_text, html_text):
            self.assertNotIn("sk-secret-999", exported)
            self.assertNotIn("private prompt content", exported)
            self.assertNotIn("private answer content", exported)

    def test_inspect_returns_failure_exit_code_on_missing_or_corrupt_storage(self) -> None:
        code, out, err = _capture(
            ["inspect", "--case-dir", str(self._dir / "does-not-exist")]
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("error:", err)

        corrupt_session = self._dir / "corrupt.jsonl"
        corrupt_session.write_text("not-valid-json\n", encoding="utf-8")
        code, out, err = _capture(
            ["inspect", "--session-file", str(corrupt_session)]
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("error:", err)

    def test_example_63_runs_offline_and_captures_expected_diagnostics(self) -> None:
        example_path = _REPO_PACKAGE_ROOT / "examples" / "63_trajectory_inspector.py"
        spec = importlib.util.spec_from_file_location("example_63", example_path)
        self.assertIsNotNone(spec)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        demo_out = self._dir / "example-63-out"
        demo_out.mkdir()
        code, summary, html_path, json_path = module.run_demo(demo_out)
        self.assertEqual(code, 0)
        self.assertTrue(html_path.is_file())
        self.assertTrue(json_path.is_file())

        payload = json.loads(json_path.read_text(encoding="utf-8"))
        diag = payload["diagnostics"]
        self.assertEqual(diag["total_turns"], 7)
        self.assertEqual(diag["compaction_events"], 1)
        self.assertEqual(diag["compaction_requests"], 1)
        # Edited src/parser.py re-read is legitimate; untouched src/tokens.py re-read is post-trim duplicate!
        self.assertEqual(diag["duplicate_read_count"], 1)
        self.assertEqual(diag["post_trim_duplicate_read_count"], 1)
        self.assertEqual(diag["edit_failures_by_reason"], {"stale_version": 1})
        self.assertIn("dynamic_injection", diag["prefix_breaks_by_reason"])
        self.assertIn("compaction", diag["prefix_breaks_by_reason"])
        self.assertIn("Session: demo__parser-strip-001", summary)


if __name__ == "__main__":
    unittest.main()
