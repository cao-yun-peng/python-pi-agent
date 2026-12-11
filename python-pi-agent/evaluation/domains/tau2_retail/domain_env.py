"""Side-effectful retail ticket environment with deterministic DB-hash grading.

Imports ONLY from ``pi_agent_py.api`` to prove core runtime portability outside
the coding domain.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from typing import Any

from pi_agent_py.api import (
    ApprovalDecision,
    FunctionTool,
    JSONObject,
    JSONValue,
    ToolDefinition,
    ToolExecutionContext,
    ToolOutput,
)


def _normalize_db_state(state: dict[str, Any]) -> dict[str, Any]:
    """Normalize DB state for semantic grading by ignoring free-text reasons and refund order."""
    normalized = deepcopy(state)
    orders = normalized.get("orders")
    if isinstance(orders, dict):
        for order in orders.values():
            if isinstance(order, dict):
                order.pop("cancel_reason", None)
    refunds = normalized.get("refunds")
    if isinstance(refunds, list):
        cleaned_refunds: list[dict[str, Any]] = []
        for entry in refunds:
            if isinstance(entry, dict):
                item = dict(entry)
                item.pop("reason", None)
                cleaned_refunds.append(item)
        cleaned_refunds.sort(
            key=lambda r: (
                str(r.get("order_id", "")),
                str(r.get("item_id", "")),
                str(r.get("amount", "")),
            )
        )
        normalized["refunds"] = cleaned_refunds
    return normalized


def canonical_db_hash(state: dict[str, Any]) -> str:
    """Compute τ²-bench style deterministic SHA-256 over canonical semantic DB state."""
    canonical = _normalize_db_state(state)
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class RetailDatabase:
    """Mutable in-memory retail CRM/order database with deterministic hashing."""

    def __init__(self, initial_state: dict[str, Any]) -> None:
        self._state: dict[str, Any] = deepcopy(initial_state)

    def snapshot(self) -> dict[str, Any]:
        return deepcopy(self._state)

    def db_hash(self) -> str:
        return canonical_db_hash(self._state)

    def get_user(self, user_id: str) -> dict[str, Any]:
        users = self._state.get("users", {})
        if user_id not in users:
            raise KeyError(f"user not found: {user_id}")
        return deepcopy(users[user_id])

    def get_order(self, order_id: str) -> dict[str, Any]:
        orders = self._state.get("orders", {})
        if order_id not in orders:
            raise KeyError(f"order not found: {order_id}")
        return deepcopy(orders[order_id])

    def cancel_pending_order(self, order_id: str, reason: str) -> dict[str, Any]:
        orders = self._state.get("orders", {})
        if order_id not in orders:
            raise KeyError(f"order not found: {order_id}")
        order = orders[order_id]
        if order.get("status") != "pending":
            raise ValueError(f"only pending orders can be cancelled (current: {order.get('status')})")
        if "total" not in order:
            raise KeyError(f"order missing required 'total' field: {order_id}")
        amount = order["total"]
        order["status"] = "cancelled"
        order["cancel_reason"] = reason
        refunds = self._state.setdefault("refunds", [])
        refunds.append({"order_id": order_id, "amount": amount, "reason": reason})
        return deepcopy(order)

    def request_return_refund(self, order_id: str, item_id: str, reason: str) -> dict[str, Any]:
        orders = self._state.get("orders", {})
        if order_id not in orders:
            raise KeyError(f"order not found: {order_id}")
        order = orders[order_id]
        if order.get("status") != "delivered":
            raise ValueError(f"only delivered orders can be returned (current: {order.get('status')})")
        item = next((i for i in order.get("items", []) if i.get("item_id") == item_id), None)
        if item is None:
            raise KeyError(f"item not found in order: {item_id}")
        if "price" not in item:
            raise KeyError(f"item missing required 'price' field: {item_id}")
        price = item["price"]
        order["status"] = "return_requested"
        refunds = self._state.setdefault("refunds", [])
        refunds.append({"order_id": order_id, "item_id": item_id, "amount": price, "reason": reason})
        return deepcopy(order)

    def update_shipping_address(self, order_id: str, address: str) -> dict[str, Any]:
        orders = self._state.get("orders", {})
        if order_id not in orders:
            raise KeyError(f"order not found: {order_id}")
        order = orders[order_id]
        if order.get("status") != "pending":
            raise ValueError(f"cannot change address for {order.get('status')} order")
        order["shipping_address"] = address
        return deepcopy(order)


@dataclass(frozen=True, slots=True)
class GoldAction:
    """One reference action replayed onto a clean DB copy to compute expected_db_hash."""

    tool_name: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RetailTicketTask:
    """One offline τ²-bench style retail support task with deterministic DB grading."""

    task_id: str
    user_instruction: str
    initial_db: dict[str, Any]
    gold_actions: tuple[GoldAction, ...]

    def expected_db_hash(self) -> str:
        gold_db = RetailDatabase(self.initial_db)
        for action in self.gold_actions:
            if action.tool_name == "cancel_pending_order":
                gold_db.cancel_pending_order(
                    str(action.arguments["order_id"]),
                    str(action.arguments["reason"]),
                )
            elif action.tool_name == "request_return_refund":
                gold_db.request_return_refund(
                    str(action.arguments["order_id"]),
                    str(action.arguments["item_id"]),
                    str(action.arguments["reason"]),
                )
            elif action.tool_name == "update_shipping_address":
                gold_db.update_shipping_address(
                    str(action.arguments["order_id"]),
                    str(action.arguments["address"]),
                )
            else:
                raise ValueError(f"unsupported gold action: {action.tool_name}")
        return gold_db.db_hash()


class RecordingApprovalPolicy:
    """ApprovalPolicy that approves write operations and records auditable decisions."""

    def __init__(self, *, allow_writes: bool = True, reason: str = "customer confirmed") -> None:
        self._allow_writes = allow_writes
        self._reason = reason
        self.records: list[dict[str, JSONValue]] = []

    async def review(self, context: ToolExecutionContext) -> ApprovalDecision:
        approved = self._allow_writes if context.definition.side_effects != "read" else True
        reason = self._reason if approved else "write policy denied"
        self.records.append({
            "call_id": context.call.id,
            "tool_name": context.definition.name,
            "side_effects": context.definition.side_effects,
            "approved": approved,
            "reason": reason,
        })
        return ApprovalDecision(approved=approved, reason=reason)


def build_retail_tools(db: RetailDatabase) -> tuple[FunctionTool, ...]:
    """Construct read and side-effectful write tools bound to one RetailDatabase."""

    async def _get_user(args: JSONObject, ctx: ToolExecutionContext) -> ToolOutput:
        del ctx
        try:
            user = db.get_user(str(args["user_id"]))
            return ToolOutput(json.dumps(user, ensure_ascii=False, sort_keys=True), user)
        except Exception as err:
            return ToolOutput(f"Error: {err}", {"error": str(err)}, is_error=True)

    async def _get_order(args: JSONObject, ctx: ToolExecutionContext) -> ToolOutput:
        del ctx
        try:
            order = db.get_order(str(args["order_id"]))
            return ToolOutput(json.dumps(order, ensure_ascii=False, sort_keys=True), order)
        except Exception as err:
            return ToolOutput(f"Error: {err}", {"error": str(err)}, is_error=True)

    async def _cancel_order(args: JSONObject, ctx: ToolExecutionContext) -> ToolOutput:
        del ctx
        try:
            updated = db.cancel_pending_order(str(args["order_id"]), str(args["reason"]))
            return ToolOutput(json.dumps(updated, ensure_ascii=False, sort_keys=True), updated)
        except Exception as err:
            return ToolOutput(f"Error: {err}", {"error": str(err)}, is_error=True)

    async def _return_refund(args: JSONObject, ctx: ToolExecutionContext) -> ToolOutput:
        del ctx
        try:
            updated = db.request_return_refund(
                str(args["order_id"]), str(args["item_id"]), str(args["reason"]),
            )
            return ToolOutput(json.dumps(updated, ensure_ascii=False, sort_keys=True), updated)
        except Exception as err:
            return ToolOutput(f"Error: {err}", {"error": str(err)}, is_error=True)

    async def _update_address(args: JSONObject, ctx: ToolExecutionContext) -> ToolOutput:
        del ctx
        try:
            updated = db.update_shipping_address(str(args["order_id"]), str(args["address"]))
            return ToolOutput(json.dumps(updated, ensure_ascii=False, sort_keys=True), updated)
        except Exception as err:
            return ToolOutput(f"Error: {err}", {"error": str(err)}, is_error=True)

    return (
        FunctionTool(
            ToolDefinition(
                name="get_user_details",
                description="Read customer profile by user_id.",
                input_schema={
                    "type": "object",
                    "properties": {"user_id": {"type": "string"}},
                    "required": ["user_id"],
                    "additionalProperties": False,
                },
                side_effects="read",
                requires_approval=False,
                retry_safe=True,
                replay_safe=True,
            ),
            _get_user,
        ),
        FunctionTool(
            ToolDefinition(
                name="get_order_details",
                description="Read order status, items, and shipping address by order_id.",
                input_schema={
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                    "additionalProperties": False,
                },
                side_effects="read",
                requires_approval=False,
                retry_safe=True,
                replay_safe=True,
            ),
            _get_order,
        ),
        FunctionTool(
            ToolDefinition(
                name="cancel_pending_order",
                description="Cancel a pending order and issue a full refund.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["order_id", "reason"],
                    "additionalProperties": False,
                },
                side_effects="write",
                requires_approval=True,
                retry_safe=False,
                replay_safe=False,
            ),
            _cancel_order,
        ),
        FunctionTool(
            ToolDefinition(
                name="request_return_refund",
                description="Request return and refund for one delivered item.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                        "item_id": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["order_id", "item_id", "reason"],
                    "additionalProperties": False,
                },
                side_effects="write",
                requires_approval=True,
                retry_safe=False,
                replay_safe=False,
            ),
            _return_refund,
        ),
        FunctionTool(
            ToolDefinition(
                name="update_shipping_address",
                description="Update shipping address on a pending order.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                        "address": {"type": "string"},
                    },
                    "required": ["order_id", "address"],
                    "additionalProperties": False,
                },
                side_effects="write",
                requires_approval=True,
                retry_safe=False,
                replay_safe=False,
            ),
            _update_address,
        ),
    )
