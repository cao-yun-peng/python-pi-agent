"""Offline audit of the pinned English retail tasks. No model or user trace required."""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterator
from itertools import permutations
import json
from pathlib import Path
from typing import Any

from tau2_retail import official_runner as runner
from tau2_retail.audit_facts import check_facts
from tau2_retail.dataset import DATASETS, FIX105, FIXED_V4, dataset_info, environment_for
from tau2_retail.manifest import _commit, code_hashes, digest
from tau2_retail.prompts import DATASET

# Manual intent rules below are specific to these inputs. Never silently reuse on new tasks.
TASKS_HASH = "7ae79e91a062ade562c7c6c791b2cff71012e9e3b21f2b1b5a8744addfca5764"
DB_HASH = "b25c9cb211f5efcaee5dd646054a73c4a9f43f4f5acc32c10713cd9f9ac20e9c"
# The single-offer branch of 45 and 60 is conditional on how the conversation unfolds.
OPTIONS = {
    45: ("conditional", "Vacuum Cleaner", {"type": "canister"}),
    60: ("conditional", "Wireless Earbuds", {"color": "blue"}),
    61: ("alternative", "Wireless Earbuds", {"color": "blue"}),
    64: ("alternative", "Action Camera", {"resolution": "4K", "waterproof": "yes"}),
    86: ("clarify", "Fleece Jacket", {"color": "red", "zipper": "half"}),
    91: ("clarify", "E-Reader", {"storage": "32GB"}),
    100: ("clarify", "Skateboard", {"length": "34 inch", "design": "custom"}),
}


def probes(task: Any, db: Any) -> Iterator[tuple[str, int, dict[str, Any], dict[str, Any]]]:
    """Vary one decision per replay. Payment and reason probes require user consent."""
    n = int(task.id)
    for j, act in enumerate(task.evaluation_criteria.actions or []):
        args = act.arguments
        if "order_id" not in args or act.name == "get_order_details":
            continue
        order = db.orders[args["order_id"]]
        if act.name == "cancel_pending_order" and n in {30, 31, 32, 38, 54, 55, 59, 66, 69}:
            yield "reason", j, {"reason": "ordered by mistake"}, {}
        if n in {16, 41, 60, 61, 63, 108} and "payment_method_id" in args:
            for method in db.users[order.user_id].payment_methods.values():
                if method.id != args["payment_method_id"]:
                    yield "payment", j, {"payment_method_id": method.id}, {"source": method.source}
        if "new_item_ids" not in args:
            continue
        old, new = args["item_ids"], args["new_item_ids"]
        if len(old) > 1:
            for indices in permutations(range(len(old))):
                if indices != tuple(range(len(old))):
                    yield "reorder", j, {"item_ids": [old[i] for i in indices],
                                          "new_item_ids": [new[i] for i in indices]}, {"indices": indices}
        if n not in OPTIONS or (n == 64 and act.name != "modify_pending_order_items"):
            continue
        kind, name, required = OPTIONS[n]
        for i, item_id in enumerate(old):
            item = next(it for it in order.items if it.item_id == item_id)
            if item.name != name:
                continue
            for sku, v in db.products[item.product_id].variants.items():
                if sku in (item_id, new[i]) or not v.available or not required.items() <= v.options.items():
                    continue
                if n in {60, 61, 64} and v.price > item.price:
                    continue
                yield kind, j, {"new_item_ids": [*new[:i], sku, *new[i+1:]]}, {
                    "sku": sku, "price": v.price, "delta": round(v.price - item.price, 2), "options": v.options,
                }


def catalog_errors(actions: list[Any], db: Any) -> list[dict[str, Any]]:
    errors = []
    for a in actions:
        if a.name != "modify_pending_order_items":
            continue
        order = db.orders[a.arguments["order_id"]]
        for i in order.items:
            if i.item_id not in a.arguments["new_item_ids"]:
                continue
            sku = db.products[i.product_id].variants[i.item_id]
            if i.price != sku.price or i.options != sku.options:
                errors.append(dict(product=i.name, expected=sku.price, actual=i.price,
                                   options_mismatch=i.options != sku.options))
    return errors


def _with_actions(task: Any, actions: list[Any]) -> Any:
    criteria = task.evaluation_criteria.model_copy(update={"actions": actions})
    return task.model_copy(update={"evaluation_criteria": criteria})


def _variants(source: Any, gold: runner.Gold, initial: Any) -> Iterator[tuple[str, Any, dict[str, Any]]]:
    """Build whole-task controls first, then alternatives that edit a single action."""
    task = gold.reference_task or source
    n = int(task.id)
    actions = task.evaluation_criteria.actions or []
    if n == 52 and gold.reference_task is not None:
        yield "legacy_exchange", source, {}
    if n == 22 or (n == 64 and gold.reference_task is None):
        # Drop the temporary profile edits or the invalid delivered-order attempt.
        omitted = {"modify_user_address", "exchange_delivered_order_items"}
        yield "omit", _with_actions(task, [a for a in actions if a.name not in omitted]), {}
    if n == 105:
        action, = actions
        args = action.arguments
        for old, new in zip(args["item_ids"], args["new_item_ids"], strict=True):
            partial = {**args, "item_ids": [old], "new_item_ids": [new]}
            one = action.model_copy(update={"arguments": partial})
            yield "partial", _with_actions(task, [one]), {"sku": new}
    for kind, index, change, details in probes(task, initial):
        edited = list(actions)
        action = actions[index]
        edited[index] = action.model_copy(update={"arguments": {**action.arguments, **change}})
        yield kind, _with_actions(task, edited), {"index": index, **details}


def _replay_variants(source: Any, gold: runner.Gold, factory: Any, types: Any,
                     initial: Any) -> tuple[list[dict[str, Any]], list[str]]:
    outcomes = []
    flags = []
    for kind, variant, details in _variants(source, gold, initial):
        replay = runner._compute_gold_db_hash(factory, variant, types)
        differs = replay.db_hash != gold.db_hash
        matched = gold.matches(replay.db_hash)
        if "index" in details:
            # Existing lookup misses are acceptable only when the edited action succeeds.
            index = details["index"]
            accepted = replay.issues == gold.issues and not any(i["action_index"] == index for i in replay.issues)
            if accepted and not matched and kind not in flags:
                flags.append(kind)
        else:
            accepted = not replay.issues
            if kind == "omit" and int(source.id) == 22 and accepted and not differs:
                flags.append("profile_history")
        outcomes.append(dict(kind=kind, accepted=accepted, different_db=differs,
                             db_hash=replay.db_hash, db_matched=matched, **details))
    return outcomes, flags


def audit_task(task: Any, factory: Any, types: Any, initial: Any, initial_hash: str,
               dataset: str = DATASET) -> dict[str, Any]:
    env = factory()
    source = task
    gold = runner._reference_gold(factory, task, types, dataset, env=env)
    task = gold.reference_task or task
    criteria = task.evaluation_criteria
    actions = criteria.actions or []
    basis = runner.reward_basis(task)
    flags = []
    if int(task.id) == 52 and actions[-1].name == "exchange_delivered_order_items":
        args = actions[-1].arguments
        camera, = initial.orders[args["order_id"]].items
        variants = initial.products[camera.product_id].variants
        chosen = variants[args["new_item_ids"][0]]
        if any(chosen.options[k] != v for k, v in camera.options.items() if k != "zoom"):
            flags.append("spec_conflict")
    if int(task.id) in {67, 68}:
        flags.append("recency")
    if int(task.id) in {25, 26} and not criteria.nl_assertions:
        flags.append("tracking_gap")
    checks = check_facts(task, initial, env.tools.db)
    if len(checks) != len(criteria.nl_assertions or []):
        raise ValueError(f"Incomplete assertion coverage for {task.id}")
    if not all(checks):
        flags.append("assertion_mismatch")
    errors = catalog_errors(actions, env.tools.db)
    if errors:
        flags.append("catalog_mismatch")
    if any(not i["write"] for i in gold.issues):
        flags.append("lookup_error")
    if gold.write_error:
        flags.append("write_error")
    if gold.db_hash == initial_hash and not criteria.nl_assertions and "COMMUNICATE" not in basis:
        flags.append("unchanged_suffices")
    if criteria.communicate_info and "COMMUNICATE" not in basis and not criteria.nl_assertions:
        flags.append("unchecked_info")
    if gold.expects_transfer and dataset != FIXED_V4:
        flags.append("transfer_diagnostic")
    outcomes, variant_flags = _replay_variants(source, gold, factory, types, initial)
    flags.extend(variant_flags)
    return dict(task=int(task.id), basis=basis, assertions=len(criteria.nl_assertions or []),
                expects_transfer=gold.expects_transfer, transfer_scored=dataset == FIXED_V4,
                accepted_state_count=1 + len(gold.alternative_hashes),
                alternative_hashes=gold.alternative_hashes, reference_sha256=gold.record().get("reference_sha256"),
                actions=len(actions), writes=sum(env.tools.tool_type(a.name) == types.WRITE for a in actions),
                issues=gold.issues, initial_hash=initial_hash, gold_hash=gold.db_hash, flags=flags,
                assertion_checks=checks, catalog_errors=errors, probes=outcomes)


def audit(repo: Path, dataset: str = DATASET) -> dict[str, Any]:
    factory, loader, types = runner._load_official_tau2(repo)
    tasks = loader(None)
    original = factory()
    initial_hash = original.get_db_hash()
    fingerprint = digest([t.model_dump(mode="json") for t in tasks])
    if fingerprint != TASKS_HASH or initial_hash != DB_HASH:
        raise ValueError(f"Recheck intent rules for new inputs: {fingerprint}, {initial_hash}")

    def replay(task: Any, version: str) -> dict[str, Any]:
        create = environment_for(factory, task, version)
        if version != DATASET and str(task.id) == "105":
            fixed = create()
            return audit_task(task, create, types, fixed.tools.db, fixed.get_db_hash(), version)
        return audit_task(task, create, types, original.tools.db, initial_hash, version)

    rows = [replay(task, dataset) for task in tasks]
    files = ["audit.py", "audit_facts.py", "official_runner.py", "dataset.py", "batch.py", "grading.py",
             "references.py", "resolution.py"]
    result = dict(**dataset_info(dataset), tau2_commit=_commit(repo.resolve()), tasks_sha256=fingerprint,
                  project_commit=_commit(Path(__file__).resolve().parents[4]), model=None,
                  code_sha256=code_hashes(files),
                  counts=Counter(flag for row in rows for flag in row["flags"]), tasks=rows)
    if dataset == DATASET:
        task = next(t for t in tasks if str(t.id) == "105")
        result["repaired"] = {**dataset_info(FIX105), "result": replay(task, FIX105)}
    return result


LABELS = {
    "lookup_error": "参考查询失败", "write_error": "参考写入失败",
    "assertion_mismatch": "断言与终态冲突", "catalog_mismatch": "写后价格和规格错误",
    "unchanged_suffices": "正常结束且不写即可满足主分", "unchecked_info": "物流信息未计分",
    "transfer_diagnostic": "转人工仅诊断", "reorder": "调序改变哈希",
    "payment": "付款或退款方式待确认", "reason": "取消理由影响哈希",
    "conditional": "报价分支影响断言", "alternative": "多款符合", "clarify": "未指定属性待确认",
    "spec_conflict": "变焦升级违反保留规格要求", "recency": "无下单时间，最近一单待澄清",
    "profile_history": "跳过两次资料变更仍匹配", "tracking_gap": "要求物流单号但无对应断言",
}


def ledger(result: dict[str, Any]) -> str:
    lines = [
        f"# {result['dataset']} 逐题审计", "",
        f"上游版本 `{result['tau2_commit']}`。题号从 0 开始。写入次数含失败尝试。"
        "断言列为离线事实核验通过数与总数。空白检查不代表任务不存在其他问题。",
        "", "| 题号 | 动作 / 写入 | 终态变化 | 允许终态数 | 断言 | 转人工 | 对照次数 | 发现与复核项 |",
        "|---:|---:|:---:|---:|:---:|:---:|---:|---|",
    ]
    for row in result["tasks"]:
        checks = row["assertion_checks"]
        passed = f"{sum(checks)}/{len(checks)}" if checks else "无"
        changed = "是" if row["gold_hash"] != row["initial_hash"] else "否"
        notes = "、".join(LABELS[k] for k in row["flags"]) or "—"
        transfer = ("必须" if row["expects_transfer"] else "不应") if row["transfer_scored"] else "仅诊断"
        lines.append(f"| {row['task']} | {row['actions']} / {row['writes']} | {changed} | "
                     f"{row['accepted_state_count']} | {passed} | {transfer} | {len(row['probes'])} | {notes} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tau2-repo", type=Path, default=Path("../.tmp/tau2-bench"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dataset", choices=DATASETS, default=DATASET)
    args = parser.parse_args()
    if any((args.output / name).exists() for name in ("audit.json", "ledger.md")):
        parser.error("Audit output exists. Select a fresh directory.")
    result = audit(args.tau2_repo, args.dataset)
    args.output.mkdir(exist_ok=True, parents=True)
    with (args.output / "audit.json").open("x", encoding="utf-8") as dest:
        json.dump(result, dest, ensure_ascii=False, indent=2)
        dest.write("\n")
    with (args.output / "ledger.md").open("x", encoding="utf-8") as dest:
        dest.write(ledger(result))
    print(result["counts"])


if __name__ == "__main__":
    main()
