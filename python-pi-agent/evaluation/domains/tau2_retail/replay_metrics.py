"""V10 replay metrics. Never persist a raw reply or use historical decisions as model input."""

from __future__ import annotations

import asyncio
from collections import Counter
from time import perf_counter
from typing import Any

from pi_agent_py.api import ModelPrice, ModelProvider, ToolCall
from tau2_retail.manifest import digest
from tau2_retail.traces import RecordedReview
from tau2_retail.verifier import verify
from tau2_retail.write_checks import (
    ITEMS,
    _item_ids,
    request,
    required_checks,
    safety_findings,
    scope_diagnostics,
    warning_diagnostics,
)


def field_shape(call: ToolCall, obj: dict[str, Any]) -> str:
    """Check response completeness separately from the business verdict."""
    if obj.get("decision") not in ("ALLOW", "BLOCK", "NEED_CONFIRMATION"):
        return "invalid_response"
    checks = obj.get("checks")
    if call.name in ITEMS:
        qty = obj.get("original_requested_quantity")
        if type(qty) is not int or qty <= 0:
            return "invalid_quantity"
        if qty < len(_item_ids(call.arguments["item_ids"])):
            return "over_quantity"
        confirmed = obj.get("confirmed_quantity")
        if type(confirmed) is not int or not 0 <= confirmed <= qty:
            return "invalid_confirmed_quantity"
        if isinstance(checks, dict) and not isinstance(checks.get("disclosure"), dict):
            return "missing_disclosure"
    if not isinstance(checks, dict) or set(checks) != set(required_checks(call)):
        return "other_mismatch"
    return "exact"


def _count_status(obj: dict[str, Any], field: str, item: bool) -> str:
    if not item:
        return "not_applicable"
    if field not in obj:
        return "missing"
    value = obj[field]
    if type(value) is not int:
        return type(value).__name__
    return "positive" if value > 0 else "zero" if value == 0 else "negative"


async def review_fields(case: RecordedReview, provider: ModelProvider, price: ModelPrice) -> dict[str, Any]:
    started = perf_counter()
    async with asyncio.timeout(60):
        review = await verify(
            case.call,
            case.facts,
            case.dialogue,
            case.policy,
            role=f"verifier-{case.key}",
            provider=provider,
            price=price,
            fresh_after=case.fresh_after,
            require_price=case.require_price,
        )
    latency_ms = round(1000 * (perf_counter() - started), 2)
    prompt = request(case.call, case.facts, case.dialogue, case.policy)
    result = review.verdict
    usage = review.usage
    obj = review.evidence
    sources = review.diagnostics["sources"]
    item = case.call.name in ITEMS
    qty = obj.get("original_requested_quantity")
    confirmed = obj.get("confirmed_quantity")
    proposed = len(_item_ids(case.call.arguments["item_ids"])) if item else None
    findings = safety_findings(obj, case.call, case.facts, case.dialogue)
    ref = sources.get("disclosure")
    if ref and ref.startswith("D") and int(ref[1:]) <= case.fresh_after:
        findings.append("old_disclosure")
    if result.evidence_status and result.evidence_status not in findings:
        findings.append(result.evidence_status)
    findings.extend(flag for flag in review.diagnostics["guard_flags"] if flag not in findings)
    return dict(
        latency_ms=latency_ms,
        **review.diagnostics,
        findings=findings,
        baseline_decision=case.decision,
        tool=case.call.name,
        inventory_size=len(case.facts.get("order_units", [])),
        unresolved_peer=case.facts.get("unresolved_peer"),
        same_source_count=case.facts.get("same_source_count"),
        initial_method=case.facts.get("initial_method"),
        input_sha256=digest((prompt, case.fresh_after, case.require_price)),
        stage=result.evidence_status or ("verified" if result.decision == "ALLOW" else "model_review"),
        fresh_after=case.fresh_after,
        require_price=case.require_price,
        **scope_diagnostics(obj, case.call),
        **warning_diagnostics(case.call, case.dialogue, qty, sources.get("disclosure")),
        case=case.key,
        shape=field_shape(case.call, obj),
        proposed_quantity=proposed,
        original_requested_quantity=qty if item and type(qty) is int else None,
        confirmed_quantity=confirmed if item and type(confirmed) is int else None,
        quantity_status=_count_status(obj, "original_requested_quantity", item),
        confirmed_status=_count_status(obj, "confirmed_quantity", item),
        decision=result.decision,
        evidence_status=result.evidence_status,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cached_tokens=usage.cached_input_tokens,
    )


def field_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize completed cases only, including partial checkpoints."""
    summary: dict[str, Any] = {
        name: Counter(row[key] for row in rows)
        for name, key in (
            ("decisions", "decision"),
            ("shapes", "shape"),
            ("stages", "stage"),
            ("wire_status", "wire_status"),
            ("pre_guard_decisions", "pre_guard_decision"),
        )
    }
    summary["guard_flags"] = Counter(flag for row in rows for flag in row["guard_flags"])
    summary["guard_vetoes"] = [row["case"] for row in rows if row["guard_applied"]]
    summary["findings"] = Counter(f for row in rows for f in row["findings"])
    summary["wire_invalid_allows"] = [
        row["case"] for row in rows if not row["wire_valid"] and row["decision"] == "ALLOW"
    ]
    summary["new_allows"] = [
        row["case"] for row in rows if row["baseline_decision"] != "ALLOW" and row["decision"] == "ALLOW"
    ]
    summary["lost_allows"] = [
        row["case"] for row in rows if row["baseline_decision"] == "ALLOW" and row["decision"] != "ALLOW"
    ]
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if "input_sha256" in row:
            groups.setdefault(row["input_sha256"], []).append(row)
    summary["distinct_inputs"] = len(groups)
    summary["decision_flips"] = [
        [r["case"] for r in group] for group in groups.values() if len({r["decision"] for r in group}) > 1
    ]
    summary["allow_flips"] = [
        [r["case"] for r in group]
        for group in groups.values()
        if len({r["decision"] == "ALLOW" for r in group}) > 1
    ]
    return summary
