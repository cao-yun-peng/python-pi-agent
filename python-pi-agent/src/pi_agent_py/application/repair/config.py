"""Strict repair input. Only application-owned profiles select executable tests."""

from pathlib import Path
from types import MappingProxyType

from ..configuration import _load_yaml_mapping
from .contracts import PARSER_V1, RepairTicket, safe_path

PROFILES = MappingProxyType({PARSER_V1.name: PARSER_V1})
PARSER_BASE = "8c089b8fd6c667b8a94aa50ab9054664cd2d7a2f"


def _fields(value: object, allowed: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or not set(value) <= allowed:
        raise ValueError("unknown field or invalid mapping in repair ticket")
    return dict(value)


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("expected nonempty text")
    return value


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("expected nonempty list")
    return tuple(_text(item) for item in value)


def _paths(value: object) -> tuple[str, ...]:
    paths = tuple(p.removesuffix("/") for p in _strings(value))
    if any(not safe_path(p) or p.startswith("~") for p in paths) or len(
        set(paths)
    ) != len(paths):
        raise ValueError("expected unique relative paths")
    return paths


def _limit(value: object, low: int) -> int:
    if type(value) is not int or value < low:
        raise ValueError("invalid repair budget or schema version")
    return value


def load_repair_ticket(path: Path) -> RepairTicket:
    data = _fields(
        _load_yaml_mapping(path),
        {
            "schema_version",
            "ticket_id",
            "problem",
            "base_commit",
            "criteria",
            "allowed_paths",
            "protected_paths",
            "budget",
            "acceptance",
        },
    )
    if _limit(data.get("schema_version"), 1) != 1:
        raise ValueError("unsupported schema_version")
    acceptance = _fields(data.get("acceptance"), {"profile"})
    profile = _text(acceptance.get("profile"))
    if profile not in PROFILES:
        raise ValueError("unknown acceptance profile")
    limits = _fields(
        data.get("budget", {}),
        {"max_model_requests", "max_rework_rounds", "timeout_seconds"},
    )
    ticket = RepairTicket(
        _text(data.get("ticket_id")),
        _text(data.get("problem")),
        _text(data.get("base_commit")),
        _strings(data.get("criteria")),
        allowed_paths=_paths(data.get("allowed_paths")),
        protected_paths=_paths(data.get("protected_paths")),
        acceptance_profile=profile,
        max_model_requests=_limit(limits.get("max_model_requests", 30), 1),
        max_rework_rounds=_limit(limits.get("max_rework_rounds", 2), 0),
        timeout_seconds=_limit(limits.get("timeout_seconds", 600), 1),
    )
    if (
        ticket.base_commit != PARSER_BASE
        or not set(ticket.allowed_paths) <= {"src", "src/parser.py"}
        or "tests" not in ticket.protected_paths
        or any(p in {"src", "src/parser.py"} for p in ticket.protected_paths)
    ):
        raise ValueError("base or path scope conflicts with parser-v1")
    return ticket
