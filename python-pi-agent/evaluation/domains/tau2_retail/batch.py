"""Pending-order batch fix for the pinned English retail toolkit.

Import only after official_runner has selected the local tau2 checkout.
"""
from __future__ import annotations

from collections import defaultdict, deque
from decimal import Decimal
from functools import wraps

from tau2.domains.retail.data_model import GiftCard, Order, OrderPayment
from tau2.domains.retail.tools import RetailTools


def install_batch_fix(tools: RetailTools) -> None:
    """Replace one bound callable on this fresh environment only.

    A decorated subclass method would move the tool ahead of all inherited
    tools in tau2's registry and change the prompt seen by the model.
    """
    original = tools.modify_pending_order_items

    @wraps(original)
    def modify_pending_order_items(
        order_id: str, item_ids: list[str], new_item_ids: list[str], payment_method_id: str,
    ) -> Order:
        if not item_ids or len(item_ids) != len(new_item_ids):
            raise ValueError("Expected a nonempty list of matching old and new items")
        if len(item_ids) == 1:
            return original(order_id, item_ids, new_item_ids, payment_method_id)

        order = tools._get_order(order_id)
        if order.status != "pending":
            raise ValueError("Non-pending order cannot be modified")

        # Resolve against original slots. An A -> B replacement must never become
        # the source of a subsequent B -> C replacement in this same request.
        slots: dict[str, deque[int]] = defaultdict(deque)
        for index, item in enumerate(order.items):
            slots[item.item_id].append(index)

        items = list(order.items)
        delta = Decimal(0)
        # For duplicate old IDs the slots are interchangeable. Break ties by
        # new SKU so the same multiset of pairs always produces the same DB.
        for old, new in sorted(zip(item_ids, new_item_ids, strict=True)):
            if not slots[old]:
                raise ValueError(f"{old} not found")
            if old == new:
                raise ValueError("The new item id should be different from the old item id")
            index = slots[old].popleft()
            source = order.items[index]
            variant = tools._get_variant(source.product_id, new)
            if not variant.available:
                raise ValueError(f"New item {new} not found or available")
            delta += Decimal(str(variant.price)) - Decimal(str(source.price))
            items[index] = source.model_copy(update={
                "item_id": new, "price": variant.price, "options": dict(variant.options),
            })

        method = tools._get_payment_method(order.user_id, payment_method_id)
        if isinstance(method, GiftCard) and Decimal(str(method.balance)) < delta:
            raise ValueError("Insufficient gift card balance to pay for the new item")
        payment = OrderPayment(
            transaction_type="payment" if delta > 0 else "refund",
            amount=float(abs(delta)), payment_method_id=payment_method_id,
        )

        # The upstream DB stores dollar amounts as floats. Convert only at commit.
        if isinstance(method, GiftCard):
            method.balance = float(Decimal(str(method.balance)) - delta)
        order.items = items
        order.payment_history.append(payment)
        order.status = "pending (item modified)"
        return order

    tools.modify_pending_order_items = modify_pending_order_items
