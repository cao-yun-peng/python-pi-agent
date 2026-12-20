"""Single V10 model call and decision path for both approval and frozen replay."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from pi_agent_py.api import (
    AgentComponents,
    AgentRuntime,
    InMemoryEventSink,
    InMemorySessionStore,
    ModelPrice,
    ModelProvider,
    ToolCall,
    TrajectoryDiagnostics,
    build_trajectory_inspection,
)
from tau2_retail.safety import guard
from tau2_retail.traces import TrialTrace
from tau2_retail.verifier_schema import contract, diagnostics
from tau2_retail.write_checks import SYSTEM, Verdict, assess, request, required_checks


@dataclass(frozen=True)
class Verification:
    """Only diagnostics are safe to copy into a verdict event."""

    verdict: Verdict
    usage: TrajectoryDiagnostics
    diagnostics: dict[str, Any]
    evidence: dict[str, Any] = field(repr=False)


def _parse_response(raw: str) -> dict[str, Any]:
    try:
        obj = json.loads(raw)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _evidence(obj: dict[str, Any], call: ToolCall, dialogue: list[str], policy: str) -> dict[str, Any]:
    """Keep source IDs and flags only. Never log free-form evidence or customer data."""
    checks = obj.get("checks")
    checks = checks if isinstance(checks, dict) else {}
    disclosure = (
        "absent"
        if "disclosure" not in checks
        else "null"
        if checks["disclosure"] is None
        else "object"
        if isinstance(checks["disclosure"], dict)
        else "invalid"
    )
    proof = checks.get("disclosure")
    warning = proof.get("ok") if isinstance(proof, dict) else None
    allowed_refs = {f"D{i}" for i in range(1, len(dialogue) + 1)}
    allowed_refs.update(f"P{i}" for i, line in enumerate(policy.splitlines(), 1) if line.strip())
    sources = {}
    failed = []
    required = required_checks(call)
    for key in required:
        check = checks.get(key)
        if isinstance(check, dict):
            ref = check.get("source")
            sources[key] = ref if isinstance(ref, str) and ref in allowed_refs else None
            if check.get("ok") is False:
                failed.append(key)
    model = obj.get("decision")
    return dict(
        sources=sources,
        negative_checks=failed,
        model_decision=model if model in ("ALLOW", "BLOCK", "NEED_CONFIRMATION") else None,
        disclosure=disclosure,
        disclosure_ok=warning if type(warning) is bool else None,
        fixed_keys=checks.keys() == set(required),
    )


async def verify(
    call: ToolCall,
    facts: dict[str, Any],
    dialogue: list[str],
    policy: str,
    *,
    role: str,
    provider: ModelProvider,
    price: ModelPrice,
    fresh_after: int = 0,
    require_price: bool = False,
    trace: TrialTrace | None = None,
) -> Verification:
    """Return the verdict, usage, redacted diagnostics and transient evidence for scoring."""
    prompt = request(call, facts, dialogue, policy)
    spec = contract(prompt)
    store = InMemorySessionStore()
    sink = trace.sink(role) if trace else InMemoryEventSink()
    components = AgentComponents(
        provider=provider, tools=(), system_prompt=SYSTEM, max_model_requests=1, structured_output=spec
    )
    async with AgentRuntime(components, store, event_sink=sink, graceful_shutdown_seconds=0) as runtime:
        result = await runtime.run(role, prompt)
    review = await store.read_events(role)
    if trace:
        trace.sessions[role] = review
    diag = build_trajectory_inspection(role, review, observer_events=sink.events, price=price).diagnostics
    raw = result.message.content
    obj = _parse_response(raw)
    base = assess(
        raw, call, dialogue, policy, fresh_after=fresh_after, facts=facts, require_price=require_price
    )
    wire = diagnostics(raw, spec)
    evidence = _evidence(obj, call, dialogue, policy)
    verdict, safety = guard(
        call,
        dialogue,
        fresh_after,
        base,
        wire["wire_valid"],
        evidence["sources"],
        evidence["disclosure_ok"] is True,
    )
    return Verification(verdict, diag, {**wire, **evidence, **safety}, obj)
