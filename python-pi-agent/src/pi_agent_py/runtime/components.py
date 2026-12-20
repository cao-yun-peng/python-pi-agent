"""Resolved, immutable configuration for model-visible agent behavior."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Self, TypedDict, Unpack

from ..context.strategies import FullHistoryContextStrategy
from ..errors import ConfigurationError
from ..domain import StructuredOutputSpec, SystemPromptSpec, ToolDefinition
from ..ports import (
    ApprovalPolicy,
    CompactionPolicy,
    CompactionStrategy,
    ContextStrategy,
    ModelProvider,
    NextTurnHook,
    SchemaValidator,
    Tool,
    ToolExecutionGate,
)
from ..tools.policy.approval import DenyByDefaultApprovalPolicy
from ..tools.policy.gates import DeclaredSideEffectGate
from ..tools.policy.schema import SubsetSchemaValidator
from .middleware import Middleware
from .prompts import render_system_prompt


_DEFAULT_MAX_MODEL_REQUESTS = 8


@dataclass(frozen=True, slots=True)
class CompactionComponents:
    """A summary strategy, optionally triggered by an automatic policy."""

    strategy: CompactionStrategy
    policy: CompactionPolicy | None = None

    def __post_init__(self) -> None:
        if self.strategy is None:
            raise ConfigurationError("compaction requires a compaction strategy")


class _ComponentChanges(TypedDict, total=False):
    schema_validator: SchemaValidator
    middleware: tuple[Middleware, ...]
    provider: ModelProvider
    tools: tuple[Tool, ...]
    approval_policy: ApprovalPolicy
    execution_gate: ToolExecutionGate
    context_strategy: ContextStrategy
    compaction: CompactionComponents | None
    next_turn_hook: NextTurnHook | None
    system_prompt: str | None
    prompt_spec: SystemPromptSpec | None
    max_model_requests: int
    max_concurrent_tool_calls: int
    structured_output: StructuredOutputSpec | None


@dataclass(frozen=True, slots=True)
class AgentComponents:
    """The resolved options and ports consumed by an Agent or Session."""

    provider: ModelProvider
    tools: tuple[Tool, ...] = ()
    approval_policy: ApprovalPolicy = field(default_factory=DenyByDefaultApprovalPolicy)
    execution_gate: ToolExecutionGate = field(default_factory=DeclaredSideEffectGate)
    context_strategy: ContextStrategy = field(default_factory=FullHistoryContextStrategy)
    compaction: CompactionComponents | None = None
    next_turn_hook: NextTurnHook | None = None
    system_prompt: str | None = None
    max_model_requests: int = _DEFAULT_MAX_MODEL_REQUESTS
    middleware: tuple[Middleware, ...] = ()
    schema_validator: SchemaValidator = field(default_factory=SubsetSchemaValidator)
    prompt_spec: SystemPromptSpec | None = None
    max_concurrent_tool_calls: int = 1
    structured_output: StructuredOutputSpec | None = None

    def __post_init__(self) -> None:
        if self.structured_output is not None:
            if not isinstance(self.structured_output, StructuredOutputSpec):
                raise ConfigurationError("invalid structured_output")
            if self.structured_output.mode not in getattr(self.provider, "output_modes", ()):
                raise ConfigurationError(f"provider does not support {self.structured_output.mode}")
        if self.prompt_spec is not None:
            if not isinstance(self.prompt_spec, SystemPromptSpec):
                raise ConfigurationError("prompt_spec must be SystemPromptSpec")
            if self.system_prompt is not None:
                raise ConfigurationError("system_prompt and prompt_spec are mutually exclusive")
        if type(self.max_model_requests) is not int or self.max_model_requests <= 0:
            raise ValueError("max_model_requests must be a positive integer")
        if type(self.max_concurrent_tool_calls) is not int or self.max_concurrent_tool_calls <= 0:
            raise ValueError("max_concurrent_tool_calls must be a positive integer")
        tools = tuple(self.tools)
        object.__setattr__(self, "tools", tools)
        counts = Counter(tool.definition.name for tool in tools)
        duplicates = sorted(name for name, count in counts.items() if count > 1)
        if duplicates:
            raise ValueError("duplicate tool names: " + ", ".join(duplicates))
        middleware = tuple(self.middleware)
        object.__setattr__(self, "middleware", middleware)
        if any(not isinstance(item, Middleware) for item in middleware):
            raise TypeError("middleware entries must be Middleware")
        if len({item.name for item in middleware}) != len(middleware):
            raise ValueError("duplicate middleware names")

    def replace(self, **changes: Unpack[_ComponentChanges]) -> Self:
        """Return a validated copy with the supplied fields replaced."""
        return replace(self, **changes)

    def resolve_system_prompt(self, tools: Sequence[ToolDefinition] | None = None) -> str | None:
        """Render only after final tool selection, without mutating configuration."""
        if self.prompt_spec is None:
            return self.system_prompt
        definitions = tuple(tool.definition for tool in self.tools) if tools is None else tools
        return render_system_prompt(self.prompt_spec, definitions)
