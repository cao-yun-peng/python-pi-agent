"""Run five separate, frozen k=1 rounds. Without --run/--resume only offline work is allowed."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import retail_report as report

PROJECT = Path(__file__).resolve().parents[1]
ROOT = PROJECT.parent
DEFAULT = ROOT / ".tmp/retail_full_v4_prewrite_x5"


def reference() -> dict[str, Any]:
    return report.read(Path(__file__).with_name("retail_stability_manifest.json"))


def invoke(directory: Path, *, budget: float | None = None, resume: bool = False) -> None:
    cmd = [sys.executable, "-B", "-m", "tau2_retail.official_runner",
           "--arm-mode", "prewrite", "--dataset", "retail_en_114_fixed_v4",
           "--split", "all", "--start", "0", "--limit", "114", "--k", "1",
           "--max-turns", "15", "--concurrency", "4", "--save-traces",
           "--config", "../.tmp/evaluation/agent-fast.yaml", "--env-file", "../.env",
           "--output", str(directory)]
    if budget is None:
        cmd.append("--preflight-only")
    else:
        cmd.extend(["--max-cost-cny", str(budget)])
        if resume:
            cmd.append("--resume")
    env = dict(os.environ, PYTHONUTF8="1",
               PYTHONPATH=os.pathsep.join(("src", "evaluation/domains")))
    subprocess.run(cmd, cwd=PROJECT, env=env, check=True,
                   stdout=subprocess.DEVNULL if budget is None else None)


def check(directory: Path, expected: dict[str, Any]) -> None:
    actual = report.read(directory / "manifest.json")
    changed = sorted(k for k in actual.keys() | expected.keys()
                     if k not in actual or k not in expected or actual[k] != expected[k])
    if changed:
        raise ValueError(f"{directory.name} 清单不匹配，停止运行 {changed}")
    gold = report.read(directory / "gold_preflight.json")
    if gold["task_count"] != 114 or gold["gold_write_error_tasks"] != []:
        raise ValueError("参考回放未通过")


def pinned() -> dict[str, Any]:
    expected = reference()
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if head != expected["project_commit"]:
        # Accept only commits that package this experiment, never a change to the harness.
        paths = subprocess.check_output(
            ["git", "diff", "--name-only", expected["project_commit"], head],
            cwd=ROOT, text=True).splitlines()
        allowed = {"python-pi-agent/" + name for name in (
            "evaluation/retail_stability.py", "evaluation/retail_report.py",
            "evaluation/retail_stability_manifest.json", "tests/test_tau2_stability.py",
            "evaluation/domains/tau2_retail/STABILITY.zh.md")}
        if set(paths) - allowed:
            raise ValueError("项目提交涉及实验脚本以外的改动，请先核对冻结版本")
        print(f"实验脚本提交 {head}，评测基准 {expected['project_commit']}")
        expected["project_commit"] = head
    return expected


def launch(out: Path, manifest: dict[str, Any], remaining: float, resume: bool) -> None:
    ledger = out / "budget.jsonl"
    if resume:
        history = report.lines(ledger)
        if not history or remaining > history[-1]["remaining"]:
            raise ValueError("请核对上一次启动的消耗，仅传入剩余预算")
    else:
        if ledger.exists() or any(out.glob("round-*")):
            raise ValueError("已有实验，请核对余额后使用 --resume")
        ledger.touch(exist_ok=False)

    def record(**entry: object) -> None:
        with ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"round": number, "remaining": remaining, **entry}) + "\n")

    for number in range(1, 6):
        directory = out / f"round-{number}"
        result = directory / "results.json"
        if directory.exists():
            check(directory, manifest)
            if result.exists():
                previous = report.read(result)
                report.pairs(directory, previous, allow_newer=True)
                if previous["paired_trials_completed"] == 114:
                    if previous["errors_count"] or previous["stop_reason"]:
                        print(f"第 {number} 轮有异常，保留原记录，已完成的配对不会重跑")
                    continue
        else:
            if remaining <= 0:
                raise SystemExit("五轮共享预算已用完")
            directory.mkdir()
            # official_runner compares its freshly computed inputs before building the client.
            for name in ("manifest.json", "gold_preflight.json"):
                (directory / name).write_bytes((out / "preflight" / name).read_bytes())
        if remaining <= 0:
            raise SystemExit("五轮共享预算已用完")
        print(f"第 {number}/5 轮，剩余保守护栏 ¥{remaining:.6f}", flush=True)
        record(event="start")
        invoke(directory, budget=remaining, resume=(directory / "launches.jsonl").exists())
        data = report.read(result)
        charge = data["total_conservative_cny"]
        remaining = round(remaining - charge, 6)
        record(event="end", conservative=charge, cached=data["total_cache_aware_cny"],
               errors=data["errors_count"], stopped=bool(data["stop_reason"]))
        report.pairs(directory, data)
        if data["errors_count"] or data["stop_reason"] or data["paired_trials_completed"] != 114:
            raise SystemExit(f"第 {number} 轮未通过验收，已停止。请查看 results.json 并核对余额")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--run", action="store_true", help="付费运行五轮")
    mode.add_argument("--resume", action="store_true", help="付费续跑，先核对已消耗金额")
    mode.add_argument("--report", action="store_true", help="仅离线汇总与更新复核表")
    parser.add_argument("--out", type=Path, default=DEFAULT)
    parser.add_argument("--budget-cny", type=float)
    parser.add_argument("--remaining-cny", type=float)
    args = parser.parse_args(argv)
    if (args.run != (args.budget_cny is not None)
            or args.resume != (args.remaining_cny is not None)):
        parser.error("--run 需配 --budget-cny，--resume 需配 --remaining-cny")
    budget = args.remaining_cny if args.resume else args.budget_cny
    if budget is not None and (not math.isfinite(budget) or budget <= 0):
        parser.error("预算应为有限正数")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    print(out, flush=True)
    if args.report:
        expected = reference()
        if (out / "preflight/manifest.json").is_file():
            expected["project_commit"] = report.read(out / "preflight/manifest.json")["project_commit"]
    else:
        expected = pinned()
        invoke(out / "preflight")
        check(out / "preflight", expected)
        print("114 题参考回放和冻结清单核对通过，模型", expected["model"], flush=True)
        if budget is None:
            return
    try:
        if budget is not None:
            launch(out, expected, budget, args.resume)
    finally:
        if any(out.glob("round-*")):
            for directory in out.glob("round-*"):
                check(directory, expected)
            report.render(out, expected)
            print(out / "STABILITY.zh.md")


if __name__ == "__main__":
    main()
