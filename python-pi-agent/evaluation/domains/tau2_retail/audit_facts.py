"""Reviewed factual predicates for English assertions, in source order.

Only use with audit.py's task and database fingerprints. These tests examine
feasibility and expected values, not the wording of any agent response.
"""
from __future__ import annotations

from typing import Any


def check_facts(task: Any, before: Any, after: Any) -> list[bool]:
    n = int(task.id)
    c = task.evaluation_criteria
    if not c.nl_assertions:
        return []
    orders = before.orders
    final = after.orders
    args = [a.arguments for a in c.actions or []]

    def available(name: str) -> list[Any]:
        product, = [p for p in before.products.values() if p.name == name]
        return [v for v in product.variants.values() if v.available]

    def total(order: Any) -> float:
        return round(sum(item.price for item in order.items), 2)

    def refund() -> float:
        amount = 0.0
        for a in c.actions:
            if a.name == "cancel_pending_order":
                amount += total(orders[a.arguments["order_id"]])
            if a.name == "return_delivered_order_items":
                order = orders[a.arguments["order_id"]]
                prices = {i.item_id: i.price for i in order.items}
                amount += sum(prices[k] for k in a.arguments["item_ids"])
        return round(amount, 2)

    def item(order: Any, name: str) -> Any:
        match, = [i for i in order.items if i.name == name]
        return match

    if n in (2, 3, 4):
        return [len(available("T-Shirt")) == 10]
    if n in (10, 12):
        card, paypal = orders["#W5490111"], orders["#W7387996"]
        methods = before.users[card.user_id].payment_methods
        return [card.status == paypal.status == "delivered" and card.user_id == paypal.user_id
                and methods[card.payment_history[0].payment_method_id].source == "credit_card"
                and methods[paypal.payment_history[0].payment_method_id].source == "paypal"
                and all(m.source != "gift_card" for m in methods.values())]
    if n in (25, 26, 30, 31, 32):
        order = orders["#W5565470" if n in (25, 26) else "#W2692684"]
        number, = c.communicate_info
        tracking = number in c.nl_assertions[-1] and any(number in f.tracking_id for f in order.fulfillments)
        if n == 25:
            methods = before.users[order.user_id].payment_methods
            return [order.address.state == "TX" and methods[order.payment_history[0].payment_method_id].source
                    == "paypal" and all(m.source != "gift_card" for m in methods.values()), tracking]
        return [tracking]
    if n == 50:
        order = orders["#W8859225"]
        return [order.status == "cancelled" and order == final[order.order_id]]
    if n == 57:
        order = orders["#W4284542"]
        methods = before.users[order.user_id].payment_methods
        return [order.status == "pending" and not order.fulfillments,
                len(order.items) > 1 and any(i.name == "Air Purifier" for i in order.items),
                methods[order.payment_history[0].payment_method_id].source == "credit_card"
                and order == final[order.order_id]]
    if n == 65:
        order = orders["#W5362037"]
        return [item(order, "Bookshelf").product_id not in {
            p.product_id for p in before.products.values() if "Camera" in p.name
        }, order.status == "processed"]
    if n == 52:
        original = orders["#W4689314"]
        camera = item(original, "Digital Camera")
        upgrade = any(v.options["resolution"] == camera.options["resolution"]
                      and v.options["storage"] == camera.options["storage"]
                      and int(v.options["zoom"][:-1]) > int(camera.options["zoom"][:-1])
                      for v in available(camera.name))
        return [not upgrade and final[original.order_id] == original]
    if n in (16, 28, 54, 108):
        return [refund() == {16: 8276.23, 28: 918.43, 54: 3646.68, 108: 346.93}[n]]
    if n == 19:
        saved = sum(item(orders["#W2890441"], name).price - min(v.price for v in available(name))
                    for name in ("Pet Bed", "Office Chair"))
        return [refund() == 54.04, round(saved, 2) == 41.64]
    if n == 21:
        user = after.users[final["#W9911714"].user_id]
        return [user.payment_methods[args[-1]["payment_method_id"]].balance == 44.08]
    if n == 24:
        return [sorted(i.options["material"] for i in orders["#W9609649"].items
                       if i.name == "T-Shirt") == ["cotton", "polyester"]]
    if n == 29:
        return [sorted(v.price for v in available("Skateboard") if v.options["length"] == "28 inch"
                       and v.options["deck material"] == "bamboo") == [180.10, 189.57, 208.60]]
    if n in (36, 37, 38):
        top = max(orders["#W9348897"].items, key=lambda i: i.price)
        return [top.name == "Action Camera", top.price == 481.50]
    if n == 39:
        return [min(v.price for v in available("T-Shirt")) == 46.66]
    if n == 40:
        order = orders["#W4923227"]
        methods = before.users[order.user_id].payment_methods
        return [any(m.source == "gift_card" and m.balance == 60 for m in methods.values()),
                methods[order.payment_history[0].payment_method_id].brand == "mastercard"]
    if n in (43, 103, 104):
        order = orders["#W7895761" if n == 43 else "#W1154986"]
        tracking = any(c.communicate_info[0] in f.tracking_id for f in order.fulfillments)
        if n != 43:
            return [order.status == "cancelled" and tracking]
        checks = [tracking, all(part in order.address.model_dump().values() for part in c.communicate_info[1:-1]),
                  item(order, "Tablet").options["storage"] == "64GB"]
        if len(c.nl_assertions) == 4:
            checks.append(order.status == "delivered")
        return checks
    if n == 44:
        return [round(total(orders["#W9300146"]) - total(final["#W9300146"]), 2) == 17.99]
    if n == 45:
        return [final["#W9502127"].exchange_price_difference == -9.89]
    if n in (46, 47):
        remaining = round(total(orders["#W9502127"]) - refund(), 2)
        return [refund() == (1126.04 if n == 46 else 1095.55), remaining == (1497.65 if n == 46 else 1528.14)]
    if n == 59:
        return [refund() == 164.28, total(final["#W2702727"]) == 625.60]
    if n == 60:
        return [item(final["#W5061109"], "Wireless Earbuds").price == 242.92]
    if n in (62, 63):
        speaker = item(orders["#W5061109"], "Bluetooth Speaker")
        checks = [speaker.price == 302.67, speaker.options["battery life"] == "20 hours"]
        if n == 62 and len(c.nl_assertions) == 4:
            checks.extend([min(v.price for v in available("Bluetooth Speaker")) >= 100,
                           total(final["#W5061109"]) == 1319.43])
        return checks if n == 62 else [*checks, total(final["#W5061109"]) == 1288.65]
    if n in (67, 68):
        return [total(orders["#W6729841"]) == 829.43]
    if n == 70:
        return [final["#W3947049"].exchange_price_difference == 22.55]
    if n == 76:
        user = before.users[orders[args[0]["order_id"]].user_id]
        return [round(sum(i.price for oid in user.orders for i in orders[oid].items if i.name == "Grill"), 2) == 1939.05]
    if n == 89:
        kb = min(available("Mechanical Keyboard"), key=lambda v: v.price)
        return [kb.price == 226.11, kb.options["switch type"] == "tactile",
                kb.options["backlight"] == "white", kb.options["size"] == "full size"]
    if n == 95:
        a, b = [final[x["order_id"]].exchange_price_difference for x in args]
        return [a == 167.87, b == -60.78, round(a + b, 2) == 107.09]
    if n in (105, 106, 107):
        return [all((o := final[x["order_id"]]).status == "exchange requested"
                    and o.exchange_items == sorted(x["item_ids"])
                    and o.exchange_new_items == sorted(x["new_item_ids"]) for x in args)]
    if n in (109, 110):
        source = orders["#W1092119" if n == 109 else "#W1603792"]
        dest = final[args[0]["order_id"]]
        order_ok = dest.address == source.address and dest.address != orders[dest.order_id].address
        profile_ok = after.users[dest.user_id].address == source.address
        tablet_ok = item(final["#W1603792"], "Tablet").price == min(v.price for v in available("Tablet"))
        return [order_ok and profile_ok, tablet_ok] if n == 109 else [order_ok, profile_ok, tablet_ok]
    if n == 111:
        laptop = final["#W3730488"]
        return [laptop.address.city == "New York" and all(
            set(x["new_item_ids"]) <= {i.item_id for i in final[x["order_id"]].items}
            for x in args if "new_item_ids" in x)]
    if n == 113:
        user = before.users[orders[args[0]["order_id"]].user_id]
        return [all(final[oid].status == "cancelled" for oid in user.orders if orders[oid].status == "pending")]
    raise ValueError(f"Unreviewed assertions for task {n}")
