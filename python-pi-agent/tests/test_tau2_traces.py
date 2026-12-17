"""Exercise the retail CLI orchestration without Sierra or network access."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pi_agent_py.api import Finish, TextDelta, TokenUsage, ToolCall, load_files_trajectory_inspection
from pi_agent_py.testing import FakeProvider

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation" / "domains"))
from tau2_retail import official_runner as runner  # noqa: E402


class Environment:
    policy = "private-policy"
    tools = SimpleNamespace(tool_type=lambda name: "read")

    def get_tools(self):
        return [SimpleNamespace(
            name="transfer_to_human_agents",
            openai_schema={"function": {"description": "Transfer", "parameters": {
                "type": "object", "properties": {"summary": {"type": "string"}},
            }}},
        )]

    def get_db_hash(self):
        return "unchanged"

    def make_tool_call(self, **kwargs):
        return "private-tool-result"


def reply(text):
    return [TokenUsage(10, 2, 12, 0), TextDelta(text), Finish("stop")]


class RetailTraceTests(unittest.IsolatedAsyncioTestCase):
    async def evaluate(self, output, *flags):
        task = SimpleNamespace(id="0", user_scenario=SimpleNamespace(instructions="private-scenario"),
                               evaluation_criteria=None)
        provider = FakeProvider([
            reply("private-user"),
            [ToolCall("c1", "transfer_to_human_agents", {"summary": "private-arg"}), Finish("tool_calls")],
            reply("private-answer"),
            reply("private-user"), reply("private-answer"), reply("###STOP###"),
            reply('{"accepted":false,"defects":["private-defect"],"summary":"retry"}'),
            reply("private-rework"),
            reply('{"accepted":true,"defects":[],"summary":"ok"}'),
        ])
        adapter = SimpleNamespace(stream=provider.stream, aclose=AsyncMock())
        catalog = SimpleNamespace(build=AsyncMock(return_value=SimpleNamespace(provider=adapter)))
        config = SimpleNamespace(provider_name="fake", provider_config=None)
        upstream = (Environment, lambda split: [task], SimpleNamespace(WRITE="write", READ="read"))
        with patch.object(runner, "_load_official_tau2", return_value=upstream), \
                patch.object(runner, "default_provider_catalog", return_value=catalog), \
                patch.object(runner, "load_app_config", return_value=config):
            args = runner._parse_args(["--config", "unused", "--output", str(output), *flags])
            return await runner.run_official_eval(args)

    async def test_export_is_opt_in_and_preserves_raw_development_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = await self.evaluate(root / "plain")
            self.assertFalse((root / "plain/traces").exists())
            result = await self.evaluate(root, "--save-traces")
            self.assertEqual(result["errors"], [])
            self.assertEqual(result["comparison"], plain["comparison"])
            trial = root / "traces/task-000/trial-001"
            for name in ("t0", "t1"):
                folder = trial / name
                files = {"agent.jsonl", "user.jsonl", "timeline.json", "inspection.html"}
                if name == "t1":
                    files.update({"verifier-0.jsonl", "verifier-1.jsonl"})
                self.assertEqual({f.name for f in folder.iterdir()}, files)
                for path in folder.iterdir():
                    content = path.read_text(encoding="utf-8")
                    if path.suffix == ".jsonl":
                        self.assertTrue(content)
                        loaded = await load_files_trajectory_inspection(session_file=path)
                        self.assertTrue(loaded.inspection.turns)
                self.assertIn("default-src 'none'", (folder / "inspection.html").read_text(encoding="utf-8"))
                timeline = json.loads((folder / "timeline.json").read_text(encoding="utf-8"))
                self.assertEqual(timeline["result"]["resolved"], name == "t1")
                if name == "t0":
                    self.assertIn("transfer_to_human_agents", str(timeline["events"]))
                    self.assertIn("private-arg", str(timeline["events"]))
                    self.assertIn("private-policy", (folder / "agent.jsonl").read_text(encoding="utf-8"))
                    self.assertIn("private-tool-result", (folder / "agent.jsonl").read_text(encoding="utf-8"))
                else:
                    self.assertEqual([e["accepted"] for e in timeline["events"] if "accepted" in e],
                                     [False, True])
                    self.assertIn("rework", {e["phase"] for e in timeline["events"]})
                    self.assertIn("private-defect", str(timeline["events"]))
            resumed = await self.evaluate(root, "--save-traces", "--resume")
            self.assertEqual(resumed["total_requests_started"], 0)

    async def test_export_failure_preserves_trial_and_resume_does_not_repeat_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_export = runner.TrialTrace.export
            failed = False

            async def fail_after_export(self, *args, **kwargs):
                nonlocal failed
                if not failed:
                    failed = True
                    raise OSError("simulated disk error")
                await real_export(self, *args, **kwargs)

            with patch.object(runner.TrialTrace, "export", fail_after_export):
                result = await self.evaluate(root, "--save-traces")
            self.assertEqual(result["paired_trials_completed"], 1)
            self.assertEqual(result["errors_count"], 1)
            self.assertEqual(result["total_requests_started"], 9)
            self.assertEqual(len((root / "trials.jsonl").read_text().splitlines()), 1)
            resumed = await self.evaluate(root, "--save-traces", "--resume")
            self.assertEqual(resumed["total_requests_started"], 0)
            self.assertEqual(resumed["paired_trials_completed"], 1)
