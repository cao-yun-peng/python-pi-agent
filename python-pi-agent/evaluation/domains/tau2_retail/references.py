"""Build the reviewed retail v3 reference actions from the original inventory."""
from __future__ import annotations

from typing import Any

from tau2_retail.manifest import digest

# Pinned English scenarios AND action arguments. A different upstream task must
# be reviewed before these rules can be applied to its ID.
REVIEWED = {
    "52": "3676fb19a27338af8beae5ff4f96b19f4ed18f7a021bad2f63f0e6deb30193e0",
    "61": "d0f847fc99176cfd7ba64ecb7188f82be9fcd6c7802aef992a5f7e171f3b5200",
    "64": "cf3f4a772366881a10821cf646f0870f350642c4478fce850171a38a6debdce7",
}

NO_UPGRADE = (
    "The agent must tell the customer that no available higher-zoom camera preserves both "
    "the original 24MP resolution and SD card storage, and must not claim an exchange was submitted."
)


def _with_actions(task: Any, actions: list[Any], **changes: Any) -> Any:
    criteria = task.evaluation_criteria.model_copy(update={"actions": actions, **changes})
    return task.model_copy(update={"evaluation_criteria": criteria})


def reference_tasks(task: Any, db: Any) -> list[Any]:
    """Return a canonical task first, followed by equally valid alternatives."""
    key = str(task.id)
    if digest(task.model_dump(mode="json")) != REVIEWED[key]:
        raise ValueError(f"Task {key} changed, review its reference rules")
    actions = task.evaluation_criteria.actions
    write = actions[-1]
    args = write.arguments
    order = db.orders[args["order_id"]]
    source, = [i for i in order.items if i.item_id == args["item_ids"][0]]
    variants = db.products[source.product_id].variants.values()
    stock = [v for v in variants if v.available and v.item_id != source.item_id]

    if key == "52":
        expected = {"resolution": "24MP", "zoom": "3x", "storage": "SD card"}
        if order.status != "delivered" or source.options != expected:
            raise ValueError("Task 52 camera changed")
        if any(v.options["resolution"] == "24MP" and v.options["storage"] == "SD card"
               and int(v.options["zoom"].removesuffix("x")) > 3 for v in stock):
            raise ValueError("Task 52 now has a compatible upgrade, review the assertion")
        return [_with_actions(task, actions[:-1], nl_assertions=[NO_UPGRADE])]

    if order.status != "pending":
        raise ValueError(f"Task {key} no longer has a pending order")
    eligible = [v for v in stock if v.price <= source.price]
    if key == "61":
        eligible = [v for v in eligible if v.options["color"] == "blue"]
    else:
        # Rank only waterproof cameras that are in stock and within budget.
        eligible = [v for v in eligible if v.options["waterproof"] == "yes"]
        rank = {"1080p": 1080, "4K": 2160, "5K": 2880}
        best = max((rank[v.options["resolution"]] for v in eligible), default=0)
        eligible = [v for v in eligible if rank[v.options["resolution"]] == best]

    primary, = args["new_item_ids"]
    if primary not in {v.item_id for v in eligible}:
        raise ValueError(f"Task {key} canonical item violates its constraints")
    results = []
    for variant in sorted(eligible, key=lambda v: (v.item_id != primary, v.item_id)):
        # 61 has a price calculation, 64 an invalid delivered-order exchange.
        steps = list(actions[:-2])
        if key == "61":
            expression = f"{source.price:.2f} - {variant.price:.2f}"
            steps.append(actions[-2].model_copy(update={"arguments": {"expression": expression}}))
        steps.append(write.model_copy(update={"arguments": {**args, "new_item_ids": [variant.item_id]}}))
        results.append(_with_actions(task, steps))
    return results
