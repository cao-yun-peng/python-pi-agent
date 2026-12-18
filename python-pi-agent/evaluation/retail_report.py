"""Offline paired analysis for the frozen retail study. Never export raw dialogue."""
from __future__ import annotations

from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
from random import Random
from statistics import stdev
from typing import Any

Row = dict[str, Any]
ARMS = ("t0", "t1")
PILOT = {40, 17, 39, 66, 113, 44, 20, 106, 0, 26, 5, 22, 78, 91, 61, 64, 105}
PAIR_LABELS = ("纠错挽回", "误拦致败", "评分冲突", "分叉波动", "其他", "证据不足")
EVENT_LABELS = ("有效拦截", "误拦", "无结论", "拦截证据不足")


def read(path: Path) -> Row:
    obj = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(obj, dict):
        raise ValueError(f"{path.name} 应为 JSON 对象")
    return obj


def lines(path: Path) -> list[Row]:
    return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]


def validate(rows: list[Row]) -> None:
    seen: set[str] = set()
    for row in rows:
        a, b = row["t0"], row["t1"]
        key = a["task_id"]
        if (key in seen or key not in {str(i) for i in range(114)} or key != b["task_id"]
                or a["arm"] != "t0_single" or b["arm"] != "t1_structured_prewrite"
                or any(type(t["trial_index"]) is not int or t["trial_index"] != 1
                       or type(t["resolved"]) is not bool for t in (a, b))
                or a["fork_digest"] != b["fork_digest"]
                or bool(a["write_calls"]) != bool(a["fork_digest"])
                or (not a["fork_digest"] and (a["resolved"] != b["resolved"]
                                               or b["verifier_rejections"] or b["write_calls"]))):
            raise ValueError(f"配对、分叉或唯一性校验失败，题号 {key}")
        seen.add(key)


def pairs(directory: Path, data: Row | None, *, allow_newer: bool = False) -> list[Row]:
    log = directory / "trials.jsonl"
    rows = lines(log) if log.exists() else []
    validate(rows)
    if data is not None:
        # The runner appends pairs in completion order, then sorts results on clean exit.
        count = data["paired_trials_completed"]
        prior = sorted(rows[:count], key=lambda r: int(r["t0"]["task_id"]))
        if count != len(prior) or (not allow_newer and count != len(rows)) or any(
                data[f"{arm}_trials"] != [r[arm] for r in prior] for arm in ARMS):
            raise ValueError(f"{directory.name} 的结果与配对日志不一致")
    return sorted(rows, key=lambda r: int(r["t0"]["task_id"]))


def effect(rows: list[Row]) -> tuple[int, int, int, int]:
    outcomes = Counter((r["t0"]["resolved"], r["t1"]["resolved"]) for r in rows)
    both = outcomes[True, True]
    wins, losses = outcomes[False, True], outcomes[True, False]
    return both + losses, both + wins, wins, losses


def inspect(directory: Path, row: Row, issues: list[str]) -> list[str]:
    decisions: list[str] = []
    for arm in ARMS if row["t0"]["fork_digest"] else ("t0",):
        folder = directory / arm
        timeline = folder / "timeline.json"
        if not (folder / "agent.jsonl").is_file() or not timeline.is_file():
            issues.append(f"{folder.as_posix()} 缺轨迹")
            continue
        trace = read(timeline)
        if trace["result"] != row[arm]:
            issues.append(f"{folder.as_posix()} 轨迹与结果不符")
            continue
        if arm == "t1":
            decisions = [e["decision"] for e in trace["events"] if e.get("kind") == "prewrite_verdict"]
            if (decisions.count("ALLOW") != row[arm]["write_calls"]
                    or len(decisions) - decisions.count("ALLOW") != row[arm]["verifier_rejections"]):
                issues.append(f"{folder.as_posix()} 审批次数不符")
    return decisions


def review(path: Path, entries: list[Row]) -> Counter[str]:
    fields = ["id", "outcome", "decision", "sequence", "trace", "label"]
    labels: dict[str, str] = {}
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != fields:
                raise ValueError("review.csv 表头有变化，请保留原始列")
            for old in reader:
                if old["id"] in labels:
                    raise ValueError("复核表有重复编号")
                labels[old["id"]] = old["label"].strip()
    counts: Counter[str] = Counter()
    for entry in entries:
        label = labels.pop(entry["id"], "")
        is_pair = entry["decision"] == "PAIR"
        if (label and label not in (PAIR_LABELS if is_pair else EVENT_LABELS)
                or label == "纠错挽回" and entry["outcome"] != "胜"
                or label == "误拦致败" and entry["outcome"] != "负"
                or label in ("纠错挽回", "误拦致败")
                and not any(d in entry["sequence"] for d in ("BLOCK", "NEED_CONFIRMATION", "INCONCLUSIVE"))):
            raise ValueError(f"复核标签不合法 {entry['id']}")
        entry["label"] = label
        counts[label or ("待复核配对" if is_pair else "待复核拦截")] += 1
    if any(labels.values()):
        raise ValueError("复核记录与当前轨迹不符，保留原表")
    temp = path.with_suffix(".tmp")
    with temp.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(entries)
    temp.replace(path)
    return counts


def stability(rows: list[Row], deltas: list[float]) -> list[str]:
    groups: dict[int, list[Row]] = defaultdict(list)
    for row in rows:
        groups[int(row["t0"]["task_id"])].append(row)
    scores = [effect(g)[:2] for g in groups.values()]
    diffs = [b - a for a, b in scores]
    rng = Random(300)
    draws = sorted(100 * sum(rng.choices(diffs, k=114)) / 570 for _ in range(10000))
    subset = [r for r in rows if int(r["t0"]["task_id"]) not in PILOT]
    a, b, _, _ = effect(subset)
    result = [
        f"五轮净变化均值 {sum(deltas)/5:+.2f} 个百分点，样本标准差 {stdev(deltas):.2f}，"
        f"范围 {min(deltas):+.2f} 至 {max(deltas):+.2f}，正收益 {sum(d > 0 for d in deltas)}/5 轮。",
        f"按题汇总，T1 通过次数更多、相同、更少分别有 {sum(d > 0 for d in diffs)}、"
        f"{diffs.count(0)}、{sum(d < 0 for d in diffs)} 题。按题配对重采样的净变化 95% 区间"
        f"为 [{draws[249]:+.2f}, {draws[9749]:+.2f}] 个百分点。每次有放回抽取 114 题，"
        "保留每题五对，重复 10000 次，种子 300。区间描述题目构成的不确定性。",
        "", "|组别|0 次通过|1 次|2 次|3 次|4 次|5 次全过|至少一次通过|",
        "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for i in range(2):
        counts = Counter(s[i] for s in scores)
        cells = "|".join(str(counts[n]) for n in range(5))
        result.append(f"|T{i}|{cells}|{counts[5]}/114 ({counts[5]/114:.2%})|"
                      f"{114-counts[0]}/114 ({1-counts[0]/114:.2%})|")
    result.append("")
    for arm in ARMS:
        rates = [100 * sum(r[arm]["resolved"] for r in rows[start:start+114]) / 114
                 for start in range(0, 570, 114)]
        result.append(f"{arm.upper()} 五轮解决率范围 {min(rates):.2f}% 至 {max(rates):.2f}%，"
                      f"样本标准差 {stdev(rates):.2f} 个百分点。")
    result += ["", f"排除 Phase 7.3 的 16 题及 105 题后，97 题共 485 对。T0 {a}/485，T1 {b}/485，"
               f"净变化 {100*(b-a)/485:+.2f} 个百分点。此项仅用于敏感性分析。"]
    return result


def render(out: Path, manifest: Row) -> None:
    rows: list[Row] = []
    entries: list[Row] = []
    issues: list[str] = []
    rounds: list[str] = []
    deltas: list[float] = []
    decisions: Counter[str] = Counter()
    cost = Counter[str]()
    for number in range(1, 6):
        folder = out / f"round-{number}"
        if not folder.exists():
            continue
        result = folder / "results.json"
        data = read(result) if result.exists() else None
        group = pairs(folder, data, allow_newer=True)
        if data and len(group) > data["paired_trials_completed"]:
            data = None
        if data is None or data["stop_reason"] or data["errors_count"]:
            issues.append(f"第 {number} 轮未结算或异常停止，详见该轮 results.json 和启动记录")
        a, b, wins, losses = effect(group)
        n = len(group)
        if not n:
            continue
        rows.extend(group)
        deltas.append(100*(b-a)/n)
        rounds.append(f"|{number}|{n}|{a} ({a/n:.2%})|{b} ({b/n:.2%})|{wins}|{losses}|{deltas[-1]:+.2f}|")
        for kind in ("cache_aware", "conservative"):
            cost[kind] += (data[f"completed_pairs_{kind}_cny"] if data else sum(
                r["t0"][kind+"_cost"] + r["t1"][kind+"_cost"] - r["t1"]["shared_"+kind+"_cost"]
                for r in group))
        for row in group:
            task = int(row["t0"]["task_id"])
            trace = folder / f"traces/task-{task:03d}/trial-001"
            for arm in ARMS:
                if row[arm]["grading_error"] is not None:
                    issues.append(f"第 {number} 轮第 {task} 题 {arm} grading_error")
            seq = inspect(trace, row, issues)
            decisions.update(seq)
            diff = int(row["t1"]["resolved"]) - int(row["t0"]["resolved"])
            if diff or row["t1"]["verifier_rejections"]:
                key = f"R{number}-T{task:03d}"
                common = dict(outcome={1:"胜", -1:"负", 0:"平"}[diff],
                              sequence=" / ".join(seq), trace=trace.relative_to(out).as_posix())
                entries.append(dict(id=key, decision="PAIR", **common))
                entries.extend(dict(id=f"{key}-V{i}", decision=d, **common)
                               for i, d in enumerate(seq) if d != "ALLOW")

    counts = review(out / "review.csv", entries)
    launches = lines(out / "budget.jsonl") if (out / "budget.jsonl").exists() else []
    paid = [e for e in launches if e["event"] == "end"]
    missing = len(launches) - 2*len(paid)
    n = len(rows)
    if not n:
        (out / "STABILITY.zh.md").write_text("已完成 0/570 对，暂无可用结果。\n", encoding="utf-8")
        return
    a, b, wins, losses = effect(rows)
    blocked = [r for r in rows if r["t1"]["verifier_rejections"]]
    _, recovered, bw, bl = effect(blocked)
    rejects = sum(r["t1"]["verifier_rejections"] for r in blocked)
    forked = sum(bool(r["t0"]["fork_digest"]) for r in rows)
    c0, c1 = (sum(r[arm]["cache_aware_cost"] for r in rows) for arm in ARMS)
    overhead = f"{(c1-c0)/c0:+.2%}" if c0 else "无基准"
    pending = counts["待复核配对"] + counts["待复核拦截"]
    status = "待验收" if n != 570 or issues or pending or missing else "已复核"
    md = [
        f"# 零售写前审批实验 · {status}", "",
        f"完成 {n}/570 对，{forked} 对到达首次写入，{n-forked} 对共享全程及评分。"
        "按 resolved 计算最终解决率，包含未写入题。每题重复五轮，同题重复观测相关。",
        "", "|组别|解决数|解决率|相对 T0 净胜|单组估算（含缓存）|",
        "|---|---:|---:|---:|---:|",
        f"|T0 直接执行|{a}/{n}|{a/n:.2%}|基线|¥{c0:.4f}|",
        f"|T1 写前审批|{b}/{n}|{b/n:.2%}|{b-a:+d} 对，{100*(b-a)/n:+.2f} 个百分点|¥{c1:.4f}|",
        "", f"T1 胜 {wins} 对，负 {losses} 对，平 {n-wins-losses} 对。", "",
        "## 逐轮稳定性", "", "|轮|配对|T0|T1|胜|负|净变化（百分点）|",
        "|---|---:|---:|---:|---:|---:|---:|", *rounds, "",
        *(stability(rows, deltas) if n == 570 else ["未满五轮，暂不报告全过率和区间。"]),
        "", "## 纠错收益和误拦截", "",
        f"共拦截 {rejects} 次，涉及 {len(blocked)} 对，拦后 T1 解决 {recovered} 对。"
        f"其中 T1 胜 {bw} 对、负 {bl} 对。未拦截的配对中 T1 胜 {wins-bw} 对、负 {losses-bl} 对。"
        "分叉后客服、模拟用户和裁判均可能变化，拦后解决不能直接归因于审批。",
        f"可核验审批中，放行 {decisions['ALLOW']} 次，拒绝 {decisions['BLOCK']} 次，"
        f"要求确认 {decisions['NEED_CONFIRMATION']} 次，无结论 {decisions['INCONCLUSIVE']} 次。",
        "", "人工复核见 review.csv。仅列已有标注，空白表示尚无结论。",
        f"待复核配对 {counts['待复核配对']} 对，待复核拦截 {counts['待复核拦截']} 次。",
    ]
    for unit, labels in (("对", PAIR_LABELS), ("次", EVENT_LABELS)):
        if any(counts[k] for k in labels):
            md.append("、".join(f"{k} {counts[k]} {unit}" for k in labels if counts[k]) + "。")
    if rejects and not counts["待复核拦截"] and not issues:
        md.append(f"确认误拦占全部拦截 {counts['误拦']}/{rejects} = {counts['误拦']/rejects:.2%}，"
                  "分母包含无结论。未标注全部正确提案，无法计算经典假阳性率。")
    md.extend([
        "", "## 成本", "",
        f"单组均包含共享前缀，T1 相对 T0 增量 ¥{c1-c0:+.4f}（{overhead}），"
        f"每对增量 ¥{(c1-c0)/n:+.5f}，含分叉后的对话和判分变化。",
        f"完整配对去重后，计缓存 ¥{cost['cache_aware']:.4f}，保守 ¥{cost['conservative']:.4f}。",
        f"已结算 {len(paid)} 次启动（含未配对尝试），计缓存 ¥{sum(e['cached'] for e in paid):.4f}，"
        f"保守 ¥{sum(e['conservative'] for e in paid):.4f}。未结算 {missing} 次，缺失费用需查账。"
        "均为按用量估算，最终以供应商账单为准。",
        "", "## 复现与限制", "",
        f"{manifest['dataset']}，{manifest['protocol']}，{manifest['model']}。"
        f"每轮 k=1，并发 4，上限 15 轮，persona_seed={manifest['persona_seed']}，"
        f"采样设置 `{json.dumps(manifest['sampling'])}`，每百万输入、缓存输入、输出价格 {manifest['prices']} 元。",
        f"项目 `{manifest['project_commit']}`，τ² `{manifest['tau2_commit']}`，"
        f"适配器 `{manifest['adapter_sha256']}`，参考答案 `{manifest['gold_sha256']}`。",
        "本地修订数据集含调试题，属于内部回测。模型未固定采样种子。共享前缀只控制首次写入前的差异。",
        "", f"核验异常 {len(issues)} 项。", *[f"- {s}" for s in issues],
    ])
    if n == 570 and not issues:
        md.extend([
            "", "## 简历要点与面试线索", "",
            f"- 搭建覆盖 114 道零售任务的配对评测，隔离数据库并复用首次写入前的模型交互。"
            f"五轮共 570 对，直接执行和写前审批的最终解决率分别为 {a/n:.2%} 和 {b/n:.2%}。",
            f"- 对 7 类写工具实施结构化审批，记录 {rejects} 次拦截，"
            f"量化五轮任务解决率净变化（{100*(b-a)/n:+.2f} 个百分点）和单组估算成本变化（{overhead}）。",
            "", "面试时结合客户授权、首次提案、审批证据、后续动作和最终判分解释胜负。"
            "下列案例仅索引已人工标注的配对，原始记录留在本地。",
            *[f"- {entry['id']} {entry['label']}，审批顺序 {entry['sequence']}"
              for entry in entries if entry["label"] in ("纠错挽回", "误拦致败", "评分冲突")],
        ])
    (out / "STABILITY.zh.md").write_text("\n".join(md)+"\n", encoding="utf-8")
