"""Teaching-first building blocks for a modular Python agent harness.

Application and extension contracts are documented in :mod:`pi_agent_py.api`.
"""

from . import api as _api
from .api import *  # noqa: F403

from .application.capabilities.bash import DockerBashSettings
from .application.configuration import (
    CredentialDiagnostic,
    DeepSeekSettings,
    GLMSettings,
    KimiSettings,
    QianwenSettings,
    SecretWriteResult,
    TimiccSettings,
    mask_secret,
    write_env_secret,
)
from .application.lifecycle import (
    LifecycleScope,
    ManagedResource,
)
from .application.provider_catalog import BuiltProvider
from .context.compaction import (
    CompactionPreparation,
    build_summary_message,
    prepare_compaction,
    serialize_conversation,
)
from .context.strategies import (
    CharacterTokenEstimator,
    group_context_messages,
)
from .domain import (
    ControlDeliveryKind,
    EventSource,
    ProviderRequestPurpose,
    SandboxEnforcement,
    SandboxProcessRequest,
    SandboxProcessResult,
    ShellCollectedOutput,
    ShellExecRequest,
    ShellExecSpec,
    ShellRunResult,
    ShellSandboxInfo,
    WorkspaceAccessMode,
)
from .errors import (
    CompactionPolicyError,
    ContextBudgetExceededError,
    PluginCleanupError,
    PluginExecutionError,
    PluginLoadError,
    PluginRegistrationError,
    ProviderBalanceError,
    ProviderExhaustedError,
    ProviderHTTPError,
    ProviderResponseError,
    ProviderRoutingError,
    SandboxError,
    SandboxTimeoutError,
    SandboxUnavailableError,
)
from .observability.events import (
    IsolatedEventSink,
    NullEventSink,
    ensure_isolated_event_sink,
    make_agent_event,
    redact_event,
)
from .plugins import (
    PluginCapabilities,
    PluginHandle,
    PluginHost,
    PluginSessionLease,
)
from .ports import (
    AttemptFailure,
    BackoffStrategy,
    ProcessSandbox,
    ProviderCandidate,
    RetryDecision,
    RetryPolicy,
    RoutePolicy,
    ShellExecutor,
)
from .providers.runtime import (
    AttemptSummary,
    CapabilityRoutePolicy,
    DefaultRetryPolicy,
    DirectModelRuntime,
    FullJitterBackoff,
    ResilientModelRuntime,
)
from .storage.transitions import (
    SessionAppendPlan,
    SessionCompactionPlan,
    SessionControlPlan,
    fork_session_events,
    prepare_session_append,
    prepare_session_compaction,
    prepare_session_control,
    replay_session,
)
from .testing import (
    FakeCompactionStrategy,
    FakeProvider,
    WaitUntilCancelled,
)
from .tools.policy.gates import TrustedToolExecutionGate
from .tools.policy.validation import validate_tool_arguments
from .tools.sandbox import DockerProcessSandbox
from .tools.shell import (
    BashTool,
    SandboxedBashExecutor,
    SandboxedShellTool,
)

__all__ = [
    *_api.__all__,
    "AttemptFailure",
    "AttemptSummary",
    "BackoffStrategy",
    "BashTool",
    "BuiltProvider",
    "CapabilityRoutePolicy",
    "CharacterTokenEstimator",
    "CompactionPolicyError",
    "CompactionPreparation",
    "ContextBudgetExceededError",
    "ControlDeliveryKind",
    "CredentialDiagnostic",
    "DeepSeekSettings",
    "DefaultRetryPolicy",
    "DirectModelRuntime",
    "DockerBashSettings",
    "DockerProcessSandbox",
    "EventSource",
    "FakeCompactionStrategy",
    "FakeProvider",
    "FullJitterBackoff",
    "GLMSettings",
    "IsolatedEventSink",
    "KimiSettings",
    "LifecycleScope",
    "ManagedResource",
    "NullEventSink",
    "PluginCapabilities",
    "PluginCleanupError",
    "PluginExecutionError",
    "PluginHandle",
    "PluginHost",
    "PluginLoadError",
    "PluginRegistrationError",
    "PluginSessionLease",
    "ProcessSandbox",
    "ProviderBalanceError",
    "ProviderCandidate",
    "ProviderExhaustedError",
    "ProviderHTTPError",
    "ProviderRequestPurpose",
    "ProviderResponseError",
    "ProviderRoutingError",
    "QianwenSettings",
    "ResilientModelRuntime",
    "RetryDecision",
    "RetryPolicy",
    "RoutePolicy",
    "SandboxEnforcement",
    "SandboxError",
    "SandboxProcessRequest",
    "SandboxProcessResult",
    "SandboxTimeoutError",
    "SandboxUnavailableError",
    "SandboxedBashExecutor",
    "SandboxedShellTool",
    "SecretWriteResult",
    "SessionAppendPlan",
    "SessionCompactionPlan",
    "SessionControlPlan",
    "ShellCollectedOutput",
    "ShellExecRequest",
    "ShellExecSpec",
    "ShellExecutor",
    "ShellRunResult",
    "ShellSandboxInfo",
    "TimiccSettings",
    "TrustedToolExecutionGate",
    "WaitUntilCancelled",
    "WorkspaceAccessMode",
    "build_summary_message",
    "ensure_isolated_event_sink",
    "fork_session_events",
    "group_context_messages",
    "make_agent_event",
    "mask_secret",
    "prepare_compaction",
    "prepare_session_append",
    "prepare_session_compaction",
    "prepare_session_control",
    "redact_event",
    "replay_session",
    "serialize_conversation",
    "validate_tool_arguments",
    "write_env_secret",
]
