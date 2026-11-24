"""Restricted, ephemeral child sessions using the ordinary Runtime and Tool ports."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from types import MappingProxyType
from uuid import uuid4

from ..domain import (
    AgentEvent, ApprovalDecision, JSONObject, RunParent, ToolDefinition,
    ToolExecutionContext, ToolOutput, ToolSideEffects,
)
from ..errors import ConfigurationError, ToolExecutionDeniedError
from ..observability.events import CallbackEventSink
from ..ports import ApprovalPolicy, InvocationBindableTool, Tool, ToolExecutionGate, ToolInvocationScope
from ..runtime.components import AgentComponents
from ..runtime.invocation import ExecutionScope
from ..storage.memory import InMemorySessionStore
from ..tools.gates import DeclaredSideEffectGate
from .profiles import AgentProfile, read_only_profile
from .runtime import AgentRuntime


_EFFECTS: dict[str, frozenset[ToolSideEffects]] = {
    "read": frozenset(("none", "read")),
    "write": frozenset(("none", "read", "write")),
    "external": frozenset(("none", "read", "write", "external")),
}


def _positive(value: int, name: str) -> None:
    if type(value) is not int or value <= 0:
        raise ConfigurationError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class SubagentProfile:
    """A trusted delegation ceiling, in addition to the Profile's live policies.

    Existing Tool implementations are always borrowed from the parent. Profiles
    cannot install tools, plugins, next-turn hooks or compaction providers here.
    """

    profile: AgentProfile = field(default_factory=read_only_profile)
    allowed_side_effects: tuple[ToolSideEffects, ...] = ("read",)
    allowed_tools: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        effects = tuple(self.allowed_side_effects)
        if not effects or not set(effects) <= _EFFECTS["external"]:
            raise ConfigurationError("invalid subagent side-effect ceiling")
        object.__setattr__(self, "allowed_side_effects", effects)
        if self.allowed_tools is not None:
            names = tuple(self.allowed_tools)
            if any(not isinstance(name, str) or not name.strip() for name in names):
                raise ConfigurationError("invalid subagent tool allowlist")
            object.__setattr__(self, "allowed_tools", names)
        profile = self.profile
        if (profile.tool_factories or profile.middleware_factories
                or profile.next_turn_hook_factory is not None
                or profile.compaction_strategy_factory is not None
                or profile.compaction_policy_factory is not None):
            raise ConfigurationError("delegation profiles cannot install new capabilities")


@dataclass(frozen=True, slots=True)
class _ApprovalIntersection:
    parent: ApprovalPolicy
    child: ApprovalPolicy

    async def review(self, context: ToolExecutionContext) -> ApprovalDecision:
        first = await self.parent.review(deepcopy(context))
        if not first.approved:
            return first
        return await self.child.review(deepcopy(context))


@dataclass(frozen=True, slots=True)
class _GateContinuation:
    """A Tool continuation lets multiple gates authorize one actual execution."""

    definition: ToolDefinition
    tool: Tool
    gate: ToolExecutionGate

    async def execute(self, arguments: JSONObject, context: ToolExecutionContext) -> ToolOutput:
        return await self.gate.execute(self.tool, arguments, context)


@dataclass(frozen=True, slots=True)
class _GateIntersection:
    first: ToolExecutionGate
    second: ToolExecutionGate

    async def execute(self, tool: Tool, arguments: JSONObject, context: ToolExecutionContext) -> ToolOutput:
        return await self.first.execute(
            _GateContinuation(context.definition, tool, self.second), arguments, context,
        )


@dataclass(frozen=True, slots=True)
class _BorrowedTool:
    definition: ToolDefinition
    implementation: Tool

    def bind_invocation(self, scope: ToolInvocationScope) -> Tool:
        if not isinstance(self.implementation, InvocationBindableTool):
            return self
        bound = self.implementation.bind_invocation(scope)
        if bound.definition != self.definition:
            raise ToolExecutionDeniedError("borrowed tool cannot change its contract")
        return _BorrowedTool(self.definition, bound)

    async def execute(self, arguments: JSONObject, context: ToolExecutionContext) -> ToolOutput:
        return await self.implementation.execute(arguments, context)


@dataclass(frozen=True, slots=True, init=False)
class RestrictedSubagentFactory:
    """Application-owned immutable selection; each run owns only a local Runtime.

    Parent components must be the final authorized selection for this Session,
    including plugin tools. Provider, tools, hooks and policies are borrowed.
    """

    _parent: AgentComponents
    profiles: Mapping[str, SubagentProfile]
    default_profile: str
    side_effects: ToolSideEffects
    max_depth: int
    max_steps: int

    def __init__(
        self, parent: AgentComponents, *,
        profiles: Mapping[str, SubagentProfile] | None = None,
        default_profile: str | None = None,
        side_effects: ToolSideEffects = "read",
        max_depth: int = 1, max_steps: int = 4,
    ) -> None:
        if not isinstance(parent, AgentComponents):
            raise TypeError("subagent factory requires resolved AgentComponents")
        _positive(max_depth, "max_depth")
        _positive(max_steps, "max_steps")
        if side_effects not in _EFFECTS:
            raise ConfigurationError("subagent effect must be read, write or external")
        selected = dict(profiles) if profiles is not None else {"read-only": SubagentProfile()}
        if not selected or any(not isinstance(k, str) or not k.strip() for k in selected):
            raise ConfigurationError("subagent profiles must have non-empty names")
        if any(not isinstance(v, SubagentProfile) for v in selected.values()):
            raise ConfigurationError("subagent profiles must be SubagentProfile values")
        if any(not set(v.allowed_side_effects) <= _EFFECTS[side_effects] for v in selected.values()):
            raise ConfigurationError("child profile exceeds the declared tool side effects")
        default = default_profile if default_profile is not None else next(iter(selected))
        if default not in selected:
            raise ConfigurationError("default subagent profile is not registered")
        object.__setattr__(self, "_parent", parent.replace(tools=tuple(
            _BorrowedTool(deepcopy(t.definition), t) for t in parent.tools
            if t.definition.name != "subagent"
        )))
        object.__setattr__(self, "profiles", MappingProxyType(selected))
        object.__setattr__(self, "default_profile", default)
        object.__setattr__(self, "side_effects", side_effects)
        object.__setattr__(self, "max_depth", max_depth)
        object.__setattr__(self, "max_steps", max_steps)

    def derive(self, profile_name: str, max_steps: int | None = None) -> AgentComponents:
        """Resolve a restricted spec without copying any parent transcript."""
        selected = self.profiles.get(profile_name)
        if selected is None:
            raise ToolExecutionDeniedError("subagent profile is not authorized")
        configured = selected.profile.build_components(self._parent.provider)
        limit = min(self.max_steps, self._parent.max_model_requests, configured.max_model_requests)
        if max_steps is not None:
            _positive(max_steps, "max_steps")
            if max_steps > limit:
                raise ToolExecutionDeniedError("subagent step limit exceeds its authorization")
            limit = max_steps
        tools = tuple(t for t in self._parent.tools
            if t.definition.side_effects in selected.allowed_side_effects
            and (selected.allowed_tools is None or t.definition.name in selected.allowed_tools))
        ceiling = DeclaredSideEffectGate(
            allowed_side_effects=selected.allowed_side_effects,
            allowed_tools=selected.allowed_tools,
        )
        components = self._parent.replace(
            tools=tools,
            system_prompt=configured.system_prompt, prompt_spec=configured.prompt_spec,
            context_strategy=configured.context_strategy,
            next_turn_hook=None, compaction=None,
            execution_gate=_GateIntersection(ceiling,
                _GateIntersection(self._parent.execution_gate, configured.execution_gate)),
            approval_policy=_ApprovalIntersection(self._parent.approval_policy, configured.approval_policy),
            max_model_requests=limit,
            max_concurrent_tool_calls=min(self._parent.max_concurrent_tool_calls, configured.max_concurrent_tool_calls),
        )
        # Nested delegation is explicit in the registered tool allowlist. Depth
        # is supplied by the owning Runtime, never by prompt/arguments/metadata.
        if selected.allowed_tools is not None and "subagent" in selected.allowed_tools:
            nested = SubagentTool(RestrictedSubagentFactory(
                components, profiles=self.profiles, default_profile=self.default_profile,
                side_effects=self.side_effects, max_depth=self.max_depth, max_steps=self.max_steps,
            ))
            components = components.replace(tools=(*components.tools, nested))
        return components

    async def run(
        self, prompt: str, profile: str, max_steps: int | None,
        context: ToolExecutionContext, scope: ToolInvocationScope,
    ) -> ToolOutput:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ToolExecutionDeniedError("subagent prompt must not be empty")
        scope.ensure_active()
        if scope.depth >= self.max_depth:
            raise ToolExecutionDeniedError("subagent recursion depth exceeded")
        if context.run_id is None or context.span_id is None:
            raise ToolExecutionDeniedError("subagent requires a managed tool invocation")
        components = self.derive(profile, max_steps)
        reference = RunParent(context.session_id, context.run_id, context.span_id)

        def forward(event: AgentEvent) -> None:
            if event.envelope.run_id is not None and event.envelope.run_parent is None:
                event = replace(event, envelope=replace(event.envelope, run_parent=reference))
            scope.event_sink.emit(event)

        runtime = AgentRuntime(
            components, InMemorySessionStore(), event_sink=CallbackEventSink(forward),
            graceful_shutdown_seconds=0,
            execution_scope=ExecutionScope(scope.depth + 1, scope.event_sink, scope.ensure_active),
        )
        child_id = "child-" + uuid4().hex
        async with runtime:
            result = await runtime.run(child_id, prompt)
            scope.ensure_active()
            return ToolOutput(result.message.content, structured_content={
                "child_session_id": child_id, "profile": profile,
                "usage": asdict(result.usage) if result.usage is not None else None,
            })


class SubagentTool:
    """Model-facing Tool; execution is bound to an explicit runtime scope."""

    def __init__(self, factory: RestrictedSubagentFactory, *, timeout_seconds: float | None = None) -> None:
        self._factory = factory
        self.definition = ToolDefinition(
            "subagent", "Delegate one task to an isolated, restricted child session.",
            {"type": "object", "properties": {
                "prompt": {"type": "string", "minLength": 1},
                "profile": {"type": "string", "enum": list(factory.profiles)},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": factory.max_steps},
            }, "required": ["prompt"], "additionalProperties": False},
            side_effects=factory.side_effects, retry_safe=False, replay_safe=False,
            timeout_seconds=timeout_seconds,
        )

    def bind_invocation(self, scope: ToolInvocationScope) -> Tool:
        return _ScopedSubagentTool(self.definition, self._factory, scope)

    async def execute(self, arguments: JSONObject, context: ToolExecutionContext) -> ToolOutput:
        raise ToolExecutionDeniedError("subagent requires runtime scope binding")


@dataclass(frozen=True, slots=True)
class _ScopedSubagentTool:
    definition: ToolDefinition
    factory: RestrictedSubagentFactory
    scope: ToolInvocationScope

    async def execute(self, arguments: JSONObject, context: ToolExecutionContext) -> ToolOutput:
        prompt = arguments.get("prompt")
        profile = arguments.get("profile", self.factory.default_profile)
        steps = arguments.get("max_steps")
        if not isinstance(prompt, str) or not isinstance(profile, str):
            raise ToolExecutionDeniedError("invalid subagent request")
        if steps is not None and (type(steps) is not int or steps <= 0):
            raise ToolExecutionDeniedError("invalid subagent step limit")
        return await self.factory.run(prompt, profile, steps, context, self.scope)
