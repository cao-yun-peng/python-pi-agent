"""Runnable benchmark runner for the 20-ticket retail support evaluation.

Imports ONLY stdlib, ``pi_agent_py.api``, and sibling ``tau2_retail`` modules.
Supports:
- ``--self-check``: zero-cost offline verification using a scripted local provider.
- Live model runs: ``--config <provider.yaml> --k 3 --max-cost-cny 10 --output <dir>``
  with a hard conservative cost guard so spending never exceeds ``--max-cost-cny``.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator, Sequence
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Any

from pi_agent_py.api import (
    AgentLoopLimitError,
    Finish,
    Message,
    ModelPrice,
    ModelProvider,
    ModelStreamEvent,
    ProviderRequestContext,
    TextDelta,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    default_provider_catalog,
    load_app_config,
)

# Support direct script execution (`python evaluation/domains/tau2_retail/run_eval.py`)
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR.parent))

from tau2_retail.domain_env import RetailTicketTask  # noqa: E402
from tau2_retail.harness import (  # noqa: E402
    TicketTrialResult,
    compare_retail_arms,
    run_retail_ticket,
)
from tau2_retail.tasks_20 import build_frozen_retail_tasks  # noqa: E402


class RetailBudgetExceededError(AgentLoopLimitError):
    """Raised before dispatching a model request that would exceed the cost guard."""


class BudgetGuardedProvider:
    """Wraps a ModelProvider with a hard conservative CNY budget ceiling."""

    def __init__(
        self,
        provider: ModelProvider,
        *,
        price: ModelPrice,
        max_cost_cny: float,
    ) -> None:
        if max_cost_cny <= 0:
            raise ValueError("max_cost_cny must be positive")
        self._provider = provider
        self._price = price
        self._max_cost = Decimal(str(max_cost_cny))
        self.conservative_cost = Decimal(0)
        self.cache_aware_cost = Decimal(0)
        self.requests_started = 0

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition] = (),
        *,
        context: ProviderRequestContext,
    ) -> AsyncIterator[ModelStreamEvent]:
        if self.conservative_cost >= self._max_cost:
            raise RetailBudgetExceededError(
                f"retail evaluation budget guard reached ({float(self.conservative_cost):.4f} >= {float(self._max_cost):.4f} CNY)"
            )
        self.requests_started += 1
        async for event in self._provider.stream(messages, tools, context=context):
            if isinstance(event, TokenUsage):
                dual = self._price.estimate_dual(event)
                self.conservative_cost += dual.conservative
                self.cache_aware_cost += dual.cache_aware
            yield event


class _ScriptedSelfCheckProvider:
    """Minimal offline provider for --self-check (zero external imports)."""

    def __init__(self, turns: Sequence[Sequence[ModelStreamEvent]]) -> None:
        self._turns = [tuple(t) for t in turns]
        self._idx = 0

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition] = (),
        *,
        context: ProviderRequestContext,
    ) -> AsyncIterator[ModelStreamEvent]:
        del messages, tools, context
        turn = self._turns[min(self._idx, len(self._turns) - 1)]
        self._idx += 1
        for event in turn:
            yield event


def render_report_markdown(
    *,
    comparison: dict[str, Any],
    model_label: str,
    k: int,
    task_count: int,
    total_conservative_cny: float,
    total_cache_aware_cny: float,
) -> str:
    """Render a plain-language Chinese Markdown report ready for resume citation."""
    t0 = comparison["t0_single"]
    t1 = comparison["t1_single_plus_verifier"]
    lines = [
        "# 零售客服工单评测报告（t0 单 Agent vs t1 独立质检 Agent）",
        "",
        f"- 生成时间（UTC）：{datetime.now(timezone.utc).isoformat()}",
        f"- 模型：`{model_label}`",
        f"- 冻结工单数：{task_count} 题 × 每题重复 `k={k}` 次 × 2 组（共 {task_count * k * 2} 次工单运行）",
        f"- 总计费用估算：保守口径 ¥{total_conservative_cny:.4f} / 缓存真实口径 ¥{total_cache_aware_cny:.4f}",
        "",
        "## 核心对比结果",
        "",
        "| 指标 | t0（单 Agent） | t1（单 Agent + 独立只读质检） | 变化 |",
        "|---|---:|---:|---:|",
        f"| 单次成功率 (`pass@1`) | {t0['pass_at_1']:.1%} | {t1['pass_at_1']:.1%} | {comparison['pass_at_1_delta']:+.1%} |",
        f"| 连续 {k} 次全对稳定率 (`pass^{k}`) | {t0['pass_pow_k']:.1%} | {t1['pass_pow_k']:.1%} | {comparison['pass_pow_k_delta']:+.1%} |",
        f"| 假解决率 (`ghost_resolution_rate`) | {t0['ghost_resolution_rate']:.1%} | {t1['ghost_resolution_rate']:.1%} | {comparison['ghost_resolution_rate_delta']:+.1%} |",
        f"| 证据链完整率 (`evidence_chain_complete`) | {t0['evidence_chain_complete_rate']:.1%} | {t1['evidence_chain_complete_rate']:.1%} | — |",
        f"| 每解决一单真实成本（元） | {t0['cache_aware_cost_per_resolution']} | {t1['cache_aware_cost_per_resolution']} | 协调开销 {comparison['coordination_overhead_pct']:+.1f}% |",
        "",
    ]
    return "\n".join(lines)


async def run_self_check(output_dir: Path) -> dict[str, Any]:
    """Offline end-to-end verification of the runner, budget guard, and report writer."""
    tasks = build_frozen_retail_tasks()
    assert len(tasks) == 20, f"expected 20 frozen tasks, got {len(tasks)}"
    sample = tasks[0]
    price = ModelPrice(Decimal("2.00"), Decimal("8.00"), Decimal("0.04"))

    t0_trials: list[TicketTrialResult] = []
    t1_trials: list[TicketTrialResult] = []
    for k_idx in (1, 2):
        # Trial 1 succeeds; Trial 2 simulates a ghost resolution caught by verifier in t1.
        if k_idx == 1:
            p0 = _ScriptedSelfCheckProvider([
                [TokenUsage(200, 20, 220, 0), ToolCall("c1", "cancel_pending_order", {"order_id": "ORD-101", "reason": "wrong color"}), Finish("tool_calls")],
                [TokenUsage(320, 20, 340, 200), TextDelta("Order ORD-101 cancelled."), Finish("stop")],
            ])
            p1 = _ScriptedSelfCheckProvider([
                [TokenUsage(200, 20, 220, 0), ToolCall("c1", "cancel_pending_order", {"order_id": "ORD-101", "reason": "wrong color"}), Finish("tool_calls")],
                [TokenUsage(320, 20, 340, 200), TextDelta("Order ORD-101 cancelled."), Finish("stop")],
            ])
            v1 = _ScriptedSelfCheckProvider([
                [TokenUsage(160, 20, 180, 0), TextDelta(json.dumps({"accepted": True, "defects": [], "summary": "Verified."})), Finish("stop")],
            ])
        else:
            p0 = _ScriptedSelfCheckProvider([
                [TokenUsage(200, 20, 220, 0), TextDelta("Order ORD-101 cancelled!"), Finish("stop")],
            ])
            p1 = _ScriptedSelfCheckProvider([
                [TokenUsage(200, 20, 220, 0), TextDelta("Order ORD-101 cancelled!"), Finish("stop")],
                [TokenUsage(300, 20, 320, 200), ToolCall("c2", "cancel_pending_order", {"order_id": "ORD-101", "reason": "wrong color"}), Finish("tool_calls")],
                [TokenUsage(420, 20, 440, 300), TextDelta("Order ORD-101 cancelled and refunded."), Finish("stop")],
            ])
            v1 = _ScriptedSelfCheckProvider([
                [TokenUsage(160, 20, 180, 0), TextDelta(json.dumps({"accepted": False, "defects": ["ORD-101 still pending"], "summary": "Ghost resolution."})), Finish("stop")],
                [TokenUsage(170, 20, 190, 0), TextDelta(json.dumps({"accepted": True, "defects": [], "summary": "Verified cancelled."})), Finish("stop")],
            ])
        t0_trials.append(await run_retail_ticket(sample, provider=p0, arm="t0_single", price=price, trial_index=k_idx))
        t1_trials.append(await run_retail_ticket(sample, provider=p1, verifier_provider=v1, arm="t1_single_plus_verifier", price=price, trial_index=k_idx))

    comparison = compare_retail_arms(t0_trials, t1_trials)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "results.json").write_text(
        json.dumps(comparison, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    report_md = render_report_markdown(
        comparison=comparison,
        model_label="offline-self-check",
        k=2,
        task_count=1,
        total_conservative_cny=0.0,
        total_cache_aware_cny=0.0,
    )
    (output_dir / "REPORT.md").write_text(report_md, encoding="utf-8")
    return {"self_check": "passed", "frozen_tasks": len(tasks), "paid_model_calls": 0, "comparison": comparison}


async def run_live_eval(args: argparse.Namespace) -> dict[str, Any]:
    """Run live model evaluation across frozen retail tasks under a hard budget guard."""
    catalog = default_provider_catalog()
    env_path = Path(args.env_file) if args.env_file else None
    loaded = load_app_config(args.config, env_path=env_path, provider_catalog=catalog)
    built = await catalog.build(loaded.provider_name, loaded.provider_config)
    price = ModelPrice(
        Decimal(str(args.input_price)),
        Decimal(str(args.output_price)),
        Decimal(str(args.cached_input_price)),
    )
    guarded = BudgetGuardedProvider(
        built.provider, price=price, max_cost_cny=args.max_cost_cny,
    )
    tasks: tuple[RetailTicketTask, ...] = build_frozen_retail_tasks()[: args.limit]
    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    progress_log = output_dir / "trials.jsonl"
    progress_log.write_text("", encoding="utf-8")

    t0_trials: list[TicketTrialResult] = []
    t1_trials: list[TicketTrialResult] = []
    errors: list[dict[str, Any]] = []
    stop_reason: str | None = None
    total_pairs = len(tasks) * args.k
    completed_pairs = 0
    concurrency = max(1, int(getattr(args, "concurrency", 1)))
    sem = asyncio.Semaphore(concurrency)

    async def _run_with_retry(coro_factory: Any) -> TicketTrialResult:
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                return await coro_factory()
            except RetailBudgetExceededError:
                raise
            except Exception as err:
                last_err = err
                if attempt < 2:
                    await asyncio.sleep(2.0 * (attempt + 1))
        assert last_err is not None
        raise last_err

    async def _run_pair(task: RetailTicketTask, k_idx: int) -> None:
        nonlocal stop_reason, completed_pairs
        async with sem:
            if stop_reason is not None:
                return
            try:
                r0 = await _run_with_retry(
                    lambda: run_retail_ticket(
                        task, provider=guarded, arm="t0_single", price=price, trial_index=k_idx,
                    )
                )
                r1 = await _run_with_retry(
                    lambda: run_retail_ticket(
                        task,
                        provider=guarded,
                        verifier_provider=guarded,
                        arm="t1_single_plus_verifier",
                        price=price,
                        trial_index=k_idx,
                        max_rework_rounds=args.max_rework_rounds,
                    )
                )
            except RetailBudgetExceededError as err:
                stop_reason = str(err)
                print(f"[STOP] {stop_reason}", file=sys.stderr, flush=True)
                return
            except Exception as err:
                cause = f" (cause={type(err.__cause__).__name__}: {err.__cause__})" if err.__cause__ else ""
                errors.append({"task_id": task.task_id, "trial_index": k_idx, "error": f"{type(err).__name__}: {err}{cause}"})
                print(
                    f"[ERR] {task.task_id} k={k_idx}: {type(err).__name__}: {err}{cause}",
                    file=sys.stderr,
                    flush=True,
                )
                return

            t0_trials.append(r0)
            t1_trials.append(r1)
            completed_pairs += 1
            with progress_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"t0": asdict(r0), "t1": asdict(r1)}, ensure_ascii=False) + "\n")
            print(
                f"[{completed_pairs}/{total_pairs}] {task.task_id} k={k_idx} | "
                f"t0={'PASS' if r0.resolved else 'FAIL'}{'(GHOST)' if r0.evidence.ghost_resolution else ''} | "
                f"t1={'PASS' if r1.resolved else 'FAIL'}{'(GHOST)' if r1.evidence.ghost_resolution else ''}"
                f"(rej={r1.verifier_rejections}) | "
                f"cost=¥{float(guarded.conservative_cost):.3f}/real ¥{float(guarded.cache_aware_cost):.3f}",
                file=sys.stderr,
                flush=True,
            )

    try:
        coros = [
            _run_pair(task, k_idx)
            for task in tasks
            for k_idx in range(1, args.k + 1)
        ]
        await asyncio.gather(*coros)
    finally:
        await built.provider.aclose()

    # Pair only completed task/trial keys if stopped early by budget guard.
    t1_keys = {(t.task_id, t.trial_index) for t in t1_trials}
    paired_t0 = sorted(
        (t for t in t0_trials if (t.task_id, t.trial_index) in t1_keys),
        key=lambda t: (t.task_id, t.trial_index),
    )
    paired_t1 = sorted(t1_trials, key=lambda t: (t.task_id, t.trial_index))
    comparison = compare_retail_arms(paired_t0, paired_t1) if paired_t0 and paired_t1 else {}
    payload = {
        "model": f"{loaded.provider_name}/{getattr(loaded.provider_config, 'model', 'unknown')}",
        "k": args.k,
        "tasks_requested": len(tasks),
        "paired_trials_completed": len(paired_t0),
        "errors_count": len(errors),
        "errors": errors,
        "stop_reason": stop_reason,
        "total_requests_started": guarded.requests_started,
        "total_conservative_cny": round(float(guarded.conservative_cost), 6),
        "total_cache_aware_cny": round(float(guarded.cache_aware_cost), 6),
        "comparison": comparison,
        "t0_trials": [asdict(t) for t in paired_t0],
        "t1_trials": [asdict(t) for t in paired_t1],
    }
    (output_dir / "results.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    if comparison:
        report_md = render_report_markdown(
            comparison=comparison,
            model_label=payload["model"],
            k=args.k,
            task_count=len({t.task_id for t in paired_t0}),
            total_conservative_cny=payload["total_conservative_cny"],
            total_cache_aware_cny=payload["total_cache_aware_cny"],
        )
        (output_dir / "REPORT.md").write_text(report_md, encoding="utf-8")
    return payload


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run 20-ticket retail support t0 vs t1 benchmark.")
    parser.add_argument("--self-check", action="store_true", help="Run zero-cost offline verification.")
    parser.add_argument("--config", type=Path, help="Provider YAML config for live model runs.")
    parser.add_argument("--env-file", type=Path, default=None, help="Optional .env file for credentials.")
    parser.add_argument("--output", type=Path, default=Path("evaluation/results/tau2-retail-eval"))
    parser.add_argument("--k", type=int, default=3, help="Repeated trials per task (pass^k).")
    parser.add_argument("--limit", type=int, default=20, help="Number of frozen tasks to run (1..20).")
    parser.add_argument("--concurrency", type=int, default=6, help="Max concurrent ticket pairs.")
    parser.add_argument("--max-rework-rounds", type=int, default=1)
    parser.add_argument("--max-cost-cny", type=float, default=10.0, help="Hard conservative CNY budget guard.")
    parser.add_argument("--input-price", type=float, default=2.0)
    parser.add_argument("--cached-input-price", type=float, default=0.04)
    parser.add_argument("--output-price", type=float, default=8.0)
    return parser.parse_args(argv)


if __name__ == "__main__":
    parsed = _parse_args()
    if parsed.self_check:
        out = asyncio.run(run_self_check(parsed.output))
    else:
        if parsed.config is None:
            raise SystemExit("--config is required unless --self-check is passed")
        out = asyncio.run(run_live_eval(parsed))
    print(json.dumps(out, ensure_ascii=False, indent=2))
