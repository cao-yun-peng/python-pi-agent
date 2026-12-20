"""Render official Sierra tau2-bench customer and support-agent system prompts."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from typing import Any, Iterator, Protocol

PERSONA_SEED = 300  # tau2 default. Deterministic persona assignment; does not seed model sampling.
DATASET = "retail_en_114"

_CODE_MODE_INSTRUCTION_ADDENDUM = """For ALL read-only lookups, variant filtering, and price calculations, call `ptc_retail_query(code)` with a short Python script.
Inside `ptc_retail_query`, these read-only helper functions are pre-bound (no imports allowed; `json` is pre-bound; use `print(...)` to return concise results):
- `find_user_id_by_name_zip(first_name, last_name, zip) -> str`
- `find_user_id_by_email(email) -> str`
- `get_user_details(user_id) -> dict`
- `get_order_details(order_id) -> dict`
- `get_product_details(product_id) -> dict`
- `get_item_details(item_id) -> dict`
- `list_all_product_types() -> dict`

Batch related lookups and filter product variants in ONE `ptc_retail_query` script, printing only the concise facts you need. Use external write tools ONLY for confirmed mutations."""


class ScenarioTask(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def user_scenario(self) -> object: ...


@dataclass(frozen=True, slots=True)
class OfficialTaskPrompts:
    user_text: str
    user_persona_id: str
    agent_text: str
    greeting: str = "Hi! How can I help you today?"

    @property
    def user_sha256(self) -> str:
        return sha256(self.user_text.encode("utf-8")).hexdigest()

    @property
    def agent_sha256(self) -> str:
        return sha256(self.agent_text.encode("utf-8")).hexdigest()


@contextmanager
def _offline_litellm_import() -> Iterator[None]:
    # tau2.user and tau2.agent import LiteLLM even for prompt rendering. Keep pricing lookup offline.
    previous = os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP")
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    try:
        yield
    except ImportError as exc:
        raise RuntimeError(
            f"Official tau2 prompt dependency unavailable ({exc.name}). "
            "Check the tau2 checkout and optional dependencies in tau2_retail/README.md."
        ) from exc
    finally:
        if previous is None:
            os.environ.pop("LITELLM_LOCAL_MODEL_COST_MAP", None)
        else:
            os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = previous


def load_retail_language(split: str | None = None) -> Any:
    """Select the English registry, including the reviewed replacements."""
    with _offline_litellm_import():
        from tau2.data_model.language import TaskSelection
        from tau2.multilingual.runtime import load_language

        language = load_language(
            "en", "retail", mode="text", selection=TaskSelection(task_split_name=split),
        )
    if split is None and len(language.tasks) != 114:
        raise ValueError(f"{DATASET} requires 114 tasks, got {len(language.tasks)}")
    return language


def english_tasks(split: str | None = None) -> list[Any]:
    return list(load_retail_language(split).tasks)


def prepare_official_prompts(
    tasks: Sequence[ScenarioTask],
    policy: str,
    *,
    code_mode: bool = False,
) -> dict[str, OfficialTaskPrompts]:
    """Freeze official customer and support-agent prompts per task across arms, retries and repetitions."""
    with _offline_litellm_import():
        from tau2.agent.llm_agent import AGENT_INSTRUCTION, SYSTEM_PROMPT
        from tau2.multilingual.agent_guidance import localized_transfer_policy
        from tau2.multilingual.runtime import agent_language_guidance, resolve_task
        from tau2.user.guidelines import simulation_guidelines
        from tau2.user.user_simulator import build_user_system_prompt

    language = load_retail_language()
    agent_instruction = (
        f"{AGENT_INSTRUCTION}\n\n{_CODE_MODE_INSTRUCTION_ADDENDUM}"
        if code_mode
        else AGENT_INSTRUCTION
    )
    prompts: dict[str, OfficialTaskPrompts] = {}
    for task in tasks:
        if task.user_scenario != language.task_index[task.id].user_scenario:
            raise ValueError(f"Task {task.id} does not match {DATASET}")
        context = resolve_task(language, task, PERSONA_SEED)
        persona = context.persona
        if persona is None:
            raise ValueError(f"Missing official English retail persona for task {task.id}")

        guidelines = simulation_guidelines(persona, mode="text", use_tools=False)
        user_text = build_user_system_prompt(
            str(task.user_scenario),
            persona_config=persona,
            mode="text",
            guidelines=guidelines,
        )

        guidance = agent_language_guidance(context, agent_voice_gender=None)
        base_policy = localized_transfer_policy(policy, "retail", context.language)
        domain_policy = base_policy + ("\n\n" + guidance if guidance else "")
        agent_text = SYSTEM_PROMPT.format(
            agent_instruction=agent_instruction,
            domain_policy=domain_policy,
        )
        prompts[str(task.id)] = OfficialTaskPrompts(
            user_text=user_text,
            user_persona_id=persona.persona_id,
            agent_text=agent_text,
            greeting=context.agent_greeting,
        )
    return prompts
