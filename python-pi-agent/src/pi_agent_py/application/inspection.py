"""Read-only multi-topology trajectory loading, text summaries, and offline HTML rendering."""

from __future__ import annotations

from functools import lru_cache
import html
from importlib.resources import files as resources_files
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


@lru_cache(maxsize=1)
def _load_html_template() -> str:
    return (
        resources_files("pi_agent_py.application")
        .joinpath("assets/inspection_report.html")
        .read_text(encoding="utf-8")
    )


def render_inspection_html(
    loaded: LoadedTrajectoryInspection,
    *,
    title: str | None = None,
) -> str:
    """Render a self-contained, zero-network, XSS-hardened HTML time-travel report."""
    page_title = title or f"Trajectory Inspector - {loaded.source_label}"
    return render_inspection_payload(loaded.to_dict(), title=page_title)


def render_inspection_payload(payload: Mapping[str, JSONValue], *, title: str) -> str:
    """Render an already redacted and serialized offline projection."""
    escaped_title = html.escape(title, quote=True)
    safe_json = _escape_json_for_html_script(payload)
    replacements = {
        "__PAGE_TITLE__": escaped_title,
        "__SAFE_JSON_PAYLOAD__": safe_json,
    }
    return re.sub(
        r"__PAGE_TITLE__|__SAFE_JSON_PAYLOAD__",
        lambda match: replacements[match.group(0)],
        _load_html_template(),
    )
