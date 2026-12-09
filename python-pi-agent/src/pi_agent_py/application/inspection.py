"""Read-only multi-topology trajectory loading, text summaries, and offline HTML rendering."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypeAlias

from .._metadata import _freeze_metadata
from ..domain import (
    AgentEvent,
    DurableSessionEvent,
    JSONValue,
    RecordedModelRequest,
)
from ..errors import (
    ConfigurationError,
    SessionReplayError,
    SessionStorageError,
)
from ..observability.events import (
    EventRedactionPolicy,
    deserialize_agent_event,
)
from ..observability.inspection import (
    TrajectoryInspection,
    build_trajectory_inspection,
)
from ..observability.usage import ModelPrice
from ..storage.jsonl import JsonlSessionStore
from ..storage.model_requests import FileModelRequestStore

InspectionTopology: TypeAlias = Literal[
    "explicit_files",
    "cli_session",
    "single_segment_case",
    "multi_segment_case",
]

_CLI_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_SAFE_REPORT_FIELDS = (
    "instance_id",
    "status",
    "resolved",
    "duration_seconds",
    "empty_patch",
    "consumed_requests",
    "segments",
    "error_type",
)


@dataclass(frozen=True, slots=True)
class LoadedTrajectoryInspection:
    """Resolved trajectory inspection bundled with non-secret source metadata."""

    inspection: TrajectoryInspection
    topology: InspectionTopology
    source_label: str
    segment_count: int = 1
    case_metadata: Mapping[str, JSONValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.source_label, str) or not self.source_label.strip():
            raise ValueError("source_label must be a non-empty string")
        if type(self.segment_count) is not int or self.segment_count < 1:
            raise ValueError("segment_count must be a positive integer")
        object.__setattr__(self, "case_metadata", _freeze_metadata(dict(self.case_metadata)))

    def to_dict(self) -> dict[str, JSONValue]:
        payload = self.inspection.to_dict()
        payload["topology"] = self.topology
        payload["source_label"] = self.source_label
        payload["segment_count"] = self.segment_count
        payload["case_metadata"] = dict(self.case_metadata)
        return payload


async def load_files_trajectory_inspection(
    *,
    session_file: str | Path | None = None,
    requests_dir: str | Path | None = None,
    trace_files: Sequence[str | Path] = (),
    session_id: str | None = None,
    redaction: EventRedactionPolicy | None = None,
    price: ModelPrice | None = None,
) -> LoadedTrajectoryInspection:
    """Load and align explicit session JSONL, request directory, and trace JSONL files."""
    if session_file is None and requests_dir is None:
        raise ConfigurationError(
            "inspect requires at least session_file or requests_dir"
        )
    if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
        raise ConfigurationError("session_id must be a non-empty string")

    resolved_session_path = Path(session_file) if session_file is not None else None
    resolved_requests_path = Path(requests_dir) if requests_dir is not None else None
    resolved_trace_paths = tuple(Path(p) for p in trace_files)

    if resolved_session_path is not None:
        if not resolved_session_path.exists():
            raise SessionStorageError(f"session file does not exist: {resolved_session_path}")
        if not resolved_session_path.is_file():
            raise ConfigurationError(f"session path is not a file: {resolved_session_path}")

    if resolved_requests_path is not None and resolved_requests_path.exists() and not resolved_requests_path.is_dir():
        raise ConfigurationError(f"requests_dir must be a directory: {resolved_requests_path}")

    for trace_path in resolved_trace_paths:
        if not trace_path.exists():
            raise SessionStorageError(f"trace file does not exist: {trace_path}")
        if not trace_path.is_file():
            raise ConfigurationError(f"trace path is not a file: {trace_path}")

    all_requests: tuple[RecordedModelRequest, ...] = ()
    if resolved_requests_path is not None and resolved_requests_path.exists():
        all_requests = await FileModelRequestStore(resolved_requests_path).read_requests(session_id)

    selected_session_id = await _resolve_session_id(
        explicit_session_id=session_id,
        session_path=resolved_session_path,
        requests=all_requests,
    )

    events: tuple[DurableSessionEvent, ...] = ()
    if resolved_session_path is not None:
        events = await JsonlSessionStore(resolved_session_path).read_events(selected_session_id)

    observer_events = _read_trace_files(resolved_trace_paths)
    inspection = build_trajectory_inspection(
        selected_session_id,
        events,
        requests=all_requests,
        observer_events=observer_events,
        redaction=redaction,
        price=price,
    )
    label = (
        resolved_session_path.name
        if resolved_session_path is not None
        else (resolved_requests_path.name if resolved_requests_path is not None else selected_session_id)
    )
    return LoadedTrajectoryInspection(
        inspection=inspection,
        topology="explicit_files",
        source_label=label or selected_session_id,
        segment_count=1,
    )


async def load_cli_session_inspection(
    data_dir: str | Path,
    session_id: str,
    *,
    redaction: EventRedactionPolicy | None = None,
) -> LoadedTrajectoryInspection:
    """Inspect one CLI session under <data_dir>/sessions/<session_id>.jsonl without locking."""
    if not isinstance(session_id, str) or _CLI_SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise ConfigurationError(
            "CLI session id must match [A-Za-z0-9][A-Za-z0-9_-]{0,63}"
        )
    try:
        base_dir = Path(data_dir).expanduser().resolve()
        sessions_dir = (base_dir / "sessions").resolve()
    except OSError as error:
        raise SessionStorageError(f"cannot resolve CLI data directory: {data_dir}") from error

    session_file = sessions_dir / f"{session_id}.jsonl"
    if session_file.parent != sessions_dir:
        raise ConfigurationError("session path must stay inside the CLI data directory")
    if not session_file.exists():
        raise SessionStorageError(f"CLI session file does not exist: {session_file}")
    if not session_file.is_file():
        raise SessionStorageError(f"CLI session path is not a file: {session_file}")

    events = await JsonlSessionStore(session_file).read_events(session_id)
    inspection = build_trajectory_inspection(
        session_id,
        events,
        redaction=redaction,
    )
    return LoadedTrajectoryInspection(
        inspection=inspection,
        topology="cli_session",
        source_label=session_id,
        segment_count=1,
    )


async def load_case_trajectory_inspection(
    case_dir: str | Path,
    *,
    session_id: str | None = None,
    redaction: EventRedactionPolicy | None = None,
    price: ModelPrice | None = None,
) -> LoadedTrajectoryInspection:
    """Load either a single-segment evaluation task directory or a multi-segment case directory."""
    if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
        raise ConfigurationError("session_id must be a non-empty string")

    root = Path(case_dir)
    if not root.exists():
        raise SessionStorageError(f"case directory does not exist: {root}")
    if not root.is_dir():
        raise ConfigurationError(f"case path is not a directory: {root}")

    segments_root = root / "segments"
    is_multi_segment = (root / "case.json").is_file() or segments_root.is_dir()

    if is_multi_segment:
        segment_dirs = (
            tuple(sorted(p for p in segments_root.glob("segment-*") if p.is_dir()))
            if segments_root.is_dir()
            else ()
        )
        if not segment_dirs:
            raise SessionStorageError(
                f"multi-segment case directory contains no segment-* subdirectories: {root}"
            )
        return await _load_multi_segment_case(
            root,
            segment_dirs,
            explicit_session_id=session_id,
            redaction=redaction,
            price=price,
        )

    return await _load_single_segment_case(
        root,
        explicit_session_id=session_id,
        redaction=redaction,
        price=price,
    )


async def _load_single_segment_case(
    root: Path,
    *,
    explicit_session_id: str | None,
    redaction: EventRedactionPolicy | None,
    price: ModelPrice | None = None,
) -> LoadedTrajectoryInspection:
    session_path = root / "session.jsonl"
    requests_path = root / "requests"
    report_path = root / "report.json"

    has_session = session_path.is_file()
    has_requests = requests_path.is_dir()
    has_report = report_path.is_file()
    if not has_session and not has_requests and not has_report:
        raise ConfigurationError(
            f"directory does not contain evaluation or session artifacts: {root}"
        )

    case_meta, report_instance_id = _read_case_metadata(report_path if has_report else None)
    requests: tuple[RecordedModelRequest, ...] = ()
    if has_requests:
        requests = await FileModelRequestStore(requests_path).read_requests(explicit_session_id)

    selected_session_id = await _resolve_session_id(
        explicit_session_id=explicit_session_id,
        session_path=session_path if has_session else None,
        requests=requests,
        fallback_session_id=report_instance_id or root.name,
    )

    events: tuple[DurableSessionEvent, ...] = ()
    if has_session:
        events = await JsonlSessionStore(session_path).read_events(selected_session_id)

    trace_paths = tuple(
        p for p in (root / "trace.jsonl", root / "resilience-trace.jsonl") if p.is_file()
    )
    observer_events = _read_trace_files(trace_paths)

    inspection = build_trajectory_inspection(
        selected_session_id,
        events,
        requests=requests,
        observer_events=observer_events,
        redaction=redaction,
        price=price,
    )
    label = report_instance_id or selected_session_id
    return LoadedTrajectoryInspection(
        inspection=inspection,
        topology="single_segment_case",
        source_label=label,
        segment_count=1,
        case_metadata=case_meta,
    )


async def _load_multi_segment_case(
    root: Path,
    segment_dirs: tuple[Path, ...],
    *,
    explicit_session_id: str | None,
    redaction: EventRedactionPolicy | None,
    price: ModelPrice | None = None,
) -> LoadedTrajectoryInspection:
    top_report = root / "report.json"
    latest_segment_report = next(
        (seg / "report.json" for seg in reversed(segment_dirs) if (seg / "report.json").is_file()),
        None,
    )
    case_meta, report_instance_id = _read_case_metadata(
        top_report if top_report.is_file() else latest_segment_report
    )
    if report_instance_id is None and (root / "case.json").is_file():
        report_instance_id = _read_case_manifest_instance_id(root / "case.json")

    latest_session_path = next(
        (seg / "session.jsonl" for seg in reversed(segment_dirs) if (seg / "session.jsonl").is_file()),
        None,
    )

    merged_requests: list[RecordedModelRequest] = []
    seen_request_keys: set[tuple[str, str]] = set()
    trace_paths: list[Path] = []
    for seg in segment_dirs:
        req_dir = seg / "requests"
        if req_dir.is_dir():
            seg_requests = await FileModelRequestStore(req_dir).read_requests(explicit_session_id)
            for req in seg_requests:
                key = (req.context.request_id, req.context.attempt_id)
                if key not in seen_request_keys:
                    seen_request_keys.add(key)
                    merged_requests.append(req)
        for trace_name in ("trace.jsonl", "resilience-trace.jsonl"):
            candidate = seg / trace_name
            if candidate.is_file():
                trace_paths.append(candidate)

    selected_session_id = await _resolve_session_id(
        explicit_session_id=explicit_session_id,
        session_path=latest_session_path,
        requests=merged_requests,
        fallback_session_id=report_instance_id or root.name,
    )

    events: tuple[DurableSessionEvent, ...] = ()
    if latest_session_path is not None:
        events = await JsonlSessionStore(latest_session_path).read_events(selected_session_id)

    observer_events = _read_trace_files(trace_paths)
    inspection = build_trajectory_inspection(
        selected_session_id,
        events,
        requests=merged_requests,
        observer_events=observer_events,
        redaction=redaction,
        price=price,
    )
    label = report_instance_id or selected_session_id
    return LoadedTrajectoryInspection(
        inspection=inspection,
        topology="multi_segment_case",
        source_label=label,
        segment_count=len(segment_dirs),
        case_metadata=case_meta,
    )


async def _resolve_session_id(
    *,
    explicit_session_id: str | None,
    session_path: Path | None,
    requests: Sequence[RecordedModelRequest],
    fallback_session_id: str | None = None,
) -> str:
    if explicit_session_id is not None:
        return explicit_session_id

    if session_path is not None:
        ids = await JsonlSessionStore(session_path).list_session_ids()
        if len(ids) == 1:
            return ids[0]
        if len(ids) > 1:
            raise ConfigurationError(
                f"session log contains multiple sessions ({', '.join(ids)}); specify session_id"
            )

    req_session_ids = tuple(
        dict.fromkeys(
            req.context.session_id
            for req in requests
            if req.context.session_id is not None
        )
    )
    if len(req_session_ids) == 1:
        return req_session_ids[0]
    if len(req_session_ids) > 1:
        raise ConfigurationError(
            "recorded requests contain multiple sessions; specify session_id"
        )

    if fallback_session_id is not None and fallback_session_id.strip():
        return fallback_session_id.strip()
    if session_path is not None and session_path.stem.strip():
        return session_path.stem.strip()
    return "standalone"


def _read_trace_files(paths: Sequence[Path]) -> tuple[AgentEvent, ...]:
    events: list[AgentEvent] = []
    seen_ids: set[str] = set()
    for path in paths:
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise SessionReplayError(f"trace file is not valid UTF-8: {path}") from error
        except OSError as error:
            raise SessionStorageError(f"failed to read trace file: {path}") from error
        for line_number, line in enumerate(content.splitlines(), start=1):
            if not line.strip():
                continue
            decoded = deserialize_agent_event(line, line_number=line_number)
            if decoded.envelope.event_id not in seen_ids:
                seen_ids.add(decoded.envelope.event_id)
                events.append(decoded)
    return tuple(events)


def _read_case_metadata(
    report_path: Path | None,
) -> tuple[dict[str, JSONValue], str | None]:
    if report_path is None or not report_path.is_file():
        return {}, None
    try:
        raw: object = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SessionReplayError(f"invalid evaluation report JSON: {report_path}") from error
    if not isinstance(raw, dict):
        raise SessionReplayError(f"evaluation report must be a JSON object: {report_path}")

    meta: dict[str, JSONValue] = {}
    for key in _SAFE_REPORT_FIELDS:
        val = raw.get(key)
        if val is None or isinstance(val, (str, int, float, bool)):
            meta[key] = val
    verification = raw.get("verification")
    if isinstance(verification, dict):
        ver_status = verification.get("status")
        ver_current = verification.get("current_patch_verified")
        if isinstance(ver_status, str):
            meta["verification_status"] = ver_status
        if isinstance(ver_current, bool):
            meta["current_patch_verified"] = ver_current
    instance_id = raw.get("instance_id")
    return meta, (instance_id if isinstance(instance_id, str) and instance_id.strip() else None)


def _read_case_manifest_instance_id(case_json_path: Path) -> str | None:
    try:
        raw: object = json.loads(case_json_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SessionReplayError(f"invalid case manifest JSON: {case_json_path}") from error
    if not isinstance(raw, dict):
        return None
    identity = raw.get("identity")
    if isinstance(identity, dict):
        task = identity.get("task")
        if isinstance(task, dict):
            inst = task.get("instance_id")
            if isinstance(inst, str) and inst.strip():
                return inst.strip()
    return None


def format_inspection_summary(loaded: LoadedTrajectoryInspection) -> str:
    """Format a concise human-readable diagnostic summary without trailing whitespace."""
    insp = loaded.inspection
    diag = insp.diagnostics
    meta = loaded.case_metadata

    lines = [
        f"Session: {insp.session_id} (source={loaded.source_label}, topology={loaded.topology}, segments={loaded.segment_count})",
    ]
    if meta:
        status_parts: list[str] = []
        for field_name in ("status", "resolved", "verification_status", "current_patch_verified"):
            if field_name in meta and meta[field_name] is not None:
                status_parts.append(f"{field_name}={meta[field_name]}")
        if status_parts:
            lines.append("Case: " + ", ".join(status_parts))

    growth_str = (
        f"{diag.input_growth_ratio:.2f}x"
        if diag.input_growth_ratio is not None
        else "n/a"
    )
    lines.extend(
        [
            (
                f"Turns: {diag.total_turns} total "
                f"({diag.committed_turns} committed, {diag.uncommitted_turns} uncommitted) | "
                f"Compactions: {diag.compaction_events} durable, {diag.compaction_requests} model calls | "
                f"Final version: {insp.final_version}"
            ),
            (
                f"Tokens: input={diag.input_tokens:,}, output={diag.output_tokens:,}, "
                f"cached_input={diag.cached_input_tokens:,} ({diag.cache_hit_ratio * 100:.1f}%), "
                f"peak_turn_input={diag.peak_input_tokens:,}, growth={growth_str}"
            ),
            (
                f"Prefix breaks: {len(diag.prefix_break_turns)} "
                f"turns={list(diag.prefix_break_turns)} "
                f"reasons={dict(diag.prefix_breaks_by_reason)}"
            ),
            (
                f"Exploration redundancy: duplicate_reads={diag.duplicate_read_count} "
                f"(post_trim={diag.post_trim_duplicate_read_count}), "
                f"duplicate_searches={diag.duplicate_search_count}"
            ),
            (
                f"Tool friction: calls={diag.total_tool_calls} (errors={diag.tool_error_count}), "
                f"edits={diag.edit_attempts} failures={dict(diag.edit_failures_by_reason)}, "
                f"timeouts={diag.tool_timeout_count} (recovered={diag.recovered_timeout_count})"
            ),
            (
                f"Convergence: turns_after_last_edit={diag.turns_after_last_edit}, "
                f"turns_after_first_accepted_verify={diag.turns_after_first_accepted_verify}"
            ),
        ]
    )
    return "\n".join(lines) + "\n"


def _escape_json_for_html_script(payload: Mapping[str, JSONValue]) -> str:
    """Serialize JSON safely for embedding inside <script type='application/json'>.

    Escapes <, >, &, U+2028, and U+2029 so untrusted repository or prompt strings
    containing '</script>' or HTML tags can never break out of the data element.
    """
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    return (
        encoded.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:;">
<title>__PAGE_TITLE__</title>
<style>
:root {
  --bg: #0f172a;
  --panel: #1e293b;
  --panel-alt: #162032;
  --border: #334155;
  --text: #f1f5f9;
  --muted: #94a3b8;
  --accent: #38bdf8;
  --emerald: #10b981;
  --amber: #f59e0b;
  --rose: #f43f5e;
  --indigo: #818cf8;
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  --sans: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: var(--sans);
  font-size: 14px;
  line-height: 1.5;
}
header {
  padding: 14px 20px;
  background: var(--panel);
  border-bottom: 1px solid var(--border);
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}
.title-group h1 {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
  display: flex;
  align-items: center;
  gap: 10px;
}
.subtitle {
  color: var(--muted);
  font-size: 12px;
  font-family: var(--mono);
  margin-top: 3px;
}
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-family: var(--mono);
  font-weight: 600;
  border: 1px solid var(--border);
  background: var(--panel-alt);
  color: var(--text);
}
.badge-emerald { border-color: rgba(16,185,129,0.5); color: #6ee7b7; background: rgba(16,185,129,0.12); }
.badge-amber { border-color: rgba(245,158,11,0.5); color: #fcd34d; background: rgba(245,158,11,0.12); }
.badge-rose { border-color: rgba(244,63,94,0.5); color: #fda4af; background: rgba(244,63,94,0.12); }
.badge-indigo { border-color: rgba(129,140,248,0.5); color: #c7d2fe; background: rgba(129,140,248,0.14); }
.badge-sky { border-color: rgba(56,189,248,0.5); color: #7dd3fc; background: rgba(56,189,248,0.12); }

.cards-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 10px;
  padding: 14px 20px 8px;
}
.card {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 12px;
}
.card-label {
  color: var(--muted);
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}
.card-value {
  font-size: 18px;
  font-weight: 700;
  font-family: var(--mono);
  margin: 4px 0 2px;
}
.card-detail {
  color: var(--muted);
  font-size: 11px;
  font-family: var(--mono);
}

.chart-section {
  margin: 6px 20px 12px;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 14px;
}
.chart-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 6px;
  font-size: 12px;
  color: var(--muted);
}
.legend {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
  font-family: var(--mono);
  font-size: 11px;
}
.chart-scroll {
  overflow-x: auto;
  padding-bottom: 4px;
}

.workspace {
  display: grid;
  grid-template-columns: 300px 1fr;
  gap: 14px;
  padding: 0 20px 24px;
  align-items: start;
}
@media (max-width: 980px) {
  .workspace { grid-template-columns: 1fr; }
}
.sidebar {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
  position: sticky;
  top: 12px;
  max-height: calc(100vh - 24px);
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.controls-row {
  display: flex;
  gap: 6px;
  align-items: center;
}
button {
  background: var(--panel-alt);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 5px 10px;
  font-size: 12px;
  cursor: pointer;
  font-family: var(--sans);
}
button:hover { border-color: var(--accent); }
button.active {
  background: rgba(56,189,248,0.18);
  border-color: var(--accent);
  color: #7dd3fc;
}
.filter-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}
.filter-pills button {
  padding: 3px 8px;
  font-size: 11px;
}
input[type="range"] {
  width: 100%;
  accent-color: var(--accent);
}
.turn-list {
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding-right: 2px;
}
.turn-item {
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--panel-alt);
  cursor: pointer;
  text-align: left;
}
.turn-item:hover { border-color: var(--muted); }
.turn-item.selected {
  border-color: var(--accent);
  background: rgba(56,189,248,0.12);
}
.turn-item-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-family: var(--mono);
  font-size: 12px;
  font-weight: 600;
}
.turn-item-sub {
  margin-top: 4px;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.main-stage {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}
.section-box {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 14px;
}
.section-title {
  margin: 0 0 10px;
  font-size: 13px;
  font-weight: 600;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.04em;
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.banner {
  padding: 8px 12px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--panel-alt);
  font-family: var(--mono);
  font-size: 12px;
  margin-top: 8px;
}
.banner-warn { border-color: rgba(244,63,94,0.5); background: rgba(244,63,94,0.08); }
.banner-ok { border-color: rgba(16,185,129,0.4); background: rgba(16,185,129,0.07); }

.diff-columns {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}
@media (max-width: 1180px) {
  .diff-columns { grid-template-columns: 1fr; }
}
.col-box {
  background: var(--panel-alt);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 10px;
  min-width: 0;
}
.col-header {
  font-size: 12px;
  font-weight: 600;
  font-family: var(--mono);
  margin-bottom: 8px;
  color: var(--accent);
}
.msg-card {
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px 10px;
  margin-bottom: 8px;
  background: var(--panel);
}
.msg-card.omitted {
  border-color: rgba(244,63,94,0.6);
  background: rgba(244,63,94,0.07);
}
.msg-card.injected {
  border-color: rgba(245,158,11,0.65);
  background: rgba(245,158,11,0.08);
}
.msg-card.diverged {
  box-shadow: 0 0 0 1px var(--rose);
}
.msg-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  margin-bottom: 5px;
  font-family: var(--mono);
  font-size: 11px;
  color: var(--muted);
}
pre.code-block {
  margin: 4px 0 0;
  padding: 8px;
  background: #0b1120;
  border: 1px solid #1e293b;
  border-radius: 4px;
  font-family: var(--mono);
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
  overflow-x: auto;
}
.toggle-link {
  background: none;
  border: none;
  color: var(--accent);
  padding: 2px 4px;
  font-size: 11px;
  font-family: var(--mono);
  cursor: pointer;
}
.tool-card {
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 10px;
  margin-bottom: 8px;
  background: var(--panel-alt);
}
.empty-state {
  padding: 24px;
  text-align: center;
  color: var(--muted);
  font-family: var(--mono);
}
</style>
</head>
<body>
<div id="app"></div>
<script id="pi-inspection-payload" type="application/json">__SAFE_JSON_PAYLOAD__</script>
<script>
(function () {
  "use strict";
  const rawJson = document.getElementById("pi-inspection-payload").textContent;
  const DATA = JSON.parse(rawJson);
  const DIAG = DATA.diagnostics || {};
  const TURNS = DATA.turns || [];
  const META = DATA.case_metadata || {};

  const state = {
    selectedIndex: TURNS.length > 0 ? 1 : 0,
    filter: "all",
    expandAll: false
  };

  function el(tag, attrs) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === null || v === undefined) continue;
        if (k === "className") node.className = String(v);
        else if (k === "onclick") node.addEventListener("click", v);
        else if (k === "oninput") node.addEventListener("input", v);
        else if (k === "onchange") node.addEventListener("change", v);
        else if (k === "checked") node.checked = Boolean(v);
        else node.setAttribute(k, String(v));
      }
    }
    for (let i = 2; i < arguments.length; i++) {
      appendChildSafe(node, arguments[i]);
    }
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === null || v === undefined) continue;
        if (k === "onclick") node.addEventListener("click", v);
        else node.setAttribute(k, String(v));
      }
    }
    for (let i = 2; i < arguments.length; i++) {
      appendChildSafe(node, arguments[i]);
    }
    return node;
  }

  function appendChildSafe(parent, child) {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) {
      for (const item of child) appendChildSafe(parent, item);
      return;
    }
    if (child instanceof Node) {
      parent.appendChild(child);
    } else {
      parent.appendChild(document.createTextNode(String(child)));
    }
  }

  function fmtInt(n) {
    return typeof n === "number" ? n.toLocaleString("en-US") : "0";
  }

  function badge(text, variant) {
    const cls = variant ? "badge badge-" + variant : "badge";
    return el("span", { className: cls }, text);
  }

  function turnHasDupRead(t) {
    return (t.tool_executions || []).some(c => c.duplicate_read);
  }

  function turnHasError(t) {
    return (t.tool_executions || []).some(c => c.is_error || c.timed_out);
  }

  function matchesFilter(t) {
    if (state.filter === "prefix") return Boolean(t.prefix_changed);
    if (state.filter === "compaction") return Boolean(t.compaction_before_turn);
    if (state.filter === "reread") return turnHasDupRead(t);
    if (state.filter === "error") return turnHasError(t);
    if (state.filter === "uncommitted") return t.status === "uncommitted_request";
    return true;
  }

  function collapsibleText(text, maxChars) {
    const str = String(text || "");
    if (state.expandAll || str.length <= maxChars) {
      return el("pre", { className: "code-block" }, str);
    }
    let expanded = false;
    const pre = el("pre", { className: "code-block" }, str.slice(0, maxChars) + " ...");
    const btn = el("button", {
      className: "toggle-link",
      type: "button",
      onclick: function () {
        expanded = !expanded;
        pre.textContent = expanded ? str : (str.slice(0, maxChars) + " ...");
        btn.textContent = expanded
          ? "Collapse (" + fmtInt(str.length) + " chars)"
          : "Expand full (" + fmtInt(str.length) + " chars)";
      }
    }, "Expand full (" + fmtInt(str.length) + " chars)");
    return el("div", null, pre, btn);
  }

  function renderHeader() {
    const badges = [
      badge("topology=" + DATA.topology, "sky"),
      badge("segments=" + DATA.segment_count, null),
      badge("version=" + DATA.final_version, null)
    ];
    if (META.status !== undefined && META.status !== null) {
      badges.push(badge("status=" + META.status, META.status === "completed" ? "emerald" : "amber"));
    }
    if (META.resolved !== undefined && META.resolved !== null) {
      badges.push(badge("resolved=" + META.resolved, META.resolved ? "emerald" : "rose"));
    }
    return el("header", null,
      el("div", { className: "title-group" },
        el("h1", null, "pi-agent-py Time-Travel Trajectory Inspector", badges),
        el("div", { className: "subtitle" },
          "session=" + DATA.session_id + " | source=" + DATA.source_label + " | Use Left/Right arrows to step turns"
        )
      ),
      el("label", { style: "font-size:12px;color:var(--muted);cursor:pointer;display:flex;align-items:center;gap:6px;" },
        el("input", {
          type: "checkbox",
          checked: state.expandAll,
          onchange: function (e) {
            state.expandAll = Boolean(e.target.checked);
            render();
          }
        }),
        "Expand all long messages"
      )
    );
  }

  function renderCards() {
    const cachePct = ((DIAG.cache_hit_ratio || 0) * 100).toFixed(1) + "%";
    const growth = typeof DIAG.input_growth_ratio === "number"
      ? DIAG.input_growth_ratio.toFixed(2) + "x"
      : "n/a";
    const reasons = Object.entries(DIAG.prefix_breaks_by_reason || {})
      .map(kv => kv[0] + ":" + kv[1]).join(", ") || "none";
    const editFailures = Object.entries(DIAG.edit_failures_by_reason || {})
      .map(kv => kv[0] + ":" + kv[1]).join(", ") || "0";

    return el("div", { className: "cards-grid" },
      el("div", { className: "card" },
        el("div", { className: "card-label" }, "Turns & Compactions"),
        el("div", { className: "card-value" }, fmtInt(DIAG.total_turns) + " turns"),
        el("div", { className: "card-detail" },
          "committed=" + fmtInt(DIAG.committed_turns) +
          ", uncommitted=" + fmtInt(DIAG.uncommitted_turns) +
          ", compactions=" + fmtInt(DIAG.compaction_events)
        )
      ),
      el("div", { className: "card" },
        el("div", { className: "card-label" }, "Input / Output Tokens"),
        el("div", { className: "card-value" }, fmtInt(DIAG.input_tokens) + " / " + fmtInt(DIAG.output_tokens)),
        el("div", { className: "card-detail" }, "peak_turn=" + fmtInt(DIAG.peak_input_tokens) + ", growth=" + growth)
      ),
      el("div", { className: "card" },
        el("div", { className: "card-label" }, "KV Prefix Cache & Breaks"),
        el("div", { className: "card-value" }, cachePct + " cached"),
        el("div", { className: "card-detail" },
          "breaks=" + fmtInt((DIAG.prefix_break_turns || []).length) + " (" + reasons + ")"
        )
      ),
      el("div", { className: "card" },
        el("div", { className: "card-label" }, "Exploration Redundancy"),
        el("div", { className: "card-value" }, fmtInt(DIAG.duplicate_read_count) + " re-reads"),
        el("div", { className: "card-detail" },
          "post_trim=" + fmtInt(DIAG.post_trim_duplicate_read_count) +
          ", dup_search=" + fmtInt(DIAG.duplicate_search_count)
        )
      ),
      el("div", { className: "card" },
        el("div", { className: "card-label" }, "Tool & Edit Friction"),
        el("div", { className: "card-value" }, fmtInt(DIAG.tool_error_count) + " / " + fmtInt(DIAG.total_tool_calls) + " errs"),
        el("div", { className: "card-detail" },
          "edits=" + fmtInt(DIAG.edit_attempts) + " (" + editFailures + "), timeouts=" + fmtInt(DIAG.tool_timeout_count)
        )
      ),
      el("div", { className: "card" },
        el("div", { className: "card-label" }, "Tail Convergence"),
        el("div", { className: "card-value" },
          (DIAG.turns_after_last_edit === null || DIAG.turns_after_last_edit === undefined)
            ? "no edits"
            : ("+" + DIAG.turns_after_last_edit + " post-edit")
        ),
        el("div", { className: "card-detail" },
          "post_accepted_verify=" +
          (DIAG.turns_after_first_accepted_verify === null || DIAG.turns_after_first_accepted_verify === undefined
            ? "n/a"
            : ("+" + DIAG.turns_after_first_accepted_verify))
        )
      )
    );
  }

  function renderSvgChart() {
    if (TURNS.length === 0) return null;
    const hasUsage = TURNS.some(t => t.usage && t.usage.input_tokens > 0);
    const values = TURNS.map(t => {
      if (hasUsage && t.usage) return t.usage.input_tokens || 0;
      if (t.recorded_request) return (t.recorded_request.messages || []).length;
      return (t.canonical_messages || []).length;
    });
    const maxVal = Math.max(1, ...values);
    const barStep = 28;
    const chartHeight = 110;
    const topPad = 22;
    const bottomPad = 20;
    const totalHeight = chartHeight + topPad + bottomPad;
    const width = Math.max(480, TURNS.length * barStep + 24);

    const bars = TURNS.map((t, i) => {
      const val = values[i];
      const h = Math.max(3, Math.round((val / maxVal) * chartHeight));
      const cachedVal = (hasUsage && t.usage && t.usage.cached_input_tokens) ? t.usage.cached_input_tokens : 0;
      const cachedH = hasUsage && val > 0 ? Math.min(h, Math.round((cachedVal / maxVal) * chartHeight)) : 0;
      const uncachedH = h - cachedH;
      const x = 12 + i * barStep;
      const yUncached = topPad + (chartHeight - h);
      const yCached = yUncached + uncachedH;
      const isSelected = t.index === state.selectedIndex;

      const markers = [];
      if (t.prefix_changed) markers.push("P");
      if (t.compaction_before_turn) markers.push("C");
      if (turnHasDupRead(t)) markers.push("R");
      if (turnHasError(t)) markers.push("E");

      return svgEl("g", {
        style: "cursor:pointer;",
        onclick: function () {
          state.selectedIndex = t.index;
          render();
        }
      },
        isSelected ? svgEl("rect", {
          x: x - 3, y: 2, width: 22, height: totalHeight - 4,
          rx: 4, fill: "rgba(56,189,248,0.16)", stroke: "#38bdf8", "stroke-width": 1
        }) : null,
        uncachedH > 0 ? svgEl("rect", {
          x: x, y: yUncached, width: 16, height: uncachedH,
          rx: 2, fill: t.prefix_changed ? "#f43f5e" : "#38bdf8"
        }) : null,
        cachedH > 0 ? svgEl("rect", {
          x: x, y: yCached, width: 16, height: cachedH,
          rx: 2, fill: "#10b981"
        }) : null,
        markers.length > 0 ? svgEl("text", {
          x: x + 8, y: 14, "text-anchor": "middle",
          fill: "#fcd34d", "font-size": "9", "font-family": "monospace"
        }, markers.join("")) : null,
        svgEl("text", {
          x: x + 8, y: totalHeight - 5, "text-anchor": "middle",
          fill: "#94a3b8", "font-size": "10", "font-family": "monospace"
        }, String(t.index))
      );
    });

    return el("div", { className: "chart-section" },
      el("div", { className: "chart-header" },
        el("span", null, hasUsage
          ? "Turn Input Token Growth & Prefix Stability (click any bar to jump)"
          : "Turn Message Count Progression (no model_usage trace attached; click any bar to jump)"),
        el("div", { className: "legend" },
          el("span", null, "[Green = Cached Input]"),
          el("span", null, "[Blue = Uncached Append]"),
          el("span", null, "[Red = Prefix Break (P)]"),
          el("span", null, "[C = Compaction | R = Re-read | E = Tool Error]")
        )
      ),
      el("div", { className: "chart-scroll" },
        svgEl("svg", { width: width, height: totalHeight }, bars)
      )
    );
  }

  function renderSidebar() {
    const filters = [
      ["all", "All (" + TURNS.length + ")"],
      ["prefix", "Prefix Breaks"],
      ["compaction", "Compactions"],
      ["reread", "Re-reads"],
      ["error", "Tool Errors"],
      ["uncommitted", "Uncommitted"]
    ];
    const visibleTurns = TURNS.filter(matchesFilter);

    return el("aside", { className: "sidebar" },
      el("div", { className: "controls-row" },
        el("button", {
          type: "button",
          onclick: function () {
            if (state.selectedIndex > 1) { state.selectedIndex -= 1; render(); }
          }
        }, "Prev"),
        el("input", {
          type: "range",
          min: TURNS.length > 0 ? 1 : 0,
          max: TURNS.length,
          value: state.selectedIndex,
          oninput: function (e) {
            state.selectedIndex = Number(e.target.value);
            render();
          }
        }),
        el("button", {
          type: "button",
          onclick: function () {
            if (state.selectedIndex < TURNS.length) { state.selectedIndex += 1; render(); }
          }
        }, "Next")
      ),
      el("div", { className: "filter-pills" },
        filters.map(pair => el("button", {
          type: "button",
          className: state.filter === pair[0] ? "active" : "",
          onclick: function () {
            state.filter = pair[0];
            render();
          }
        }, pair[1]))
      ),
      el("div", { className: "turn-list" },
        visibleTurns.length === 0
          ? el("div", { className: "empty-state" }, "No turns match filter.")
          : visibleTurns.map(t => {
              const pills = [];
              if (t.status === "uncommitted_request") pills.push(badge("uncommitted", "rose"));
              if (t.prefix_changed) pills.push(badge("break:" + t.prefix_change_reason, "rose"));
              if (t.compaction_before_turn) pills.push(badge("compacted", "indigo"));
              if (turnHasDupRead(t)) pills.push(badge("re-read", "amber"));
              if (turnHasError(t)) pills.push(badge("tool-err", "rose"));
              const tokLabel = t.usage ? (fmtInt(t.usage.input_tokens) + " in") : ("v" + t.canonical_version_before);
              return el("div", {
                className: "turn-item" + (t.index === state.selectedIndex ? " selected" : ""),
                onclick: function () {
                  state.selectedIndex = t.index;
                  render();
                }
              },
                el("div", { className: "turn-item-top" },
                  el("span", null, "Turn #" + t.index + " (req " + t.request_number + ")"),
                  el("span", { style: "color:var(--muted);" }, tokLabel)
                ),
                pills.length > 0 ? el("div", { className: "turn-item-sub" }, pills) : null
              );
            })
      )
    );
  }

  function renderMessageCard(msg, idx, extraTags, cardClass) {
    const callsSummary = (msg.tool_calls || []).map(c => c.name + "(" + c.id + ")").join(", ");
    return el("div", { className: "msg-card" + (cardClass ? " " + cardClass : "") },
      el("div", { className: "msg-meta" },
        el("strong", { style: "color:var(--text);" }, "#" + idx + " [" + msg.role + "]"),
        msg.tool_name ? badge("tool=" + msg.tool_name, null) : null,
        msg.is_error ? badge("error", "rose") : null,
        callsSummary ? badge("calls: " + callsSummary, "sky") : null,
        extraTags
      ),
      msg.thinking ? el("div", null,
        el("div", { style: "font-size:11px;color:var(--indigo);font-family:var(--mono);" }, "thinking:"),
        collapsibleText(msg.thinking, 280)
      ) : null,
      msg.content ? collapsibleText(msg.content, 420) : null
    );
  }

  function renderSelectedTurn() {
    if (TURNS.length === 0) {
      return el("div", { className: "section-box empty-state" }, "No turns recorded in this session.");
    }
    const turn = TURNS[state.selectedIndex - 1] || TURNS[0];
    const omittedSet = new Set(turn.omitted_canonical_indices || []);
    const injectedSet = new Set(turn.injected_request_indices || []);
    const preservedPct = ((turn.prefix_preserved_ratio || 0) * 100).toFixed(1) + "%";

    const prefixBanner = turn.prefix_changed
      ? el("div", { className: "banner banner-warn" },
          "KV PREFIX BROKEN at request message #" + turn.prefix_divergence_index +
          " | reason=" + turn.prefix_change_reason +
          " | shared_prefix_messages=" + turn.shared_prefix_messages +
          " (" + preservedPct + " of previous request preserved)"
        )
      : el("div", { className: "banner banner-ok" },
          "KV Prefix Intact (" + turn.prefix_change_reason +
          ") | shared_prefix_messages=" + turn.shared_prefix_messages +
          " (" + preservedPct + " preserved)"
        );

    const compactionBox = turn.compaction_before_turn
      ? el("div", { className: "section-box" },
          el("div", { className: "section-title" },
            el("span", null, "Durable Compaction Applied Before This Turn"),
            badge(
              "replaced " + turn.compaction_before_turn.replaced_message_count +
              " msgs at index " + turn.compaction_before_turn.replace_start,
              "indigo"
            )
          ),
          collapsibleText(turn.compaction_before_turn.summary_message.content, 500)
        )
      : null;

    const canonicalList = (turn.canonical_messages || []).map((m, idx) => {
      const isOmitted = omittedSet.has(idx);
      const tags = isOmitted ? [badge("OMITTED FROM REQUEST", "rose")] : [];
      return renderMessageCard(m, idx, tags, isOmitted ? "omitted" : "");
    });

    let requestColumnBody;
    if (!turn.recorded_request) {
      requestColumnBody = el("div", { className: "empty-state" },
        "No RecordedModelRequest snapshot attached (session_only mode)."
      );
    } else {
      requestColumnBody = (turn.recorded_request.messages || []).map((m, idx) => {
        const isInjected = injectedSet.has(idx);
        const isDivergence = turn.prefix_changed && turn.prefix_divergence_index === idx;
        const tags = [];
        if (isInjected) tags.push(badge("INJECTED BY MIDDLEWARE / HOOK", "amber"));
        if (isDivergence) tags.push(badge("FIRST PREFIX DIVERGENCE", "rose"));
        const cls = [isInjected ? "injected" : "", isDivergence ? "diverged" : ""].filter(Boolean).join(" ");
        return renderMessageCard(m, idx, tags, cls);
      });
    }

    const assistantSection = el("div", { className: "section-box" },
      el("div", { className: "section-title" },
        el("span", null, "Assistant Output & Tool Executions"),
        el("div", { style: "display:flex;gap:6px;flex-wrap:wrap;" },
          turn.finish_reason ? badge("finish=" + turn.finish_reason, "sky") : null,
          badge("attempts=" + turn.physical_attempts, null),
          turn.duration_ms !== null && turn.duration_ms !== undefined
            ? badge(Math.round(turn.duration_ms) + " ms", null)
            : null
        )
      ),
      turn.assistant_message
        ? renderMessageCard(turn.assistant_message, "assistant", [], "")
        : el("div", { className: "banner banner-warn" },
            "No committed assistant message (request was cancelled, timed out, or failed in flight)."
          ),
      (turn.tool_executions || []).map(tc => {
        const tags = [
          badge("outcome=" + tc.outcome, tc.is_error ? "rose" : "emerald")
        ];
        if (tc.duration_ms !== null && tc.duration_ms !== undefined) {
          tags.push(badge(Math.round(tc.duration_ms) + " ms", null));
        }
        if (tc.duplicate_read) {
          tags.push(badge(tc.post_trim_duplicate_read ? "POST-TRIM RE-READ" : "DUPLICATE READ", "amber"));
        }
        if (tc.duplicate_search) tags.push(badge("DUPLICATE SEARCH", "amber"));
        if (tc.edit_failure_reason) tags.push(badge("EDIT FAIL: " + tc.edit_failure_reason, "rose"));
        if (tc.timed_out) tags.push(badge("TIMEOUT", "rose"));
        if (tc.recovered) tags.push(badge("RECOVERED", "amber"));
        if (tc.verify_accepted === true) tags.push(badge("VERIFY ACCEPTED", "emerald"));
        if (tc.verify_accepted === false) tags.push(badge("VERIFY REJECTED", "rose"));

        return el("div", { className: "tool-card" },
          el("div", { className: "msg-meta" },
            el("strong", { style: "color:var(--text);" }, tc.tool_name + " (" + tc.call_id + ")"),
            tags
          ),
          el("div", { style: "font-size:11px;color:var(--muted);font-family:var(--mono);" }, "arguments:"),
          collapsibleText(JSON.stringify(tc.arguments, null, 2), 360),
          tc.result_content !== null && tc.result_content !== undefined
            ? el("div", { style: "margin-top:6px;" },
                el("div", { style: "font-size:11px;color:var(--muted);font-family:var(--mono);" }, "result:"),
                collapsibleText(tc.result_content, 480)
              )
            : null
        );
      })
    );

    return el("main", { className: "main-stage" },
      el("div", { className: "section-box" },
        el("div", { className: "section-title" },
          el("span", null,
            "Turn #" + turn.index +
            " | run=" + (turn.run_id || "n/a") +
            " | turn_id=" + (turn.turn_id || "n/a") +
            " | request_id=" + (turn.request_id || "n/a")
          ),
          el("div", { style: "display:flex;gap:6px;flex-wrap:wrap;" },
            badge("status=" + turn.status, turn.status === "committed" ? "emerald" : "amber"),
            turn.usage ? badge(
              "in=" + fmtInt(turn.usage.input_tokens) +
              " out=" + fmtInt(turn.usage.output_tokens) +
              " cached=" + fmtInt(turn.usage.cached_input_tokens || 0),
              "sky"
            ) : null
          )
        ),
        prefixBanner
      ),
      compactionBox,
      el("div", { className: "section-box" },
        el("div", { className: "section-title" },
          el("span", null, "Context Projection Diff (Session Log vs Actual Provider Input)"),
          el("div", { style: "display:flex;gap:6px;flex-wrap:wrap;" },
            badge("omitted=" + turn.omitted_history_count, turn.omitted_history_count > 0 ? "rose" : null),
            badge("injected=" + turn.injected_messages_count, turn.injected_messages_count > 0 ? "amber" : null)
          )
        ),
        el("div", { className: "diff-columns" },
          el("div", { className: "col-box" },
            el("div", { className: "col-header" },
              "Canonical Session History (v" + turn.canonical_version_before +
              ", " + (turn.canonical_messages || []).length + " msgs)"
            ),
            canonicalList
          ),
          el("div", { className: "col-box" },
            el("div", { className: "col-header" },
              "Recorded Model Request (" +
              (turn.recorded_request ? (turn.recorded_request.messages || []).length + " msgs" : "unavailable") + ")"
            ),
            requestColumnBody
          )
        )
      ),
      assistantSection
    );
  }

  function render() {
    const root = document.getElementById("app");
    root.textContent = "";
    root.appendChild(renderHeader());
    root.appendChild(renderCards());
    const chart = renderSvgChart();
    if (chart) root.appendChild(chart);
    root.appendChild(el("div", { className: "workspace" },
      renderSidebar(),
      renderSelectedTurn()
    ));
  }

  document.addEventListener("keydown", function (e) {
    if (e.target && (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA")) return;
    if (e.key === "ArrowLeft" && state.selectedIndex > 1) {
      state.selectedIndex -= 1;
      render();
    } else if (e.key === "ArrowRight" && state.selectedIndex < TURNS.length) {
      state.selectedIndex += 1;
      render();
    }
  });

  render();
})();
</script>
</body>
</html>
"""


def render_inspection_html(
    loaded: LoadedTrajectoryInspection,
    *,
    title: str | None = None,
) -> str:
    """Render a self-contained, zero-network, XSS-hardened HTML time-travel report."""
    page_title = title or f"Trajectory Inspector - {loaded.source_label}"
    escaped_title = html.escape(page_title, quote=True)
    safe_json = _escape_json_for_html_script(loaded.to_dict())
    replacements = {
        "__PAGE_TITLE__": escaped_title,
        "__SAFE_JSON_PAYLOAD__": safe_json,
    }
    return re.sub(
        r"__PAGE_TITLE__|__SAFE_JSON_PAYLOAD__",
        lambda match: replacements[match.group(0)],
        _HTML_TEMPLATE,
    )
