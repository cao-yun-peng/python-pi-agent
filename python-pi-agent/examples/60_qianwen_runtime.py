"""YAML -> Catalog -> Builder -> Runtime, offline unless --live is explicit.

From the repository root:
    python python-pi-agent/examples/60_qianwen_runtime.py
    python python-pi-agent/examples/60_qianwen_runtime.py --config agent.yaml --live
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import httpx

from pi_agent_py.api import (
    AgentEvent,
    AgentRuntimeBuilder,
    CallbackEventSink,
    ProviderCatalog,
    ProviderRegistration,
    ProviderRuntimeConfig,
    default_provider_catalog,
    format_config_diagnostics,
    load_app_config,
)
from pi_agent_py.providers import QianwenConfig, QianwenProvider


def offline_response(request: httpx.Request) -> httpx.Response:
    payload = json.loads(request.content)
    print(
        f"wire model={payload['model']} enable_thinking={payload.get('enable_thinking')}"
    )
    chunks = [
        {"choices": [{"delta": {"reasoning_content": "offline reasoning"}}]},
        {"choices": [{"delta": {"content": "Hello from the configured runtime."}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {
            "choices": [],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    ]
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    return httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        content=(body + "data: [DONE]\n\n").encode(),
    )


def observe(event: AgentEvent) -> None:
    print(f"{event.channel:10} {event.kind}")


async def run(config: Path, live: bool, env_file: Path) -> None:
    builtin = default_provider_catalog()
    loaded = load_app_config(
        config,
        env_path=env_file if live else None,
        api_key_override=None if live else "offline-example-key",
        environ=None if live else {},
    )
    if loaded.provider_name != "qianwen":
        raise ValueError("This example requires provider.name: qianwen")
    print(format_config_diagnostics(loaded))
    # Same parser/config/adapter/runtime. Only the offline HTTP transport differs.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(offline_response)
    ) as client:

        def factory(settings: ProviderRuntimeConfig) -> QianwenProvider:
            if not isinstance(settings, QianwenConfig):
                raise TypeError("Expected QianwenConfig")
            return QianwenProvider(settings, client=client)

        offline = ProviderCatalog(
            (
                ProviderRegistration(
                    "qianwen",
                    factory,
                    parse_settings=lambda raw: builtin.parse_settings("qianwen", raw),
                ),
            )
        )
        runtime = await (
            AgentRuntimeBuilder.from_loaded_config(
                loaded, provider_catalog=builtin if live else offline
            )
            .with_event_sink(CallbackEventSink(observe))
            .build()
        )
        async with runtime:
            result = await runtime.run("qianwen-demo", "请简短打个招呼。")
            print(result.message.content)
            print(f"usage={result.usage}")


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=root / "agent.yaml.example"
    )
    parser.add_argument("--env-file", type=Path, default=root / ".env")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Call the configured model; may incur charges.",
    )
    args = parser.parse_args()
    asyncio.run(run(args.config, args.live, args.env_file))
