"""First-party model provider adapters."""

from .deepseek import DeepSeekConfig, DeepSeekProvider, ReasoningEffort, ThinkingMode
from .glm import (
    GLMConfig,
    GLMProvider,
    GLMReasoningEffort,
    GLMThinkingMode,
)
from .kimi import (
    KimiConfig,
    KimiProvider,
    KimiReasoningEffort,
    KimiThinkingKeep,
    KimiThinkingMode,
)
from .timicc_responses import (
    TimiccReasoningEffort,
    TimiccReasoningSummary,
    TimiccResponsesConfig,
    TimiccResponsesProvider,
)
from .qianwen import (
    QianwenConfig,
    QianwenProvider,
    QianwenReasoningEffort,
    QianwenThinkingMode,
)

__all__ = [
    "DeepSeekConfig",
    "DeepSeekProvider",
    "GLMConfig",
    "GLMProvider",
    "GLMReasoningEffort",
    "GLMThinkingMode",
    "KimiConfig",
    "KimiProvider",
    "KimiReasoningEffort",
    "KimiThinkingKeep",
    "KimiThinkingMode",
    "QianwenConfig",
    "QianwenProvider",
    "QianwenReasoningEffort",
    "QianwenThinkingMode",
    "ReasoningEffort",
    "ThinkingMode",
    "TimiccReasoningEffort",
    "TimiccReasoningSummary",
    "TimiccResponsesConfig",
    "TimiccResponsesProvider",
]
