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


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:;">
<title>__PAGE_TITLE__</title>
<style>
/* Tone UI (TN-BRAND-111) Offline Design Tokens — 90/9/1 Warm Neutral Palette */
:root,
.tone-app {
  --tone-bg: #F7F7F5;
  --tone-bg-surface: #FFFFFF;
  --tone-bg-subtle: #F1F1EE;
  --tone-bg-muted: #E8E8E3;
  --tone-bg-elevated: #FFFFFF;
  --tone-glass: rgba(247, 247, 245, 0.82);

  --tone-ink: #1A1A17;
  --tone-ink-secondary: #484842;
  --tone-ink-muted: #73736B;
  --tone-ink-subtle: #9A9A91;

  --tone-accent: #1A1A17;
  --tone-accent-ink: #F7F7F5;
  --tone-accent-soft: rgba(26, 26, 23, 0.06);
  --tone-accent-ring: rgba(26, 26, 23, 0.16);

  --tone-line: rgba(26, 26, 23, 0.075);
  --tone-line-strong: rgba(26, 26, 23, 0.14);

  /* Restrained semantic tones (1% accent budget for diagnostics only) */
  --tone-sky: #2563EB;
  --tone-sky-soft: rgba(37, 99, 235, 0.08);
  --tone-sky-line: rgba(37, 99, 235, 0.22);

  --tone-ok: #15803D;
  --tone-ok-bar: #16A34A;
  --tone-ok-soft: rgba(22, 163, 74, 0.08);
  --tone-ok-line: rgba(22, 163, 74, 0.22);

  --tone-warn: #B45309;
  --tone-warn-bar: #D97706;
  --tone-warn-soft: rgba(217, 119, 6, 0.09);
  --tone-warn-line: rgba(217, 119, 6, 0.24);

  --tone-danger: #C23B2B;
  --tone-danger-bar: #DC2626;
  --tone-danger-soft: rgba(220, 38, 38, 0.075);
  --tone-danger-line: rgba(220, 38, 38, 0.24);

  --tone-indigo: #4F46E5;
  --tone-indigo-soft: rgba(79, 70, 229, 0.075);
  --tone-indigo-line: rgba(79, 70, 229, 0.22);

  /* Optical shadows instead of heavy borders */
  --tone-shadow-xs: 0 0 0 1px var(--tone-line), 0 1px 2px rgba(26, 26, 23, 0.035);
  --tone-shadow-sm: 0 0 0 1px var(--tone-line), 0 2px 6px rgba(26, 26, 23, 0.045), 0 1px 2px rgba(26, 26, 23, 0.03);
  --tone-shadow-hover: 0 0 0 1px var(--tone-line-strong), 0 6px 18px rgba(26, 26, 23, 0.06);

  /* Concentric radius scale (outer 16px -> nested 12px -> controls 8px) */
  --tone-radius-xs: 6px;
  --tone-radius-sm: 8px;
  --tone-radius-md: 12px;
  --tone-radius-lg: 16px;

  /* Crisp damping motion <= 250ms */
  --tone-ease: cubic-bezier(0.2, 0.8, 0.2, 1);
  --tone-dur-in: 160ms;
  --tone-dur-out: 110ms;

  /* Chart SVG tokens */
  --tone-chart-grid: rgba(26, 26, 23, 0.07);
  --tone-chart-axis: rgba(26, 26, 23, 0.16);
  --tone-chart-hit-hover: rgba(26, 26, 23, 0.045);
  --tone-chart-hit-selected: rgba(26, 26, 23, 0.07);
  --tone-chart-uncached: #3B82F6;

  --tone-sans: "MiSans", "HarmonyOS Sans SC", "Inter", -apple-system, BlinkMacSystemFont, "PingFang SC", "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  --tone-mono: "IBM Plex Mono", ui-monospace, "SF Mono", SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
}

.tone-app[data-theme="dark"] {
  --tone-bg: #111110;
  --tone-bg-surface: #151514;
  --tone-bg-subtle: #1C1C1A;
  --tone-bg-muted: #242421;
  --tone-bg-elevated: #222220;
  --tone-glass: rgba(17, 17, 16, 0.80);

  --tone-ink: #F0F0EC;
  --tone-ink-secondary: #C5C5BE;
  --tone-ink-muted: #8E8E86;
  --tone-ink-subtle: #66665F;

  --tone-accent: #EEEEEC;
  --tone-accent-ink: #111110;
  --tone-accent-soft: rgba(238, 238, 236, 0.09);
  --tone-accent-ring: rgba(238, 238, 236, 0.22);

  --tone-line: rgba(255, 255, 255, 0.075);
  --tone-line-strong: rgba(255, 255, 255, 0.14);

  --tone-sky: #60A5FA;
  --tone-sky-soft: rgba(96, 165, 250, 0.12);
  --tone-sky-line: rgba(96, 165, 250, 0.28);

  --tone-ok: #4ADE80;
  --tone-ok-bar: #22C55E;
  --tone-ok-soft: rgba(74, 222, 128, 0.11);
  --tone-ok-line: rgba(74, 222, 128, 0.26);

  --tone-warn: #FBBF24;
  --tone-warn-bar: #F59E0B;
  --tone-warn-soft: rgba(251, 191, 36, 0.11);
  --tone-warn-line: rgba(251, 191, 36, 0.26);

  --tone-danger: #F87171;
  --tone-danger-bar: #EF4444;
  --tone-danger-soft: rgba(248, 113, 113, 0.12);
  --tone-danger-line: rgba(248, 113, 113, 0.28);

  --tone-indigo: #A5B4FC;
  --tone-indigo-soft: rgba(165, 180, 252, 0.11);
  --tone-indigo-line: rgba(165, 180, 252, 0.26);

  /* Dark mode: 1px specular top catchlight rim instead of heavy drop shadows */
  --tone-shadow-xs: inset 0 1px 0 rgba(255, 255, 255, 0.075), 0 0 0 1px rgba(255, 255, 255, 0.06);
  --tone-shadow-sm: inset 0 1px 0 rgba(255, 255, 255, 0.085), 0 0 0 1px rgba(255, 255, 255, 0.075);
  --tone-shadow-hover: inset 0 1px 0 rgba(255, 255, 255, 0.11), 0 0 0 1px rgba(255, 255, 255, 0.13);

  --tone-chart-grid: rgba(255, 255, 255, 0.06);
  --tone-chart-axis: rgba(255, 255, 255, 0.14);
  --tone-chart-hit-hover: rgba(255, 255, 255, 0.05);
  --tone-chart-hit-selected: rgba(255, 255, 255, 0.085);
  --tone-chart-uncached: #60A5FA;
}

* { box-sizing: border-box; }
html {
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  text-rendering: optimizeLegibility;
}

body {
  margin: 0;
  background: var(--tone-bg);
  color: var(--tone-ink);
  font-family: var(--tone-sans);
  font-size: 13.5px;
  font-weight: 400;
  line-height: 1.6;
  transition: background var(--tone-dur-in) var(--tone-ease), color var(--tone-dur-in) var(--tone-ease);
}

:focus-visible {
  outline: 2px solid var(--tone-accent);
  outline-offset: 2px;
}

/* Subtle warm scrollbars */
::-webkit-scrollbar { width: 6px; height: 6px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: var(--tone-line-strong); border-radius: 999px; }
::-webkit-scrollbar-thumb:hover { background: var(--tone-ink-subtle); }

.page-shell {
  max-width: 1540px;
  margin: 0 auto;
  padding: 24px 32px 56px;
}

/* Sticky Overlay Glass Topbar */
header.topbar {
  position: sticky;
  top: 0;
  z-index: 30;
  background: var(--tone-glass);
  backdrop-filter: blur(16px) saturate(160%);
  -webkit-backdrop-filter: blur(16px) saturate(160%);
  border-bottom: 1px solid var(--tone-line);
}
.topbar-inner {
  max-width: 1540px;
  margin: 0 auto;
  padding: 14px 32px;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
}
.brand-wrap {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.brand-icon {
  width: 34px;
  height: 34px;
  border-radius: 10px;
  background: var(--tone-accent);
  color: var(--tone-accent-ink);
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  box-shadow: var(--tone-shadow-xs);
}
.title-group { min-width: 0; }
.title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.title-group h1 {
  margin: 0;
  font-size: 15.5px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--tone-ink);
}
.subtitle {
  color: var(--tone-ink-muted);
  font-size: 12px;
  font-family: var(--tone-mono);
  margin-top: 2px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.subtitle-sep { color: var(--tone-ink-subtle); }

.header-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.kbd-hint {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  color: var(--tone-ink-muted);
  margin-right: 4px;
}
kbd {
  display: inline-block;
  padding: 1px 6px;
  font-family: var(--tone-mono);
  font-size: 11px;
  font-weight: 500;
  color: var(--tone-ink-secondary);
  background: var(--tone-bg-surface);
  box-shadow: var(--tone-shadow-xs);
  border-radius: var(--tone-radius-xs);
  line-height: 1.45;
}
.switch-label {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  font-weight: 500;
  color: var(--tone-ink-secondary);
  cursor: pointer;
  user-select: none;
  padding: 5px 11px;
  border-radius: var(--tone-radius-sm);
  background: var(--tone-bg-surface);
  box-shadow: var(--tone-shadow-xs);
  transition: background var(--tone-dur-in) var(--tone-ease), color var(--tone-dur-in) var(--tone-ease), box-shadow var(--tone-dur-in) var(--tone-ease);
}
.switch-label:hover {
  color: var(--tone-ink);
  box-shadow: var(--tone-shadow-sm);
}
.switch-label input {
  accent-color: var(--tone-accent);
  margin: 0;
  cursor: pointer;
}
.theme-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 11px;
  border-radius: var(--tone-radius-sm);
  border: none;
  background: var(--tone-bg-surface);
  color: var(--tone-ink-secondary);
  box-shadow: var(--tone-shadow-xs);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  font-family: var(--tone-sans);
  transition: background var(--tone-dur-in) var(--tone-ease), color var(--tone-dur-in) var(--tone-ease), box-shadow var(--tone-dur-in) var(--tone-ease), transform var(--tone-dur-out) var(--tone-ease);
}
.theme-toggle:hover {
  color: var(--tone-ink);
  box-shadow: var(--tone-shadow-sm);
}
.theme-toggle:active {
  transform: scale(0.98);
}

/* Badges — quiet tonal pills */
.badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-family: var(--tone-mono);
  font-weight: 500;
  line-height: 1.45;
  border: 1px solid var(--tone-line);
  background: var(--tone-bg-subtle);
  color: var(--tone-ink-secondary);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.badge-emerald { border-color: var(--tone-ok-line); color: var(--tone-ok); background: var(--tone-ok-soft); }
.badge-amber { border-color: var(--tone-warn-line); color: var(--tone-warn); background: var(--tone-warn-soft); }
.badge-rose { border-color: var(--tone-danger-line); color: var(--tone-danger); background: var(--tone-danger-soft); }
.badge-indigo { border-color: var(--tone-indigo-line); color: var(--tone-indigo); background: var(--tone-indigo-soft); }
.badge-sky { border-color: var(--tone-sky-line); color: var(--tone-sky); background: var(--tone-sky-soft); }
.badge-dark { border-color: transparent; color: var(--tone-accent-ink); background: var(--tone-accent); }

/* KPI Metrics Grid — generous whitespace, optical shadows */
.cards-grid {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 14px;
  margin-bottom: 20px;
}
@media (max-width: 1320px) {
  .cards-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 720px) {
  .cards-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.card {
  background: var(--tone-bg-surface);
  border-radius: var(--tone-radius-md);
  padding: 16px 18px;
  box-shadow: var(--tone-shadow-xs);
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  transition: box-shadow var(--tone-dur-in) var(--tone-ease), transform var(--tone-dur-in) var(--tone-ease);
}
.card:hover {
  box-shadow: var(--tone-shadow-hover);
}
.card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.card-label {
  color: var(--tone-ink-muted);
  font-size: 11px;
  font-weight: 500;
  text-transform: uppercase;
  letter-spacing: 0.055em;
}
.status-dot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: var(--tone-line-strong);
  flex-shrink: 0;
}
.dot-emerald { background: var(--tone-ok-bar); }
.dot-amber { background: var(--tone-warn-bar); }
.dot-rose { background: var(--tone-danger-bar); }
.dot-sky { background: var(--tone-sky); }
.dot-indigo { background: var(--tone-indigo); }

.card-value {
  font-size: 20px;
  font-weight: 600;
  font-family: var(--tone-mono);
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.025em;
  color: var(--tone-ink);
  margin: 8px 0 6px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.card-meter {
  height: 4px;
  width: 100%;
  background: var(--tone-bg-muted);
  border-radius: 999px;
  overflow: hidden;
  margin: 0 0 8px;
}
.card-meter-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--tone-ok-bar);
  transition: width 220ms var(--tone-ease);
}
.card-detail {
  color: var(--tone-ink-muted);
  font-size: 11.5px;
  font-family: var(--tone-mono);
  font-variant-numeric: tabular-nums;
  line-height: 1.45;
  word-break: break-word;
}

/* Chart Card */
.chart-section {
  background: var(--tone-bg-surface);
  border-radius: var(--tone-radius-lg);
  padding: 18px 22px 16px;
  margin-bottom: 20px;
  box-shadow: var(--tone-shadow-xs);
}
.chart-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 14px;
}
.chart-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--tone-ink);
  letter-spacing: -0.015em;
}
.chart-sub {
  font-size: 12px;
  color: var(--tone-ink-muted);
  margin-left: 10px;
  font-weight: 400;
}
.legend {
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
  align-items: center;
  font-size: 11.5px;
  color: var(--tone-ink-muted);
}
.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.legend-swatch {
  width: 8px;
  height: 8px;
  border-radius: 2.5px;
  display: inline-block;
}
.chart-scroll {
  overflow-x: auto;
  padding-bottom: 2px;
}
svg.trajectory-chart {
  display: block;
}
svg.trajectory-chart .bar-group .bar-hit {
  transition: fill var(--tone-dur-in) var(--tone-ease);
}
svg.trajectory-chart .bar-group:hover .bar-hit {
  fill: var(--tone-chart-hit-hover);
}

/* Main Workspace */
.workspace {
  display: grid;
  grid-template-columns: 312px minmax(0, 1fr);
  gap: 20px;
  align-items: start;
}
@media (max-width: 1020px) {
  .workspace { grid-template-columns: 1fr; }
}

/* Sidebar */
.sidebar {
  background: var(--tone-bg-surface);
  border-radius: var(--tone-radius-lg);
  padding: 16px;
  position: sticky;
  top: 80px;
  max-height: calc(100vh - 100px);
  display: flex;
  flex-direction: column;
  gap: 14px;
  box-shadow: var(--tone-shadow-xs);
}
.sidebar-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.sidebar-title {
  font-size: 11.5px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--tone-ink-muted);
}
.turn-counter {
  font-family: var(--tone-mono);
  font-variant-numeric: tabular-nums;
  font-size: 11.5px;
  font-weight: 500;
  color: var(--tone-ink);
  background: var(--tone-bg-subtle);
  padding: 2px 9px;
  border-radius: 999px;
}
.controls-row {
  display: flex;
  gap: 8px;
  align-items: center;
}
button {
  background: var(--tone-bg-surface);
  color: var(--tone-ink-secondary);
  border: none;
  box-shadow: var(--tone-shadow-xs);
  border-radius: var(--tone-radius-sm);
  padding: 5px 11px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  font-family: var(--tone-sans);
  transition: background var(--tone-dur-in) var(--tone-ease), color var(--tone-dur-in) var(--tone-ease), box-shadow var(--tone-dur-in) var(--tone-ease), transform var(--tone-dur-out) var(--tone-ease);
}
button:hover:not(:disabled) {
  background: var(--tone-bg-subtle);
  color: var(--tone-ink);
  box-shadow: var(--tone-shadow-sm);
}
button:active:not(:disabled) {
  transform: scale(0.985);
}
button:disabled {
  opacity: 0.38;
  cursor: not-allowed;
}
button.active {
  background: var(--tone-accent);
  color: var(--tone-accent-ink);
  box-shadow: none;
}
.filter-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.filter-pills button {
  padding: 3px 9px;
  font-size: 11px;
  border-radius: 999px;
  font-weight: 500;
  font-variant-numeric: tabular-nums;
  background: var(--tone-bg-subtle);
  box-shadow: none;
}
.filter-pills button:hover:not(:disabled) {
  background: var(--tone-bg-muted);
  box-shadow: none;
}
.filter-pills button.active {
  background: var(--tone-accent);
  color: var(--tone-accent-ink);
}
.filter-pills button.zero {
  color: var(--tone-ink-subtle);
}
input[type="range"] {
  width: 100%;
  accent-color: var(--tone-accent);
  cursor: pointer;
}
.turn-list {
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 1px 3px 2px 1px;
}
.turn-item {
  position: relative;
  padding: 10px 12px 10px 14px;
  border-radius: var(--tone-radius-sm);
  background: var(--tone-bg-subtle);
  cursor: pointer;
  text-align: left;
  transition: background var(--tone-dur-in) var(--tone-ease), box-shadow var(--tone-dur-in) var(--tone-ease);
}
.turn-item::before {
  content: "";
  position: absolute;
  left: 0;
  top: 8px;
  bottom: 8px;
  width: 2.5px;
  border-radius: 0 3px 3px 0;
  background: transparent;
  transition: background var(--tone-dur-in) var(--tone-ease), top var(--tone-dur-in) var(--tone-ease), bottom var(--tone-dur-in) var(--tone-ease);
}
.turn-item.has-break::before { background: var(--tone-danger-bar); }
.turn-item.has-compaction::before { background: var(--tone-indigo); }
.turn-item:hover {
  background: var(--tone-bg-muted);
}
.turn-item.selected {
  background: var(--tone-bg-surface);
  box-shadow: 0 0 0 1.5px var(--tone-accent), var(--tone-shadow-xs);
}
.turn-item.selected::before {
  background: var(--tone-accent);
  top: 0;
  bottom: 0;
  border-radius: var(--tone-radius-sm) 0 0 var(--tone-radius-sm);
}
.turn-item-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-family: var(--tone-mono);
  font-size: 12px;
  font-weight: 600;
  color: var(--tone-ink);
  font-variant-numeric: tabular-nums;
}
.turn-item-tok {
  font-size: 11px;
  font-weight: 500;
  color: var(--tone-ink-muted);
  font-variant-numeric: tabular-nums;
}
.turn-item-sub {
  margin-top: 6px;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

/* Main Stage */
.main-stage {
  display: flex;
  flex-direction: column;
  gap: 18px;
  min-width: 0;
}
.section-box {
  background: var(--tone-bg-surface);
  border-radius: var(--tone-radius-lg);
  padding: 20px 22px;
  box-shadow: var(--tone-shadow-xs);
}
.section-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: 14px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--tone-line);
}
.section-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--tone-ink);
  letter-spacing: -0.015em;
  display: flex;
  align-items: center;
  gap: 8px;
}
.section-meta-ids {
  font-family: var(--tone-mono);
  font-size: 11.5px;
  color: var(--tone-ink-muted);
  margin-top: 4px;
  word-break: break-all;
}

/* View Tabs Bar — Tone UI Segmented Control */
.tabs-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
}
.segmented {
  display: inline-flex;
  background: var(--tone-bg-subtle);
  padding: 3px;
  border-radius: 10px;
  gap: 2px;
}
.segmented button {
  box-shadow: none;
  background: transparent;
  padding: 5px 13px;
  border-radius: 7px;
  font-size: 12px;
  font-weight: 500;
  color: var(--tone-ink-muted);
}
.segmented button:hover {
  color: var(--tone-ink);
  background: var(--tone-accent-soft);
  box-shadow: none;
}
.segmented button.active {
  background: var(--tone-bg-surface);
  color: var(--tone-ink);
  box-shadow: var(--tone-shadow-xs);
}

/* Prefix Banner */
.banner {
  padding: 11px 15px;
  border-radius: var(--tone-radius-md);
  border: 1px solid var(--tone-line);
  background: var(--tone-bg-subtle);
  font-size: 12.5px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
}
.banner-main {
  display: flex;
  align-items: center;
  gap: 9px;
  font-weight: 500;
}
.banner-metrics {
  font-family: var(--tone-mono);
  font-variant-numeric: tabular-nums;
  font-size: 11.5px;
  color: var(--tone-ink-muted);
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
}
.banner-warn {
  border-color: var(--tone-danger-line);
  background: var(--tone-danger-soft);
  color: var(--tone-danger);
}
.banner-warn .banner-metrics { color: var(--tone-danger); opacity: 0.88; }
.banner-ok {
  border-color: var(--tone-ok-line);
  background: var(--tone-ok-soft);
  color: var(--tone-ok);
}
.banner-ok .banner-metrics { color: var(--tone-ok); opacity: 0.88; }

/* Diff Columns */
.diff-columns {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px;
}
@media (max-width: 1220px) {
  .diff-columns { grid-template-columns: 1fr; }
}
.col-box {
  background: var(--tone-bg-subtle);
  border-radius: var(--tone-radius-md);
  padding: 14px;
  min-width: 0;
}
.col-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 12px;
  font-weight: 600;
  font-family: var(--tone-mono);
  margin-bottom: 12px;
  color: var(--tone-ink-secondary);
  padding-bottom: 8px;
  border-bottom: 1px solid var(--tone-line);
}

/* Message Cards — concentric inner radius 8px */
.msg-card {
  border-left: 2.5px solid var(--tone-line-strong);
  border-radius: var(--tone-radius-sm);
  padding: 11px 13px;
  margin-bottom: 10px;
  background: var(--tone-bg-surface);
  box-shadow: var(--tone-shadow-xs);
}
.msg-card:last-child { margin-bottom: 0; }
.msg-card.role-system { border-left-color: var(--tone-ink-muted); }
.msg-card.role-user { border-left-color: var(--tone-sky); }
.msg-card.role-assistant { border-left-color: var(--tone-indigo); }
.msg-card.role-tool { border-left-color: var(--tone-ok-bar); }

.msg-card.omitted {
  border-left-color: var(--tone-danger);
  background: var(--tone-danger-soft);
  box-shadow: 0 0 0 1px var(--tone-danger-line);
}
.msg-card.injected {
  border-left-color: var(--tone-warn);
  background: var(--tone-warn-soft);
  box-shadow: 0 0 0 1px var(--tone-warn-line);
}
.msg-card.folded {
  border-left-color: var(--tone-indigo);
  background: var(--tone-indigo-soft);
  box-shadow: 0 0 0 1px var(--tone-indigo-line);
}
.msg-card.diverged {
  box-shadow: 0 0 0 1.5px var(--tone-danger), 0 0 0 4px var(--tone-danger-soft);
}

.msg-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  margin-bottom: 8px;
  font-family: var(--tone-mono);
  font-size: 11.5px;
  color: var(--tone-ink-muted);
}
.role-pill {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: var(--tone-radius-xs);
  font-weight: 600;
  font-size: 10.5px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  background: var(--tone-bg-subtle);
  color: var(--tone-ink-secondary);
}
.role-pill.role-user { background: var(--tone-sky-soft); color: var(--tone-sky); }
.role-pill.role-assistant { background: var(--tone-indigo-soft); color: var(--tone-indigo); }
.role-pill.role-tool { background: var(--tone-ok-soft); color: var(--tone-ok); }
.role-pill.role-system { background: var(--tone-bg-muted); color: var(--tone-ink-secondary); }

.thinking-box {
  margin-top: 6px;
  margin-bottom: 8px;
  padding: 9px 11px;
  border-radius: var(--tone-radius-sm);
  background: var(--tone-indigo-soft);
  border: 1px solid var(--tone-indigo-line);
}
.thinking-label {
  font-size: 10.5px;
  font-weight: 600;
  font-family: var(--tone-mono);
  color: var(--tone-indigo);
  text-transform: uppercase;
  letter-spacing: 0.05em;
  margin-bottom: 5px;
}

.code-wrap {
  position: relative;
  margin-top: 4px;
}
pre.code-block {
  margin: 0;
  padding: 11px 13px;
  background: var(--tone-bg-subtle);
  border: 1px solid var(--tone-line);
  border-radius: var(--tone-radius-sm);
  color: var(--tone-ink);
  font-family: var(--tone-mono);
  font-size: 12px;
  line-height: 1.58;
  white-space: pre-wrap;
  word-break: break-word;
  overflow-x: auto;
}
.thinking-box pre.code-block {
  background: var(--tone-bg-surface);
  border-color: var(--tone-indigo-line);
  color: var(--tone-ink-secondary);
}
.code-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 6px;
}
.toggle-link {
  background: transparent;
  box-shadow: 0 0 0 1px var(--tone-line-strong);
  color: var(--tone-ink-secondary);
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 11px;
  font-family: var(--tone-mono);
  font-weight: 500;
  cursor: pointer;
}
.toggle-link:hover {
  background: var(--tone-accent-soft);
  color: var(--tone-ink);
}
.copy-btn {
  background: transparent;
  box-shadow: 0 0 0 1px var(--tone-line);
  color: var(--tone-ink-muted);
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 11px;
  font-family: var(--tone-mono);
  cursor: pointer;
  margin-left: auto;
}
.copy-btn:hover {
  color: var(--tone-ink);
  box-shadow: 0 0 0 1px var(--tone-line-strong);
}

/* Tool Cards */
.tool-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin-top: 14px;
}
.tool-card {
  border-radius: var(--tone-radius-md);
  padding: 14px 16px;
  background: var(--tone-bg-surface);
  box-shadow: var(--tone-shadow-xs);
}
.tool-card.tool-err {
  box-shadow: 0 0 0 1px var(--tone-danger-line);
  background: var(--tone-danger-soft);
}
.tool-sublabel {
  font-size: 10.5px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.055em;
  color: var(--tone-ink-muted);
  font-family: var(--tone-mono);
  margin: 10px 0 5px;
}

.empty-state {
  padding: 28px 18px;
  text-align: center;
  color: var(--tone-ink-muted);
  font-family: var(--tone-mono);
  font-size: 12px;
  background: var(--tone-bg-subtle);
  border: 1px dashed var(--tone-line-strong);
  border-radius: var(--tone-radius-md);
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    transition-duration: 0.01ms !important;
    animation-duration: 0.01ms !important;
  }
}
</style>
</head>
<body class="tone-app">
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

  const prefersDark = Boolean(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  const state = {
    selectedIndex: TURNS.length > 0 ? 1 : 0,
    filter: "all",
    expandAll: false,
    viewTab: "all",
    diffOnly: false,
    theme: prefersDark ? "dark" : "light"
  };

  function applyTheme() {
    document.body.setAttribute("data-theme", state.theme);
  }
  applyTheme();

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
        else if (k === "disabled") node.disabled = Boolean(v);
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
        if (k === "className") node.setAttribute("class", String(v));
        else if (k === "onclick") node.addEventListener("click", v);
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

  function fmtCompact(n) {
    if (typeof n !== "number") return "0";
    if (n >= 1000000) return (n / 1000000).toFixed(2) + "M";
    if (n >= 1000) return (n / 1000).toFixed(1) + "k";
    return String(Math.round(n));
  }

  function fmtDuration(ms) {
    if (typeof ms !== "number") return null;
    if (ms >= 1000) return (ms / 1000).toFixed(2) + "s";
    return Math.round(ms) + " ms";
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

  function matchesFilter(t, filterKey) {
    const f = filterKey || state.filter;
    if (f === "prefix") return Boolean(t.prefix_changed);
    if (f === "compaction") return Boolean(t.compaction_before_turn);
    if (f === "reread") return turnHasDupRead(t);
    if (f === "error") return turnHasError(t);
    if (f === "uncommitted") return t.status === "uncommitted_request";
    return true;
  }

  function getModelLabel() {
    for (const t of TURNS) {
      if (t.recorded_request && t.recorded_request.target) {
        const tgt = t.recorded_request.target;
        if (tgt.provider && tgt.model) return tgt.provider + " / " + tgt.model;
        if (tgt.model) return tgt.model;
      }
    }
    return null;
  }

  function copyButton(text) {
    const btn = el("button", {
      className: "copy-btn",
      type: "button",
      onclick: function () {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(function () {
            btn.textContent = "Copied";
            setTimeout(function () { btn.textContent = "Copy"; }, 1200);
          }).catch(function () {
            btn.textContent = "Copy failed";
            setTimeout(function () { btn.textContent = "Copy"; }, 1200);
          });
        }
      }
    }, "Copy");
    return btn;
  }

  function collapsibleText(text, maxChars) {
    const str = String(text || "");
    const needsCollapse = !state.expandAll && str.length > maxChars;
    let expanded = !needsCollapse;
    const pre = el("pre", { className: "code-block" }, expanded ? str : (str.slice(0, maxChars) + "\n..."));
    const actions = el("div", { className: "code-actions" });

    if (needsCollapse) {
      const toggleBtn = el("button", {
        className: "toggle-link",
        type: "button",
        onclick: function () {
          expanded = !expanded;
          pre.textContent = expanded ? str : (str.slice(0, maxChars) + "\n...");
          toggleBtn.textContent = expanded
            ? "Collapse (" + fmtInt(str.length) + " chars)"
            : "Expand full (" + fmtInt(str.length) + " chars)";
        }
      }, "Expand full (" + fmtInt(str.length) + " chars)");
      actions.appendChild(toggleBtn);
    }

    if (str.length > 0 && navigator.clipboard) {
      actions.appendChild(copyButton(str));
    }

    return el("div", { className: "code-wrap" }, pre, actions.childNodes.length > 0 ? actions : null);
  }

  function makeBrandSvg() {
    return svgEl("svg", { width: 17, height: 17, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round" },
      svgEl("circle", { cx: 12, cy: 12, r: 9 }),
      svgEl("polyline", { points: "12 7 12 12 15.5 14" })
    );
  }

  function makeThemeSvg(isDark) {
    if (isDark) {
      return svgEl("svg", { width: 14, height: 14, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round" },
        svgEl("circle", { cx: 12, cy: 12, r: 4 }),
        svgEl("path", { d: "M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41" })
      );
    }
    return svgEl("svg", { width: 14, height: 14, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round" },
      svgEl("path", { d: "M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" })
    );
  }

  function makeStatusSvg(isWarn) {
    if (isWarn) {
      return svgEl("svg", { width: 15, height: 15, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round", style: "flex-shrink:0;" },
        svgEl("path", { d: "M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z" }),
        svgEl("line", { x1: 12, y1: 9, x2: 12, y2: 13 }),
        svgEl("line", { x1: 12, y1: 17, x2: 12.01, y2: 17 })
      );
    }
    return svgEl("svg", { width: 15, height: 15, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round", style: "flex-shrink:0;" },
      svgEl("path", { d: "M22 11.08V12a10 10 0 1 1-5.93-9.14" }),
      svgEl("polyline", { points: "22 4 12 14.01 9 11.01" })
    );
  }

  function renderHeader() {
    const modelLabel = getModelLabel();
    const badges = [
      badge(DATA.topology, "sky"),
      badge("segments: " + DATA.segment_count, null),
      badge("v" + DATA.final_version, null)
    ];
    if (META.status !== undefined && META.status !== null) {
      badges.push(badge("status: " + META.status, META.status === "completed" ? "emerald" : "amber"));
    }
    if (META.resolved !== undefined && META.resolved !== null) {
      badges.push(badge(META.resolved ? "resolved" : "unresolved", META.resolved ? "emerald" : "rose"));
    }
    if (META.verification_status) {
      badges.push(badge("verify: " + META.verification_status, META.current_patch_verified ? "emerald" : "amber"));
    }

    const subtitleParts = [
      el("span", null, "session: " + DATA.session_id)
    ];
    if (DATA.source_label && DATA.source_label !== DATA.session_id) {
      subtitleParts.push(el("span", { className: "subtitle-sep" }, "/"));
      subtitleParts.push(el("span", null, "source: " + DATA.source_label));
    }
    if (modelLabel) {
      subtitleParts.push(el("span", { className: "subtitle-sep" }, "/"));
      subtitleParts.push(el("span", null, "model: " + modelLabel));
    }

    const isDark = state.theme === "dark";

    return el("header", { className: "topbar" },
      el("div", { className: "topbar-inner" },
        el("div", { className: "brand-wrap" },
          el("div", { className: "brand-icon" }, makeBrandSvg()),
          el("div", { className: "title-group" },
            el("div", { className: "title-row" },
              el("h1", null, "Trajectory Inspector"),
              badges
            ),
            el("div", { className: "subtitle" }, subtitleParts)
          )
        ),
        el("div", { className: "header-actions" },
          el("span", { className: "kbd-hint" },
            el("kbd", null, "←"),
            el("kbd", null, "→"),
            "step turns"
          ),
          el("label", { className: "switch-label" },
            el("input", {
              type: "checkbox",
              checked: state.expandAll,
              onchange: function (e) {
                state.expandAll = Boolean(e.target.checked);
                render();
              }
            }),
            "Expand all"
          ),
          el("button", {
            type: "button",
            className: "theme-toggle",
            "aria-label": isDark ? "Switch to light mode" : "Switch to dark mode",
            onclick: function () {
              state.theme = isDark ? "light" : "dark";
              applyTheme();
              render();
            }
          },
            makeThemeSvg(isDark),
            isDark ? "Light" : "Dark"
          )
        )
      )
    );
  }

  function renderCards() {
    const cacheRatio = Math.max(0, Math.min(1, DIAG.cache_hit_ratio || 0));
    const cachePct = (cacheRatio * 100).toFixed(1) + "%";
    const growth = typeof DIAG.input_growth_ratio === "number"
      ? DIAG.input_growth_ratio.toFixed(2) + "x"
      : "n/a";
    const reasons = Object.entries(DIAG.prefix_breaks_by_reason || {})
      .map(kv => kv[0] + ": " + kv[1]).join(", ") || "none";
    const editFailures = Object.entries(DIAG.edit_failures_by_reason || {})
      .map(kv => kv[0] + ": " + kv[1]).join(", ") || "none";
    const breakCount = (DIAG.prefix_break_turns || []).length;
    const costParts = [];
    if (typeof DIAG.cache_aware_cost === "number") costParts.push("cache-aware $" + DIAG.cache_aware_cost.toFixed(4));
    if (typeof DIAG.conservative_cost === "number") costParts.push("base $" + DIAG.conservative_cost.toFixed(4));

    const tokenDetail = "peak " + fmtCompact(DIAG.peak_input_tokens) + " · growth " + growth +
      (costParts.length > 0 ? " · " + costParts.join(" / ") : "");

    const cacheDetail = "breaks: " + fmtInt(breakCount) + " (" + reasons + ")" +
      (DIAG.prefix_break_recomputed_input_tokens > 0
        ? " · recomputed " + fmtCompact(DIAG.prefix_break_recomputed_input_tokens)
        : "");

    return el("div", { className: "cards-grid" },
      el("div", { className: "card" },
        el("div", { className: "card-top" },
          el("div", { className: "card-label" }, "Turns & Compactions"),
          DIAG.uncommitted_turns > 0 ? el("span", { className: "status-dot dot-amber" }) : null
        ),
        el("div", { className: "card-value" }, fmtInt(DIAG.total_turns) + " turns"),
        el("div", { className: "card-detail" },
          "committed " + fmtInt(DIAG.committed_turns) +
          " · uncommitted " + fmtInt(DIAG.uncommitted_turns) +
          " · compact " + fmtInt(DIAG.compaction_events)
        )
      ),
      el("div", { className: "card" },
        el("div", { className: "card-top" },
          el("div", { className: "card-label" }, "Token Volume")
        ),
        el("div", { className: "card-value", title: fmtInt(DIAG.input_tokens) + " in / " + fmtInt(DIAG.output_tokens) + " out" },
          fmtCompact(DIAG.input_tokens) + " / " + fmtCompact(DIAG.output_tokens)
        ),
        el("div", { className: "card-detail" }, tokenDetail)
      ),
      el("div", { className: "card" },
        el("div", { className: "card-top" },
          el("div", { className: "card-label" }, "KV Prefix Cache"),
          el("span", { className: "status-dot " + (breakCount > 0 ? "dot-rose" : "dot-emerald") })
        ),
        el("div", { className: "card-value" }, cachePct),
        el("div", { className: "card-meter" },
          el("div", {
            className: "card-meter-fill",
            style: "width:" + (cacheRatio * 100).toFixed(1) + "%;background:" + (cacheRatio >= 0.5 ? "var(--tone-ok-bar)" : (cacheRatio >= 0.2 ? "var(--tone-warn-bar)" : "var(--tone-danger-bar)")) + ";"
          })
        ),
        el("div", { className: "card-detail" }, cacheDetail)
      ),
      el("div", { className: "card" },
        el("div", { className: "card-top" },
          el("div", { className: "card-label" }, "Exploration Redundancy"),
          el("span", { className: "status-dot " + (DIAG.duplicate_read_count > 0 ? "dot-amber" : "dot-emerald") })
        ),
        el("div", { className: "card-value" }, fmtInt(DIAG.duplicate_read_count) + " re-reads"),
        el("div", { className: "card-detail" },
          "post-trim " + fmtInt(DIAG.post_trim_duplicate_read_count) +
          " · dup-search " + fmtInt(DIAG.duplicate_search_count)
        )
      ),
      el("div", { className: "card" },
        el("div", { className: "card-top" },
          el("div", { className: "card-label" }, "Tool & Edit Friction"),
          el("span", { className: "status-dot " + (DIAG.tool_error_count > 0 ? "dot-rose" : "dot-emerald") })
        ),
        el("div", { className: "card-value" }, fmtInt(DIAG.tool_error_count) + " / " + fmtInt(DIAG.total_tool_calls) + " errs"),
        el("div", { className: "card-detail" },
          "edits " + fmtInt(DIAG.edit_attempts) + " (" + editFailures + ") · timeouts " + fmtInt(DIAG.tool_timeout_count)
        )
      ),
      el("div", { className: "card" },
        el("div", { className: "card-top" },
          el("div", { className: "card-label" }, "Tail Convergence")
        ),
        el("div", { className: "card-value" },
          (DIAG.turns_after_last_edit === null || DIAG.turns_after_last_edit === undefined)
            ? "no edits"
            : ("+" + DIAG.turns_after_last_edit + " post-edit")
        ),
        el("div", { className: "card-detail" },
          "post-verify " +
          (DIAG.turns_after_first_accepted_verify === null || DIAG.turns_after_first_accepted_verify === undefined
            ? "n/a"
            : ("+" + DIAG.turns_after_first_accepted_verify + " turns"))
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
    const leftPad = 48;
    const rightPad = 20;
    const topPad = 26;
    const bottomPad = 26;
    const chartHeight = 132;
    const totalHeight = chartHeight + topPad + bottomPad;
    const barStep = 34;
    const barWidth = 18;
    const width = Math.max(640, leftPad + TURNS.length * barStep + rightPad);

    const gridLines = [0, 0.5, 1].map(frac => {
      const y = topPad + Math.round(chartHeight * (1 - frac));
      const labelVal = Math.round(maxVal * frac);
      return svgEl("g", null,
        svgEl("line", {
          x1: leftPad, y1: y, x2: width - rightPad, y2: y,
          stroke: frac === 0 ? "var(--tone-chart-axis)" : "var(--tone-chart-grid)",
          "stroke-width": 1,
          "stroke-dasharray": frac === 0 ? null : "3 3"
        }),
        svgEl("text", {
          x: leftPad - 8, y: y + 3.5,
          "text-anchor": "end",
          fill: "var(--tone-ink-subtle)",
          "font-size": "10",
          "font-family": "var(--tone-mono)"
        }, hasUsage ? fmtCompact(labelVal) : String(labelVal))
      );
    });

    const bars = TURNS.map((t, i) => {
      const val = values[i];
      const h = Math.max(4, Math.round((val / maxVal) * chartHeight));
      const cachedVal = (hasUsage && t.usage && t.usage.cached_input_tokens) ? t.usage.cached_input_tokens : 0;
      const cachedH = hasUsage && val > 0 ? Math.min(h, Math.round((cachedVal / maxVal) * chartHeight)) : 0;
      const uncachedH = h - cachedH;
      const x = leftPad + 10 + i * barStep;
      const yUncached = topPad + (chartHeight - h);
      const yCached = yUncached + uncachedH;
      const isSelected = t.index === state.selectedIndex;

      const markers = [];
      if (t.prefix_changed) markers.push("P");
      if (t.compaction_before_turn) markers.push("C");
      if (turnHasDupRead(t)) markers.push("R");
      if (turnHasError(t)) markers.push("E");

      const tooltipLines = [
        "Turn #" + t.index + " (req " + t.request_number + ")",
        hasUsage
          ? ("Input: " + fmtInt(val) + " | Cached: " + fmtInt(cachedVal))
          : ("Messages: " + fmtInt(val)),
        "Prefix: " + (t.prefix_changed ? ("BROKEN (" + t.prefix_change_reason + ")") : t.prefix_change_reason)
      ];

      return svgEl("g", {
        className: "bar-group",
        style: "cursor:pointer;",
        onclick: function () {
          state.selectedIndex = t.index;
          render();
        }
      },
        svgEl("title", null, tooltipLines.join("\n")),
        svgEl("rect", {
          className: "bar-hit",
          x: x - 6, y: 4, width: barWidth + 12, height: totalHeight - 8,
          rx: 8,
          fill: isSelected ? "var(--tone-chart-hit-selected)" : "transparent",
          stroke: isSelected ? "var(--tone-accent)" : "none",
          "stroke-width": isSelected ? 1.25 : 0
        }),
        uncachedH > 0 ? svgEl("rect", {
          x: x, y: yUncached, width: barWidth, height: uncachedH,
          rx: 3.5, fill: t.prefix_changed ? "var(--tone-danger-bar)" : "var(--tone-chart-uncached)"
        }) : null,
        cachedH > 0 ? svgEl("rect", {
          x: x, y: yCached, width: barWidth, height: cachedH,
          rx: 3.5, fill: "var(--tone-ok-bar)"
        }) : null,
        markers.length > 0 ? svgEl("text", {
          x: x + barWidth / 2, y: 17, "text-anchor": "middle",
          fill: t.prefix_changed ? "var(--tone-danger)" : "var(--tone-warn)",
          "font-size": "9.5", "font-weight": "600", "font-family": "var(--tone-mono)"
        }, markers.join("")) : null,
        svgEl("text", {
          x: x + barWidth / 2, y: totalHeight - 8, "text-anchor": "middle",
          fill: isSelected ? "var(--tone-ink)" : "var(--tone-ink-muted)",
          "font-weight": isSelected ? "600" : "400",
          "font-size": "10.5", "font-family": "var(--tone-mono)"
        }, String(t.index))
      );
    });

    function legendDot(color, label) {
      return el("span", { className: "legend-item" },
        el("span", { className: "legend-swatch", style: "background:" + color + ";" }),
        label
      );
    }

    return el("section", { className: "chart-section" },
      el("div", { className: "chart-header" },
        el("div", null,
          el("span", { className: "chart-title" }, hasUsage
            ? "Input Token Growth & Prefix Stability"
            : "Message Count Progression"),
          el("span", { className: "chart-sub" }, hasUsage
            ? "Click any turn bar to inspect"
            : "No model_usage trace attached · click any bar to inspect")
        ),
        el("div", { className: "legend" },
          legendDot("var(--tone-ok-bar)", "Cached Input"),
          legendDot("var(--tone-chart-uncached)", "Uncached Append"),
          legendDot("var(--tone-danger-bar)", "Prefix Break (P)"),
          el("span", { className: "legend-item", style: "font-family:var(--tone-mono);font-size:11px;" },
            "C Compact · R Re-read · E Error"
          )
        )
      ),
      el("div", { className: "chart-scroll" },
        svgEl("svg", { className: "trajectory-chart", width: width, height: totalHeight }, gridLines, bars)
      )
    );
  }

  function renderSidebar() {
    const filters = [
      ["all", "All"],
      ["prefix", "Prefix Breaks"],
      ["compaction", "Compactions"],
      ["reread", "Re-reads"],
      ["error", "Errors"],
      ["uncommitted", "Uncommitted"]
    ];
    const visibleTurns = TURNS.filter(t => matchesFilter(t, state.filter));

    return el("aside", { className: "sidebar" },
      el("div", { className: "sidebar-head" },
        el("span", { className: "sidebar-title" }, "Timeline"),
        el("span", { className: "turn-counter" },
          TURNS.length > 0 ? ("Turn " + state.selectedIndex + " / " + TURNS.length) : "0 turns"
        )
      ),
      el("div", { className: "controls-row" },
        el("button", {
          type: "button",
          disabled: state.selectedIndex <= 1,
          onclick: function () {
            if (state.selectedIndex > 1) { state.selectedIndex -= 1; render(); }
          }
        }, "← Prev"),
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
          disabled: state.selectedIndex >= TURNS.length,
          onclick: function () {
            if (state.selectedIndex < TURNS.length) { state.selectedIndex += 1; render(); }
          }
        }, "Next →")
      ),
      el("div", { className: "filter-pills" },
        filters.map(pair => {
          const count = pair[0] === "all"
            ? TURNS.length
            : TURNS.filter(t => matchesFilter(t, pair[0])).length;
          const cls = [
            state.filter === pair[0] ? "active" : "",
            count === 0 && pair[0] !== "all" ? "zero" : ""
          ].filter(Boolean).join(" ");
          return el("button", {
            type: "button",
            className: cls,
            onclick: function () {
              state.filter = pair[0];
              render();
            }
          }, pair[1] + " (" + count + ")");
        })
      ),
      el("div", { className: "turn-list" },
        visibleTurns.length === 0
          ? el("div", { className: "empty-state" }, "No turns match filter.")
          : visibleTurns.map(t => {
              const pills = [];
              if (t.status === "uncommitted_request") pills.push(badge("uncommitted", "rose"));
              if (t.prefix_changed) pills.push(badge("break: " + t.prefix_change_reason, "rose"));
              if (t.compaction_before_turn) pills.push(badge("compacted", "indigo"));
              if (turnHasDupRead(t)) pills.push(badge("re-read", "amber"));
              if (turnHasError(t)) pills.push(badge("tool-err", "rose"));
              const toolCount = (t.tool_executions || []).length;
              if (toolCount > 0) pills.push(badge(toolCount + (toolCount === 1 ? " tool" : " tools"), null));

              const tokLabel = t.usage
                ? (fmtCompact(t.usage.input_tokens) + " in")
                : ("v" + t.canonical_version_before);

              const itemCls = [
                "turn-item",
                t.index === state.selectedIndex ? "selected" : "",
                t.prefix_changed ? "has-break" : "",
                t.compaction_before_turn ? "has-compaction" : ""
              ].filter(Boolean).join(" ");

              return el("div", {
                className: itemCls,
                onclick: function () {
                  state.selectedIndex = t.index;
                  render();
                }
              },
                el("div", { className: "turn-item-top" },
                  el("span", null, "Turn #" + t.index),
                  el("span", { className: "turn-item-tok" }, tokLabel)
                ),
                pills.length > 0 ? el("div", { className: "turn-item-sub" }, pills) : null
              );
            })
      )
    );
  }

  function renderMessageCard(msg, idx, extraTags, cardClass) {
    const role = String(msg.role || "unknown");
    const roleCls = "role-" + role;
    const callsSummary = (msg.tool_calls || []).map(c => c.name + "(" + c.id + ")").join(", ");
    const fullCls = ["msg-card", roleCls, cardClass || ""].filter(Boolean).join(" ");

    return el("div", { className: fullCls },
      el("div", { className: "msg-meta" },
        el("span", { style: "color:var(--tone-ink-muted);font-weight:600;" }, "#" + idx),
        el("span", { className: "role-pill " + roleCls }, role),
        msg.tool_name ? badge("tool: " + msg.tool_name, null) : null,
        msg.is_error ? badge("error", "rose") : null,
        callsSummary ? badge("calls: " + callsSummary, "sky") : null,
        extraTags
      ),
      msg.thinking ? el("div", { className: "thinking-box" },
        el("div", { className: "thinking-label" }, "Thinking (" + fmtInt(msg.thinking.length) + " chars)"),
        collapsibleText(msg.thinking, 320)
      ) : null,
      msg.content ? collapsibleText(msg.content, 480) : null
    );
  }

  function renderSelectedTurn() {
    if (TURNS.length === 0) {
      return el("div", { className: "section-box empty-state" }, "No turns recorded in this session.");
    }
    const turn = TURNS[state.selectedIndex - 1] || TURNS[0];
    const omittedSet = new Set(turn.omitted_canonical_indices || []);
    const injectedSet = new Set(turn.injected_request_indices || []);
    const foldedSet = new Set(turn.folded_request_indices || []);
    const preservedPct = ((turn.prefix_preserved_ratio || 0) * 100).toFixed(1) + "%";
    const turnDur = fmtDuration(turn.duration_ms);
    const turnCachePct = (turn.usage && turn.usage.input_tokens > 0)
      ? (((turn.usage.cached_input_tokens || 0) / turn.usage.input_tokens) * 100).toFixed(1) + "% cached"
      : null;

    const prefixBanner = turn.prefix_changed
      ? el("div", { className: "banner banner-warn" },
          el("div", { className: "banner-main" },
            makeStatusSvg(true),
            el("span", null, "KV Prefix Broken at request message #" + turn.prefix_divergence_index + " (" + turn.prefix_change_reason + ")")
          ),
          el("div", { className: "banner-metrics" },
            el("span", null, "shared_prefix: " + turn.shared_prefix_messages),
            el("span", null, "preserved: " + preservedPct)
          )
        )
      : el("div", { className: "banner banner-ok" },
          el("div", { className: "banner-main" },
            makeStatusSvg(false),
            el("span", null, "KV Prefix Intact (" + turn.prefix_change_reason + ")")
          ),
          el("div", { className: "banner-metrics" },
            el("span", null, "shared_prefix: " + turn.shared_prefix_messages),
            el("span", null, "preserved: " + preservedPct)
          )
        );

    const compactionBox = turn.compaction_before_turn
      ? el("section", { className: "section-box" },
          el("div", { className: "section-header" },
            el("h2", { className: "section-title" }, "Durable Compaction Applied Before This Turn"),
            badge(
              "replaced " + turn.compaction_before_turn.replaced_message_count +
              " msgs at index " + turn.compaction_before_turn.replace_start,
              "indigo"
            )
          ),
          collapsibleText(turn.compaction_before_turn.summary_message.content, 520)
        )
      : null;

    const assistantSection = el("section", { className: "section-box" },
      el("div", { className: "section-header" },
        el("h2", { className: "section-title" },
          "Assistant Output & Tool Executions",
          badge(((turn.tool_executions || []).length) + " calls", null)
        ),
        el("div", { style: "display:flex;gap:6px;flex-wrap:wrap;" },
          turn.finish_reason ? badge("finish: " + turn.finish_reason, "sky") : null,
          badge("attempts: " + turn.physical_attempts, null),
          turnDur ? badge(turnDur, null) : null
        )
      ),
      turn.assistant_message
        ? renderMessageCard(turn.assistant_message, "assistant", [], "")
        : el("div", { className: "banner banner-warn" },
            el("div", { className: "banner-main" },
              makeStatusSvg(true),
              el("span", null, "No committed assistant message (request was cancelled, timed out, or failed in flight).")
            )
          ),
      (turn.tool_executions || []).length > 0
        ? el("div", { className: "tool-list" },
            (turn.tool_executions || []).map(tc => {
              const tags = [
                badge(tc.outcome, tc.is_error ? "rose" : "emerald")
              ];
              const tcDur = fmtDuration(tc.duration_ms);
              if (tcDur) tags.push(badge(tcDur, null));
              if (tc.duplicate_read) {
                tags.push(badge(tc.post_trim_duplicate_read ? "POST-TRIM RE-READ" : "DUPLICATE READ", "amber"));
              }
              if (tc.duplicate_search) tags.push(badge("DUPLICATE SEARCH", "amber"));
              if (tc.edit_failure_reason) tags.push(badge("EDIT FAIL: " + tc.edit_failure_reason, "rose"));
              if (tc.timed_out) tags.push(badge("TIMEOUT", "rose"));
              if (tc.recovered) tags.push(badge("RECOVERED", "amber"));
              if (tc.verify_accepted === true) tags.push(badge("VERIFY ACCEPTED", "emerald"));
              if (tc.verify_accepted === false) tags.push(badge("VERIFY REJECTED", "rose"));

              return el("div", { className: "tool-card" + (tc.is_error || tc.timed_out ? " tool-err" : "") },
                el("div", { className: "msg-meta" },
                  el("span", { className: "role-pill role-tool" }, tc.tool_name),
                  el("span", { style: "color:var(--tone-ink-muted);" }, tc.call_id),
                  tags
                ),
                el("div", { className: "tool-sublabel" }, "Arguments"),
                collapsibleText(JSON.stringify(tc.arguments, null, 2), 380),
                tc.result_content !== null && tc.result_content !== undefined
                  ? el("div", null,
                      el("div", { className: "tool-sublabel" }, "Result"),
                      collapsibleText(tc.result_content, 520)
                    )
                  : null
              );
            })
          )
        : null
    );

    const canonicalMessages = turn.canonical_messages || [];
    const canonicalList = [];
    for (let idx = 0; idx < canonicalMessages.length; idx++) {
      const m = canonicalMessages[idx];
      const isOmitted = omittedSet.has(idx);
      if (state.diffOnly && !isOmitted) continue;
      const tags = isOmitted ? [badge("OMITTED FROM REQUEST", "rose")] : [];
      canonicalList.push(renderMessageCard(m, idx, tags, isOmitted ? "omitted" : ""));
    }

    let requestColumnBody;
    if (!turn.recorded_request) {
      requestColumnBody = el("div", { className: "empty-state" },
        "No RecordedModelRequest snapshot attached (session_only mode)."
      );
    } else {
      const reqMessages = turn.recorded_request.messages || [];
      const renderedReq = [];
      for (let idx = 0; idx < reqMessages.length; idx++) {
        const m = reqMessages[idx];
        const isInjected = injectedSet.has(idx);
        const isFolded = foldedSet.has(idx);
        const isDivergence = turn.prefix_changed && turn.prefix_divergence_index === idx;
        if (state.diffOnly && !isInjected && !isFolded && !isDivergence) continue;
        const tags = [];
        if (isInjected) tags.push(badge("INJECTED", "amber"));
        if (isFolded) tags.push(badge("FOLDED", "indigo"));
        if (isDivergence) tags.push(badge("PREFIX DIVERGENCE", "rose"));
        const cls = [
          isInjected ? "injected" : "",
          isFolded ? "folded" : "",
          isDivergence ? "diverged" : ""
        ].filter(Boolean).join(" ");
        renderedReq.push(renderMessageCard(m, idx, tags, cls));
      }
      requestColumnBody = renderedReq.length > 0
        ? renderedReq
        : el("div", { className: "empty-state" }, "No differing messages in Recorded Model Request.");
    }

    const diffSection = el("section", { className: "section-box" },
      el("div", { className: "section-header" },
        el("h2", { className: "section-title" }, "Context Projection Diff"),
        el("div", { style: "display:flex;gap:8px;flex-wrap:wrap;align-items:center;" },
          badge("omitted: " + turn.omitted_history_count, turn.omitted_history_count > 0 ? "rose" : null),
          badge("injected: " + turn.injected_messages_count, turn.injected_messages_count > 0 ? "amber" : null),
          (turn.folded_message_count || 0) > 0 ? badge("folded: " + turn.folded_message_count, "indigo") : null,
          el("label", { className: "switch-label", style: "padding:3px 10px;font-size:11.5px;" },
            el("input", {
              type: "checkbox",
              checked: state.diffOnly,
              onchange: function (e) {
                state.diffOnly = Boolean(e.target.checked);
                render();
              }
            }),
            "Diffs only"
          )
        )
      ),
      el("div", { className: "diff-columns" },
        el("div", { className: "col-box" },
          el("div", { className: "col-header" },
            el("span", null, "Canonical Session History"),
            el("span", { style: "color:var(--tone-ink-muted);font-weight:500;" },
              "v" + turn.canonical_version_before + " · " + canonicalMessages.length + " msgs"
            )
          ),
          canonicalList.length > 0
            ? canonicalList
            : el("div", { className: "empty-state" }, "No omitted messages in Canonical History.")
        ),
        el("div", { className: "col-box" },
          el("div", { className: "col-header" },
            el("span", null, "Recorded Model Request"),
            el("span", { style: "color:var(--tone-ink-muted);font-weight:500;" },
              turn.recorded_request ? ((turn.recorded_request.messages || []).length + " msgs") : "unavailable"
            )
          ),
          requestColumnBody
        )
      )
    );

    const tabs = [
      ["all", "All Sections"],
      ["assistant", "Assistant & Tools"],
      ["diff", "Context Diff"]
    ];

    return el("main", { className: "main-stage" },
      el("section", { className: "section-box" },
        el("div", { className: "section-header" },
          el("div", null,
            el("h2", { className: "section-title" },
              "Turn #" + turn.index,
              badge("req #" + turn.request_number, null),
              badge(turn.status, turn.status === "committed" ? "emerald" : "amber")
            ),
            el("div", { className: "section-meta-ids" },
              "run: " + (turn.run_id || "n/a") +
              " · turn_id: " + (turn.turn_id || "n/a") +
              " · request_id: " + (turn.request_id || "n/a")
            )
          ),
          el("div", { style: "display:flex;gap:6px;flex-wrap:wrap;align-items:center;" },
            turn.usage ? badge("in " + fmtInt(turn.usage.input_tokens) + " · out " + fmtInt(turn.usage.output_tokens), "sky") : null,
            turnCachePct ? badge(turnCachePct, (turn.usage.cached_input_tokens || 0) > 0 ? "emerald" : null) : null,
            turnDur ? badge(turnDur, null) : null
          )
        ),
        prefixBanner,
        el("div", { className: "tabs-bar", style: "margin-top:14px;" },
          el("div", { className: "segmented" },
            tabs.map(pair => el("button", {
              type: "button",
              className: state.viewTab === pair[0] ? "active" : "",
              onclick: function () {
                state.viewTab = pair[0];
                render();
              }
            }, pair[1]))
          )
        )
      ),
      compactionBox,
      (state.viewTab === "all" || state.viewTab === "assistant") ? assistantSection : null,
      (state.viewTab === "all" || state.viewTab === "diff") ? diffSection : null
    );
  }

  function render() {
    const root = document.getElementById("app");
    root.textContent = "";
    root.appendChild(renderHeader());
    const chart = renderSvgChart();
    root.appendChild(el("div", { className: "page-shell" },
      renderCards(),
      chart,
      el("div", { className: "workspace" },
        renderSidebar(),
        renderSelectedTurn()
      )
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
