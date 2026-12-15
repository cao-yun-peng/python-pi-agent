"""Read-only comparison of saved batch arms across models or variants, with failure taxonomy."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from .batch import BatchSummary, analyze_batch, output_lock, read_record

_SCHEMA_VERSION = 2
_USAGE_KEYS = ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")
_MISSING = object()

Attribution = Literal[
    "success", "model", "policy", "harness", "external", "operator", "pending",
]

_COMPACTION_ERRORS: Final = frozenset({
    "CompactionError", "CompactionPolicyError", "CompactionNotNeededError",
})
_ENVIRONMENT_ERRORS: Final = frozenset({
    "TaskEnvironmentLostError", "SandboxUnavailableError", "SandboxError", "SandboxTimeoutError",
})
_PENDING_EXECUTION: Final = frozenset({"not_started", "preflight", "running"})
_HARNESS_VALID: Final = frozenset({"success", "model", "policy"})


@dataclass(frozen=True, slots=True)
class OutcomeClassification:
    """Deterministic failure category plus who is accountable for the outcome."""

    category: str
    attribution: Attribution
    detail: str | None

    @property
    def is_harness_valid(self) -> bool:
        return self.attribution in _HARNESS_VALID

    def record(self) -> dict[str, object]:
        return {"category": self.category, "attribution": self.attribution, "detail": self.detail}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def classify_outcome(row: dict[str, object]) -> OutcomeClassification:
    """Classify one saved batch row into a stable category and attribution."""
    execution = _text(row.get("execution_status")) or _text(row.get("status")) or "not_started"
    grade = _text(row.get("grade_status")) or "not_started"
    error_type = _text(row.get("error_type"))
    resolved = row.get("resolved")
    detail = error_type or execution

    if resolved is True:
        return OutcomeClassification("resolved", "success", error_type)
    if grade == "preflight_failed":
        return OutcomeClassification("gold_preflight_failed", "harness", grade)
    if grade == "grader_error":
        grader_error_type = _text(row.get("grade_error_type"))
        return OutcomeClassification("grader_failure", "harness", grader_error_type or error_type or grade)
    if execution in {"cancelled", "interrupted"}:
        return OutcomeClassification("interrupted", "operator", execution)
    if execution == "budget_exhausted":
        return OutcomeClassification("budget_exhausted", "policy", execution)
    if execution == "request_limit":
        return OutcomeClassification("request_limit", "policy", error_type or execution)
    if execution == "timeout":
        return OutcomeClassification("wall_clock_timeout", "policy", execution)
    if error_type == "ContextBudgetExceededError":
        return OutcomeClassification("context_budget_exceeded", "policy", error_type)
    if error_type in _COMPACTION_ERRORS:
        return OutcomeClassification("compaction_failure", "harness", error_type)
    if error_type is not None and error_type.startswith("Provider"):
        return OutcomeClassification("provider_failure", "external", error_type)
    if execution in {"environment_lost", "environment_failed"} or error_type in _ENVIRONMENT_ERRORS:
        return OutcomeClassification("environment_failure", "harness", detail)
    if execution == "infrastructure_error":
        return OutcomeClassification("infrastructure_failure", "harness", detail)
    if execution == "runtime_error":
        return OutcomeClassification("runtime_failure", "harness", detail)
    if grade == "empty_patch":
        return OutcomeClassification("empty_patch", "model", grade)
    if grade == "no_prediction":
        return OutcomeClassification("missing_prediction", "harness", grade)
    if execution in _PENDING_EXECUTION:
        return OutcomeClassification("not_executed", "pending", execution)
    if resolved is False:
        return OutcomeClassification("wrong_patch", "model", grade)
    if execution == "completed":
        return OutcomeClassification("not_graded", "pending", execution)
    return OutcomeClassification("unknown", "harness", detail)


@dataclass(frozen=True, slots=True)
class _Arm:
    label: str
    path: Path
    identity: dict[str, object]
    target: dict[str, object] | None
    variant: dict[str, object] | None
    summary: BatchSummary
    outcomes: dict[str, OutcomeClassification]

    @property
    def rows(self) -> dict[str, dict[str, object]]:
        return self.summary["rows"]


def _optional_dict(value: object) -> dict[str, object] | None:
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return value
    return None


def _load_arm(label: str, path: str | Path) -> _Arm:
    output = Path(path)
    if not (output / "batch.json").is_file() or not (output / "state.json").is_file():
        raise ValueError(f"arm {label!r}: batch.json and state.json are required")
    with output_lock(output):
        manifest = read_record(output / "batch.json")
        state = read_record(output / "state.json")
        summary = analyze_batch(manifest, state)
    identity = _optional_dict(manifest.get("identity")) or {}
    return _Arm(
        label=label,
        path=output.resolve(),
        identity=identity,
        target=_optional_dict(identity.get("target")),
        variant=_optional_dict(identity.get("variant")),
        summary=summary,
        outcomes={instance: classify_outcome(row) for instance, row in summary["rows"].items()},
    )


def _identity_diff(left: dict[str, object], right: dict[str, object]) -> list[str]:
    return sorted(
        key for key in (set(left) | set(right)) - {"tasks"}
        if left.get(key, _MISSING) != right.get(key, _MISSING)
    )


def _task_identity(identity: dict[str, object]) -> dict[str, dict[str, object]]:
    raw_tasks = identity.get("tasks")
    if not isinstance(raw_tasks, list) or any(not isinstance(task, dict) for task in raw_tasks):
        raise ValueError("batch identity must contain task records")
    tasks = {
        task["instance_id"]: task
        for task in raw_tasks
        if isinstance(task.get("instance_id"), str)
    }
    if len(tasks) != len(raw_tasks):
        raise ValueError("batch identity contains invalid or duplicate task records")
    return tasks


def _int_value(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _usage(row: dict[str, object]) -> dict[str, int]:
    usage = row.get("reported_usage")
    if not isinstance(usage, dict):
        return {key: 0 for key in _USAGE_KEYS}
    return {key: _int_value(usage.get(key)) for key in _USAGE_KEYS}


def _self_verified(row: dict[str, object]) -> bool:
    verification = row.get("verification")
    return isinstance(verification, dict) and verification.get("current_patch_verified") is True


def _harness_valid_fraction(arm: _Arm) -> float:
    valid = sum(outcome.is_harness_valid for outcome in arm.outcomes.values())
    resolved = sum(row.get("resolved") is True for row in arm.rows.values())
    return resolved / valid if valid else 0.0


def _arm_record(arm: _Arm) -> dict[str, object]:
    rows = arm.rows
    valid = sum(outcome.is_harness_valid for outcome in arm.outcomes.values())
    failed = {k: v for k, v in arm.outcomes.items() if v.category != "resolved"}
    return {
        "label": arm.label,
        "path": str(arm.path),
        "target": arm.target,
        "variant": arm.variant,
        "variant_name": None if arm.variant is None else arm.variant.get("name"),
        "selected_instances": arm.summary["selected_instances"],
        "resolved_instances": arm.summary["resolved_instances"],
        "resolved_fraction": arm.summary["resolved_fraction"],
        "harness_valid_instances": valid,
        "harness_valid_resolved_fraction": _harness_valid_fraction(arm),
        "self_verified_instances": sum(_self_verified(row) for row in rows.values()),
        "execution_counts": arm.summary["execution_counts"],
        "grade_counts": arm.summary["grade_counts"],
        "category_counts": dict(Counter(o.category for o in arm.outcomes.values())),
        "failure_counts": dict(Counter(o.category for o in failed.values())),
        "attribution_counts": dict(Counter(o.attribution for o in arm.outcomes.values())),
        "reported_usage": arm.summary["reported_usage"],
        "consumed_requests": sum(_int_value(row.get("consumed_requests")) for row in rows.values()),
    }


def _delta(base: _Arm, arm: _Arm) -> dict[str, object]:
    ids = list(base.rows)
    gained = [
        i for i in ids if arm.rows[i].get("resolved") is True and base.rows[i].get("resolved") is not True
    ]
    lost = [
        i for i in ids if base.rows[i].get("resolved") is True and arm.rows[i].get("resolved") is not True
    ]
    transitions = Counter(
        (base.outcomes[i].category, arm.outcomes[i].category)
        for i in ids
        if base.outcomes[i].category != arm.outcomes[i].category
    )
    return {
        "resolved_delta": arm.summary["resolved_instances"] - base.summary["resolved_instances"],
        "resolved_fraction_delta": arm.summary["resolved_fraction"] - base.summary["resolved_fraction"],
        "harness_valid_resolved_fraction_delta": _harness_valid_fraction(arm) - _harness_valid_fraction(base),
        "reported_usage_delta": {
            key: arm.summary["reported_usage"].get(key, 0) - base.summary["reported_usage"].get(key, 0)
            for key in _USAGE_KEYS
        },
        "gained_instance_ids": gained,
        "lost_instance_ids": lost,
        "category_transitions": [
            {"from": src, "to": dst, "count": count}
            for (src, dst), count in sorted(transitions.items(), key=lambda x: (-x[1], x[0][0], x[0][1]))
        ],
    }


def compare_batches(
    arms: Sequence[tuple[str, str | Path]], *, baseline: str | None = None
) -> dict[str, object]:
    """Compare stored batch arms across models or variants. Only requires identical task sets."""
    if not arms:
        raise ValueError("compare requires at least one arm")
    labels = [label for label, _ in arms]
    if any(not label.strip() for label in labels) or len(labels) != len(set(labels)):
        raise ValueError("arm labels must be nonempty and unique")
    loaded = [_load_arm(label, path) for label, path in arms]
    first = loaded[0]
    first_ids = set(first.rows)
    first_tasks = _task_identity(first.identity)
    if set(first_tasks) != first_ids:
        raise ValueError("batch identity does not match selected task ids")
    for arm in loaded[1:]:
        arm_ids = set(arm.rows)
        if arm_ids != first_ids:
            raise ValueError(
                f"arms cover different tasks; {arm.label!r} missing "
                f"{sorted(first_ids - arm_ids)} and adding {sorted(arm_ids - first_ids)}"
            )
        if _task_identity(arm.identity) != first_tasks:
            raise ValueError(f"arms use different task data; {arm.label!r} does not match {first.label!r}")
        if arm.identity.get("grading_data_sha256") != first.identity.get("grading_data_sha256"):
            raise ValueError(f"arms use different grading data; {arm.label!r} does not match {first.label!r}")
    if baseline is None:
        baseline = first.label
    if baseline not in labels:
        raise ValueError(f"baseline arm {baseline!r} is not present")
    base = next(arm for arm in loaded if arm.label == baseline)
    instance_ids = list(base.rows)

    return {
        "schema_version": _SCHEMA_VERSION,
        "baseline": baseline,
        "task_count": len(instance_ids),
        "identity_differences": {
            arm.label: _identity_diff(base.identity, arm.identity)
            for arm in loaded
            if arm.label != baseline
        },
        "arms": {arm.label: _arm_record(arm) for arm in loaded},
        "deltas": {arm.label: _delta(base, arm) for arm in loaded if arm.label != baseline},
        "instances": [
            {
                "instance_id": iid,
                "baseline_category": base.outcomes[iid].category,
                "arms": {
                    arm.label: {
                        **arm.outcomes[iid].record(),
                        "resolved": arm.rows[iid].get("resolved")
                        if isinstance(arm.rows[iid].get("resolved"), bool)
                        else None,
                        "execution_status": _text(arm.rows[iid].get("execution_status")),
                        "grade_status": _text(arm.rows[iid].get("grade_status")),
                        "self_verified": _self_verified(arm.rows[iid]),
                        "reported_usage": _usage(arm.rows[iid]),
                    }
                    for arm in loaded
                },
            }
            for iid in instance_ids
        ],
    }
