"""Pure offline stall/loop detection on durable logs and optional circuit-breaker hook."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from ..domain import (
    ContextPlan,
    DurableSessionEvent,
    JSONValue,
    Message,
    ProviderRequestContext,
)
from ..errors import AgentLoopLimitError
from ..storage.transitions import replay_session

StallReason = Literal["repeated_action", "no_progress_error", "edit_oscillation"]
StallAction = Literal["inject_recovery_hint", "abort_run"]
CircuitBreakerMode = Literal["inject_recovery_hint", "abort"]


@dataclass(frozen=True, slots=True)
class StallDetectionConfig:
    """Thresholds for deterministic stall/loop detection."""

    repeat_action_threshold: int = 3
    no_progress_error_threshold: int = 3
    edit_oscillation_window: int = 6
    edit_oscillation_threshold: int = 3

    def __post_init__(self) -> None:
        for name in (
            "repeat_action_threshold",
            "no_progress_error_threshold",
            "edit_oscillation_window",
            "edit_oscillation_threshold",
        ):
            val = getattr(self, name)
            if type(val) is not int or val < 2:
                raise ValueError(f"{name} must be an integer >= 2")


@dataclass(frozen=True, slots=True)
class StallSignal:
    """One deterministic stall/loop finding at a specific assistant step."""

    reason: StallReason
    turn_index: int
    evidence: str
    recommended_action: StallAction

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "reason": self.reason,
            "turn_index": self.turn_index,
            "evidence": self.evidence,
            "recommended_action": self.recommended_action,
        }


@dataclass(frozen=True, slots=True)
class StallReport:
    """Aggregate offline stall analysis for a session or message sequence."""

    stalled: bool
    signals: tuple[StallSignal, ...]
    first_stall_turn: int | None
    evaluated_steps: int
    currently_stalled: bool = False

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "stalled": self.stalled,
            "currently_stalled": self.currently_stalled,
            "first_stall_turn": self.first_stall_turn,
            "evaluated_steps": self.evaluated_steps,
            "signals": [signal.to_dict() for signal in self.signals],
        }


@dataclass(frozen=True, slots=True)
class _StepSummary:
    turn_index: int
    action_signature: str | None
    error_signature: str | None
    edited_paths: tuple[str, ...]
    verify_accepted: bool


def _normalize_action_signature(message: Message) -> str | None:
    if not message.tool_calls:
        return None
    parts = [
        {
            "tool": call.name,
            "args": json.loads(json.dumps(call.arguments, sort_keys=True, default=str)),
        }
        for call in message.tool_calls
    ]
    return json.dumps(parts, sort_keys=True, ensure_ascii=False)


def _extract_steps(messages: Sequence[Message]) -> list[_StepSummary]:
    steps: list[_StepSummary] = []
    idx = 0
    turn_index = 0
    while idx < len(messages):
        msg = messages[idx]
        if msg.role != "assistant":
            idx += 1
            continue
        turn_index += 1
        action_sig = _normalize_action_signature(msg)
        args_by_id = {call.id: call.arguments for call in msg.tool_calls}
        idx += 1
        error_hashes: list[str] = []
        edited: list[str] = []
        verify_accepted = False
        while idx < len(messages) and messages[idx].role == "tool":
            tmsg = messages[idx]
            structured = (
                tmsg.structured_content
                if isinstance(tmsg.structured_content, dict)
                else None
            )
            if tmsg.is_error:
                digest = hashlib.sha256(
                    f"{tmsg.tool_name}:{tmsg.content[:512]}".encode("utf-8", errors="replace")
                ).hexdigest()[:12]
                error_hashes.append(f"{tmsg.tool_name}:{digest}")
            elif tmsg.tool_name in {"edit", "write"}:
                args = args_by_id.get(tmsg.tool_call_id or "")
                path = None
                if isinstance(args, dict) and isinstance(args.get("path"), str):
                    path = args["path"]
                elif structured is not None and isinstance(structured.get("path"), str):
                    path = structured["path"]
                if isinstance(path, str) and path:
                    edited.append(path)
            elif tmsg.tool_name == "verify":
                if structured is None or structured.get("accepted") is True:
                    verify_accepted = True
            idx += 1
        error_sig = "|".join(error_hashes) if error_hashes else None
        steps.append(
            _StepSummary(
                turn_index=turn_index,
                action_signature=action_sig,
                error_signature=error_sig,
                edited_paths=tuple(edited),
                verify_accepted=verify_accepted,
            )
        )
    return steps


def detect_stall_from_messages(
    messages: Sequence[Message],
    *,
    config: StallDetectionConfig | None = None,
) -> StallReport:
    """Purely detect repeated-action loops, zero-progress errors, and edit oscillation."""
    cfg = config or StallDetectionConfig()
    steps = _extract_steps(messages)
    signals: list[StallSignal] = []

    action_streak = 0
    prev_action: str | None = None
    error_streak = 0
    prev_error: str | None = None
    recent_edits: list[tuple[int, str]] = []
    last_verified_turn = 0

    for step in steps:
        # 1. Repeated identical tool action loop
        if step.action_signature is not None and step.action_signature == prev_action:
            action_streak += 1
        else:
            prev_action = step.action_signature
            action_streak = 1 if step.action_signature is not None else 0
        if action_streak >= cfg.repeat_action_threshold:
            signals.append(
                StallSignal(
                    reason="repeated_action",
                    turn_index=step.turn_index,
                    evidence=f"identical tool action repeated {action_streak} consecutive turns",
                    recommended_action=(
                        "abort_run"
                        if action_streak > cfg.repeat_action_threshold
                        else "inject_recovery_hint"
                    ),
                )
            )

        # 2. Zero-progress identical tool error loop
        if step.error_signature is not None and step.error_signature == prev_error:
            error_streak += 1
        else:
            prev_error = step.error_signature
            error_streak = 1 if step.error_signature is not None else 0
        if error_streak >= cfg.no_progress_error_threshold:
            signals.append(
                StallSignal(
                    reason="no_progress_error",
                    turn_index=step.turn_index,
                    evidence=f"identical tool error ({step.error_signature}) repeated {error_streak} turns",
                    recommended_action=(
                        "abort_run"
                        if error_streak > cfg.no_progress_error_threshold
                        else "inject_recovery_hint"
                    ),
                )
            )

        # 3. Edit oscillation on the same file without verification progress
        if step.verify_accepted:
            last_verified_turn = step.turn_index
            recent_edits.clear()
        for path in step.edited_paths:
            recent_edits.append((step.turn_index, path))
        min_turn = max(last_verified_turn + 1, step.turn_index - cfg.edit_oscillation_window + 1)
        recent_edits = [(t, p) for t, p in recent_edits if t >= min_turn]
        if step.edited_paths:
            counts = Counter(p for _, p in recent_edits)
            for path in dict.fromkeys(step.edited_paths):
                if counts[path] >= cfg.edit_oscillation_threshold:
                    signals.append(
                        StallSignal(
                            reason="edit_oscillation",
                            turn_index=step.turn_index,
                            evidence=(
                                f"file '{path}' edited {counts[path]} times within "
                                f"{cfg.edit_oscillation_window} turns without accepted verify"
                            ),
                            recommended_action="inject_recovery_hint",
                        )
                    )

    first_turn = min((s.turn_index for s in signals), default=None)
    currently_stalled = bool(steps) and any(s.turn_index == len(steps) for s in signals)
    return StallReport(
        stalled=bool(signals),
        signals=tuple(signals),
        first_stall_turn=first_turn,
        evaluated_steps=len(steps),
        currently_stalled=currently_stalled,
    )


def detect_stall_from_events(
    session_id: str,
    events: Sequence[DurableSessionEvent],
    *,
    config: StallDetectionConfig | None = None,
) -> StallReport:
    """Replay durable session events and run pure stall detection on canonical history."""
    snapshot = replay_session(session_id, events)
    return detect_stall_from_messages(snapshot.messages, config=config)


class StallCircuitBreakerHook:
    """Optional ProviderRequestHook that injects a tail recovery hint or aborts on stall."""

    def __init__(
        self,
        *,
        config: StallDetectionConfig | None = None,
        mode: CircuitBreakerMode = "inject_recovery_hint",
        max_hints_before_abort: int | None = None,
    ) -> None:
        if mode not in ("inject_recovery_hint", "abort"):
            raise ValueError("mode must be 'inject_recovery_hint' or 'abort'")
        if max_hints_before_abort is not None and (
            type(max_hints_before_abort) is not int or max_hints_before_abort < 0
        ):
            raise ValueError("max_hints_before_abort must be a non-negative integer")
        self._config = config or StallDetectionConfig()
        self._mode = mode
        self._max_hints_before_abort = max_hints_before_abort
        self._hints_by_scope: dict[tuple[str | None, str | None], int] = {}
        self._last_report: StallReport | None = None

    @property
    def last_report(self) -> StallReport | None:
        return self._last_report

    @property
    def hints_emitted(self) -> int:
        return sum(self._hints_by_scope.values())

    def hints_emitted_for(self, session_id: str | None, run_id: str | None = None) -> int:
        if run_id is not None:
            return self._hints_by_scope.get((session_id, run_id), 0)
        return sum(
            count for (sid, _), count in self._hints_by_scope.items()
            if sid == session_id
        )

    async def prepare(
        self,
        context: ProviderRequestContext,
        plan: ContextPlan,
    ) -> ContextPlan:
        report = detect_stall_from_messages(plan.messages, config=self._config)
        self._last_report = report
        if not report.currently_stalled:
            return plan
        current_signals = [s for s in report.signals if s.turn_index == report.evaluated_steps]
        latest = current_signals[-1]
        scope_key = (context.session_id, context.run_id)
        emitted = self._hints_by_scope.get(scope_key, 0)
        if self._mode == "abort" or (
            self._max_hints_before_abort is not None
            and emitted >= self._max_hints_before_abort
        ):
            raise AgentLoopLimitError(
                f"stall circuit breaker aborted run ({latest.reason}): {latest.evidence}"
            )
        self._hints_by_scope[scope_key] = emitted + 1
        hint = (
            f"[Stall detected: {latest.reason}] {latest.evidence}. "
            "Stop repeating the same action; re-read diagnostics, change hypothesis, or summarize blockers."
        )
        messages = plan.messages
        if messages and messages[-1].role in ("user", "tool"):
            decorated = replace(messages[-1], content=messages[-1].content + "\n\n" + hint)
            return replace(plan, messages=messages[:-1] + (decorated,))
        return replace(plan, messages=messages + (Message("user", hint),))
