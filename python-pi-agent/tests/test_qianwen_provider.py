from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from pi_agent_py.api import (
    AgentRuntimeBuilder,
    CallbackEventSink,
    ConfigurationError,
    Message,
    ProviderRequestContext,
    default_provider_catalog,
    format_config_diagnostics,
    load_app_config,
    parse_app_config,
)
from pi_agent_py import (
    DeclaredSideEffectGate,
    FunctionTool,
    ProviderAuthenticationError,
    ProviderError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderTransportError,
    ToolDefinition,
    ToolOutput,
)
from pi_agent_py.providers import QianwenConfig, QianwenProvider


CONTEXT = ProviderRequestContext(
    request_id="request-test",
    attempt_id="attempt-test",
    purpose="agent_turn",
    request_number=1,
    run_id="run-test",
    turn_id="run-test:turn:1",
)


def sse(*chunks: object, done: bool = True) -> httpx.Response:
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    if done:
        body += "data: [DONE]\n\n"
    return httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        content=body.encode(),
    )


def chunk(delta=None, finish=None):
    return {"choices": [{"delta": delta or {}, "finish_reason": finish}]}


async def collect(provider, messages=None):
    return [
        event
        async for event in provider.stream(
            messages
            if messages is not None
            else [Message(role="user", content="hello")],
            context=CONTEXT,
        )
    ]


class QianwenConfigurationTests(unittest.TestCase):
    def test_yaml_selects_platform_model_and_secret_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "agent.yaml"
            for model in ("deepseek-v4.1-flash", "qwen3.8-flash"):
                path.write_text(
                    "version: 1\nprovider:\n  name: qianwen\n"
                    f"  model: {model}\n  api_key_env: TEST_QIANWEN_KEY\n"
                    "  thinking: enabled\n  reasoning_effort: high\n  max_tokens: 4096\n",
                    encoding="utf-8",
                )
                loaded = load_app_config(
                    path, environ={"TEST_QIANWEN_KEY": "secret-test-value"}
                )
                self.assertIsInstance(loaded.provider_config, QianwenConfig)
                self.assertEqual(loaded.provider_config.model, model)
                self.assertEqual(loaded.provider_name, "qianwen")
                self.assertNotIn("secret-test-value", repr(loaded))
                self.assertNotIn("secret-test-value", format_config_diagnostics(loaded))
                self.assertIn(model, format_config_diagnostics(loaded))

    def test_rejects_invalid_settings_before_resolving_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "agent.yaml"
            for option in (
                "thinking: maybe",
                "thinking: true",
                "reasoning_effort: invalid",
                "max_tokens: 0",
                "base_url: relative",
                "timeout_seconds: -1",
                "thinking: disabled\n  reasoning_effort: high",
                "thinking: enabled\n  reasoning_effort: none",
                "enable_thinking: true",
                "api_key: do-not-print-me",
            ):
                with self.subTest(option=option):
                    path.write_text(
                        "version: 1\nprovider:\n  name: qianwen\n  " + option + "\n",
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigurationError) as raised:
                        parse_app_config(path)
                    self.assertNotIn("do-not-print-me", str(raised.exception))


class QianwenProviderTests(unittest.IsolatedAsyncioTestCase):
    def provider(self, handler, **settings):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        return QianwenProvider(
            QianwenConfig(api_key="test-key", **settings), client=client
        )

    async def test_native_output_is_per_request_and_preserves_streaming(self):
        from dataclasses import replace
        from pi_agent_py.api import StructuredOutputSpec
        sent = []

        def handle(request):
            sent.append(json.loads(request.content))
            return sse(chunk({"content": "{}"}), chunk(finish="stop"))

        provider = self.provider(handle)
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        spec = StructuredOutputSpec(name="review", schema=schema)
        schema.clear()
        for output in (spec, StructuredOutputSpec(), None):
            context = replace(CONTEXT, structured_output=output)
            events = [ev async for ev in provider.stream([Message("user", "Return JSON")], context=context)]
            self.assertTrue(events)
        self.assertEqual(sent[0]["response_format"], {"type": "json_schema", "json_schema": {
            "name": "review", "strict": True, "schema": spec.schema}})
        self.assertTrue(sent[0]["stream"])
        self.assertEqual(sent[1]["response_format"], {"type": "json_object"})
        self.assertNotIn("response_format", sent[2])
        with self.assertRaises(ValueError):
            StructuredOutputSpec(name="bad name", schema={"type": "object"})

    async def test_default_catalog_yaml_builder_tool_roundtrip_and_cleanup(
        self,
    ) -> None:
        requests = []

        def handle(request):
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
            self.assertEqual(
                str(request.url), "https://example.test/v1/chat/completions"
            )
            payload = json.loads(request.content)
            requests.append(payload)
            if len(requests) == 1:
                return sse(
                    chunk({"reasoning_content": "check tool"}),
                    chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "c1",
                                    "type": "function",
                                    "function": {
                                        "name": "weather",
                                        "arguments": '{"city":',
                                    },
                                }
                            ]
                        }
                    ),
                    chunk(
                        {
                            "tool_calls": [
                                {"index": 0, "function": {"arguments": '"Shenzhen"}'}}
                            ]
                        }
                    ),
                    chunk(finish="tool_calls"),
                )
            return sse(
                chunk({"content": "sunny"}),
                chunk(finish="stop"),
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 4,
                        "total_tokens": 14,
                        "prompt_tokens_details": {"cached_tokens": 3},
                    },
                },
            )

        async def weather(arguments, context):
            self.assertEqual(arguments, {"city": "Shenzhen"})
            return ToolOutput(content="sunny")

        tool = FunctionTool(
            ToolDefinition(
                name="weather",
                description="Weather",
                side_effects="read",
                input_schema={
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            ),
            weather,
        )
        events = []
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(client.aclose)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "agent.yaml"
            path.write_text(
                "version: 1\nprovider:\n  name: qianwen\n  thinking: enabled\n"
                "  base_url: https://example.test/v1/\n  max_tokens: 4096\n"
                "  reasoning_effort: high\n",
                encoding="utf-8",
            )
            loaded = load_app_config(path, environ={"DASHSCOPE_API_KEY": "test-key"})
            with patch(
                "pi_agent_py.providers.qianwen.httpx.AsyncClient", return_value=client
            ):
                runtime = await (
                    AgentRuntimeBuilder.from_loaded_config(
                        loaded, provider_catalog=default_provider_catalog()
                    )
                    .with_tools([tool])
                    .with_execution_gate(
                        DeclaredSideEffectGate(allowed_side_effects=("none", "read"))
                    )
                    .with_event_sink(CallbackEventSink(events.append))
                    .build()
                )
            async with runtime:
                result = await runtime.run("qianwen-test", "weather?")
        self.assertEqual(result.message.content, "sunny")
        self.assertEqual(result.usage.total_tokens, 14)
        self.assertEqual(result.usage.cached_input_tokens, 3)
        payload = requests[0]
        self.assertEqual(payload["model"], "deepseek-v4.1-flash")
        self.assertTrue(payload["stream"])
        self.assertTrue(payload["enable_thinking"])
        self.assertEqual(payload["stream_options"], {"include_usage": True})
        self.assertEqual(payload["reasoning_effort"], "high")
        self.assertEqual(payload["max_tokens"], 4096)
        self.assertNotIn("thinking", payload)
        self.assertEqual(requests[1]["messages"][-2]["reasoning_content"], "check tool")
        self.assertEqual(requests[1]["messages"][-1]["tool_call_id"], "c1")
        self.assertTrue(client.is_closed)
        kinds = [event.kind for event in events]
        for kind in (
            "thinking_delta",
            "text_delta",
            "tool_execution_finished",
            "run_settled",
        ):
            self.assertIn(kind, kinds)
        attempts = [
            event for event in events if event.kind == "provider_attempt_started"
        ]
        self.assertEqual(
            [e.payload["provider_name"] for e in attempts], ["qianwen", "qianwen"]
        )
        self.assertNotIn("test-key", repr(events))

    async def test_omits_unspecified_options_and_replays_thinking_without_tools(
        self,
    ) -> None:
        def handle(request):
            body = json.loads(request.content)
            self.assertEqual(body["model"], "qwen3.8-flash")
            for key in (
                "enable_thinking",
                "reasoning_effort",
                "max_tokens",
                "tools",
                "thinking",
            ):
                self.assertNotIn(key, body)
            self.assertEqual(body["messages"][1]["reasoning_content"], "prior thinking")
            return sse(chunk({"content": "ok"}), chunk(finish="stop"))

        await collect(
            self.provider(handle, model="qwen3.8-flash"),
            [
                Message(role="user", content="first"),
                Message(role="assistant", content="answer", thinking="prior thinking"),
                Message(role="user", content="second"),
            ],
        )

    async def test_disabled_thinking_is_boolean_false(self) -> None:
        def handle(request):
            self.assertIs(json.loads(request.content)["enable_thinking"], False)
            return sse(chunk({"content": "ok"}), chunk(finish="stop"))

        await collect(self.provider(handle, thinking="disabled"))

    async def test_http_errors_keep_classification_and_redact_key(self) -> None:
        for status, error in (
            (401, ProviderAuthenticationError),
            (429, ProviderRateLimitError),
        ):
            with self.subTest(status=status):
                provider = self.provider(
                    lambda r: httpx.Response(
                        status,
                        json={"error": {"message": "rejected test-key"}},
                        headers={"Retry-After": "2"},
                    )
                )
                with self.assertRaises(error) as raised:
                    await collect(provider)
                self.assertNotIn("test-key", str(raised.exception))
                if status == 429:
                    self.assertEqual(raised.exception.retry_after_seconds, 2)

    async def test_transport_errors_keep_causes(self) -> None:
        for original, mapped in (
            (httpx.ReadTimeout, ProviderTimeoutError),
            (httpx.ConnectError, ProviderTransportError),
        ):

            def handle(request):
                raise original("offline failure", request=request)

            with self.assertRaises(mapped) as raised:
                await collect(self.provider(handle))
            self.assertIsInstance(raised.exception.__cause__, original)

    async def test_rejects_incomplete_malformed_or_post_finish_streams(self) -> None:
        for response in (
            sse(chunk({"content": "partial"}), done=False),
            sse(chunk({"content": "partial"})),
            sse(chunk(finish="stop"), done=False),
            sse(chunk(finish="stop"), chunk(finish="stop")),
            sse(chunk(finish="stop"), chunk({"content": "late"})),
            sse(
                chunk(finish="stop"),
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "late-call",
                                "function": {"name": "weather", "arguments": "{}"},
                            }
                        ]
                    }
                ),
            ),
            sse({"error": {"message": "failed"}}),
            httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=b"data: bad-json\n\n",
            ),
            httpx.Response(200, json={"unexpected": "body"}),
        ):
            with self.subTest(response=response):
                with self.assertRaises(ProviderResponseError):
                    await collect(self.provider(lambda r: response))

    async def test_named_sse_error_redacts_key_and_does_not_echo_html(self) -> None:
        for data in (
            '{"error":{"message":"rejected test-key"}}',
            "<html>test-key</html>",
        ):
            response = httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=f"event: error\ndata: {data}\n\n".encode(),
            )
            with self.assertRaises(ProviderResponseError) as raised:
                await collect(self.provider(lambda r: response))
            self.assertNotIn("test-key", str(raised.exception))
            self.assertNotIn("<html>", str(raised.exception))

    async def test_cancellation_closes_response_and_leaves_borrowed_client_open(
        self,
    ) -> None:
        entered, closed = asyncio.Event(), asyncio.Event()

        class BlockingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
                entered.set()
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        provider = self.provider(
            lambda r: httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=BlockingStream(),
            )
        )
        task = asyncio.create_task(collect(provider))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
        finally:
            task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())
        await provider.aclose()
        await provider.aclose()
        with self.assertRaises(ProviderError):
            await collect(provider)

    async def test_borrowed_client_remains_open(self) -> None:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: sse(chunk(finish="stop")))
        )
        self.addAsyncCleanup(client.aclose)
        async with QianwenProvider(QianwenConfig(api_key="test-key"), client=client):
            pass
        self.assertFalse(client.is_closed)
