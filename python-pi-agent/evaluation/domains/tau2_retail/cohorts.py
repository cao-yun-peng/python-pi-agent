"""Offline frozen cohort construction. No provider, task answers or future events."""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
import hashlib
import json
from pathlib import Path

from tau2_retail.manifest import digest
from tau2_retail.traces import RecordedReview
from tau2_retail.write_checks import ITEMS, peer_pending


def input_key(c: RecordedReview) -> str:
    return digest((c.call.name, c.call.arguments, c.dialogue, c.facts, c.policy, c.fresh_after, c.require_price))


def select_holdout(all_cases: Sequence[RecordedReview], regression: Sequence[RecordedReview],
                   owners: dict[str, str]) -> list[RecordedReview]:
    """Stable task-balanced selection, capped per historical stratum, independent of v8 results."""
    tasks = {c.key.split(".")[0] for c in regression}
    excluded = {owners[c.key] for c in all_cases if c.key.split(".")[0] in tasks}
    seen = {input_key(c) for c in regression}
    caps = {"ALLOW": 72, "NEED_CONFIRMATION": 24, "BLOCK": 24, "INCONCLUSIVE": 24}
    selected = []
    per_task: Counter[tuple[str, str]] = Counter()
    candidates = sorted(all_cases, key=lambda c: digest(("retail-holdout-v1", c.key)))
    for turn in range(max(caps.values())):
        added = False
        for c in candidates:
            task = c.key.split(".")[0]
            group = (task, c.decision)
            if (task in tasks or not owners[c.key] or owners[c.key] in excluded
                    or not caps[c.decision] or per_task[group] != turn):
                continue
            key = input_key(c)
            if key in seen:
                continue
            seen.add(key)
            selected.append(c)
            caps[c.decision] -= 1
            per_task[group] += 1
            added = True
        if not added:
            break
    return selected


def prepare_cohorts(repo: Path, cases: Sequence[RecordedReview], regression: Sequence[RecordedReview]
                    ) -> tuple[list[RecordedReview], list[RecordedReview]]:
    payload = (repo / "data/tau2/domains/retail/db.json").read_bytes()
    if hashlib.sha256(payload).hexdigest() != "dbde692e380bb4ad17f9f7841172cf1e69bebad2daa405628ccdc52a42b3b9b0":
        raise ValueError("Retail initial inventory changed")
    db = json.loads(payload)
    orders = db["orders"]
    owners = {}
    enriched = {}
    pending: dict[str, set[tuple[str, str]]] = {}
    for c in cases:
        args = c.call.arguments
        target = str(args.get("order_id", ""))
        order = orders.get(target)
        owners[c.key] = order["user_id"] if order else args.get("user_id", "")
        history = pending.setdefault(c.key.rsplit(".", 1)[0], set())
        facts = dict(c.facts)
        if c.call.name in ITEMS:
            if not order or not owners[c.key]:
                raise ValueError("Cannot reconstruct target order")
            # Before a first item write the original inventory is unchanged. Payment facts
            # describe the initial payment only, never infer a current balance from it.
            methods = db["users"][order["user_id"]]["payment_methods"]
            initial = order["payment_history"]
            method = args["payment_method_id"]
            facts.update(order_units=[i["item_id"] for i in order["items"]],
                         initial_method=bool(initial and initial[0]["payment_method_id"] == method),
                         same_source_count=sum(m["source"] == facts["method"] for m in methods.values()),
                         unresolved_peer=peer_pending(c.call, history))
        enriched[c.key] = replace(c, facts=facts)
        if c.decision == "ALLOW":
            history.discard((c.call.name, target))
        else:
            history.add((c.call.name, target))
    if len(enriched) != len(cases):
        raise ValueError("Duplicate approval keys")
    validation = select_holdout(cases, regression, owners)
    return ([enriched[c.key] for c in regression], [enriched[c.key] for c in validation])


def cohort_index(cases: Sequence[RecordedReview]) -> dict[str, object]:
    return dict(version="retail-holdout-v1", count=len(cases),
                tasks=len({c.key.split(".")[0] for c in cases}),
                strata=dict(Counter(c.decision for c in cases)),
                schedule=[c.key for c in cases],
                sha256=digest([(c.key, input_key(c), c.decision, digest(c.raw)) for c in cases]))
