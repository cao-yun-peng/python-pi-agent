# 第 67 章：跨域基座验证——客服工单适配器与可审计解决证据链

> 对应 ADR：[0068](../docs/adr/0068-tau2-domain-adapter-and-auditable-outcome.md)。离线示例：[71_tau2_offline_auditable_ticket.py](../examples/71_tau2_offline_auditable_ticket.py)。

## 1 要解决的问题

如果一个 Agent Harness 只能在写代码场景下跑，很难证明它的抽象边界是通用的。本章把 `python-pi-agent` 迁移到**带副作用的零售客服工单域**（τ²-bench 风格 `reward_basis=["DB"]`），同时回答三个工程问题：

1. **基座可复用性**：能不能一行核心代码不改、只导入 `pi_agent_py.api` 就搭起完整的新业务 Agent？
2. **治理“幽灵解决”**：当 Agent 口头安抚客户“订单已取消”但实际没有改库时，如何用 durable event log 确定性抓出来？
3. **验证节点的真实账单**：加上一个干净上下文独立审计验证器（`t1_single_plus_verifier`），`pass^k` 与幽灵解决率改善了多少，付出的 `coordination_overhead_pct` 是多少？

## 2 架构落点（`evaluation/domains/tau2_retail/`）

- **`domain_env.py`**：可哈希的 `RetailDatabase`（`canonical_db_hash` 确定性比对终态）、5 个声明了 `side_effects` 与 `requires_approval` 的客服工具、以及记录每笔授权决定的 `RecordingApprovalPolicy`。
- **`harness.py`**：
  - `ResolutionEvidenceBundle`：把 durable log 里的每次写操作（`event_id` / `run_id` / `turn_id` / `call_id`）与审批记录、DB 终态哈希对账，直接计算 `ghost_resolution` 与 `evidence_chain_complete`；
  - `run_retail_ticket()` & `compare_retail_arms()`：对比 `t0_single` 与 `t1_single_plus_verifier`，输出 `pass@1`、`pass^k`、缓存感知单工单成本与协调开销。
- **AST 导入守卫**：`tests/test_tau2_domain_adapter.py` 静态扫描整个适配器目录，强制禁止任何 `pi_agent_py` 内部模块导入。

## 3 离线示例 71

```bash
python examples/71_tau2_offline_auditable_ticket.py
```

演示在 `k=2` 重复试验中，`t0_single` 出现 1 次幽灵解决（`pass@1=0.5`、`pass^2=0.0`、`ghost_resolution_rate=0.5`），而 `t1_single_plus_verifier` 通过独立只读验证拦截并返工修复（`pass@1=1.0`、`pass^2=1.0`、`ghost_resolution_rate=0.0`），同时透明给出协调开销与缓存感知单工单成本。
