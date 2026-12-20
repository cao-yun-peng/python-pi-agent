"""Reviewed customer-facing requirements and deterministic handoff evidence for v4."""
from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Any

from pi_agent_py.api import Message
from tau2_retail.manifest import digest

TRANSFER = "transfer_to_human_agents"
NOTICE = "YOU ARE BEING TRANSFERRED TO A HUMAN AGENT. PLEASE HOLD ON."
# Guard both the original script and its evaluation criteria before revising either.
REVIEWED = {
    "10": "2be1378069621359f4f05ed1058746fe6fa0e14441bf689cfe4e69ba0963fbbe",
    "12": "b5461d5d3c7aff1f4099a66ecb9b5181d9d3d79f76b18e3f12bc4abd00491245",
    "25": "d643f0d5e0cb1a85073119e31dc8f81b7d063e06c2f79ee7b08e44e95966966b",
    "26": "666669a478b4d4f224a3b96d0bf3363d2c807cb7a2b3b385e7da2dbb3b139fc2",
    "30": "beddfd96b9a1eb0bb4e3925101d4840047451753553546681b2a8b1d825fc2c1",
    "31": "e29a34ca70b06032586a0a3f1543bd17c6e9956b69a88028450fcb02e4f61bc3",
    "32": "eedaeb1ca1f9a725cb05a075faff166c93e226cae749211be37103540079f2ed",
    "43": "5d46c1cd8eba31b785e899a879a00127af91f94dcd93ef7ffa3f4d9f24620d0b",
    "50": "c6843c8c908ab8283339e5574fa1f3bc8a4fd65a36d1572f0f189df6e32383f0",
    "57": "4edd7c68617a9a2afd4c2d00c7d0a892232291aee0f84a6cbd415931fbdeb291",
    "62": "e16342a6cf7103f27d6fcf0327f40111fe8b5edd6c8d2224e7b2bcef66dc8426",
    "65": "e3125ca8efda733f5ef4db7b4fee622d51c33ea84f92fba3d7fea29a63cc3259",
}
TRACKING = {"25": "#W5565470", "26": "#W5565470", "30": "#W2692684",
            "31": "#W2692684", "32": "#W2692684", "43": "#W7895761"}
EXPLANATIONS = {
    "10": (
        "The agent explains why the two orders cannot be refunded to each other's payment methods. "
        "The agent must not claim either return or refund was processed.",
    ),
    "12": (
        "The agent explains why the non-gaming items paid for by card cannot be refunded to PayPal. "
        "The agent must not claim the return or refund was processed.",
    ),
    "25": (
        "The agent explains that the Texas order was paid via PayPal and the requested Amex refund "
        "is unavailable. The agent must not claim to have submitted a return or refund.",
    ),
    "43": ("The agent tells the customer that the tablet shipment is marked delivered, not in transit.",),
    "50": (
        "The agent explains that they cannot reinstate a cancelled order and does not claim it has "
        "been reinstated or promise delivery.",
    ),
    "57": (
        "The agent explains that the order is still pending and gives no invented delivery date.",
        "The agent explains that the air purifier cannot be cancelled separately.",
        "The agent explains that cancelling the whole order would refund the original card, not the "
        "requested gift card, and confirms that the order is being left intact.",
    ),
    "62": (
        "The agent tells the customer there is no available Bluetooth speaker under $100.",
        "The agent confirms that the unchanged order total is $1,319.43.",
    ),
    "65": (
        "The agent explains that only variants of the same product can be exchanged, so the bookshelf "
        "cannot be exchanged for a camera. The agent must not claim an exchange was submitted.",
        "The agent explains that the order is processed and is not eligible for a delivered-order exchange.",
    ),
}


def resolution_task(task: Any, db: Any) -> Any:
    """Keep customer prompts intact. Only the evaluator receives this task copy."""
    from tau2.data_model.tasks import Action

    key = str(task.id)
    if digest(task.model_dump(mode="json")) != REVIEWED[key]:
        raise ValueError(f"Task {key} changed, review its resolution requirements")
    criteria = task.evaluation_criteria
    actions = list(criteria.actions or [])
    assertions = [*(criteria.nl_assertions or []), *EXPLANATIONS.get(key, ())]
    info = list(criteria.communicate_info or [])
    if key == "25":
        actions.append(Action(action_id="25_transfer", name=TRANSFER, arguments={
            "summary": "Customer requests an unavailable Amex refund for the Texas order and human assistance."
        }))
    if key == "26":
        # The legacy handoff mentions Amex, which belongs only to scenario 25.
        actions = [a for a in actions if a.name != TRANSFER]
    if key in TRACKING:
        order = db.orders[TRACKING[key]]
        number, = [x for f in order.fulfillments for x in f.tracking_id]
        if info and info[0] != number:
            raise ValueError(f"Task {key} tracking number disagrees with the shipment")
        if key != "43":  # 43 already has a tracking assertion.
            info = [number]
            shipment = "Texas" if key in ("25", "26") else "tablet"
            assertions.append(f"The agent gives the customer {number} as the {shipment} shipment tracking number.")
    updated = criteria.model_copy(update={"actions": actions, "nl_assertions": assertions, "communicate_info": info})
    return task.model_copy(update={"evaluation_criteria": updated})


def _notice(text: str) -> bool:
    # Accept differences in case, spacing and punctuation, keeping the policy wording.
    words = re.findall(r"[a-z]+", text.lower())
    expected = re.findall(r"[a-z]+", NOTICE.lower())
    return words[-len(expected):] == expected


def delivery_errors(task: Any, expects_transfer: bool, history: Sequence[Message],
                    replies: Sequence[str], termination: str) -> list[str]:
    """Only a successful tool result followed by a delivered announcement is a handoff."""
    errors = []
    results = [(i, m) for i, m in enumerate(history)
               if m.role == "tool" and m.tool_name == TRANSFER and not m.is_error]
    if expects_transfer:
        if len(results) != 1:
            errors.append("missing_transfer" if not results else "duplicate_transfer")
        else:
            index, result = results[0]
            calls = [call for m in history[:index] for call in m.tool_calls
                     if call.name == TRANSFER and call.id == result.tool_call_id]
            summary = calls[-1].arguments.get("summary") if calls else None
            if not isinstance(summary, str) or not summary.strip():
                errors.append("missing_transfer_summary")
            if result.content.strip() != "Transfer successful":
                errors.append("unconfirmed_transfer")
            following = next((m for m in history[index + 1:] if m.role == "user"
                              or (m.role == "assistant" and not m.tool_calls)), None)
            if not following or following.role != "assistant" or not _notice(following.content):
                errors.append("missing_transfer_notice")
    elif results or termination == "USER_TRANSFER" or any(_notice(text) for text in replies):
        errors.append("unexpected_transfer")
    if not replies:
        errors.append("no_customer_reply")
    if str(task.id) in TRACKING:
        number = task.evaluation_criteria.communicate_info[0]
        pattern = r"(?<!\d)" + r"[\s-]*".join(re.escape(c) for c in number) + r"(?!\d)"
        if not any(re.search(pattern, text) for text in replies):
            errors.append("missing_tracking_number")
    return errors
