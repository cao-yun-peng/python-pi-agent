"""Raw local development traces for one retail evaluation attempt."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from pi_agent_py.api import (
    AgentEvent, DurableSessionEvent, InMemoryEventSink, JsonlSessionStore,
    LoadedTrajectoryInspection, ModelPrice, SessionEventContext,
    build_trajectory_inspection, render_inspection_html, serialize_agent_event,
)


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
