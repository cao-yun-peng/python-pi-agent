"""Raw local development traces for one retail evaluation attempt."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from pi_agent_py.api import (
    AgentEvent, DurableSessionEvent, InMemoryEventSink, JsonlSessionStore,
    LoadedTrajectoryInspection, ModelPrice, SessionEventContext, ToolCall,
    build_trajectory_inspection, render_inspection_html, serialize_agent_event,
)


@dataclass(frozen=True, slots=True)
class RecordedReview:
    key: str
    call: ToolCall
    dialogue: list[str]
    policy: str
    facts: dict[str, Any]
    fresh_after: int
    require_price: bool
    decision: str
    raw: str


def recorded_reviews(root: Path) -> Iterator[RecordedReview]:
    """Restore approval inputs, including the original per-target confirmation boundaries."""
    for timeline in sorted((root / "traces").glob("task-*/trial-*/t1/timeline.json")):
        trace = json.loads(timeline.read_text(encoding="utf-8"))
        trial = trace["result"]
        reviews = [e for e in trace["events"] if e.get("kind") == "prewrite_verdict"]
        waiting: dict[tuple[str, str], int] = {}
        holds: set[tuple[str, str]] = set()
        for i, event in enumerate(reviews):
            path = timeline.with_name(f"verifier-{i}.jsonl")
            if not path.exists():  # A local rule can reject before a model call.
                continue
            _, prompt, raw = [json.loads(line)["message"]["content"]
                              for line in path.read_text(encoding="utf-8").splitlines()]
            data = json.loads(prompt)
            proposal = data["proposal"]
            args = proposal["arguments"]
            call = ToolCall(event["call_id"], proposal["tool"], args)
            target = call.name, str(args.get("order_id") or args.get("user_id"))
            dialogue = list(data["dialogue"].values())
            policy = data["policy"]
            last = max(int(key[1:]) for key in policy)
            text = "\n".join(policy.get(f"P{n}", "") for n in range(1, last + 1))
            key = f"{trial['task_id']}.{trial['trial_index']}.{i}"
            yield RecordedReview(key, call, dialogue, text, data["verified_facts"],
                                 waiting.get(target, 0), target in holds, event["decision"], raw)
            # Replayed decisions must never change the next historical input.
            if event["decision"] == "NEED_CONFIRMATION":
                waiting[target] = len(dialogue)
            if "verified amount" in event["reason"]:
                holds.add(target)


class _RoleSink(InMemoryEventSink):
    def __init__(self, trace: TrialTrace, role: str) -> None:
        super().__init__()
        self.trace = trace
        self.role = role

    def emit(self, event: AgentEvent) -> None:
        super().emit(event)
        self.trace.events.append({
            "role": self.role,
            "phase": self.trace.phase,
            "event": json.loads(serialize_agent_event(event)),
        })


async def _write_session(path: Path, events: tuple[DurableSessionEvent, ...]) -> None:
    """Persist the exact development messages through the session-store codec."""
    store = JsonlSessionStore(path)
    path.touch()
    for event in events:
        msg = event.message
        if msg is None:
            raise ValueError(f"Unexpected retail event: {event.kind}")
        await store.append(
            event.session_id, event.sequence - 1, (msg,),
            event_context=SessionEventContext(event.run_id, event.turn_id, event.provenance),
        )


class TrialTrace:
    """Capture raw local diagnostics for one attempt only."""

    def __init__(self) -> None:
        self.phase = "conversation"
        self.events: list[dict[str, object]] = []
        self.sessions: dict[str, tuple[DurableSessionEvent, ...]] = {}
        self.sinks: dict[str, InMemoryEventSink] = {}

    def sink(self, role: str) -> InMemoryEventSink:
        sink = _RoleSink(self, role)
        self.sinks[role] = sink
        return sink

    async def export(self, directory: Path, result: dict[str, object], price: ModelPrice) -> None:
        directory.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=directory.parent) as tmp:
            stage = Path(tmp)
            for role, events in self.sessions.items():
                await _write_session(stage / f"{role}.jsonl", events)
            session_id = self.sessions["agent"][0].session_id if self.sessions["agent"] else "empty-agent"
            events = await JsonlSessionStore(stage / "agent.jsonl").read_events(session_id)
            inspection = build_trajectory_inspection(
                session_id, events, observer_events=self.sinks["agent"].events, price=price,
            )
            loaded = LoadedTrajectoryInspection(
                inspection=inspection, topology="explicit_files",
                source_label=" / ".join(directory.parts[-3:]),
                case_metadata={"resolved": bool(result["resolved"])},
            )
            data = {"schema_version": 1, "result": result, "events": self.events}
            (stage / "timeline.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            (stage / "inspection.html").write_text(render_inspection_html(loaded), encoding="utf-8")
            directory.mkdir(exist_ok=True)
            for path in stage.iterdir():
                path.replace(directory / path.name)
            for old in directory.glob("verifier-*.jsonl"):
                if old.stem.removeprefix("verifier-").isdecimal() and old.stem not in self.sessions:
                    old.unlink()
