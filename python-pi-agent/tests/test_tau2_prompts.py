"""Official Sierra prompt contracts for retail evaluation."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation" / "domains"))
from tau2_retail import official_runner as runner  # noqa: E402
from tau2_retail.prompts import OfficialTaskPrompts, prepare_official_prompts  # noqa: E402


def sample_task() -> SimpleNamespace:
    return SimpleNamespace(
        id="0",
        user_scenario=SimpleNamespace(instructions="test"),
        evaluation_criteria="private-answer",
    )


class OfficialPromptTests(unittest.TestCase):
    def test_legacy_prompt_flags_are_removed(self) -> None:
        for removed_flag in ("--user-prompt", "--agent-prompt", "--preview-user-prompt", "--preview-agent-prompt"):
            with self.subTest(flag=removed_flag), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                runner._parse_args(["--config", "unused", removed_flag])

    def test_preview_prompts_needs_no_config_or_provider(self) -> None:
        upstream = (lambda: SimpleNamespace(policy="preview-policy"), lambda split: [sample_task()], None)
        fake_prompts = {
            "0": OfficialTaskPrompts(
                user_text="official-user-text",
                user_persona_id="mamadou_diallo",
                agent_text="official-agent-text",
            )
        }
        output = io.StringIO()
        with patch.object(runner, "_load_official_tau2", return_value=upstream), \
                patch.object(runner, "prepare_official_prompts", return_value=fake_prompts), \
                patch.object(runner, "default_provider_catalog") as catalog, \
                redirect_stdout(output):
            runner.main(["--preview-prompts", "--limit", "1"])
        catalog.assert_not_called()
        data = json.loads(output.getvalue())
        self.assertEqual(data["task_id"], "0")
        self.assertEqual(data["user_persona_id"], "mamadou_diallo")
        self.assertEqual(data["user_prompt"], "official-user-text")
        self.assertEqual(data["agent_prompt"], "official-agent-text")
        self.assertEqual(data["user_prompt_sha256"], fake_prompts["0"].user_sha256)
        self.assertEqual(data["agent_prompt_sha256"], fake_prompts["0"].agent_sha256)

    def test_missing_tau2_dependency_raises_clear_runtime_error_without_fallback(self) -> None:
        with patch.dict(sys.modules, {"tau2": None, "tau2.multilingual.runtime": None}):
            with self.assertRaisesRegex(RuntimeError, "Official tau2 prompt dependency unavailable"):
                prepare_official_prompts([sample_task()], "store-policy")

    @unittest.skipUnless(os.environ.get("TAU2_REPO"), "set TAU2_REPO for local Sierra parity")
    def test_official_user_and_agent_prompts_match_upstream_for_all_114_retail_tasks(self) -> None:
        repo = Path(os.environ["TAU2_REPO"])
        get_environment, get_tasks, _ = runner._load_official_tau2(repo)
        env = get_environment()
        tasks = get_tasks(None)
        rendered = prepare_official_prompts(tasks, env.policy)

        from tau2.agent.llm_agent import LLMAgent
        from tau2.data_model.language import TaskSelection
        from tau2.multilingual.agent_guidance import localized_transfer_policy
        from tau2.multilingual.runtime import agent_language_guidance, load_language, resolve_task
        from tau2.user.user_simulator import UserSimulator

        language = load_language("en", "retail", mode="text", selection=TaskSelection(task_split_name=None))
        self.assertEqual([str(t.user_scenario) for t in tasks],
                         [str(t.user_scenario) for t in language.tasks])
        tools = env.get_tools()
        self.assertEqual(len(rendered), 114)
        for task in language.tasks:
            with self.subTest(task=task.id):
                context = resolve_task(language, task, 300)
                persona = context.persona
                assert persona is not None
                official_user = UserSimulator(
                    llm="unused",
                    instructions=str(task.user_scenario),
                    tools=None,
                    persona_config=persona,
                )
                guidance = agent_language_guidance(context, agent_voice_gender=None)
                domain_policy = localized_transfer_policy(
                    env.get_policy(), env.get_domain_name(), context.language
                ) + ("\n\n" + guidance if guidance else "")
                official_agent = LLMAgent(tools=tools, domain_policy=domain_policy, llm="unused")

                item = rendered[str(task.id)]
                self.assertEqual(item.user_text, official_user.system_prompt)
                self.assertEqual(item.user_persona_id, persona.persona_id)
                self.assertEqual(item.agent_text, official_agent.system_prompt)
                self.assertIn("Never make up or hallucinate information", item.user_text)
                self.assertIn("You cannot do both at the same time.", item.agent_text)

        code_mode_rendered = prepare_official_prompts(tasks[:1], env.policy, code_mode=True)["0"]
        self.assertEqual(code_mode_rendered.user_text, rendered["0"].user_text)
        self.assertIn("ptc_retail_query(code)", code_mode_rendered.agent_text)
        self.assertIn("You cannot do both at the same time.", code_mode_rendered.agent_text)
