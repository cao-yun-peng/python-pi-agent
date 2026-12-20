"""V10 evidence contract and local validation of provider responses."""

from __future__ import annotations

import json
from typing import Any

from pi_agent_py.api import (
    StructuredOutputSpec,
    SubsetSchemaValidator,
    ToolValidationError,
)
from tau2_retail.manifest import digest


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)


def _string(values: list[str] | None = None) -> dict[str, Any]:
    return {"type": "string", **({"enum": values} if values else {})}


def contract(prompt: str) -> StructuredOutputSpec:
    """Limit each evidence reference to an actual source of the appropriate role."""
    data = json.loads(prompt)
    checks = {}
    for key in data["required_checks"]:
        if key == "policy":
            allowed = list(data["policy"])
        elif key == "details":
            allowed = list(data["dialogue"])
        else:
            allowed = data["customer_sources" if key in ("intent", "consent") else "agent_sources"]
        checks[key] = _object(
            dict(ok={"type": "boolean"}, source=_string(allowed or ["UNRESOLVED"]), basis=_string())
        )
    fields = {}
    if "scope" in data:
        # Keep the [SKU, disposition] wire format. The portable homogeneous array profile does not
        # express tuple positions. The original scope validator still checks both.
        fields.update(
            original_requested_quantity={"type": "integer"},
            confirmed_quantity={"type": "integer"},
            units={"type": "array", "items": {"type": "array", "items": _string()}},
            conflict=_string(["incompatible", "unclear", "none"]),
            quote_scope=_string(["combined_only", "per_order", "none"]),
        )
    fields.update(decision=_string(["ALLOW", "BLOCK", "NEED_CONFIRMATION"]), checks=_object(checks))
    return StructuredOutputSpec(name="retail_verifier", schema=_object(fields))


def format_hash(spec: StructuredOutputSpec) -> str:
    return digest((spec.mode, spec.name, spec.schema_json))


def diagnostics(raw: str, spec: StructuredOutputSpec) -> dict[str, Any]:
    """Measure provider conformance separately. Never repair or coerce the reply."""
    try:
        obj = json.loads(raw)
    except ValueError:
        obj = None
    status = "ok" if isinstance(obj, dict) else "not_object"
    schema = spec.schema
    if schema is not None and isinstance(obj, dict):
        try:
            SubsetSchemaValidator().validate(schema, obj)
        except ToolValidationError:
            status = "schema_mismatch"
    return dict(
        wire_valid=status == "ok", wire_status=status, format_sha256=format_hash(spec), output_mode=spec.mode
    )
