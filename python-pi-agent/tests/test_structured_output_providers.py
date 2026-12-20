"""Deterministic tests ensuring non-Qianwen providers fail closed on structured_output."""

from __future__ import annotations

import unittest

import httpx

from pi_agent_py.domain import Message, ProviderRequestContext, StructuredOutputSpec
from pi_agent_py.errors import ProviderError
from pi_agent_py.providers.deepseek import DeepSeekConfig, DeepSeekProvider
from pi_agent_py.providers.glm import GLMConfig, GLMProvider
from pi_agent_py.providers.kimi import KimiConfig, KimiProvider
from pi_agent_py.providers.timicc_responses import (
    TimiccResponsesConfig,
    TimiccResponsesProvider,
)


class UnsupportedStructuredOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_qianwen_providers_fail_closed_without_http_calls(self) -> None:
        calls = 0

        def unexpected_http(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise AssertionError(f"unexpected HTTP request: {request.url}")

        client = httpx.AsyncClient(transport=httpx.MockTransport(unexpected_http))
        self.addAsyncCleanup(client.aclose)

        providers = [
            ("DeepSeek", DeepSeekProvider(DeepSeekConfig(api_key="test-key"), client=client)),
            ("Kimi", KimiProvider(KimiConfig(api_key="test-key"), client=client)),
            ("GLM", GLMProvider(GLMConfig(api_key="test-key"), client=client)),
            (
                "TiMi Responses",
                TimiccResponsesProvider(
                    TimiccResponsesConfig(api_key="test-key", model="gpt-5.4"),
                    client=client,
                ),
            ),
        ]
        specs = [
            StructuredOutputSpec(),
            StructuredOutputSpec(
                name="verdict",
                schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
            ),
        ]

        for provider_name, provider in providers:
            for spec in specs:
                context = ProviderRequestContext(
                    request_id="req-structured-01",
                    attempt_id="att-structured-01",
                    purpose="agent_turn",
                    request_number=1,
                    run_id="run-1",
                    turn_id="run-1:turn:1",
                    structured_output=spec,
                )
                with self.subTest(provider=provider_name, mode=spec.mode):
                    with self.assertRaises(ProviderError) as raised:
                        async for _ in provider.stream(
                            [Message(role="user", content="hi")],
                            context=context,
                        ):
                            pass
                    self.assertIn(provider_name, str(raised.exception))
                    self.assertIn("structured_output", str(raised.exception))
                    self.assertIn(spec.mode, str(raised.exception))

        self.assertEqual(calls, 0)
