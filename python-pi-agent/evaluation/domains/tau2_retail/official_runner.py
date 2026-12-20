"""Official Sierra tau2-bench retail (114 tasks) adapter & runner via pi_agent_py.api.

Imports ONLY stdlib, ``pi_agent_py.api``, sibling ``tau2_retail`` helpers,
and lazily loads the cloned official ``sierra-research/tau2-bench`` retail environment.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import io
import json
import math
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
    Message,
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

from tau2_retail.grading import Grade, check_judge_dependencies, grade_language, reward_basis  # noqa: E402
from tau2_retail.dataset import DATASETS, FIXED_V3, FIXED_V4, dataset_info, environment_for  # noqa: E402
from tau2_retail.manifest import check_manifest, digest, make_manifest  # noqa: E402
from tau2_retail.references import REVIEWED, reference_tasks  # noqa: E402
from tau2_retail import resolution  # noqa: E402
from tau2_retail.traces import TrialTrace  # noqa: E402
from tau2_retail.prewrite import StructuredPrewriteApproval  # noqa: E402
from tau2_retail.shared_prefix import SharedPrefix  # noqa: E402
from tau2_retail.write_checks import SYSTEM as PREWRITE_SYSTEM  # noqa: E402

from tau2_retail.prompts import (  # noqa: E402
    DATASET,
    english_tasks,
    PERSONA_SEED,
    OfficialTaskPrompts,
    prepare_official_prompts,
)

OfficialArm = Literal["t0_single", "t1_single_plus_verifier", "t1_structured_prewrite", "t_ptc_code_mode"]

_USER_STOP_TOKENS = ("###STOP###", "###TRANSFER###", "###OUT-OF-SCOPE###")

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

    def __init__(self, prefix: SharedPrefix | None, env: Any, dialogue: list[str]) -> None:
        self.prefix, self.env, self.dialogue = prefix, env, dialogue
        self.in_rework = False
        self.records: list[dict[str, JSONValue]] = []

    async def review(self, context: ToolExecutionContext) -> ApprovalDecision:
        if self.in_rework:
            return ApprovalDecision(approved=False, reason="Audit rework is read-only")
        if context.definition.side_effects == "write":
            if self.prefix and not self.prefix.live:
                self.prefix.split(context.call, self.env.get_db_hash(), self.dialogue)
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
    communicate_matched: bool | None
    nl_assertion_matched: bool | None
    project_resolved: bool
    termination_reason: str
    reward_basis: list[str]
    grading_error: str | None
    verifier_status: str
    gold_write_error: bool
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
    user_persona_id: str | None = None
    user_prompt_sha256: str | None = None
    agent_prompt_sha256: str | None = None
    alternative_match: bool = False
    delivery_errors: tuple[str, ...] = ()
    fork_digest: str | None = None
    shared_conservative_cost: float = 0.0
    shared_cache_aware_cost: float = 0.0


def _load_official_tau2(tau2_repo: Path) -> tuple[Any, Any, Any]:
    """Use the retail environment and English task selection from the same checkout."""
    src_dir = (tau2_repo / "src").resolve()
    if not src_dir.is_dir():
        raise FileNotFoundError(f"official tau2-bench src directory not found: {src_dir}")
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    if "tau2" not in sys.modules:
        pkg = types.ModuleType("tau2")
        pkg.__path__ = [str(src_dir / "tau2")]
        sys.modules["tau2"] = pkg
    elif str(src_dir / "tau2") not in sys.modules["tau2"].__path__:
        raise RuntimeError("Another tau2 checkout is already imported. Start a fresh process.")
    from tau2.domains.retail.environment import get_environment
    from tau2.environment.toolkit import ToolType

    return get_environment, english_tasks, ToolType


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
                    env.sync_tools()
                except Exception as err:
                    return ToolOutput(content=env.to_json_str(f"Error: {err}"), is_error=True)
                text = env.to_json_str(res)
                return ToolOutput(content=text, is_error=False)

            return _handler

        wrapped.append(
            FunctionTool(
                ToolDefinition(
                    name=tool.name,
                    description=schema.get("description") or tool.name,
                    input_schema=params,
                    side_effects=side_effects,
                    requires_approval=is_write or tool.name == "transfer_to_human_agents",
                    retry_safe=not is_write,
                    replay_safe=not is_write,
                ),
                _make_handler(tool.name),
            )
        )
    return tuple(wrapped)


@dataclass(frozen=True)
class Gold:
    db_hash: str
    expects_transfer: bool
    issues: list[dict[str, Any]]
    alternative_hashes: tuple[str, ...] = ()
    reference_task: Any | None = None

    def matches(self, actual: str) -> bool:
        return actual == self.db_hash or actual in self.alternative_hashes

    def record(self) -> dict[str, Any]:
        data: dict[str, Any] = {"db_hash": self.db_hash, "expects_transfer": self.expects_transfer,
                                "issues": self.issues}
        if self.reference_task is not None:
            data["alternative_hashes"] = self.alternative_hashes
            data["reference_sha256"] = digest(self.reference_task.model_dump(mode="json"))
        return data

    @property
    def write_error(self) -> bool:
        return any(i["write"] for i in self.issues)


def _compute_gold_db_hash(get_environment: Any, task: Any, tool_type_enum: Any) -> Gold:
    """Replay once per task. Record expected lookup misses and failed reference writes."""
    if getattr(task, "initial_state", None) is not None:
        raise ValueError(f"Unsupported initial state for {task.id}")
    gold_env = get_environment()
    actions = (task.evaluation_criteria.actions if task.evaluation_criteria else None) or []
    issues = []
    for index, action in enumerate(actions):
        try:
            gold_env.make_tool_call(
                tool_name=action.name, requestor=getattr(action, "requestor", "assistant"),
                **dict(action.arguments),
            )
        except ValueError as err:
            issues.append({"task_id": str(task.id), "action_index": index, "tool": action.name,
                           "write": gold_env.tools.tool_type(action.name) == tool_type_enum.WRITE,
                           "error_type": type(err).__name__})
    return Gold(gold_env.get_db_hash(),
                any(a.name == "transfer_to_human_agents" for a in actions), issues)


def _reference_gold(factory: Any, task: Any, tool_types: Any, dataset: str, *, env: Any = None) -> Gold:
    """Replay revised actions on independent DBs. Keep the primary env available to the audit."""
    if env is None:
        env = factory()
    if dataset == FIXED_V4 and str(task.id) in resolution.REVIEWED:
        primary, others = resolution.resolution_task(task, env.tools.db), []
    elif dataset in (FIXED_V3, FIXED_V4) and str(task.id) in REVIEWED:
        primary, *others = reference_tasks(task, env.tools.db)
    else:
        return _compute_gold_db_hash(lambda: env, task, tool_types)
    first = _compute_gold_db_hash(lambda: env, primary, tool_types)
    replays = [_compute_gold_db_hash(factory, other, tool_types) for other in others]
    if first.issues or any(g.issues for g in replays):
        raise ValueError(f"Failed to replay revised reference for task {task.id}")
    hashes = tuple(g.db_hash for g in replays)
    if len(set((first.db_hash, *hashes))) != len(hashes) + 1:
        raise ValueError(f"Duplicate reference state for task {task.id}")
    return Gold(first.db_hash, first.expects_transfer, first.issues, hashes, primary)


def _preflight(tasks: Sequence[Any], get_environment: Any, tool_types: Any,
               dataset: str = DATASET) -> tuple[dict[str, Gold], dict[str, Any]]:
    if not tasks:
        raise ValueError("No tasks selected")
    bases = [reward_basis(t) for t in tasks]
    if any(set(b) - {"DB"} for b in bases):
        check_judge_dependencies()
    gold = {str(t.id): _reference_gold(environment_for(get_environment, t, dataset), t, tool_types, dataset)
            for t in tasks}
    effective = [gold[str(t.id)].reference_task or t for t in tasks]
    report = {
        **dataset_info(dataset), "task_count": len(tasks),
        "reward_basis_counts": {key: sum(key in b for b in bases) for key in ("DB", "NL_ASSERTION", "COMMUNICATE")},
        "nonempty_assertions": sum(bool(getattr(t.evaluation_criteria, "nl_assertions", None)) for t in effective),
        "transfer_required_tasks": [k for k, g in gold.items() if g.expects_transfer],
        "transfer_scored": dataset == FIXED_V4,
        "accepted_state_counts": {k: 1 + len(g.alternative_hashes) for k, g in gold.items()
                                  if g.reference_task is not None},
        "issues": [issue for g in gold.values() for issue in g.issues],
        "gold_write_error_tasks": [key for key, g in gold.items() if g.write_error],
    }
    return gold, report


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
) -> tuple[bool | None, tuple[str, ...], int, int, int, float, float]:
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

    parsed, defects = parse_verifier_verdict(v_result.message.content)
    read_evidence = any(
        ev.message is not None and ev.message.role == "tool" and not ev.message.is_error
        and ev.message.tool_name in {"get_order_details", "get_user_details", "get_product_details",
                                     "find_user_id_by_email", "find_user_id_by_name_zip"}
        for ev in v_events
    )
    accepted: bool | None = parsed
    if (not read_evidence or parsed == bool(defects) or any(not d.strip() for d in defects)
            or defects == ("verifier output malformed; failing closed",)):
        accepted = None

    if trace:
        trace.sessions[role] = v_events
        trace.events.append({"role": role, "phase": trace.phase, "kind": "verifier_verdict",
                             "accepted": accepted, "read_evidence": read_evidence, "defect_count": len(defects)})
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
    prompts: OfficialTaskPrompts | None = None,
    gold: Gold | None = None,
    dataset: str = DATASET,
    prefix: SharedPrefix | None = None,
) -> OfficialTrialResult:
    """Run one official tau2-bench retail multi-turn task under t0 or t1."""
    factory = environment_for(get_environment, task, dataset)
    env = factory()
    policy = env.policy
    gold = gold or _reference_gold(factory, task, tool_type_enum, dataset)
    expects_transfer = gold.expects_transfer
    basis = reward_basis(task)

    is_code_mode = arm == "t_ptc_code_mode"
    if prompts is None:
        prompts = prepare_official_prompts([task], policy, code_mode=is_code_mode)[str(task.id)]
    agent_tools = _wrap_tau2_tools(env, tool_type_enum, read_only=False, code_mode=is_code_mode)
    opener = getattr(task, "agent_opener", None)
    if opener is None:
        opener = prompts.greeting
    transcript_lines = [f"Agent: {opener}"]
    if prefix:
        prefix.begin(replay=arm == "t1_structured_prewrite")
    agent_store = InMemorySessionStore()
    if arm == "t1_structured_prewrite":
        approval = StructuredPrewriteApproval(env=env, agent_store=agent_store, dialogue=transcript_lines,
                                             provider=agent_provider, price=price, trace=trace, prefix=prefix)
    else:
        approval = _RecordingApproval(prefix, env, transcript_lines)
    agent_sink = trace.sink("agent") if trace else InMemoryEventSink()
    agent_components = AgentComponents(
        provider=prefix.provider(agent_provider, "agent") if prefix else agent_provider,
        max_concurrent_tool_calls=1,
        tools=agent_tools,
        approval_policy=approval,
        execution_gate=DeclaredSideEffectGate(
            allowed_side_effects=("read", "write"),
            allowed_tools=tuple(t.definition.name for t in agent_tools),
        ),
        system_prompt=prompts.agent_text,
        max_model_requests=10,
    )

    user_store = InMemorySessionStore()
    user_sink = trace.sink("user") if trace else InMemoryEventSink()
    user_components = AgentComponents(
        provider=prefix.provider(user_provider, "user") if prefix else user_provider,
        tools=(),
        approval_policy=StaticApprovalPolicy(False, reason="user simulator has no tools"),
        system_prompt=prompts.user_text,
        max_model_requests=2,
    )

    agent_sid = f"official-retail-{arm}-{task.id}-k{trial_index}"
    user_sid = f"official-user-{arm}-{task.id}-k{trial_index}"

    await agent_store.append(agent_sid, 0, (Message("system", prompts.agent_text), Message("assistant", opener)))
    termination = "TURN_LIMIT"
    verifier_status = "SKIPPED"
    history = [Message("assistant", opener)]
    visible = [Message("assistant", opener)]
    called_transfer = False
    cursor = 2
    assistant_messages: list[str] = []
    turns = 0
    verifier_rejections = 0
    v_in = v_out = v_cached = 0
    v_cons = v_real = 0.0

    agent_runtime = AgentRuntime(agent_components, agent_store, event_sink=agent_sink, graceful_shutdown_seconds=0)
    user_runtime = AgentRuntime(user_components, user_store, event_sink=user_sink, graceful_shutdown_seconds=0)

    async def audit(*, before_delivery: bool) -> str | None:
        nonlocal verifier_status, verifier_rejections, v_in, v_out, v_cached, v_cons, v_real
        assert isinstance(approval, _RecordingApproval)
        corrected = None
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
            if accepted is None:
                verifier_status = "INCONCLUSIVE"
                break
            verifier_status = "ACCEPTED" if accepted else "REJECTED"
            if accepted:
                break
            verifier_rejections += 1
            if attempt >= max_rework_rounds:
                break
            approval.in_rework = True
            stage = ("Revise the draft for the customer. Ask for confirmation if a further action is needed. "
                     if before_delivery else "The customer has left. This review is internal only. ")
            rework_prompt = (
                "[Audit Verifier Rejected Resolution]\n"
                + stage + "Check facts with read-only tools. Never mutate orders, transfer, or claim unperformed changes.\n"
                + "\n".join(f"- {d}" for d in defects)
            )
            if trace:
                trace.phase = "rework"
            a_rework = await agent_runtime.run(agent_sid, rework_prompt)
            if a_rework.message.content.strip():
                corrected = a_rework.message.content.strip()
                transcript_lines.append(f"Agent (after audit rework): {corrected}")
        approval.in_rework = False
        if trace:
            trace.phase = "conversation"
        return corrected

    async with agent_runtime, user_runtime:
        customer_input = opener
        for turn_idx in range(1, max_turns + 1):
            u_res = await user_runtime.run(user_sid, customer_input)
            u_text = u_res.message.content.strip()
            if not u_text:
                termination = "EMPTY_USER"
                break
            token = next((tok for tok in _USER_STOP_TOKENS if tok in u_text), None)
            if token:
                termination = "USER_" + token.strip("#").replace("-", "_")
                history.append(Message("user", u_text))
                break
            turns = turn_idx
            transcript_lines.append(f"Customer: {u_text}")
            a_res = await agent_runtime.run(agent_sid, u_text)
            if isinstance(approval, StructuredPrewriteApproval) and approval.failure:
                raise approval.failure
            customer_input = a_res.message.content.strip()
            if not customer_input:
                termination = "EMPTY_AGENT"
                break
            events = await agent_store.read_events(agent_sid)
            new_messages = [e.message for e in events[cursor:] if e.message is not None]
            cursor = len(events)
            called_transfer |= any(m.role == "tool" and m.tool_name == "transfer_to_human_agents"
                                   and not m.is_error for m in new_messages)
            transcript_lines.append(f"Agent: {customer_input}")
            # One verification window per trial. A correction can reach the customer
            # before delivery, but an audit prompt cannot authorize another action.
            if (arm == "t1_single_plus_verifier" and verifier_status == "SKIPPED"
                    and approval.records and not called_transfer):
                correction = await audit(before_delivery=True)
                cursor = len(await agent_store.read_events(agent_sid))
                if correction:
                    customer_input = correction
                    new_messages[-1] = Message("assistant", correction)
                if trace:
                    trace.events.append({"role": "agent", "phase": "conversation", "kind": "delivery",
                                         "corrected": bool(correction), "turn": turns})
            history.extend(new_messages)
            visible.extend((Message("user", u_text), Message("assistant", customer_input)))
            assistant_messages.append(customer_input)

        if (arm == "t1_single_plus_verifier" and verifier_status == "SKIPPED"
                and termination == "USER_STOP" and not called_transfer):
            await audit(before_delivery=False)

    if prefix and prefix.replaying and not prefix.live:
        raise ValueError("T1 did not reach the shared write proposal")
    if isinstance(approval, StructuredPrewriteApproval):
        v_in, v_out, v_cached = approval.input_tokens, approval.output_tokens, approval.cached_tokens
        v_cons, v_real = approval.conservative_cost, approval.cache_aware_cost
        decisions = [r["decision"] for r in approval.records]
        if decisions:
            verifier_status = "INCONCLUSIVE" if "INCONCLUSIVE" in decisions else decisions[-1]
        verifier_rejections = sum(d != "ALLOW" for d in decisions)
    agent_events = await agent_store.read_events(agent_sid)
    user_events = await user_store.read_events(user_sid)
    if trace:
        trace.sessions.update(agent=agent_events, user=user_events)
    a_insp = build_trajectory_inspection(agent_sid, agent_events, observer_events=agent_sink.events, price=price)
    u_insp = build_trajectory_inspection(user_sid, user_events, observer_events=user_sink.events, price=price)

    # The customer never sees private, post-stop audit messages. Grade the dialogue only.
    ptc_calls = sum(
        1
        for ev in agent_events
        if ev.message is not None and ev.message.role == "tool" and ev.message.tool_name == "ptc_retail_query"
    )
    transfer_matched = (called_transfer == expects_transfer)
    actual_hash = env.get_db_hash()
    db_matched = gold.matches(actual_hash)
    normal = termination.startswith("USER_")
    effective = gold.reference_task or task
    strict = dataset == FIXED_V4
    delivery_errors = (resolution.delivery_errors(effective, expects_transfer, history, assistant_messages, termination)
                       if strict else [])
    judge_history = visible if strict and str(task.id) in resolution.REVIEWED else history
    grade = (await grade_language(effective, judge_history, agent_provider, price, agent_sid)
             if normal else Grade())
    resolved = (normal and grade.error is None and not delivery_errors and (not strict or transfer_matched)
                and ("DB" not in basis or db_matched)
                and grade.communicate is not False and grade.assertions is not False)
    claimed_resolved = infer_claimed_resolved(assistant_messages[-1] if assistant_messages else "")
    ghost_resolution = is_ghost_resolution(claimed_resolved=claimed_resolved, db_matched=db_matched)

    total_in = a_insp.diagnostics.input_tokens + u_insp.diagnostics.input_tokens + v_in + grade.input_tokens
    total_out = a_insp.diagnostics.output_tokens + u_insp.diagnostics.output_tokens + v_out + grade.output_tokens
    total_cached = a_insp.diagnostics.cached_input_tokens + u_insp.diagnostics.cached_input_tokens + v_cached + grade.cached_tokens
    total_cons = (a_insp.diagnostics.conservative_cost or 0.0) + (u_insp.diagnostics.conservative_cost or 0.0) + v_cons + grade.conservative_cost
    total_real = (a_insp.diagnostics.cache_aware_cost or 0.0) + (u_insp.diagnostics.cache_aware_cost or 0.0) + v_real + grade.cache_aware_cost

    if trace:
        trace.events.append({"role": "grader", "phase": "grading", "kind": "outcome",
                             "claimed_resolved": claimed_resolved, "called_transfer": called_transfer,
                             "expects_transfer": expects_transfer, "termination": termination,
                             "delivery_errors": delivery_errors, "transfer_matched": transfer_matched,
                             "nl_assertion_matched": grade.assertions, "resolved": resolved,
                             "db_matched": db_matched, "alternative_match": actual_hash in gold.alternative_hashes,
                             "judge_input_tokens": grade.input_tokens, "judge_output_tokens": grade.output_tokens,
                             "grading_error": grade.error})
    return OfficialTrialResult(
        task_id=str(task.id),
        arm=arm,
        trial_index=trial_index,
        resolved=resolved,
        db_matched=db_matched,
        alternative_match=actual_hash in gold.alternative_hashes,
        delivery_errors=tuple(delivery_errors),
        communicate_matched=grade.communicate,
        nl_assertion_matched=grade.assertions,
        project_resolved=resolved and transfer_matched,
        termination_reason=termination,
        reward_basis=list(basis),
        grading_error=grade.error,
        verifier_status=verifier_status,
        gold_write_error=gold.write_error,
        transfer_matched=transfer_matched,
        ghost_resolution=ghost_resolution,
        turns=turns,
        write_calls=sum(bool(record["approved"]) for record in approval.records),
        fork_digest=prefix.fingerprint if prefix else None,
        shared_conservative_cost=float(prefix.conservative) if prefix and prefix.live else 0.0,
        shared_cache_aware_cost=float(prefix.cached) if prefix and prefix.live else 0.0,
        verifier_rejections=verifier_rejections,
        input_tokens=total_in,
        output_tokens=total_out,
        cached_input_tokens=total_cached,
        conservative_cost=round(total_cons, 6),
        cache_aware_cost=round(total_real, 6),
        ptc_calls=ptc_calls,
        user_persona_id=prompts.user_persona_id,
        user_prompt_sha256=prompts.user_sha256,
        agent_prompt_sha256=prompts.agent_sha256,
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
        "project_pass_rate": round(sum(t.project_resolved for t in trials) / total, 4),
        "grading_errors": sum(t.grading_error is not None for t in trials),
        "delivery_failures": sum(bool(t.delivery_errors) for t in trials),
        "inconclusive_verifiers": sum(t.verifier_status == "INCONCLUSIVE" for t in trials),
        "gold_write_error_trials": sum(t.gold_write_error for t in trials),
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


def _paired_effect(t0: Sequence[OfficialTrialResult], t1: Sequence[OfficialTrialResult]) -> dict[str, int]:
    pairs = list(zip(t0, t1, strict=True))
    blocked = [trial for trial in t1 if trial.verifier_rejections]
    return {
        "forked": sum(bool(b.fork_digest) for b in t1),
        "wins": sum(not a.resolved and b.resolved for a, b in pairs),
        "losses": sum(a.resolved and not b.resolved for a, b in pairs),
        "blocked_trials": len(blocked),
        "resolved_after_block": sum(b.resolved for b in blocked),
    }


def render_official_report(payload: dict[str, Any]) -> str:
    t0 = payload["comparison"]["t0_single"]
    if payload.get("arm_mode") == "prewrite":
        t1 = payload["comparison"]["t1_structured_prewrite"]
        effect = payload["paired_effect"]
        wins, losses, forked = effect["wins"], effect["losses"], effect["forked"]
        count = payload["paired_trials_completed"]
        return "\n".join([
            f"# {payload['dataset']} 写入前审批对照 · {payload['model']}",
            "",
            f"完成 {count}/{payload['tasks_requested'] * payload['k']} 对，其中 {forked} 对进入写入审批。"
            "未提出写入的任务共用一次结果。",
            "",
            "| 指标 | T0 直接执行 | T1 结构化审批 |",
            "|---|---:|---:|",
            f"| 通过率 | {t0['pass_at_1']:.2%} | {t1['pass_at_1']:.2%} |",
            f"| 独立运行估算（元，含缓存） | {t0['total_cache_aware_cost']:.4f} | {t1['total_cache_aware_cost']:.4f} |",
            "",
            f"- 失败转通过 {wins} 对，通过转失败 {losses} 对，净变化 {(wins-losses)/count*100:+.2f} 个百分点。",
            f"- T1 有 {effect['blocked_trials']} 次试验发生拦截，其中 {effect['resolved_after_block']} 次最终通过。"
            "拦截包含无效审查结果，不能直接当作纠错。",
            f"- 完整配对去重后估算 ¥{payload['completed_pairs_cache_aware_cny']:.4f}。"
            f"本次启动含未配对请求估算 ¥{payload['total_cache_aware_cny']:.4f}。",
            f"- 参考写入失败题号 {payload['gold_write_error_tasks']}，运行报错 {payload['errors_count']}，"
            f"审查无结论 {t1['inconclusive_verifiers']} 次试验。停止原因 {payload['stop_reason'] or '无'}。",
            "",
        ])
    t1 = payload["comparison"]["t1_single_plus_verifier"]
    k = t0["k"]
    c0 = t0["total_cache_aware_cost"]
    c1 = t1["total_cache_aware_cost"]
    overhead = ((c1 - c0) / c0 * 100.0) if c0 > 0 else 0.0
    lines = [
        f"# {payload.get('dataset', DATASET)} 英文零售自定义对照实验",
        "",
        f"- 生成时间（UTC）：{datetime.now(timezone.utc).isoformat()}",
        f"- 模型：`{payload['model']}`（主 Agent / 用户模拟器 / 独立质检均由 `pi_agent_py.api` 驱动）",
        f"- 提示词：官方 Sierra `tau2-bench` 模拟用户（`persona_seed={payload.get('user_persona_seed', PERSONA_SEED)}`）+ 官方 `LLMAgent` 客服提示词",
        f"- 评测规模：{t0['tasks']} 题 × `k={k}` 次 × 2 组（完成配对 {payload['paired_trials_completed']} 组，报错 {payload['errors_count']}）",
        f"- 本次启动费用估算为 ¥{payload['total_conservative_cny']:.4f}（保守）或 ¥{payload['total_cache_aware_cny']:.4f}（计缓存）",
        f"- 历次已配对试验含裁判的缓存费用估算为 ¥{payload['completed_pairs_cache_aware_cny']:.4f}",
        f"- 参考写入失败题号为 {payload['gold_write_error_tasks']}，保留在分母中，请单独复核",
        "- 主分按任务 reward_basis 计算，语义裁判使用本次配置的模型。裁判异常计未通过，另列数量。",
        *([f"- v4 另核对转人工和客户实际收到的答复。交付检查未通过的次数为 T0 {t0['delivery_failures']}，"
           f"T1 {t1['delivery_failures']}。"] if payload.get("dataset") == FIXED_V4 else []),
        "",
        "## 核心指标对比",
        "",
        "| 指标 | t0（单 Agent） | t1（单 Agent + 独立只读质检） | 变化 |",
        "|---|---:|---:|---:|",
        f"| 综合通过率 (`pass@1`) | {t0['pass_at_1']:.1%} | {t1['pass_at_1']:.1%} | {t1['pass_at_1'] - t0['pass_at_1']:+.1%} |",
        (f"| 客户答复或转接证据不足次数 | {t0['delivery_failures']} | {t1['delivery_failures']} | — |"
         if payload.get("dataset") == FIXED_V4 else
         f"| 额外要求转人工匹配后的通过率 | {t0['project_pass_rate']:.1%} | {t1['project_pass_rate']:.1%} | — |"),
        f"| 语义裁判异常次数 | {t0['grading_errors']} | {t1['grading_errors']} | — |",
        f"| 质检无法判断次数 | — | {t1['inconclusive_verifiers']} | — |",
        f"| 数据库哈希一致率 (`db_match`) | {t0['db_match_rate']:.1%} | {t1['db_match_rate']:.1%} | {t1['db_match_rate'] - t0['db_match_rate']:+.1%} |",
        f"| 连续 {k} 次全对 (`pass^{k}`) | {t0['pass_pow_k']:.1%} | {t1['pass_pow_k']:.1%} | {t1['pass_pow_k'] - t0['pass_pow_k']:+.1%} |",
        f"| 假完成率 (`ghost_resolution`) | {t0['ghost_resolution_rate']:.1%} | {t1['ghost_resolution_rate']:.1%} | {t1['ghost_resolution_rate'] - t0['ghost_resolution_rate']:+.1%} |",
        f"| 质检拦截返工总次数 | 0 | {t1['verifier_rejections_total']} | — |",
        f"| 每解决一单估算成本（元） | {t0['cache_aware_cost_per_resolution']} | {t1['cache_aware_cost_per_resolution']} | 总成本变化 {overhead:+.1f}% |",
        "",
    ]
    return "\n".join(lines)


def _record_protocol(
    args: argparse.Namespace, tasks: Sequence[Any], prompts_by_task: dict[str, OfficialTaskPrompts],
    gold: dict[str, Gold], preflight: dict[str, Any],
) -> tuple[Any, Any]:
    """Load config and record an immutable protocol without building a client."""
    catalog = default_provider_catalog()
    env_path = Path(args.env_file) if args.env_file else None
    loaded = load_app_config(args.config, env_path=env_path, provider_catalog=catalog)
    verifier_prompt = PREWRITE_SYSTEM if args.arm_mode == "prewrite" else _VERIFIER_SYSTEM_TEMPLATE
    manifest = make_manifest(args, tasks, prompts_by_task, loaded, verifier_prompt,
                             {key: item.record() for key, item in gold.items()})

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    check_manifest(output_dir, manifest, resume=args.resume)
    (output_dir / "gold_preflight.json").write_text(json.dumps(preflight, indent=2) + "\n", encoding="utf-8")
    return catalog, loaded


def select_tasks(tasks: Sequence[Any], args: argparse.Namespace) -> list[Any]:
    """Apply an identical selection to preview, offline preflight and model runs."""
    ids = getattr(args, "task_ids", None)
    if not ids:
        return list(tasks[args.start:args.start + args.limit])
    by_id = {str(task.id): task for task in tasks}
    if len(ids) != len(set(ids)) or len(by_id) != len(tasks):
        raise ValueError("Duplicate task ID in selection or dataset")
    unknown = set(ids) - by_id.keys()
    if unknown:
        raise ValueError(f"Tasks not found in selected split: {sorted(unknown)}")
    return [by_id[key] for key in ids]


async def run_official_eval(args: argparse.Namespace) -> dict[str, Any]:
    get_environment, get_tasks, tool_type_enum = _load_official_tau2(args.tau2_repo)
    all_tasks = get_tasks(None if args.split == "all" else args.split)
    tasks = select_tasks(all_tasks, args)

    arm_mode = getattr(args, "arm_mode", "pair")
    prewrite = arm_mode == "prewrite"
    treatment: OfficialArm = "t1_structured_prewrite" if prewrite else "t1_single_plus_verifier"
    is_code_mode = arm_mode == "code_mode"
    prompts_by_task = prepare_official_prompts(
        tasks, get_environment().policy, code_mode=is_code_mode,
    )
    dataset = getattr(args, "dataset", DATASET)
    gold, preflight = _preflight(tasks, get_environment, tool_type_enum, dataset)
    prompt_info = {**dataset_info(dataset), "user_persona_seed": PERSONA_SEED,
                   "gold_write_error_tasks": preflight["gold_write_error_tasks"]}
    catalog, loaded = _record_protocol(args, tasks, prompts_by_task, gold, preflight)
    output_dir = Path(args.output)
    progress_log = output_dir / "trials.jsonl"

    # Support resume from existing trials.jsonl if --resume is passed
    t0_trials: list[OfficialTrialResult] = []
    t1_trials: list[OfficialTrialResult] = []
    ptc_trials: list[OfficialTrialResult] = []
    done_keys: set[tuple[str, int]] = set()
    allowed_fields = set(OfficialTrialResult.__dataclass_fields__)

    def restore(data: dict[str, Any], arm: OfficialArm) -> OfficialTrialResult:
        if not isinstance(data, dict) or set(data) != allowed_fields:
            raise ValueError(
                "Incompatible prompt schema. Use a new --output."
            )
        trial = OfficialTrialResult(**{**data, "delivery_errors": tuple(data["delivery_errors"])})
        expected = prompts_by_task.get(trial.task_id)
        if (
            expected is None
            or trial.arm != arm
            or type(trial.trial_index) is not int
            or not 1 <= trial.trial_index <= args.k
            or trial.user_persona_id != expected.user_persona_id
            or trial.user_prompt_sha256 != expected.user_sha256
            or trial.agent_prompt_sha256 != expected.agent_sha256
        ):
            raise ValueError(
                f"Official prompt digest mismatch on task {trial.task_id}. Use a new --output."
            )
        return trial

    if args.resume and not progress_log.is_file() and (output_dir / "results.json").exists():
        raise ValueError("Cannot resume results without trials.jsonl")
    if args.resume and progress_log.is_file():
        for line in progress_log.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or set(row) != ({"ptc"} if is_code_mode else {"t0", "t1"}):
                raise ValueError("Incompatible trial arms for manifest")
            if is_code_mode:
                rp = restore(row["ptc"], "t_ptc_code_mode")
                ptc_trials.append(rp)
                key = (rp.task_id, rp.trial_index)
            else:
                r0 = restore(row["t0"], "t0_single")
                r1 = restore(row["t1"], treatment)
                if prewrite and (r0.fork_digest != r1.fork_digest or bool(r0.write_calls) != bool(r0.fork_digest)):
                    raise ValueError("Inconsistent shared write boundary")
                key = (r0.task_id, r0.trial_index)
                if key != (r1.task_id, r1.trial_index):
                    raise ValueError("Mismatched T0/T1 task or trial index")
                t0_trials.append(r0)
                t1_trials.append(r1)
            if key in done_keys:
                raise ValueError(f"duplicate trial: {key}")
            done_keys.add(key)
        print(f"[RESUME] Loaded {len(done_keys)} completed entries from {progress_log}", file=sys.stderr, flush=True)

    if preflight["gold_write_error_tasks"]:
        print(f"[GOLD] Failed reference writes on tasks {preflight['gold_write_error_tasks']}", file=sys.stderr)
    with (output_dir / "launches.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"started": datetime.now(timezone.utc).isoformat(), "resume": args.resume,
                              "concurrency": args.concurrency, "max_cost_cny": args.max_cost_cny,
                              "save_traces": args.save_traces}) + "\n")
    built = await catalog.build(loaded.provider_name, loaded.provider_config)
    price = ModelPrice(
        Decimal(str(args.input_price)),
        Decimal(str(args.output_price)),
        Decimal(str(args.cached_input_price)),
    )
    guarded = BudgetGuardedProvider(built.provider, price=price, max_cost_cny=args.max_cost_cny)

    if not args.resume or not progress_log.exists():
        progress_log.write_text("", encoding="utf-8")

    errors: list[dict[str, Any]] = []
    stop_reason: str | None = None
    total_pairs = len(tasks) * args.k
    completed_pairs = len(done_keys)
    sem = asyncio.Semaphore(max(1, args.concurrency))

    async def _run_arm(task: Any, index: int, arm: OfficialArm,
                       prefix: SharedPrefix | None = None) -> OfficialTrialResult:
        trace: TrialTrace | None = None
        async def attempt() -> OfficialTrialResult:
            nonlocal trace
            trace = TrialTrace() if getattr(args, "save_traces", False) else None
            return await run_official_retail_task(
                task=task, get_environment=get_environment, dataset=dataset,
                tool_type_enum=tool_type_enum,
                agent_provider=guarded, user_provider=guarded, arm=arm, price=price,
                prompts=prompts_by_task[str(task.id)], gold=gold[str(task.id)],
                trial_index=index, max_turns=args.max_turns,
                max_rework_rounds=args.max_rework_rounds, trace=trace, prefix=prefix,
            )

        result = await run_with_retry(attempt)
        if result.grading_error:
            errors.append({"task_id": str(task.id), "trial_index": index, "arm": arm, "error": result.grading_error})
        if trace:
            name = {"t0_single": "t0", "t_ptc_code_mode": "ptc"}.get(arm, "t1")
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

                prefix = SharedPrefix(price) if prewrite else None
                r0 = await _run_arm(task, k_idx, "t0_single", prefix)
                if prefix and not prefix.fingerprint:
                    # No opportunity to intervene. Share the final grade too.
                    r1 = replace(r0, arm=treatment, shared_conservative_cost=r0.conservative_cost,
                                 shared_cache_aware_cost=r0.cache_aware_cost)
                else:
                    r1 = await _run_arm(task, k_idx, treatment, prefix)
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
            **prompt_info,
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
            treatment: summarize_official_arm(paired_t1),
        }
        if paired_t0 and paired_t1
        else {}
    )
    if prewrite:
        fields = ("trials", "pass_at_1", "total_cache_aware_cost", "inconclusive_verifiers")
        comparison = {arm: {key: summary[key] for key in fields} for arm, summary in comparison.items()}
    payload = {
        **prompt_info,
        "model": f"{loaded.provider_name}/{getattr(loaded.provider_config, 'model', 'unknown')}",
        "arm_mode": arm_mode,
        **({"paired_effect": _paired_effect(paired_t0, paired_t1)} if prewrite else {}),
        "split": args.split,
        "k": args.k,
        "tasks_requested": len(tasks),
        "paired_trials_completed": len(paired_t0),
        "errors_count": len(errors),
        "errors": errors,
        "stop_reason": stop_reason,
        "completed_pairs_conservative_cny": round(sum(a.conservative_cost + b.conservative_cost - b.shared_conservative_cost
                                                       for a, b in zip(paired_t0, paired_t1, strict=True)), 6),
        "completed_pairs_cache_aware_cny": round(sum(a.cache_aware_cost + b.cache_aware_cost - b.shared_cache_aware_cost
                                                     for a, b in zip(paired_t0, paired_t1, strict=True)), 6),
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
    parser.add_argument("--config", type=Path)
    preview = parser.add_mutually_exclusive_group()
    preview.add_argument("--preflight-only", action="store_true", help="Replay reference actions offline and exit")
    preview.add_argument("--preview-prompts", action="store_true",
                        help="Print the first selected task's official customer and support-agent prompts locally and exit")
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--dataset", choices=DATASETS, default=DATASET)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--arm-mode", choices=("pair", "prewrite", "code_mode"), default="pair",
                        help="prewrite shares one prefix then compares direct execution with structured approval")
    parser.add_argument("--split", choices=("all", "train", "test", "base"), default="all")
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--limit", type=int, default=114)
    parser.add_argument("--task-ids", nargs="+", help="Explicit task IDs in dispatch order, e.g. 40 17 39")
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
    args = parser.parse_args(argv)
    if args.task_ids:
        if args.start != 0 or args.limit != 114:
            parser.error("--task-ids cannot be combined with a custom --start or --limit")
        args.limit = len(args.task_ids)
    if args.output is None:
        suffix = "_prewrite" if args.arm_mode == "prewrite" else ""
        args.output = Path("../.tmp/evaluation") / (args.dataset + suffix)
    if min(args.limit, args.k, args.max_turns, args.concurrency) <= 0 or min(args.start, args.max_rework_rounds) < 0:
        parser.error("Invalid range, k, concurrency or turn limit")
    if (not math.isfinite(args.max_cost_cny) or args.max_cost_cny <= 0
            or any(not math.isfinite(x) or x < 0 for x in (args.input_price, args.cached_input_price, args.output_price))):
        parser.error("Invalid budget or token prices")
    if not (args.preview_prompts or args.preflight_only) and args.config is None:
        parser.error("--config is required for model runs")
    return args


def main(argv: Sequence[str] | None = None) -> None:
    parsed = _parse_args(argv)
    if parsed.preview_prompts or parsed.preflight_only:
        get_environment, get_tasks, tool_types = _load_official_tau2(parsed.tau2_repo)
        tasks = get_tasks(None if parsed.split == "all" else parsed.split)
        selected = select_tasks(tasks, parsed)
        if not selected:
            raise SystemExit("No task selected for prompt preview")
        if parsed.preflight_only:
            prompts = prepare_official_prompts(selected, get_environment().policy, code_mode=parsed.arm_mode == "code_mode")
            gold, report = _preflight(selected, get_environment, tool_types, parsed.dataset)
            if parsed.config is not None:
                _record_protocol(parsed, selected, prompts, gold, report)
            print(json.dumps(report, indent=2))
            return
        task = selected[0]
        item = prepare_official_prompts(
            [task],
            get_environment().policy,
            code_mode=(parsed.arm_mode == "code_mode"),
        )[str(task.id)]
        print(
            json.dumps(
                {
                    **dataset_info(parsed.dataset),
                    "task_id": str(task.id),
                    "user_persona_id": item.user_persona_id,
                    "user_prompt_sha256": item.user_sha256,
                    "agent_prompt_sha256": item.agent_sha256,
                    "user_prompt": item.user_text,
                    "agent_prompt": item.agent_text,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    out = asyncio.run(run_official_eval(parsed))
    if parsed.arm_mode == "prewrite":
        if out["comparison"]:
            print(render_official_report(out))
        else:
            print(f"No completed pairs. Errors: {out['errors_count']}. Stop: {out['stop_reason']}. See {parsed.output}.")
        return
    print(json.dumps(out.get("comparison", out), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
