"""Offline replay evaluation of the pure stall/loop detector + circuit breaker.

Replays 4 labeled synthetic durable-event trajectories (3 stalled, 1 healthy)
to report precision/recall with zero paid API calls, and demonstrates the
tail-only recovery hint -> hard abort escalation.

Run directly:

    python examples/68_offline_stall_replay_detector.py
"""

from __future__ import annotations

import json

from pi_agent_py.domain import DurableSessionEvent, Message, ToolCall
from pi_agent_py.observability.stall_detection import detect_stall_from_events


def _pack(session_id: str, messages: list[Message]) -> tuple[DurableSessionEvent, ...]:
    return tuple(
        DurableSessionEvent(session_id, idx, "message_committed", message=m)
        for idx, m in enumerate(messages, start=1)
    )


def _turn(cid: str, tool: str, args: dict[str, object], content: str, *, is_error: bool = False, structured=None):
    return [
        Message("assistant", "", tool_calls=(ToolCall(cid, tool, args),)),
        Message("tool", content, tool_call_id=cid, tool_name=tool, is_error=is_error, structured_content=structured),
    ]


def run_demo() -> dict[str, object]:
    cases = [
        ("loop_repeated_read", True, _pack("loop_repeated_read", [
            Message("user", "Inspect parser.py"),
            *_turn("c1", "read", {"path": "parser.py"}, "same"),
            *_turn("c2", "read", {"path": "parser.py"}, "same"),
            *_turn("c3", "read", {"path": "parser.py"}, "same"),
        ])),
        ("loop_same_error", True, _pack("loop_same_error", [
            Message("user", "Run test suite"),
            *_turn("e1", "bash", {"command": "pytest a"}, "ModuleNotFoundError: pkg", is_error=True),
            *_turn("e2", "bash", {"command": "pytest b"}, "ModuleNotFoundError: pkg", is_error=True),
            *_turn("e3", "bash", {"command": "pytest c"}, "ModuleNotFoundError: pkg", is_error=True),
        ])),
        ("loop_edit_oscillation", True, _pack("loop_edit_oscillation", [
            Message("user", "Fix edge case"),
            *_turn("m1", "edit", {"path": "core.py", "try": 1}, "ok", structured={"path": "core.py"}),
            *_turn("m2", "edit", {"path": "core.py", "try": 2}, "ok", structured={"path": "core.py"}),
            *_turn("m3", "edit", {"path": "core.py", "try": 3}, "ok", structured={"path": "core.py"}),
        ])),
        ("healthy_fix_and_verify", False, _pack("healthy_fix_and_verify", [
            Message("user", "Fix edge case"),
            *_turn("h1", "read", {"path": "core.py"}, "source"),
            *_turn("h2", "edit", {"path": "core.py"}, "ok", structured={"path": "core.py"}),
            *_turn("h3", "verify", {"script": "assert True"}, "ok", structured={"accepted": True}),
            Message("assistant", "Done."),
        ])),
    ]

    tp = fp = fn = tn = 0
    rows = []
    for name, expected, events in cases:
        report = detect_stall_from_events(name, events)
        if expected and report.stalled:
            tp += 1
        elif not expected and report.stalled:
            fp += 1
        elif expected and not report.stalled:
            fn += 1
        else:
            tn += 1
        rows.append({
            "case": name,
            "expected_stalled": expected,
            "detected_stalled": report.stalled,
            "first_stall_turn": report.first_stall_turn,
            "reasons": [s.reason for s in report.signals],
        })

    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    return {
        "precision": precision,
        "recall": recall,
        "confusion": {"tp": tp, "fp": fp, "fn": fn, "tn": tn},
        "cases": rows,
    }


if __name__ == "__main__":
    print(json.dumps(run_demo(), ensure_ascii=False, indent=2))
