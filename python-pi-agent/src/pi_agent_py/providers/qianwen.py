"""Qianwen platform Chat Completions adapter, independent of model vendor.

Model selection belongs to configuration. The platform owns authentication and
wire options; the shared codec owns text, thinking, tools and usage decoding.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import Literal, TypeAlias

import httpx

from ..domain import (
    Finish,
    Message,
    ModelStreamEvent,
    ProviderRequestContext,
    TokenUsage,
    ToolDefinition,
)
from ..errors import (
    ConfigurationError,
    ProviderError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderTransportError,
)
from ._openai_compat import (
    ToolCallAccumulator,
    iter_sse,
    normalize_chunk,
    serialize_message,
    serialize_tool,
)
from ._provider_support import (
    DEFAULT_TIMEOUT_SECONDS,
    classify_http_error,
    parse_retry_after_seconds,
    validate_openai_compatible_config,
)

QIANWEN_DEFAULT_API_KEY_ENV = "DASHSCOPE_API_KEY"
QIANWEN_DEFAULT_MODEL = "deepseek-v4.1-flash"
QIANWEN_DEFAULT_BASE_URL = "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1"
QianwenThinkingMode: TypeAlias = Literal["enabled", "disabled"]
QianwenReasoningEffort: TypeAlias = Literal[
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
]


@dataclass(frozen=True, slots=True)
class QianwenConfig:
    """One platform endpoint and model; omitted options use server defaults.

    Supported reasoning levels and model capabilities are checked by the service,
    whose model catalog evolves independently of this package.
    """

    api_key: str = field(repr=False)
    model: str = QIANWEN_DEFAULT_MODEL
    base_url: str = QIANWEN_DEFAULT_BASE_URL
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    thinking: QianwenThinkingMode | None = None
    reasoning_effort: QianwenReasoningEffort | None = None
    max_tokens: int | None = None

    def __post_init__(self) -> None:
        validate_openai_compatible_config(
            provider_name="Qianwen",
            api_key=self.api_key,
            model=self.model,
            base_url=self.base_url,
            timeout_seconds=self.timeout_seconds,
            max_tokens=self.max_tokens,
        )
        if self.thinking is not None and self.thinking not in ("enabled", "disabled"):
            raise ConfigurationError("Qianwen thinking must be 'enabled' or 'disabled'")
        if self.reasoning_effort is not None and self.reasoning_effort not in (
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
            "ultra",
        ):
            raise ConfigurationError("Qianwen reasoning_effort is not supported")
        if self.thinking == "disabled" and self.reasoning_effort not in (None, "none"):
            raise ConfigurationError(
                "Qianwen reasoning_effort conflicts with disabled thinking"
            )
        if self.thinking == "enabled" and self.reasoning_effort == "none":
            raise ConfigurationError(
                "Qianwen reasoning_effort=none conflicts with enabled thinking"
            )


class QianwenProvider:
    """Implement ModelProvider with explicit HTTP client ownership."""

    output_modes = frozenset({"json_object", "json_schema"})

    def __init__(
        self, config: QianwenConfig, *, client: httpx.AsyncClient | None = None
    ) -> None:
        self._config = config
        self._client = client if client is not None else httpx.AsyncClient()
        self._owns_client = client is None
        self._closed = False

    async def __aenter__(self) -> QianwenProvider:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_client:
            await self._client.aclose()

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition] = (),
        *,
        context: ProviderRequestContext,
    ) -> AsyncIterator[ModelStreamEvent]:
        if self._closed:
            raise ProviderError("Qianwen provider is closed")
        if not messages:
            raise ProviderError("Qianwen requires at least one message")
        payload = self._build_payload(messages, tools)
        spec = context.structured_output
        if spec is not None:
            response_format: dict[str, object] = {"type": spec.mode}
            if spec.mode == "json_schema":
                response_format["json_schema"] = {"name": spec.name, "strict": True, "schema": spec.schema}
            payload["response_format"] = response_format
        try:
            async with self._client.stream(
                "POST",
                f"{self._config.base_url.rstrip('/')}/chat/completions",
                headers={
                    "Authorization": f"Bearer {self._config.api_key}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
                json=payload,
                timeout=self._config.timeout_seconds,
            ) as response:
                if response.status_code != 200:
                    body = await response.aread()
                    raise classify_http_error(
                        provider_name="Qianwen",
                        status_code=response.status_code,
                        detail=_error_detail(body, self._config.api_key),
                        retry_after_seconds=parse_retry_after_seconds(
                            response.headers.get("Retry-After")
                        ),
                    )
                if "text/event-stream" not in response.headers.get("Content-Type", ""):
                    raise ProviderResponseError(
                        "Qianwen streaming response is not text/event-stream"
                    )
                calls = ToolCallAccumulator("Qianwen")
                finished = False
                async for event_name, data in iter_sse(response):
                    if event_name == "error":
                        raise ProviderResponseError(
                            f"Qianwen stream failed: {_error_detail(data.encode(), self._config.api_key)}"
                        )
                    if data == "[DONE]":
                        if not finished:
                            raise ProviderResponseError(
                                "Qianwen stream completed without a finish reason"
                            )
                        return
                    for event in normalize_chunk(data, calls, provider_name="Qianwen"):
                        if finished and not isinstance(event, TokenUsage):
                            raise ProviderResponseError(
                                "Qianwen emitted content after its finish reason"
                            )
                        if isinstance(event, Finish):
                            finished = True
                            calls = ToolCallAccumulator("Qianwen")
                        yield event
                    if finished and calls.has_calls:
                        raise ProviderResponseError(
                            "Qianwen emitted tool arguments after its finish reason"
                        )
                raise ProviderResponseError(
                    "Qianwen stream ended before the [DONE] marker"
                )
        except ProviderError:
            raise
        except httpx.TimeoutException as error:
            raise ProviderTimeoutError(
                f"Qianwen request timed out after {self._config.timeout_seconds:g}s"
            ) from error
        except httpx.HTTPError as error:
            raise ProviderTransportError(
                f"Qianwen transport failed: {type(error).__name__}"
            ) from error

    def _build_payload(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition],
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "model": self._config.model,
            # Preserve supplied thinking even with no tools: platform models may
            # read it on ordinary follow-up turns as well as tool continuations.
            "messages": [
                serialize_message(message, include_reasoning_content=True)
                for message in messages
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if self._config.thinking is not None:
            payload["enable_thinking"] = self._config.thinking == "enabled"
        if self._config.reasoning_effort is not None:
            payload["reasoning_effort"] = self._config.reasoning_effort
        if self._config.max_tokens is not None:
            payload["max_tokens"] = self._config.max_tokens
        if tools:
            payload["tools"] = [serialize_tool(tool) for tool in tools]
        return payload


def _error_detail(body: bytes, api_key: str) -> str:
    """Do not include raw HTML/non-JSON responses or reflected credentials."""
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return "unrecognized error response"
    if isinstance(payload, dict):
        error = payload.get("error", payload)
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return str(error["message"]).replace(api_key, "[REDACTED]")[:500]
    return "unrecognized error response"
