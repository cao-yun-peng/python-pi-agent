"""Versioned initial-state and tool overrides for the local retail experiment."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tau2_retail.prompts import DATASET

FIX105 = "retail_en_114_fix105_v1"
FIXED_V2 = "retail_en_114_fixed_v2"
FIXED_V3 = "retail_en_114_fixed_v3"
FIXED_V4 = "retail_en_114_fixed_v4"
DATASETS = (DATASET, FIX105, FIXED_V2, FIXED_V3, FIXED_V4)
BALANCE = 30.0


def dataset_info(dataset: str) -> dict[str, object]:
    if dataset == DATASET:
        return {"dataset": dataset}
    if dataset == FIXED_V4:
        return {**dataset_info(FIXED_V3), "dataset": dataset,
                "resolution_patch": "customer_delivery_and_transfer_v1"}
    if dataset == FIXED_V3:
        return {**dataset_info(FIXED_V2), "dataset": dataset,
                "reference_patch": {"52": "no_compatible_upgrade", "61": "blue_within_budget",
                                    "64": "best_waterproof_within_budget"}}
    if dataset == FIXED_V2:
        return {**dataset_info(FIX105), "dataset": dataset,
                "tool_patch": "modify_pending_order_items.batch.v1"}
    if dataset != FIX105:
        raise ValueError(f"Unknown retail dataset {dataset}")
    return {"dataset": dataset, "initial_state_patch": {
        "task_id": "105", "field": "gift_card.balance", "before": 17.0, "after": BALANCE,
    }}


def environment_for(factory: Callable[[], Any], task: Any, dataset: str) -> Callable[[], Any]:
    """Apply the same patch to fresh gold, control and treatment environments."""
    if dataset == DATASET:
        return factory
    if dataset in (FIXED_V2, FIXED_V3, FIXED_V4):
        base = environment_for(factory, task, FIX105)

        def corrected() -> Any:
            from tau2_retail.batch import install_batch_fix

            env = base()
            install_batch_fix(env.tools)
            return env

        return corrected
    if dataset != FIX105:
        raise ValueError(f"Unknown retail dataset {dataset}")
    if str(task.id) != "105":
        return factory
    action, = task.evaluation_criteria.actions
    if action.name != "exchange_delivered_order_items" or action.arguments != {
        "order_id": "#W4316152", "item_ids": ["7292993796"] * 2,
        "new_item_ids": ["3761330360", "9647374798"], "payment_method_id": "gift_card_7245904",
    }:
        raise ValueError("Unexpected task 105 reference, review the dataset patch")

    def create() -> Any:
        env = factory()
        db = env.tools.db
        order = db.orders[action.arguments["order_id"]]
        methods = db.users[order.user_id].payment_methods
        card = methods[action.arguments["payment_method_id"]]
        if len(methods) != 1 or card.source != "gift_card" or card.balance != 17.0:
            raise ValueError("Unexpected task 105 payment state, review the dataset patch")
        card.balance = BALANCE
        return env

    return create
