"""Offline demonstration of state-aware segment compaction and cache-aware gating.

Shows:
1. Deterministic working-state extraction (modified files, verification status,
   pruned superseded dead-end failures, preserved unresolved errors).
2. ``CacheAwareCompactionPolicy`` protecting the KV prefix under 50x cache
   discount near end-of-run vs compacting under 1x or hard context ceiling.

Run directly (zero network, zero paid API calls):

    python examples/67_segment_compaction_offline.py
"""

from __future__ import annotations

import asyncio
import json

from pi_agent_py.context.observation_masking import CacheEconomicsPolicy
from pi_agent_py.context.segment_compaction import (
    CacheAwareCompactionPolicy,
    SegmentCompactionStrategy,
    extract_working_state,
)
from pi_agent_py.domain import (
    Finish,
    Message,
    ProviderRequestContext,
    TextDelta,
    ToolCall,
)
from pi_agent_py.testing import FakeProvider


async def run_demo() -> dict[str, object]:
    segment = (
        Message("user", "Fix null handling in parser.py and verify."),
        Message("assistant", "", tool_calls=(ToolCall("c1", "edit", {"path": "parser.py"}),)),
        Message("tool", "stale sha256; read again\n" + ("diff noise\n" * 40), tool_call_id="c1", tool_name="edit", is_error=True),
        Message("assistant", "", tool_calls=(ToolCall("c2", "edit", {"path": "parser.py"}),)),
        Message("tool", "applied 1 hunk", tool_call_id="c2", tool_name="edit", is_error=False, structured_content={"path": "parser.py"}),
        Message("assistant", "", tool_calls=(ToolCall("c3", "verify", {"script": "assert parse(None) == ''"}),)),
        Message("tool", "red-green accepted", tool_call_id="c3", tool_name="verify", is_error=False, structured_content={"accepted": True, "patch_sha256": "deadbeef"}),
    )
    state = extract_working_state(segment)
    provider = FakeProvider([[TextDelta("## Goal\nFixed null handling in parser.py."), Finish("stop")]])
    strategy = SegmentCompactionStrategy(provider)
    summary = await strategy.summarize(
        segment,
        context=ProviderRequestContext("req-1", "att-1", "compaction", 1, session_id="demo"),
    )

    history = (
        Message("system", "rules"),
        Message("user", "turn 1"),
        Message("assistant", "a1 " + ("x" * 6_000)),
        Message("user", "turn 2"),
        Message("assistant", "a2 " + ("y" * 4_000)),
    )
    policy_50x = CacheAwareCompactionPolicy(
        token_threshold=1_000,
        keep_recent_turns=1,
        estimated_summary_tokens=500,
        cache_economics=CacheEconomicsPolicy(
            cache_read_ratio=0.02, expected_total_steps=4, force_fold_above_tokens=20_000,
        ),
    )
    policy_1x = CacheAwareCompactionPolicy(
        token_threshold=1_000,
        keep_recent_turns=1,
        estimated_summary_tokens=500,
        cache_economics=CacheEconomicsPolicy(cache_read_ratio=1.0, expected_total_steps=10),
    )
    d50 = policy_50x.evaluate(history)
    d1 = policy_1x.evaluate(history)
    return {
        "modified_files": list(state.modified_files),
        "verification_passed": state.verification_passed,
        "pruned_dead_end_count": len(state.pruned_dead_end_call_ids),
        "summary_contains_working_state": "## Deterministic Working State" in summary,
        "policy_50x_near_end": {
            "should_compact": d50.should_compact,
            "reason": policy_50x.last_economics_decision.reason if policy_50x.last_economics_decision else None,
        },
        "policy_1x": {
            "should_compact": d1.should_compact,
            "reason": policy_1x.last_economics_decision.reason if policy_1x.last_economics_decision else None,
        },
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_demo()), ensure_ascii=False, indent=2))
