"""Read-only comparison of saved batch arms; never calls a model.

Arms must cover the same tasks and share every identity field except
``variant``. The fixed-denominator resolved fraction stays the primary metric;
``harness_valid_resolved_fraction`` is a secondary diagnostic that excludes
rows attributable to harness, external, operator or pending states.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .batch import BatchSummary, analyze_batch
from .cases import output_lock, read_record
from .taxonomy import OutcomeClassification, classify_outcome

_SCHEMA_VERSION = 1
_USAGE_KEYS = ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")
_MISSING = object()


@dataclass(frozen=True, slots=True)
class _Arm:
    label: str
    path: Path
    comparable_identity: dict[str, object]
    variant: dict[str, object] | None
    summary: BatchSummary
    outcomes: dict[str, OutcomeClassification]

    @property
    def rows(self) -> dict[str, dict[str, object]]:
        return self.summary["rows"]

    @property
    def identity_sha256(self) -> str:
        encoded = json.dumps(self.comparable_identity, sort_keys=True).encode()
        return hashlib.sha256(encoded).hexdigest()


def _string_dict(value: object, label: str, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"arm {label!r}: invalid {field}")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ValueError(f"arm {label!r}: invalid {field} keys")
        result[key] = item
    return result


def _load_arm(label: str, path: str | Path) -> _Arm:
    output = Path(path)
    if not (output / "batch.json").is_file() or not (output / "state.json").is_file():
        raise ValueError(f"arm {label!r}: batch.json and state.json are required")
    with output_lock(output):
        manifest = read_record(output / "batch.json")
        state = read_record(output / "state.json")
        summary = analyze_batch(manifest, state)
    identity = _string_dict(manifest.get("identity"), label, "batch identity")
    variant_value = identity.get("variant")
    variant = None if variant_value is None else _string_dict(variant_value, label, "variant")
    comparable = {key: value for key, value in identity.items() if key != "variant"}
    outcomes = {
        instance: classify_outcome(row) for instance, row in summary["rows"].items()
    }
    return _Arm(label, output.resolve(), comparable, variant, summary, outcomes)


def _identity_diff(left: dict[str, object], right: dict[str, object]) -> list[str]:
    keys = set(left) | set(right)
    return sorted(
        key for key in keys
        if left.get(key, _MISSING) != right.get(key, _MISSING)
    )


def _int_value(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return 0


def _float_value(value: object) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _usage(row: dict[str, object]) -> dict[str, int]:
    usage = row.get("reported_usage")
    if not isinstance(usage, dict):
        return {key: 0 for key in _USAGE_KEYS}
    return {key: _int_value(usage.get(key)) for key in _USAGE_KEYS}


def _optional_float(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _diagnostics(row: dict[str, object]) -> dict[str, object] | None:
    value = row.get("trajectory_diagnostics")
    if not isinstance(value, dict):
        return None
    prefix = value.get("prefix_breaks_by_reason")
    prefix_counts = {
        key: _int_value(count) for key, count in prefix.items()
        if isinstance(prefix, dict) and isinstance(key, str)
    } if isinstance(prefix, dict) else {}
    recomputed = value.get("prefix_break_recomputed_tokens_by_reason")
    recomputed_by_reason = {
        key: _int_value(count) for key, count in recomputed.items()
        if isinstance(recomputed, dict) and isinstance(key, str)
    } if isinstance(recomputed, dict) else {}
    return {
        "input_tokens": _int_value(value.get("input_tokens")),
        "cached_input_tokens": _int_value(value.get("cached_input_tokens")),
        "prefix_breaks_by_reason": prefix_counts,
        "prefix_break_recomputed_input_tokens": _int_value(
            value.get("prefix_break_recomputed_input_tokens")
        ),
        "prefix_break_recomputed_tokens_by_reason": recomputed_by_reason,
        "conservative_cost": _optional_float(value.get("conservative_cost")),
        "cache_aware_cost": _optional_float(value.get("cache_aware_cost")),
        "post_trim_duplicate_read_count": _int_value(value.get("post_trim_duplicate_read_count")),
    }


def _arm_diagnostics(arm: _Arm) -> dict[str, object] | None:
    records = [record for row in arm.rows.values() if (record := _diagnostics(row)) is not None]
    if not records:
        return None
    usage = [_usage(row) for row in arm.rows.values()]
    input_tokens = sum(record["input_tokens"] for record in usage)
    cached_tokens = sum(record["cached_input_tokens"] for record in usage)
    prefix_counts: Counter[str] = Counter()
    recomputed_by_reason: Counter[str] = Counter()
    conservative_costs: list[float] = []
    cache_aware_costs: list[float] = []
    for record in records:
        prefix = record.get("prefix_breaks_by_reason")
        if isinstance(prefix, dict):
            prefix_counts.update({key: _int_value(value) for key, value in prefix.items()})
        recomputed = record.get("prefix_break_recomputed_tokens_by_reason")
        if isinstance(recomputed, dict):
            recomputed_by_reason.update({key: _int_value(value) for key, value in recomputed.items()})
        if (cons := _optional_float(record.get("conservative_cost"))) is not None:
            conservative_costs.append(cons)
        if (real := _optional_float(record.get("cache_aware_cost"))) is not None:
            cache_aware_costs.append(real)
    return {
        "inspected_instances": len(records),
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "inspector_cached_input_tokens": sum(
            _int_value(record.get("cached_input_tokens")) for record in records
        ),
        "cache_hit_ratio": round(cached_tokens / input_tokens, 6) if input_tokens else 0.0,
        "prefix_breaks_by_reason": dict(prefix_counts),
        "prefix_break_recomputed_input_tokens": sum(
            _int_value(record.get("prefix_break_recomputed_input_tokens")) for record in records
        ),
        "prefix_break_recomputed_tokens_by_reason": dict(recomputed_by_reason),
        "conservative_cost": round(sum(conservative_costs), 6) if conservative_costs else None,
        "cache_aware_cost": round(sum(cache_aware_costs), 6) if cache_aware_costs else None,
        "post_trim_duplicate_read_count": sum(
            _int_value(record.get("post_trim_duplicate_read_count")) for record in records
        ),
    }


def _self_verified(row: dict[str, object]) -> bool:
    verification = row.get("verification")
    return isinstance(verification, dict) and verification.get(
        "current_patch_verified"
    ) is True


def _category_counts(
    outcomes: dict[str, OutcomeClassification],
) -> dict[str, int]:
    return dict(Counter(outcome.category for outcome in outcomes.values()))


def _harness_valid_fraction(arm: _Arm) -> float:
    valid = sum(outcome.is_harness_valid for outcome in arm.outcomes.values())
    resolved = sum(row.get("resolved") is True for row in arm.rows.values())
    return resolved / valid if valid else 0.0


def _arm_record(arm: _Arm) -> dict[str, object]:
    rows = arm.rows
    valid = sum(outcome.is_harness_valid for outcome in arm.outcomes.values())
    failed = {
        instance: outcome for instance, outcome in arm.outcomes.items()
        if outcome.category != "resolved"
    }
    return {
        "label": arm.label,
        "path": str(arm.path),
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
        "category_counts": _category_counts(arm.outcomes),
        "failure_counts": _category_counts(failed),
        "attribution_counts": dict(
            Counter(outcome.attribution for outcome in arm.outcomes.values())
        ),
        "reported_usage": arm.summary["reported_usage"],
        "trajectory_diagnostics": _arm_diagnostics(arm),
        "consumed_requests": sum(
            _int_value(row.get("consumed_requests")) for row in rows.values()
        ),
    }


def _arm_payload(arm: _Arm, instance_id: str) -> dict[str, object]:
    row = arm.rows[instance_id]
    resolved_value = row.get("resolved")
    resolved = resolved_value if isinstance(resolved_value, bool) else None
    return {
        **arm.outcomes[instance_id].record(),
        "resolved": resolved,
        "execution_status": _text(row.get("execution_status")) or _text(row.get("status")),
        "grade_status": _text(row.get("grade_status")),
        "self_verified": _self_verified(row),
        "reported_usage": _usage(row),
        "trajectory_diagnostics": _diagnostics(row),
    }


def _instance_record(
    instance_id: str, arms: Sequence[_Arm], baseline: _Arm,
) -> dict[str, object]:
    return {
        "instance_id": instance_id,
        "baseline_category": baseline.outcomes[instance_id].category,
        "arms": {arm.label: _arm_payload(arm, instance_id) for arm in arms},
    }


def _delta(base: _Arm, arm: _Arm) -> dict[str, object]:
    ids = list(base.rows)
    gained = [
        instance for instance in ids
        if arm.rows[instance].get("resolved") is True
        and base.rows[instance].get("resolved") is not True
    ]
    lost = [
        instance for instance in ids
        if base.rows[instance].get("resolved") is True
        and arm.rows[instance].get("resolved") is not True
    ]
    transitions = Counter(
        (base.outcomes[instance].category, arm.outcomes[instance].category)
        for instance in ids
        if base.outcomes[instance].category != arm.outcomes[instance].category
    )
    usage_delta = {
        key: arm.summary["reported_usage"].get(key, 0)
        - base.summary["reported_usage"].get(key, 0)
        for key in _USAGE_KEYS
    }
    base_diagnostics = _arm_diagnostics(base)
    arm_diagnostics = _arm_diagnostics(arm)
    diagnostics_delta: dict[str, object] | None = None
    if base_diagnostics is not None and arm_diagnostics is not None:
        base_prefix = base_diagnostics["prefix_breaks_by_reason"]
        arm_prefix = arm_diagnostics["prefix_breaks_by_reason"]
        assert isinstance(base_prefix, dict) and isinstance(arm_prefix, dict)
        base_recomputed = base_diagnostics["prefix_break_recomputed_tokens_by_reason"]
        arm_recomputed = arm_diagnostics["prefix_break_recomputed_tokens_by_reason"]
        assert isinstance(base_recomputed, dict) and isinstance(arm_recomputed, dict)
        base_cons = _optional_float(base_diagnostics.get("conservative_cost"))
        arm_cons = _optional_float(arm_diagnostics.get("conservative_cost"))
        base_real = _optional_float(base_diagnostics.get("cache_aware_cost"))
        arm_real = _optional_float(arm_diagnostics.get("cache_aware_cost"))
        diagnostics_delta = {
            "cached_input_tokens": (
                _int_value(arm_diagnostics["cached_input_tokens"])
                - _int_value(base_diagnostics["cached_input_tokens"])
            ),
            "cache_hit_ratio": round(
                _float_value(arm_diagnostics["cache_hit_ratio"])
                - _float_value(base_diagnostics["cache_hit_ratio"]), 6,
            ),
            "post_trim_duplicate_read_count": (
                _int_value(arm_diagnostics["post_trim_duplicate_read_count"])
                - _int_value(base_diagnostics["post_trim_duplicate_read_count"])
            ),
            "prefix_breaks_by_reason": {
                reason: _int_value(arm_prefix.get(reason)) - _int_value(base_prefix.get(reason))
                for reason in sorted(set(base_prefix) | set(arm_prefix))
            },
            "prefix_break_recomputed_input_tokens": (
                _int_value(arm_diagnostics["prefix_break_recomputed_input_tokens"])
                - _int_value(base_diagnostics["prefix_break_recomputed_input_tokens"])
            ),
            "prefix_break_recomputed_tokens_by_reason": {
                reason: _int_value(arm_recomputed.get(reason)) - _int_value(base_recomputed.get(reason))
                for reason in sorted(set(base_recomputed) | set(arm_recomputed))
            },
            "conservative_cost": (
                round(arm_cons - base_cons, 6)
                if base_cons is not None and arm_cons is not None
                else None
            ),
            "cache_aware_cost": (
                round(arm_real - base_real, 6)
                if base_real is not None and arm_real is not None
                else None
            ),
        }
    return {
        "resolved_delta": (
            arm.summary["resolved_instances"] - base.summary["resolved_instances"]
        ),
        "resolved_fraction_delta": (
            arm.summary["resolved_fraction"] - base.summary["resolved_fraction"]
        ),
        "harness_valid_resolved_fraction_delta": (
            _harness_valid_fraction(arm) - _harness_valid_fraction(base)
        ),
        "reported_usage_delta": usage_delta,
        "trajectory_diagnostics_delta": diagnostics_delta,
        "gained_instance_ids": gained,
        "lost_instance_ids": lost,
        "category_transitions": [
            {"from": source, "to": target, "count": count}
            for (source, target), count in sorted(
                transitions.items(),
                key=lambda item: (-item[1], item[0][0], item[0][1]),
            )
        ],
    }


def compare_batches(
    arms: Sequence[tuple[str, str | Path]], *, baseline: str | None = None,
) -> dict[str, object]:
    """Compare stored arms without provider, Docker, network or evidence mutation."""
    if not arms:
        raise ValueError("compare requires at least one arm")
    labels = [label for label, _ in arms]
    if any(not label.strip() for label in labels):
        raise ValueError("arm labels must be non-empty")
    if len(labels) != len(set(labels)):
        raise ValueError("arm labels must be unique")
    loaded = [_load_arm(label, path) for label, path in arms]
    first = loaded[0]
    first_ids = set(first.rows)
    for arm in loaded[1:]:
        arm_ids = set(arm.rows)
        if arm_ids != first_ids:
            raise ValueError(
                f"arms cover different tasks; {arm.label!r} missing "
                f"{sorted(first_ids - arm_ids)} and adding {sorted(arm_ids - first_ids)}"
            )
        differing = _identity_diff(first.comparable_identity, arm.comparable_identity)
        if differing:
            raise ValueError(
                "arms are not comparable; identity differs in: " + ", ".join(differing)
            )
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
        "identity_sha256": first.identity_sha256,
        "arms": {arm.label: _arm_record(arm) for arm in loaded},
        "deltas": {
            arm.label: _delta(base, arm) for arm in loaded if arm.label != baseline
        },
        "instances": [
            _instance_record(instance_id, loaded, base)
            for instance_id in instance_ids
        ],
    }
