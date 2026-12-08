"""Deterministic failure categories for persisted evaluation rows.

The classifier reads only saved batch/case fields; it never calls a model or
inspects a live container. Precedence is intentional:

1. official ``resolved`` success;
2. gold-control and grader failures;
3. lifecycle interruption;
4. explicit budget stops;
5. context, compaction, provider and environment errors;
6. missing, empty or wrong patches;
7. pending/unknown states.

Attribution separates the arm's own budget behaviour from evidence that never
reached a fair model comparison. ``harness_valid`` therefore keeps ``policy``
stops in the denominator while excluding harness, external, operator and
pending rows from the secondary diagnostic fraction.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

Attribution = Literal[
    "success", "model", "policy", "harness", "external", "operator", "pending",
]

_COMPACTION_ERRORS: Final = frozenset({
    "CompactionError", "CompactionPolicyError", "CompactionNotNeededError",
})
_ENVIRONMENT_ERRORS: Final = frozenset({
    "TaskEnvironmentLostError", "SandboxUnavailableError", "SandboxError",
    "SandboxTimeoutError",
})
_PENDING_EXECUTION: Final = frozenset({"not_started", "preflight", "running"})
_HARNESS_VALID: Final = frozenset({"success", "model", "policy"})


@dataclass(frozen=True, slots=True)
class OutcomeClassification:
    """One stable category plus who is accountable for the outcome."""

    category: str
    attribution: Attribution
    detail: str | None

    @property
    def is_harness_valid(self) -> bool:
        return self.attribution in _HARNESS_VALID

    def record(self) -> dict[str, object]:
        return {
            "category": self.category,
            "attribution": self.attribution,
            "detail": self.detail,
        }


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _result(
    category: str, attribution: Attribution, detail: str | None,
) -> OutcomeClassification:
    return OutcomeClassification(category, attribution, detail)


def classify_outcome(row: dict[str, object]) -> OutcomeClassification:
    execution = _text(row.get("execution_status")) or _text(row.get("status")) or "not_started"
    grade = _text(row.get("grade_status")) or "not_started"
    error_type = _text(row.get("error_type"))
    resolved = row.get("resolved")
    detail = error_type or execution

    if resolved is True:
        return _result("resolved", "success", error_type)
    if grade == "preflight_failed":
        return _result("gold_preflight_failed", "harness", grade)
    if grade == "grader_error":
        grader_error_type = _text(row.get("grade_error_type"))
        return _result("grader_failure", "harness", grader_error_type or error_type or grade)
    if execution in {"cancelled", "interrupted"}:
        return _result("interrupted", "operator", execution)
    if execution == "budget_exhausted":
        return _result("budget_exhausted", "policy", execution)
    if execution == "request_limit":
        return _result("request_limit", "policy", error_type or execution)
    if execution == "timeout":
        return _result("wall_clock_timeout", "policy", execution)
    if error_type == "ContextBudgetExceededError":
        return _result("context_budget_exceeded", "policy", error_type)
    if error_type in _COMPACTION_ERRORS:
        return _result("compaction_failure", "harness", error_type)
    if error_type is not None and error_type.startswith("Provider"):
        return _result("provider_failure", "external", error_type)
    if execution == "environment_lost" or error_type in _ENVIRONMENT_ERRORS:
        return _result("environment_failure", "harness", detail)
    if execution == "environment_failed":
        return _result("environment_failure", "harness", detail)
    if execution == "infrastructure_error":
        return _result("infrastructure_failure", "harness", detail)
    if execution == "runtime_error":
        return _result("runtime_failure", "harness", detail)
    if grade == "empty_patch":
        return _result("empty_patch", "model", grade)
    if grade == "no_prediction":
        return _result("missing_prediction", "harness", grade)
    if execution in _PENDING_EXECUTION:
        return _result("not_executed", "pending", execution)
    if resolved is False:
        return _result("wrong_patch", "model", grade)
    if execution == "completed":
        return _result("not_graded", "pending", execution)
    return _result("unknown", "harness", detail)
