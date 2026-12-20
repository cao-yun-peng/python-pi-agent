"""Run tau2 semantic checks through the same budgeted, cancellable provider.

The 114 English tasks use DB or DB + NL_ASSERTION. COMMUNICATE, if selected
by a task, is a separate per-fact semantic test, never a substring fallback.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
from types import FunctionType
from typing import Any

from pi_agent_py.api import (
    AgentComponents, AgentRuntime, InMemoryEventSink, InMemorySessionStore,
    Message, ModelPrice, ModelProvider, ProviderError, build_trajectory_inspection,
)

from tau2_retail.prompts import _offline_litellm_import


@dataclass
class Grade:
    communicate: bool | None = None
    assertions: bool | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    conservative_cost: float = 0.0
    cache_aware_cost: float = 0.0
    error: str | None = None


def reward_basis(task: Any) -> tuple[str, ...]:
    criteria = task.evaluation_criteria
    if criteria is None:
        return ("DB",)
    basis = tuple(getattr(item, "value", item) for item in criteria.reward_basis)
    if not basis or set(basis) - {"DB", "NL_ASSERTION", "COMMUNICATE"}:
        raise ValueError(f"Unsupported reward_basis for task {task.id}: {basis}")
    return basis


def check_judge_dependencies() -> None:
    with _offline_litellm_import():
        from tau2.evaluator.evaluator_communicate import CommunicateEvaluator  # noqa: F401
        from tau2.evaluator.evaluator_nl_assertions import NLAssertionsEvaluator  # noqa: F401


def _assertion_prompt(history: Sequence[Message], assertions: list[str]) -> tuple[str, str]:
    """Extract the pinned evaluator's inline prompt without invoking LiteLLM.

    d922290 exposes no prompt builder for NL assertions. Bind generate only in
    a private copy of this synchronous function's namespace. No module patch,
    global transport registration, or paid upstream request, even in parallel.
    """
    from tau2.evaluator.evaluator_nl_assertions import NLAssertionsEvaluator

    class PromptReady(Exception):
        pass

    def capture(*, messages: list[Any], **kwargs: object) -> None:
        raise PromptReady(messages[0].content, messages[1].content)

    method = NLAssertionsEvaluator.evaluate_nl_assertions.__func__
    render = FunctionType(method.__code__, {**method.__globals__, "generate": capture})
    try:
        render(NLAssertionsEvaluator, history, assertions)
    except PromptReady as ready:
        return ready.args[0], ready.args[1]
    raise RuntimeError("Unsupported tau2 NL assertion renderer")


async def grade_language(
    task: Any, history: Sequence[Message], provider: ModelProvider, price: ModelPrice, sid: str,
) -> Grade:
    grade = Grade()
    basis = reward_basis(task)
    criteria = task.evaluation_criteria

    async def ask(key: str, system: str, question: str) -> str | None:
        store, sink = InMemorySessionStore(), InMemoryEventSink()
        session = f"{sid}-judge-{key}"
        components = AgentComponents(provider=provider, system_prompt=system, max_model_requests=1)
        try:
            async with AgentRuntime(components, store, event_sink=sink, graceful_shutdown_seconds=0) as runtime:
                reply = await runtime.run(session, question)
        except ProviderError:
            # Do not replay the entire customer interaction for a grading outage.
            grade.error = "judge_provider_error"
            return None
        stats = build_trajectory_inspection(
            session, await store.read_events(session), observer_events=sink.events, price=price,
        ).diagnostics
        grade.input_tokens += stats.input_tokens
        grade.output_tokens += stats.output_tokens
        grade.cached_tokens += stats.cached_input_tokens
        grade.conservative_cost += stats.conservative_cost or 0.0
        grade.cache_aware_cost += stats.cache_aware_cost or 0.0
        return reply.message.content

    if "COMMUNICATE" in basis:
        from tau2.data_model.semantic_communication import SemanticCommunicateReply
        from tau2.evaluator.evaluator_communicate import (
            COMMUNICATE_JUDGE_SYSTEM_PROMPT, COMMUNICATE_JUDGE_USER_PROMPT_TEMPLATE,
            extract_json_from_llm_response,
        )
        transcript = "\n".join(f"{m.role}: {m.content}" for m in history
                               if m.role in ("user", "assistant") and m.content.strip())
        checks = []
        for index, fact in enumerate(criteria.communicate_info or []):
            question = COMMUNICATE_JUDGE_USER_PROMPT_TEMPLATE.format(info_str=fact, transcript=transcript)
            raw = await ask(f"comm-{index}", COMMUNICATE_JUDGE_SYSTEM_PROMPT, question)
            if raw is None:
                return grade
            try:
                checks.append(SemanticCommunicateReply.model_validate_json(
                    extract_json_from_llm_response(raw)).met)
            except ValueError:
                grade.error = "invalid_communication_verdict"
                return grade
        grade.communicate = all(checks)

    if "NL_ASSERTION" in basis:
        assertions = criteria.nl_assertions or []
        if not assertions:
            grade.assertions = True
            return grade
        raw = await ask("nl", *_assertion_prompt(history, assertions))
        if raw is None:
            return grade
        try:
            results = json.loads(raw)["results"]
            if not isinstance(results, list) or len(results) != len(assertions):
                raise ValueError("Incomplete verdict")
            if sorted(r["expectedOutcome"] for r in results) != sorted(assertions):
                raise ValueError("Wrong assertions")
            if not all(type(r["metExpectation"]) is bool and isinstance(r["reasoning"], str)
                       and r["reasoning"].strip() for r in results):
                raise ValueError("Invalid verdict")
            grade.assertions = all(r["metExpectation"] for r in results)
        except (KeyError, TypeError, ValueError):
            grade.error = "invalid_assertion_verdict"
    return grade
