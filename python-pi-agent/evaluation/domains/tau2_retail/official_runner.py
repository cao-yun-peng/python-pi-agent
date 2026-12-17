"""Official Sierra tau2-bench retail (114 tasks) adapter & runner via pi_agent_py.api.

Imports ONLY stdlib, ``pi_agent_py.api``, sibling ``tau2_retail.run_eval`` (budget guard),
and lazily loads the cloned official ``sierra-research/tau2-bench`` retail environment.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
import io
import json
from pathlib import Path
import sys
import types
from typing import Any, Literal

from pi_agent_py.api import (
    AgentComponents,
    AgentRuntime,
    ApprovalDecision,
    DeclaredSideEffectGate,
    FunctionTool,
    InMemoryEventSink,
    InMemorySessionStore,
    JSONObject,
    JSONValue,
    ModelPrice,
    ModelProvider,
    StaticApprovalPolicy,
    ToolDefinition,
    ToolExecutionContext,
    ToolOutput,
    build_trajectory_inspection,
    default_provider_catalog,
    load_app_config,
)

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR.parent))

from tau2_retail.common import (  # noqa: E402
    BudgetGuardedProvider,
    RetailBudgetExceededError,
    compute_pass_pow_k,
    infer_claimed_resolved,
    is_ghost_resolution,
    parse_verifier_verdict,
    run_with_retry,
)

from tau2_retail.traces import TrialTrace  # noqa: E402

OfficialArm = Literal["t0_single", "t1_single_plus_verifier", "t_ptc_code_mode"]

_USER_STOP_TOKENS = ("###STOP###", "###TRANSFER###", "###OUT-OF-SCOPE###")

_USER_SIM_SYSTEM_TEMPLATE = """You are playing the role of a retail customer contacting customer support.
Follow your scenario instructions faithfully.
Rules:
- Stay in character as the customer; never act as the support agent.
- Reveal details naturally as needed or when the agent asks.
- When the agent asks you to confirm an action (cancel, modify, return, exchange), confirm clearly if it matches your goal.
- Once ALL of your goals have been completely addressed (or if the agent transfers you to a human / clearly cannot help), reply with ONLY the exact token `###STOP###`.
- Do NOT output `###STOP###` until the agent has actually confirmed completing your requested changes.

<scenario>
{scenario}
</scenario>
"""

_AGENT_SYSTEM_TEMPLATE = """You are a helpful retail customer-support agent.
Follow the store policy strictly, verify user and order details using your read tools before making changes, obtain explicit user confirmation before impactful write actions, and execute the required write tools before telling the customer an action is complete.

<policy>
{policy}
</policy>
"""

_AGENT_CODE_MODE_SYSTEM_TEMPLATE = """You are a helpful retail customer-support agent operating in Code Mode.
Follow the store policy strictly, obtain explicit user confirmation before impactful write actions, and execute the required write tools before telling the customer an action is complete.

For ALL read-only lookups, variant filtering, and price calculations, call `ptc_retail_query(code)` with a short Python script.
Inside `ptc_retail_query`, these read-only helper functions are pre-bound (no imports allowed; `json` is pre-bound; use `print(...)` to return concise results):
- `find_user_id_by_name_zip(first_name, last_name, zip) -> str`
- `find_user_id_by_email(email) -> str`
- `get_user_details(user_id) -> dict`
- `get_order_details(order_id) -> dict`
- `get_product_details(product_id) -> dict`
- `get_item_details(item_id) -> dict`
- `list_all_product_types() -> dict`

Batch related lookups and filter product variants in ONE `ptc_retail_query` script (e.g., find user + inspect orders + filter matching available `item_id`s + compute price differences), printing only the concise facts you need.
Use the external write tools ONLY for confirmed mutations.

<policy>
{policy}
</policy>
"""

_VERIFIER_SYSTEM_TEMPLATE = """You are an independent read-only retail audit verifier.
Review the customer-agent conversation and inspect the live database using your read-only tools.
Check whether EVERY action requested and confirmed by the customer (cancellations, address edits, item modifications, exchanges, returns, payment method updates) has been accurately applied to the database according to store policy.
If the customer's request was out of policy or required transfer to human agents and was handled per policy, return accepted=true.
If any confirmed database mutation is missing, incomplete, or applied to the wrong order/item/payment method, return accepted=false with concrete defects.
Return ONLY raw JSON without markdown fences: {{"accepted": bool, "defects": ["..."], "summary": "..."}}.

<policy>
{policy}
</policy>
"""


class _RecordingApproval:
    """Records every write-tool approval for auditable evidence."""

    def __init__(self) -> None:
        self.records: list[dict[str, JSONValue]] = []

    async def review(self, context: ToolExecutionContext) -> ApprovalDecision:
        if context.definition.side_effects == "write":
            self.records.append({
                "call_id": context.call.id,
                "tool_name": context.definition.name,
                "side_effects": context.definition.side_effects,
                "approved": True,
            })
        return ApprovalDecision(approved=True, reason="retail policy permitted")


@dataclass(frozen=True, slots=True)
class OfficialTrialResult:
    task_id: str
    arm: OfficialArm
    trial_index: int
    resolved: bool
    db_matched: bool
    communicate_matched: bool
    transfer_matched: bool
    ghost_resolution: bool
    turns: int
    write_calls: int
    verifier_rejections: int
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    conservative_cost: float
    cache_aware_cost: float
    ptc_calls: int = 0


def _load_official_tau2(tau2_repo: Path) -> tuple[Any, Any, Any]:
    """Lazily load official tau2-bench retail get_environment, get_tasks, ToolType."""
    src_dir = (tau2_repo / "src").resolve()
    if not src_dir.is_dir():
        raise FileNotFoundError(f"official tau2-bench src directory not found: {src_dir}")
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    if "tau2" not in sys.modules:
        pkg = types.ModuleType("tau2")
        pkg.__path__ = [str(src_dir / "tau2")]
        sys.modules["tau2"] = pkg
    from tau2.domains.retail.environment import get_environment, get_tasks
    from tau2.environment.toolkit import ToolType

    return get_environment, get_tasks, ToolType


def _format_user_scenario(task: Any) -> str:
    instr = task.user_scenario.instructions
    if isinstance(instr, str):
        return instr
    parts: list[str] = []
    if getattr(instr, "reason_for_call", None):
        parts.append(f"Reason for call: {instr.reason_for_call}")
    if getattr(instr, "known_info", None):
        parts.append(f"Known info: {instr.known_info}")
    if getattr(instr, "unknown_info", None):
        parts.append(f"Unknown info: {instr.unknown_info}")
    if getattr(instr, "task_instructions", None):
        parts.append(f"Behavioral instructions: {instr.task_instructions}")
    return "\n".join(parts)


_PTC_SAFE_BUILTINS: dict[str, Any] = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "float": float,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "max": max,
    "min": min,
    "range": range,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
}


def _validate_ptc_ast(code: str) -> None:
    tree = ast.parse(code, mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise ValueError("imports are not allowed inside ptc_retail_query")
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise ValueError(f"dunder attribute access not allowed: {node.attr}")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise ValueError(f"dunder name access not allowed: {node.id}")


def _to_plain_data(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    if hasattr(value, "model_dump"):
        return value.model_dump()
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _build_ptc_retail_query_tool(env: Any, tool_type_enum: Any) -> FunctionTool:
    """Build one read-only PTC sandbox tool replacing all 7 READ tools + calculate."""
    read_helpers: dict[str, Any] = {}
    for tool in env.get_tools():
        if env.tools.tool_type(tool.name) == tool_type_enum.READ:
            p_names = tuple(tool.openai_schema["function"]["parameters"].get("properties", {}).keys())

            def _make_helper(t_name: str, param_names: tuple[str, ...]):
                def _helper(*args: Any, **kwargs: Any) -> Any:
                    if args:
                        for p_name, val in zip(param_names, args):
                            kwargs.setdefault(p_name, val)
                    raw = env.make_tool_call(tool_name=t_name, requestor="assistant", **kwargs)
                    return _to_plain_data(raw)
                return _helper

            read_helpers[tool.name] = _make_helper(tool.name, p_names)

    async def _run_ptc(arguments: JSONObject, ctx: ToolExecutionContext) -> ToolOutput:
        del ctx
        code = str(arguments.get("code", "")).strip()
        if not code:
            return ToolOutput(content="Error: code must be non-empty", is_error=True)
        try:
            _validate_ptc_ast(code)
            buf = io.StringIO()
            safe_globals: dict[str, Any] = {
                "__builtins__": dict(_PTC_SAFE_BUILTINS, print=lambda *a, **kw: print(*a, file=buf, **kw)),
                "json": json,
                **read_helpers,
            }
            exec(compile(code, "<ptc_retail_query>", "exec"), safe_globals, safe_globals)
            out = buf.getvalue().strip()
            if not out:
                out = "(no output; remember to call print(...) with your concise findings)"
            if len(out) > 6000:
                out = out[:6000] + "\n...[truncated]"
            return ToolOutput(content=out, is_error=False)
        except Exception as err:
            return ToolOutput(content=f"Error: {type(err).__name__}: {err}", is_error=True)

    return FunctionTool(
        ToolDefinition(
            name="ptc_retail_query",
            description=(
                "Execute a short read-only Python script with pre-bound retail lookup helpers "
                "(find_user_id_by_name_zip, find_user_id_by_email, get_user_details, "
                "get_order_details, get_product_details, get_item_details, list_all_product_types) "
                "and `json`. Use print(...) to return concise filtered results."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "Short Python snippet using pre-bound read helpers and print(...).",
                    }
                },
                "required": ["code"],
                "additionalProperties": False,
            },
            side_effects="read",
            requires_approval=False,
            retry_safe=True,
            replay_safe=True,
        ),
        _run_ptc,
    )


def _wrap_tau2_tools(
    env: Any,
    tool_type_enum: Any,
    *,
    read_only: bool = False,
    code_mode: bool = False,
) -> tuple[FunctionTool, ...]:
    """Wrap official tau2-bench retail tools as pi_agent_py.api FunctionTools."""
    wrapped: list[FunctionTool] = []
    if code_mode:
        wrapped.append(_build_ptc_retail_query_tool(env, tool_type_enum))
    for tool in env.get_tools():
        ttype = env.tools.tool_type(tool.name)
        is_write = ttype == tool_type_enum.WRITE
        if read_only and (is_write or tool.name == "transfer_to_human_agents"):
            continue
        if code_mode and (ttype == tool_type_enum.READ or tool.name == "calculate"):
            continue
        schema = tool.openai_schema["function"]
        params: JSONObject = schema.get("parameters") or {"type": "object", "properties": {}}
        side_effects: Literal["read", "write"] = "write" if is_write else "read"

        def _make_handler(t_name: str):
            async def _handler(arguments: JSONObject, ctx: ToolExecutionContext) -> ToolOutput:
                del ctx
                try:
                    res = env.make_tool_call(tool_name=t_name, requestor="assistant", **dict(arguments))
                    if isinstance(res, str):
                        text = res
                    else:
                        text = json.dumps(res, ensure_ascii=False, default=str)
                    return ToolOutput(content=text, is_error=False)
                except Exception as err:
                    return ToolOutput(content=f"Error: {err}", is_error=True)

            return _handler

        wrapped.append(
            FunctionTool(
                ToolDefinition(
                    name=tool.name,
                    description=schema.get("description") or tool.name,
                    input_schema=params,
                    side_effects=side_effects,
                    requires_approval=is_write,
                    retry_safe=not is_write,
                    replay_safe=not is_write,
                ),
                _make_handler(tool.name),
            )
        )
    return tuple(wrapped)


def _compute_gold_db_hash(get_environment: Any, task: Any) -> tuple[str, bool]:
    """Replay official task golden actions on a clean RetailDB to get expected DB hash."""
    gold_env = get_environment()
    actions = (task.evaluation_criteria.actions if task.evaluation_criteria else None) or []
    expects_transfer = False
    for action in actions:
        if action.name == "transfer_to_human_agents":
            expects_transfer = True
        try:
            gold_env.make_tool_call(
                tool_name=action.name,
                requestor=getattr(action, "requestor", "assistant"),
                **dict(action.arguments),
            )
        except Exception:
            pass
    return gold_env.get_db_hash(), expects_transfer


def _check_communicate_info(task: Any, assistant_messages: Sequence[str]) -> bool:
    comm_info = (task.evaluation_criteria.communicate_info if task.evaluation_criteria else None) or []
    if not comm_info:
        return True
    joined = " ".join(assistant_messages).lower().replace(",", "")
    for info in comm_info:
        target = str(info).lower().replace(",", "")
        if target not in joined:
            return False
    return True


async def _run_official_verifier(
    *,
    verifier_provider: ModelProvider,
    env: Any,
    tool_type_enum: Any,
    policy: str,
    transcript_lines: Sequence[str],
    price: ModelPrice,
    task_id: str,
    trace: TrialTrace | None = None,
    attempt: int = 0,
) -> tuple[bool, tuple[str, ...], int, int, int, float, float]:
    """Fresh-context read-only audit verifier over live official tau2 RetailDB."""
    read_tools = _wrap_tau2_tools(env, tool_type_enum, read_only=True)
    v_store = InMemorySessionStore()
    role = f"verifier-{attempt}"
    v_sink = trace.sink(role) if trace else InMemoryEventSink()
    v_components = AgentComponents(
        provider=verifier_provider,
        tools=read_tools,
        approval_policy=StaticApprovalPolicy(True, reason="read-only audit verifier"),
        execution_gate=DeclaredSideEffectGate(
            allowed_side_effects=("read",),
            allowed_tools=tuple(t.definition.name for t in read_tools),
        ),
        system_prompt=_VERIFIER_SYSTEM_TEMPLATE.format(policy=policy),
        max_model_requests=10,
    )
    prompt = (
        "Audit the following customer-support conversation against the live database.\n"
        "Use read tools ONLY to check the specific order/user IDs mentioned in the conversation "
        "(do not waste turns on unrelated lookups), then return ONLY the JSON verdict.\n\n"
        + "\n".join(transcript_lines)
    )
    v_sid = f"official-tau2-verifier-{task_id}"
    v_runtime = AgentRuntime(v_components, v_store, event_sink=v_sink, graceful_shutdown_seconds=0)
    async with v_runtime:
        v_result = await v_runtime.run(v_sid, prompt)
    v_events = await v_store.read_events(v_sid)
    v_insp = build_trajectory_inspection(v_sid, v_events, observer_events=v_sink.events, price=price)
    v_diag = v_insp.diagnostics

    accepted, defects = parse_verifier_verdict(v_result.message.content)

    if trace:
        trace.sessions[role] = v_events
        trace.events.append({"role": role, "phase": trace.phase, "kind": "verifier_verdict",
                             "accepted": accepted, "defect_count": len(defects)})
    return (
        accepted,
        defects,
        v_diag.input_tokens,
        v_diag.output_tokens,
        v_diag.cached_input_tokens,
        v_diag.conservative_cost or 0.0,
        v_diag.cache_aware_cost or 0.0,
    )


async def run_official_retail_task(
    *,
    task: Any,
    get_environment: Any,
    tool_type_enum: Any,
    agent_provider: ModelProvider,
    user_provider: ModelProvider,
    arm: OfficialArm,
    price: ModelPrice,
    trial_index: int = 1,
    max_turns: int = 15,
    max_rework_rounds: int = 1,
    trace: TrialTrace | None = None,
) -> OfficialTrialResult:
    """Run one official tau2-bench retail multi-turn task under t0 or t1."""
    env = get_environment()
    policy = env.policy
    expected_db_hash, expects_transfer = _compute_gold_db_hash(get_environment, task)

    is_code_mode = arm == "t_ptc_code_mode"
    agent_tools = _wrap_tau2_tools(env, tool_type_enum, read_only=False, code_mode=is_code_mode)
    approval = _RecordingApproval()
    agent_store = InMemorySessionStore()
    agent_sink = trace.sink("agent") if trace else InMemoryEventSink()
    sys_tmpl = _AGENT_CODE_MODE_SYSTEM_TEMPLATE if is_code_mode else _AGENT_SYSTEM_TEMPLATE
    agent_components = AgentComponents(
        provider=agent_provider,
        tools=agent_tools,
        approval_policy=approval,
        execution_gate=DeclaredSideEffectGate(
            allowed_side_effects=("read", "write"),
            allowed_tools=tuple(t.definition.name for t in agent_tools),
        ),
        system_prompt=sys_tmpl.format(policy=policy),
        max_model_requests=10,
    )

    user_store = InMemorySessionStore()
    user_sink = trace.sink("user") if trace else InMemoryEventSink()
    user_components = AgentComponents(
        provider=user_provider,
        tools=(),
        approval_policy=StaticApprovalPolicy(False, reason="user simulator has no tools"),
        system_prompt=_USER_SIM_SYSTEM_TEMPLATE.format(scenario=_format_user_scenario(task)),
        max_model_requests=2,
    )

    agent_sid = f"official-retail-{arm}-{task.id}-k{trial_index}"
    user_sid = f"official-user-{arm}-{task.id}-k{trial_index}"

    transcript_lines: list[str] = []
    assistant_messages: list[str] = []
    turns = 0
    verifier_rejections = 0
    v_in = v_out = v_cached = 0
    v_cons = v_real = 0.0

    agent_runtime = AgentRuntime(agent_components, agent_store, event_sink=agent_sink, graceful_shutdown_seconds=0)
    user_runtime = AgentRuntime(user_components, user_store, event_sink=user_sink, graceful_shutdown_seconds=0)

    async with agent_runtime, user_runtime:
        user_prompt = "Hi! How can I help you today?"
        for turn_idx in range(1, max_turns + 1):
            turns = turn_idx
            u_res = await user_runtime.run(user_sid, user_prompt)
            u_text = u_res.message.content.strip()
            if not u_text or any(tok in u_text for tok in _USER_STOP_TOKENS):
                break
            transcript_lines.append(f"Customer: {u_text}")

            a_res = await agent_runtime.run(agent_sid, u_text)
            a_text = a_res.message.content.strip()
            assistant_messages.append(a_text)
            transcript_lines.append(f"Agent: {a_text}")

            # Stop if agent called transfer_to_human_agents
            events_so_far = await agent_store.read_events(agent_sid)
            if any(
                ev.message is not None
                and ev.message.role == "tool"
                and ev.message.tool_name == "transfer_to_human_agents"
                for ev in events_so_far
            ):
                break
            user_prompt = a_text or "Could you please continue?"

        if arm == "t1_single_plus_verifier":
            for attempt in range(max_rework_rounds + 1):
                if trace:
                    trace.phase = "verification"
                accepted, defects, tin, tout, tcac, tcons, treal = await _run_official_verifier(
                    trace=trace, attempt=attempt,
                    verifier_provider=agent_provider,
                    env=env,
                    tool_type_enum=tool_type_enum,
                    policy=policy,
                    transcript_lines=transcript_lines,
                    price=price,
                    task_id=f"{task.id}-k{trial_index}-a{attempt}",
                )
                v_in += tin
                v_out += tout
                v_cached += tcac
                v_cons += tcons
                v_real += treal
                if accepted:
                    break
                verifier_rejections += 1
                if attempt >= max_rework_rounds:
                    break
                rework_prompt = (
                    "[Audit Verifier Rejected Resolution]\n"
                    "Before closing this ticket, fix the following verified database discrepancies "
                    "using your tools (do NOT ask the customer again; apply confirmed changes now):\n"
                    + "\n".join(f"- {d}" for d in (defects or ("Database state incomplete",)))
                )
                if trace:
                    trace.phase = "rework"
                a_rework = await agent_runtime.run(agent_sid, rework_prompt)
                if a_rework.message.content.strip():
                    assistant_messages.append(a_rework.message.content.strip())
                    transcript_lines.append(f"Agent (after audit rework): {a_rework.message.content.strip()}")

    agent_events = await agent_store.read_events(agent_sid)
    user_events = await user_store.read_events(user_sid)
    if trace:
        trace.sessions.update(agent=agent_events, user=user_events)
    a_insp = build_trajectory_inspection(agent_sid, agent_events, observer_events=agent_sink.events, price=price)
    u_insp = build_trajectory_inspection(user_sid, user_events, observer_events=user_sink.events, price=price)

    called_transfer = any(
        ev.message is not None
        and ev.message.role == "tool"
        and ev.message.tool_name == "transfer_to_human_agents"
        for ev in agent_events
    )
    ptc_calls = sum(
        1
        for ev in agent_events
        if ev.message is not None and ev.message.role == "tool" and ev.message.tool_name == "ptc_retail_query"
    )
    transfer_matched = (called_transfer == expects_transfer)
    db_matched = env.get_db_hash() == expected_db_hash
    comm_matched = _check_communicate_info(task, assistant_messages)
    resolved = db_matched and comm_matched and transfer_matched
    claimed_resolved = infer_claimed_resolved(assistant_messages[-1] if assistant_messages else "")
    ghost_resolution = is_ghost_resolution(claimed_resolved=claimed_resolved, db_matched=db_matched)

    total_in = a_insp.diagnostics.input_tokens + u_insp.diagnostics.input_tokens + v_in
    total_out = a_insp.diagnostics.output_tokens + u_insp.diagnostics.output_tokens + v_out
    total_cached = a_insp.diagnostics.cached_input_tokens + u_insp.diagnostics.cached_input_tokens + v_cached
    total_cons = (a_insp.diagnostics.conservative_cost or 0.0) + (u_insp.diagnostics.conservative_cost or 0.0) + v_cons
    total_real = (a_insp.diagnostics.cache_aware_cost or 0.0) + (u_insp.diagnostics.cache_aware_cost or 0.0) + v_real

    if trace:
        trace.events.append({"role": "grader", "phase": "grading", "kind": "outcome",
                             "claimed_resolved": claimed_resolved, "called_transfer": called_transfer,
                             "expects_transfer": expects_transfer})
    return OfficialTrialResult(
        task_id=str(task.id),
        arm=arm,
        trial_index=trial_index,
        resolved=resolved,
        db_matched=db_matched,
        communicate_matched=comm_matched,
        transfer_matched=transfer_matched,
        ghost_resolution=ghost_resolution,
        turns=turns,
        write_calls=len(approval.records),
        verifier_rejections=verifier_rejections,
        input_tokens=total_in,
        output_tokens=total_out,
        cached_input_tokens=total_cached,
        conservative_cost=round(total_cons, 6),
        cache_aware_cost=round(total_real, 6),
        ptc_calls=ptc_calls,
    )


def summarize_official_arm(trials: Sequence[OfficialTrialResult]) -> dict[str, Any]:
    total = len(trials)
    if total == 0:
        return {"trials": 0, "tasks": 0, "pass_at_1": 0.0, "pass_pow_k": 0.0, "k": 0}
    by_task: dict[str, list[OfficialTrialResult]] = {}
    for t in trials:
        by_task.setdefault(t.task_id, []).append(t)
    k, pass_pow_k = compute_pass_pow_k(
        [[r.resolved for r in group] for group in by_task.values()]
    )
    resolved_count = sum(1 for t in trials if t.resolved)
    db_match_count = sum(1 for t in trials if t.db_matched)
    ghost_count = sum(1 for t in trials if t.ghost_resolution)
    total_real = sum(t.cache_aware_cost for t in trials)
    total_cons = sum(t.conservative_cost for t in trials)
    return {
        "trials": total,
        "tasks": len(by_task),
        "k": k,
        "pass_at_1": round(resolved_count / total, 4),
        "db_match_rate": round(db_match_count / total, 4),
        "pass_pow_k": round(pass_pow_k, 4),
        "ghost_resolution_rate": round(ghost_count / total, 4),
        "avg_turns": round(sum(t.turns for t in trials) / total, 2),
        "ptc_calls_total": sum(t.ptc_calls for t in trials),
        "verifier_rejections_total": sum(t.verifier_rejections for t in trials),
        "total_input_tokens": sum(t.input_tokens for t in trials),
        "total_cached_tokens": sum(t.cached_input_tokens for t in trials),
        "total_output_tokens": sum(t.output_tokens for t in trials),
        "total_conservative_cost": round(total_cons, 6),
        "total_cache_aware_cost": round(total_real, 6),
        "cache_aware_cost_per_resolution": (
            round(total_real / resolved_count, 6) if resolved_count else None
        ),
    }


def render_official_report(payload: dict[str, Any]) -> str:
    t0 = payload["comparison"]["t0_single"]
    t1 = payload["comparison"]["t1_single_plus_verifier"]
    k = t0["k"]
    c0 = t0["total_cache_aware_cost"]
    c1 = t1["total_cache_aware_cost"]
    overhead = ((c1 - c0) / c0 * 100.0) if c0 > 0 else 0.0
    lines = [
        "# 官方 Sierra τ²-bench 零售域（114 题）受控评测报告",
        "",
        f"- 生成时间（UTC）：{datetime.now(timezone.utc).isoformat()}",
        f"- 模型：`{payload['model']}`（主 Agent / 用户模拟器 / 独立质检均由 `pi_agent_py.api` 驱动）",
        f"- 评测规模：{t0['tasks']} 题 × `k={k}` 次 × 2 组（完成配对 {payload['paired_trials_completed']} 组，报错 {payload['errors_count']}）",
        f"- 总计费用：保守口径 ¥{payload['total_conservative_cny']:.4f} / 缓存真实口径 ¥{payload['total_cache_aware_cny']:.4f}",
        "",
        "## 核心指标对比",
        "",
        "| 指标 | t0（单 Agent） | t1（单 Agent + 独立只读质检） | 变化 |",
        "|---|---:|---:|---:|",
        f"| 综合通过率 (`pass@1`) | {t0['pass_at_1']:.1%} | {t1['pass_at_1']:.1%} | {t1['pass_at_1'] - t0['pass_at_1']:+.1%} |",
        f"| 数据库哈希一致率 (`db_match`) | {t0['db_match_rate']:.1%} | {t1['db_match_rate']:.1%} | {t1['db_match_rate'] - t0['db_match_rate']:+.1%} |",
        f"| 连续 {k} 次全对 (`pass^{k}`) | {t0['pass_pow_k']:.1%} | {t1['pass_pow_k']:.1%} | {t1['pass_pow_k'] - t0['pass_pow_k']:+.1%} |",
        f"| 假完成率 (`ghost_resolution`) | {t0['ghost_resolution_rate']:.1%} | {t1['ghost_resolution_rate']:.1%} | {t1['ghost_resolution_rate'] - t0['ghost_resolution_rate']:+.1%} |",
        f"| 质检拦截返工总次数 | 0 | {t1['verifier_rejections_total']} | — |",
        f"| 每解决一单真实成本（元） | {t0['cache_aware_cost_per_resolution']} | {t1['cache_aware_cost_per_resolution']} | 协调开销 {overhead:+.1f}% |",
        "",
    ]
    return "\n".join(lines)


async def run_official_eval(args: argparse.Namespace) -> dict[str, Any]:
    get_environment, get_tasks, tool_type_enum = _load_official_tau2(args.tau2_repo)
    all_tasks = get_tasks(None if args.split == "all" else args.split)
    tasks = all_tasks[args.start : args.start + args.limit]

    catalog = default_provider_catalog()
    env_path = Path(args.env_file) if args.env_file else None
    loaded = load_app_config(args.config, env_path=env_path, provider_catalog=catalog)
    built = await catalog.build(loaded.provider_name, loaded.provider_config)
    price = ModelPrice(
        Decimal(str(args.input_price)),
        Decimal(str(args.output_price)),
        Decimal(str(args.cached_input_price)),
    )
    guarded = BudgetGuardedProvider(built.provider, price=price, max_cost_cny=args.max_cost_cny)

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    progress_log = output_dir / "trials.jsonl"

    # Support resume from existing trials.jsonl if --resume is passed
    arm_mode = getattr(args, "arm_mode", "pair")
    t0_trials: list[OfficialTrialResult] = []
    t1_trials: list[OfficialTrialResult] = []
    ptc_trials: list[OfficialTrialResult] = []
    done_keys: set[tuple[str, int]] = set()
    if args.resume and progress_log.is_file():
        for line in progress_log.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if arm_mode == "code_mode":
                rp = OfficialTrialResult(**row["ptc"])
                ptc_trials.append(rp)
                done_keys.add((rp.task_id, rp.trial_index))
            else:
                r0 = OfficialTrialResult(**row["t0"])
                r1 = OfficialTrialResult(**row["t1"])
                t0_trials.append(r0)
                t1_trials.append(r1)
                done_keys.add((r0.task_id, r0.trial_index))
        print(f"[RESUME] Loaded {len(done_keys)} completed entries from {progress_log}", file=sys.stderr, flush=True)
    else:
        progress_log.write_text("", encoding="utf-8")

    errors: list[dict[str, Any]] = []
    stop_reason: str | None = None
    total_pairs = len(tasks) * args.k
    completed_pairs = len(done_keys)
    sem = asyncio.Semaphore(max(1, args.concurrency))

    async def _run_arm(task: Any, index: int, arm: OfficialArm) -> OfficialTrialResult:
        trace: TrialTrace | None = None
        async def attempt() -> OfficialTrialResult:
            nonlocal trace
            trace = TrialTrace() if getattr(args, "save_traces", False) else None
            return await run_official_retail_task(
                task=task, get_environment=get_environment, tool_type_enum=tool_type_enum,
                agent_provider=guarded, user_provider=guarded, arm=arm, price=price,
                trial_index=index, max_turns=args.max_turns,
                max_rework_rounds=args.max_rework_rounds, trace=trace,
            )

        result = await run_with_retry(attempt)
        if trace:
            name = {"t0_single": "t0", "t1_single_plus_verifier": "t1", "t_ptc_code_mode": "ptc"}[arm]
            trial = output_dir / "traces" / f"task-{int(task.id):03d}" / f"trial-{index:03d}"
            try:
                await trace.export(trial / name, asdict(result), price)
            except OSError as err:
                errors.append({
                    "task_id": str(task.id), "trial_index": index,
                    "error": f"trace export failed for completed {arm}: {type(err).__name__}: {err}",
                })
                print(
                    f"[TRACE-ERR] task={task.id} k={index} arm={arm}; "
                    f"trial completed, preserving result without trace: {err}",
                    file=sys.stderr, flush=True,
                )
        return result

    async def _run_pair(task: Any, k_idx: int) -> None:
        nonlocal stop_reason, completed_pairs
        key = (str(task.id), k_idx)
        if key in done_keys:
            return
        async with sem:
            if stop_reason is not None:
                return
            try:
                if arm_mode == "code_mode":
                    rp = await _run_arm(task, k_idx, "t_ptc_code_mode")
                    ptc_trials.append(rp)
                    completed_pairs += 1
                    with progress_log.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"ptc": asdict(rp)}, ensure_ascii=False) + "\n")
                    print(
                        f"[{completed_pairs}/{total_pairs}] task={task.id} k={k_idx} | "
                        f"ptc={'PASS' if rp.resolved else 'FAIL'}{'(GHOST)' if rp.ghost_resolution else ''}"
                        f"(db={int(rp.db_matched)},t={rp.turns},ptc_calls={rp.ptc_calls}) | "
                        f"cost=¥{float(guarded.conservative_cost):.3f}/real ¥{float(guarded.cache_aware_cost):.3f}",
                        file=sys.stderr,
                        flush=True,
                    )
                    return

                r0 = await _run_arm(task, k_idx, "t0_single")
                r1 = await _run_arm(task, k_idx, "t1_single_plus_verifier")
            except RetailBudgetExceededError as err:
                stop_reason = str(err)
                print(f"[STOP] {stop_reason}", file=sys.stderr, flush=True)
                return
            except Exception as err:
                cause = f" ({type(err.__cause__).__name__}: {err.__cause__})" if err.__cause__ else ""
                errors.append({"task_id": str(task.id), "trial_index": k_idx, "error": f"{type(err).__name__}: {err}{cause}"})
                print(f"[ERR] task={task.id} k={k_idx}: {type(err).__name__}: {err}{cause}", file=sys.stderr, flush=True)
                return

            t0_trials.append(r0)
            t1_trials.append(r1)
            completed_pairs += 1
            with progress_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"t0": asdict(r0), "t1": asdict(r1)}, ensure_ascii=False) + "\n")
            print(
                f"[{completed_pairs}/{total_pairs}] task={task.id} k={k_idx} | "
                f"t0={'PASS' if r0.resolved else 'FAIL'}{'(GHOST)' if r0.ghost_resolution else ''}(db={int(r0.db_matched)},t={r0.turns}) | "
                f"t1={'PASS' if r1.resolved else 'FAIL'}{'(GHOST)' if r1.ghost_resolution else ''}(db={int(r1.db_matched)},rej={r1.verifier_rejections}) | "
                f"cost=¥{float(guarded.conservative_cost):.3f}/real ¥{float(guarded.cache_aware_cost):.3f}",
                file=sys.stderr,
                flush=True,
            )

    try:
        coros = [_run_pair(task, k_idx) for task in tasks for k_idx in range(1, args.k + 1)]
        await asyncio.gather(*coros)
    finally:
        await built.provider.aclose()

    if arm_mode == "code_mode":
        sorted_ptc = sorted(ptc_trials, key=lambda t: (int(t.task_id), t.trial_index))
        summary_ptc = summarize_official_arm(sorted_ptc) if sorted_ptc else {}
        payload = {
            "model": f"{loaded.provider_name}/{getattr(loaded.provider_config, 'model', 'unknown')}",
            "arm_mode": "code_mode",
            "split": args.split,
            "k": args.k,
            "tasks_requested": len(tasks),
            "trials_completed": len(sorted_ptc),
            "errors_count": len(errors),
            "errors": errors,
            "stop_reason": stop_reason,
            "total_requests_started": guarded.requests_started,
            "total_conservative_cny": round(float(guarded.conservative_cost), 6),
            "total_cache_aware_cny": round(float(guarded.cache_aware_cost), 6),
            "comparison": {"t_ptc_code_mode": summary_ptc},
            "ptc_trials": [asdict(t) for t in sorted_ptc],
        }
        (output_dir / "results.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return payload

    t1_keys = {(t.task_id, t.trial_index) for t in t1_trials}
    paired_t0 = sorted((t for t in t0_trials if (t.task_id, t.trial_index) in t1_keys), key=lambda t: (int(t.task_id), t.trial_index))
    paired_t1 = sorted(t1_trials, key=lambda t: (int(t.task_id), t.trial_index))
    comparison = (
        {
            "t0_single": summarize_official_arm(paired_t0),
            "t1_single_plus_verifier": summarize_official_arm(paired_t1),
        }
        if paired_t0 and paired_t1
        else {}
    )
    payload = {
        "model": f"{loaded.provider_name}/{getattr(loaded.provider_config, 'model', 'unknown')}",
        "arm_mode": "pair",
        "split": args.split,
        "k": args.k,
        "tasks_requested": len(tasks),
        "paired_trials_completed": len(paired_t0),
        "errors_count": len(errors),
        "errors": errors,
        "stop_reason": stop_reason,
        "total_requests_started": guarded.requests_started,
        "total_conservative_cny": round(float(guarded.conservative_cost), 6),
        "total_cache_aware_cny": round(float(guarded.cache_aware_cost), 6),
        "comparison": comparison,
        "t0_trials": [asdict(t) for t in paired_t0],
        "t1_trials": [asdict(t) for t in paired_t1],
    }
    (output_dir / "results.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if comparison:
        (output_dir / "REPORT.md").write_text(render_official_report(payload), encoding="utf-8")
    return payload


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run official Sierra tau2-bench retail 114-task evaluation via pi_agent_py.api.")
    parser.add_argument("--tau2-repo", type=Path, default=Path("../.tmp/tau2-bench"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=Path("../.tmp/evaluation/official-tau2-retail"))
    parser.add_argument("--arm-mode", choices=("pair", "code_mode"), default="pair")
    parser.add_argument("--split", choices=("all", "train", "test", "base"), default="all")
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--limit", type=int, default=114)
    parser.add_argument("--k", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--max-turns", type=int, default=15)
    parser.add_argument("--max-rework-rounds", type=int, default=1)
    parser.add_argument("--max-cost-cny", type=float, default=50.0)
    parser.add_argument("--save-traces", action="store_true", help="Export raw local development traces; may contain PII, prompts, tool data, and provider state")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--input-price", type=float, default=2.0)
    parser.add_argument("--cached-input-price", type=float, default=0.04)
    parser.add_argument("--output-price", type=float, default=8.0)
    return parser.parse_args(argv)


if __name__ == "__main__":
    parsed = _parse_args()
    out = asyncio.run(run_official_eval(parsed))
    print(json.dumps(out.get("comparison", out), ensure_ascii=False, indent=2))
