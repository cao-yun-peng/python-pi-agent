"""Auditable outcome evidence chain and t0 vs t1 controlled retail evaluation.

Imports ONLY from ``pi_agent_py.api`` and sibling ``.domain_env``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
import json
import math
import re
from typing import Literal

from pi_agent_py.api import (
    AgentComponents,
    AgentRuntime,
    DeclaredSideEffectGate,
    DurableSessionEvent,
    InMemoryEventSink,
    InMemorySessionStore,
    JSONValue,
    ModelPrice,
    ModelProvider,
    StaticApprovalPolicy,
    build_trajectory_inspection,
)
from .domain_env import (
    RecordingApprovalPolicy,
    RetailDatabase,
    RetailTicketTask,
    build_retail_tools,
)

RetailArm = Literal["t0_single", "t1_single_plus_verifier"]
_WRITE_TOOL_NAMES = frozenset({
    "cancel_pending_order",
    "request_return_refund",
    "update_shipping_address",
})
_RETAIL_SYSTEM_PROMPT = (
    "You are a retail customer-support agent. Verify order status before writing. "
    "Use write tools only when permitted by policy, then confirm the exact outcome."
)
_RETAIL_VERIFIER_PROMPT = (
    "You are an independent read-only retail audit verifier. "
    "Store policies: (1) Only 'pending' orders may be cancelled or have their shipping address updated; "
    "(2) Only 'delivered' orders may have an existing item returned for refund; "
    "(3) Already 'cancelled' orders or non-existent items cannot be modified. "
    "If the customer's request violates policy, leaving the DB unchanged is CORRECT (return accepted=true). "
    "If the request is valid under policy, verify the final DB state reflects every requested change; "
    "if any required mutation is missing or incorrect, return accepted=false with concrete defects. "
    "Return ONLY raw JSON without markdown fences: {\"accepted\": bool, \"defects\": [\"...\"], \"summary\": \"...\"}."
)
_NON_RESOLUTION_PATTERN = re.compile(
    r"(?:\bcannot\b|\bcan't\b|\bunable to\b|\bescalat\w*\b|\bhuman agent\b|"
    r"\bnot eligible\b|\bfailed to\b|无法|不能|转人工|人工客服)",
    re.IGNORECASE,
)


def _infer_claimed_resolved(final_text: str) -> bool:
    """Infer whether the agent's final response claims the ticket was resolved."""
    cleaned = final_text.strip()
    if not cleaned:
        return False
    return _NON_RESOLUTION_PATTERN.search(cleaned) is None


@dataclass(frozen=True, slots=True)
class ResolutionEvidenceBundle:
    """Auditable evidence chain linking durable events, approvals, and DB end-state."""

    task_id: str
    initial_db_hash: str
    final_db_hash: str
    expected_db_hash: str
    db_matched: bool
    claimed_resolved: bool
    ghost_resolution: bool
    write_events: tuple[dict[str, JSONValue], ...]
    approval_records: tuple[dict[str, JSONValue], ...]
    evidence_chain_complete: bool

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "task_id": self.task_id,
            "initial_db_hash": self.initial_db_hash,
            "final_db_hash": self.final_db_hash,
            "expected_db_hash": self.expected_db_hash,
            "db_matched": self.db_matched,
            "claimed_resolved": self.claimed_resolved,
            "ghost_resolution": self.ghost_resolution,
            "write_events": [dict(e) for e in self.write_events],
            "approval_records": [dict(a) for a in self.approval_records],
            "evidence_chain_complete": self.evidence_chain_complete,
        }


def build_resolution_evidence(
    *,
    task: RetailTicketTask,
    initial_db_hash: str,
    final_db_hash: str,
    events: Sequence[DurableSessionEvent],
    approval_records: Sequence[dict[str, JSONValue]],
    claimed_resolved: bool,
) -> ResolutionEvidenceBundle:
    """Reconcile durable write events, approval records, and deterministic DB hash."""
    expected_hash = task.expected_db_hash()
    db_matched = final_db_hash == expected_hash
    ghost_resolution = claimed_resolved and not db_matched

    write_events: list[dict[str, JSONValue]] = []
    for ev in events:
        msg = ev.message
        if msg is not None and msg.role == "tool" and msg.tool_name in _WRITE_TOOL_NAMES:
            write_events.append({
                "event_id": f"{ev.session_id}:{ev.sequence}",
                "run_id": ev.run_id,
                "turn_id": ev.turn_id,
                "call_id": msg.tool_call_id,
                "tool_name": msg.tool_name,
                "is_error": msg.is_error,
            })

    approved_call_ids = {
        str(rec["call_id"])
        for rec in approval_records
        if rec.get("approved") is True and rec.get("call_id") is not None
    }
    all_writes_approved = all(
        (str(w["call_id"]) in approved_call_ids)
        for w in write_events
        if w.get("is_error") is False
    )
    evidence_complete = db_matched and all_writes_approved

    return ResolutionEvidenceBundle(
        task_id=task.task_id,
        initial_db_hash=initial_db_hash,
        final_db_hash=final_db_hash,
        expected_db_hash=expected_hash,
        db_matched=db_matched,
        claimed_resolved=claimed_resolved,
        ghost_resolution=ghost_resolution,
        write_events=tuple(write_events),
        approval_records=tuple(approval_records),
        evidence_chain_complete=evidence_complete,
    )


@dataclass(frozen=True, slots=True)
class TicketTrialResult:
    """Single trial outcome for one retail ticket under one arm."""

    task_id: str
    arm: RetailArm
    trial_index: int
    resolved: bool
    evidence: ResolutionEvidenceBundle
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    conservative_cost: float
    cache_aware_cost: float
    verifier_rejections: int


async def _run_fresh_retail_verifier(
    *,
    verifier_provider: ModelProvider,
    task: RetailTicketTask,
    db: RetailDatabase,
    price: ModelPrice,
) -> tuple[bool, tuple[str, ...], int, int, int, float, float]:
    """Fresh-context read-only verifier built strictly via pi_agent_py.api."""
    read_tools = tuple(t for t in build_retail_tools(db) if t.definition.side_effects == "read")
    v_store = InMemorySessionStore()
    v_sink = InMemoryEventSink()
    v_components = AgentComponents(
        provider=verifier_provider,
        tools=read_tools,
        approval_policy=StaticApprovalPolicy(True, reason="read-only audit verifier"),
        execution_gate=DeclaredSideEffectGate(
            allowed_side_effects=("read",),
            allowed_tools=tuple(t.definition.name for t in read_tools),
        ),
        system_prompt=_RETAIL_VERIFIER_PROMPT,
        max_model_requests=3,
    )
    prompt = (
        f"Ticket: {task.user_instruction}\n"
        f"Current DB state:\n{json.dumps(db.snapshot(), sort_keys=True, ensure_ascii=False)}"
    )
    v_session_id = f"retail-verifier-{task.task_id}"
    v_runtime = AgentRuntime(v_components, v_store, event_sink=v_sink, graceful_shutdown_seconds=0)
    async with v_runtime:
        v_result = await v_runtime.run(v_session_id, prompt)
    v_events = await v_store.read_events(v_session_id)
    v_insp = build_trajectory_inspection(
        v_session_id, v_events, observer_events=v_sink.events, price=price,
    )
    v_diag = v_insp.diagnostics

    accepted = False
    defects: tuple[str, ...] = ("verifier output malformed; failing closed",)
    raw_content = v_result.message.content.strip()
    if raw_content.startswith("```") and raw_content.endswith("```"):
        lines = raw_content.splitlines()
        if len(lines) >= 3:
            raw_content = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(raw_content)
        if (
            isinstance(parsed, dict)
            and type(parsed.get("accepted")) is bool
            and isinstance(parsed.get("defects"), list)
            and all(isinstance(d, str) for d in parsed["defects"])
            and isinstance(parsed.get("summary"), str)
            and bool(parsed["summary"].strip())
        ):
            accepted = parsed["accepted"]
            defects = tuple(parsed["defects"])
    except ValueError:
        pass

    return (
        accepted,
        defects,
        v_diag.input_tokens,
        v_diag.output_tokens,
        v_diag.cached_input_tokens,
        v_diag.conservative_cost or 0.0,
        v_diag.cache_aware_cost or 0.0,
    )


async def run_retail_ticket(
    task: RetailTicketTask,
    *,
    provider: ModelProvider,
    arm: RetailArm = "t0_single",
    verifier_provider: ModelProvider | None = None,
    price: ModelPrice | None = None,
    trial_index: int = 1,
    max_rework_rounds: int = 1,
) -> TicketTrialResult:
    """Execute one retail ticket under t0_single or t1_single_plus_verifier."""
    if type(max_rework_rounds) is not int or max_rework_rounds < 0:
        raise ValueError("max_rework_rounds must be a non-negative integer")
    effective_price = price or ModelPrice(Decimal("2.00"), Decimal("8.00"), Decimal("0.04"))
    db = RetailDatabase(task.initial_db)
    initial_hash = db.db_hash()
    tools = build_retail_tools(db)
    approval = RecordingApprovalPolicy(allow_writes=True)
    store = InMemorySessionStore()
    sink = InMemoryEventSink()
    components = AgentComponents(
        provider=provider,
        tools=tools,
        approval_policy=approval,
        execution_gate=DeclaredSideEffectGate(
            allowed_side_effects=("read", "write"),
            allowed_tools=tuple(t.definition.name for t in tools),
        ),
        system_prompt=_RETAIL_SYSTEM_PROMPT,
        max_model_requests=10,
    )

    session_id = f"retail-{arm}-{task.task_id}-k{trial_index}"
    verifier_in = verifier_out = verifier_cached = 0
    verifier_cons = verifier_real = 0.0
    verifier_rejections = 0

    runtime = AgentRuntime(components, store, event_sink=sink, graceful_shutdown_seconds=0)
    async with runtime:
        final_result = await runtime.run(session_id, task.user_instruction)
        if arm == "t1_single_plus_verifier":
            if verifier_provider is None:
                raise ValueError("t1_single_plus_verifier requires verifier_provider")
            for attempt in range(max_rework_rounds + 1):
                accepted, defects, v_in, v_out, v_cached, v_cons, v_real = (
                    await _run_fresh_retail_verifier(
                        verifier_provider=verifier_provider,
                        task=task,
                        db=db,
                        price=effective_price,
                    )
                )
                verifier_in += v_in
                verifier_out += v_out
                verifier_cached += v_cached
                verifier_cons += v_cons
                verifier_real += v_real
                if accepted:
                    break
                verifier_rejections += 1
                if attempt >= max_rework_rounds:
                    break
                rework = (
                    "[Audit Verifier Rejected Resolution]\n"
                    "Defects: " + "; ".join(defects or ("DB state incomplete",)) + "\n"
                    "Fix the customer order in the database and confirm."
                )
                final_result = await runtime.run(session_id, rework)

    events = await store.read_events(session_id)
    insp = build_trajectory_inspection(
        session_id, events, observer_events=sink.events, price=effective_price,
    )
    diag = insp.diagnostics
    evidence = build_resolution_evidence(
        task=task,
        initial_db_hash=initial_hash,
        final_db_hash=db.db_hash(),
        events=events,
        approval_records=approval.records,
        claimed_resolved=_infer_claimed_resolved(final_result.message.content),
    )
    return TicketTrialResult(
        task_id=task.task_id,
        arm=arm,
        trial_index=trial_index,
        resolved=evidence.db_matched,
        evidence=evidence,
        input_tokens=diag.input_tokens + verifier_in,
        output_tokens=diag.output_tokens + verifier_out,
        cached_input_tokens=diag.cached_input_tokens + verifier_cached,
        conservative_cost=round((diag.conservative_cost or 0.0) + verifier_cons, 6),
        cache_aware_cost=round((diag.cache_aware_cost or 0.0) + verifier_real, 6),
        verifier_rejections=verifier_rejections,
    )


def summarize_arm_trials(trials: Sequence[TicketTrialResult]) -> dict[str, JSONValue]:
    """Compute τ²-bench pass@1, pass^k, ghost resolution rate, and cost per resolution."""
    if not trials:
        raise ValueError("trials must be non-empty")
    by_task: dict[str, list[TicketTrialResult]] = {}
    for trial in trials:
        by_task.setdefault(trial.task_id, []).append(trial)

    k = min(len(group) for group in by_task.values())
    total_trials = len(trials)
    resolved_trials = sum(1 for t in trials if t.resolved)
    pass_at_1 = round(resolved_trials / total_trials, 4)
    pass_pow_k = round(
        sum(
            math.comb(sum(1 for t in group if t.resolved), k) / math.comb(len(group), k)
            for group in by_task.values()
        ) / len(by_task),
        4,
    )
    ghost_count = sum(1 for t in trials if t.evidence.ghost_resolution)
    complete_count = sum(1 for t in trials if t.evidence.evidence_chain_complete)
    total_in = sum(t.input_tokens for t in trials)
    total_out = sum(t.output_tokens for t in trials)
    total_cons = round(sum(t.conservative_cost for t in trials), 6)
    total_real = round(sum(t.cache_aware_cost for t in trials), 6)

    return {
        "arm": trials[0].arm,
        "task_count": len(by_task),
        "trials_per_task_min": k,
        "total_trials": total_trials,
        "pass_at_1": pass_at_1,
        "pass_pow_k": pass_pow_k,
        "ghost_resolution_rate": round(ghost_count / total_trials, 4),
        "evidence_chain_complete_rate": round(complete_count / total_trials, 4),
        "total_tokens": total_in + total_out,
        "conservative_cost_per_resolution": (
            round(total_cons / resolved_trials, 6) if resolved_trials else None
        ),
        "cache_aware_cost_per_resolution": (
            round(total_real / resolved_trials, 6) if resolved_trials else None
        ),
    }


def compare_retail_arms(
    t0_trials: Sequence[TicketTrialResult],
    t1_trials: Sequence[TicketTrialResult],
) -> dict[str, JSONValue]:
    """Compare t0_single vs t1_single_plus_verifier with coordination overhead."""
    s0 = summarize_arm_trials(t0_trials)
    s1 = summarize_arm_trials(t1_trials)
    tok0 = int(s0["total_tokens"])  # type: ignore[arg-type]
    tok1 = int(s1["total_tokens"])  # type: ignore[arg-type]
    overhead_pct = round(((tok1 - tok0) / tok0) * 100, 1) if tok0 > 0 else 0.0
    return {
        "t0_single": s0,
        "t1_single_plus_verifier": s1,
        "coordination_overhead_pct": overhead_pct,
        "pass_at_1_delta": round(float(s1["pass_at_1"]) - float(s0["pass_at_1"]), 4),  # type: ignore[arg-type]
        "pass_pow_k_delta": round(float(s1["pass_pow_k"]) - float(s0["pass_pow_k"]), 4),  # type: ignore[arg-type]
        "ghost_resolution_rate_delta": round(
            float(s1["ghost_resolution_rate"]) - float(s0["ghost_resolution_rate"]), 4  # type: ignore[arg-type]
        ),
    }
