"""Offline: a reusable request format survives the builder and reaches a scripted provider."""
import asyncio
import json

from pi_agent_py.api import AgentRuntimeBuilder, Finish, StructuredOutputSpec, TextDelta
from pi_agent_py.testing import FakeProvider


async def main() -> None:
    spec = StructuredOutputSpec(name="answer", schema={
        "type": "object", "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"], "additionalProperties": False,
    })
    provider = FakeProvider([[TextDelta('{"ok":true}'), Finish("stop")]])
    builder = AgentRuntimeBuilder().with_provider(provider).with_structured_output(spec)
    async with await builder.build() as runtime:
        result = await runtime.run("example", "Return JSON with ok=true.")
    context, = provider.request_contexts
    assert context.structured_output == spec
    print(context.purpose, spec.mode, spec.name, json.loads(result.message.content))


if __name__ == "__main__":
    asyncio.run(main())
