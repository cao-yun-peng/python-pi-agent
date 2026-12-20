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
from tau2_retail.prompts import OfficialTaskPrompts  # noqa: E402


class Environment:
    policy = "private-policy"
    tools = SimpleNamespace(tool_type=lambda name: "read")

    def get_tools(self):
        return [SimpleNamespace(
            name="transfer_to_human_agents",
            openai_schema={"function": {"description": "Transfer", "parameters": {
                "type": "object", "properties": {"summary": {"type": "string"}},
            }}},
        ), SimpleNamespace(name="get_order_details", openai_schema={"function": {
            "parameters": {"type": "object", "properties": {}},
        }})]

    def get_db_hash(self):
        return "unchanged"

    def make_tool_call(self, **kwargs):
        return "private-tool-result"

    def sync_tools(self):
        pass

    def to_json_str(self, value):
        return value


def reply(text):
    return [TokenUsage(10, 2, 12, 0), TextDelta(text), Finish("stop")]


def default_prompts() -> dict[str, OfficialTaskPrompts]:
    return {
        "0": OfficialTaskPrompts(
            user_text="official-user-prompt: private-scenario",
            user_persona_id="mamadou_diallo",
            agent_text="official-agent-prompt: private-policy",
        )
    }


class RetailTraceTests(unittest.IsolatedAsyncioTestCase):
    async def evaluate(self, output, *flags, prompts=None, verifier=None):
        task = SimpleNamespace(id="0", user_scenario=SimpleNamespace(instructions="private-scenario"),
                               evaluation_criteria=None)
        provider = FakeProvider([
            reply("private-user"),
            [ToolCall("c1", "transfer_to_human_agents", {"summary": "private-arg"}), Finish("tool_calls")],
            reply("private-answer"),
            reply("###TRANSFER###"),
            reply("private-user"), reply("private-answer"), reply("###STOP###"),
            [ToolCall("lookup-0", "get_order_details", {}), Finish("tool_calls")],
            reply(verifier or '{"accepted":false,"defects":["private-defect"],"summary":"retry"}'),
            reply("private-rework"),
            [ToolCall("lookup-1", "get_order_details", {}), Finish("tool_calls")],
            reply('{"accepted":true,"defects":[],"summary":"ok"}'),
        ])
        adapter = SimpleNamespace(stream=provider.stream, aclose=AsyncMock())
        catalog = SimpleNamespace(build=AsyncMock(return_value=SimpleNamespace(provider=adapter)))
        config = SimpleNamespace(provider_name="fake", provider_config=None)
        upstream = (Environment, lambda split: [task], SimpleNamespace(WRITE="write", READ="read"))
        active_prompts = prompts or default_prompts()
        with patch.object(runner, "_load_official_tau2", return_value=upstream), \
                patch.object(runner, "prepare_official_prompts", return_value=active_prompts), \
                patch.object(runner, "default_provider_catalog", return_value=catalog), \
                patch.object(runner, "load_app_config", return_value=config):
            args = runner._parse_args(["--config", "unused", "--output", str(output), *flags])
            result = await runner.run_official_eval(args)
            if provider.requests:
                self.assertEqual([m.role for m in provider.requests[1]], ["system", "assistant", "user"])
                self.assertEqual(provider.requests[1][1].content, provider.requests[0][-1].content)
            return result

    async def test_manifest_blocks_changed_protocol_and_duplicate_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = await self.evaluate(root)
            manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["dataset"], "retail_en_114")
            self.assertNotIn("private-", json.dumps(manifest))
            self.assertEqual(result["t0_trials"][0]["termination_reason"], "USER_TRANSFER")
            self.assertEqual(result["t1_trials"][0]["turns"], 1)
            for flags in (("--k", "2"), ("--arm-mode", "code_mode"), ("--max-turns", "3")):
                with self.assertRaisesRegex(ValueError, "manifest"):
                    await self.evaluate(root, "--resume", *flags)
            changed = await self.evaluate(root, "--resume", "--concurrency", "2", "--max-cost-cny", "5")
            self.assertEqual(changed["total_requests_started"], 0)
            path = root / "trials.jsonl"
            path.write_bytes(path.read_bytes() * 2)
            with self.assertRaisesRegex(ValueError, "duplicate"):
                await self.evaluate(root, "--resume")

    async def test_bad_verdict_does_not_trigger_rework(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = await self.evaluate(Path(tmp), verifier="invalid")
            self.assertEqual(result["t1_trials"][0]["verifier_status"], "INCONCLUSIVE")
            self.assertEqual(result["t1_trials"][0]["verifier_rejections"], 0)
            self.assertEqual(result["total_requests_started"], 9)

    async def test_official_prompts_are_shared_by_arms_and_resume_checks_digests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prompts = default_prompts()
            item = prompts["0"]
            result = await self.evaluate(root, "--save-traces", prompts=prompts)
            for name in ("t0", "t1"):
                u_path = root / "traces/task-000/trial-001" / name / "user.jsonl"
                u_first = json.loads(u_path.read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(u_first["message"]["content"], item.user_text)
                a_path = root / "traces/task-000/trial-001" / name / "agent.jsonl"
                a_first = json.loads(a_path.read_text(encoding="utf-8").splitlines()[0])
                self.assertEqual(a_first["message"]["content"], item.agent_text)
                trial = result[f"{name}_trials"][0]
                self.assertEqual(trial["user_prompt_sha256"], item.user_sha256)
                self.assertEqual(trial["user_persona_id"], "mamadou_diallo")
                self.assertEqual(trial["agent_prompt_sha256"], item.agent_sha256)
            self.assertEqual(result["user_persona_seed"], 300)
            results_text = (root / "results.json").read_text(encoding="utf-8")
            self.assertNotIn(item.user_text, results_text)
            self.assertNotIn(item.agent_text, results_text)

            resumed = await self.evaluate(root, "--resume", prompts=prompts)
            self.assertEqual(resumed["total_requests_started"], 0)

            changed_user = {
                "0": OfficialTaskPrompts("different-user", "mamadou_diallo", item.agent_text)
            }
            with self.assertRaisesRegex(ValueError, "prompt"):
                await self.evaluate(root, "--resume", prompts=changed_user)

            changed_agent = {
                "0": OfficialTaskPrompts(item.user_text, "mamadou_diallo", "different-agent")
            }
            with self.assertRaisesRegex(ValueError, "prompt"):
                await self.evaluate(root, "--resume", prompts=changed_agent)

    async def test_legacy_progress_without_official_digests_cannot_be_resumed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            await self.evaluate(root)
            path = root / "trials.jsonl"
            row = json.loads(path.read_text(encoding="utf-8"))
            for trial in row.values():
                for key in ("user_persona_id", "user_prompt_sha256", "agent_prompt_sha256"):
                    trial.pop(key, None)
            path.write_text(json.dumps(row) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "prompt"):
                await self.evaluate(root, "--resume")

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
                self.assertEqual(timeline["result"]["project_resolved"], name == "t1")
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
            self.assertEqual(result["total_requests_started"], 12)
            self.assertEqual(len((root / "trials.jsonl").read_text(encoding="utf-8").splitlines()), 1)
            resumed = await self.evaluate(root, "--save-traces", "--resume")
            self.assertEqual(resumed["total_requests_started"], 0)
            self.assertEqual(resumed["paired_trials_completed"], 1)
