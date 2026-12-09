# ADR 0068：基于公开 API 的 τ² 风格客服工单适配器、可审计解决证据链与 `t0/t1` 对照

## 状态

Accepted，2026-12-09。

## 背景

`python-pi-agent` 前期所有端到端验证都集中在编码/SWE-bench 场景。为了证明核心运行时与 `pi_agent_py.api` 是**业务无关的通用 Agent 基座**，需要在一个带强副作用的非编码场景完成最小闭环验证。

客服工单（τ²-bench retail 域）具备三项关键特征：
1. **确定性终态判分（`reward_basis=["DB"]`）**：通过比对终态数据库规范 JSON 的 SHA-256 哈希判断等价解决，彻底去掉 LLM 裁判；
2. **强副作用与审批需求**：取消订单、退款、改地址均为不可逆写操作，天然消费 `DeclaredSideEffectGate` 与 `ApprovalPolicy`；
3. **计量漏洞（幽灵解决 / Ghost Resolution）**：按单收费场景下“口头声称解决但数据库未正确变更”直接构成财务漏洞，正好由本项目 durable event log 的 `event_id` + 审批记录 + DB 哈希对账闭环治理。

## 决定

1. **严格只依赖 `pi_agent_py.api` 的跨域适配器（`evaluation/domains/tau2_retail/`）。**
   - `domain_env.py` 实现可哈希的 `RetailDatabase`、只读/写入 `FunctionTool`、`GoldAction` 确定性 `expected_db_hash()` 与 `RecordingApprovalPolicy`；
   - `tests/test_tau2_domain_adapter.py` 通过 AST 扫描锁死导入边界：适配器目录内任何 `pi_agent_py` 导入必须严格等于 `pi_agent_py.api`，零内部模块耦合。

2. **可审计解决证据链（`ResolutionEvidenceBundle`）。**
   - `harness.py::build_resolution_evidence()` 将 durable session event（稳定 `event_id`、`run_id`、`turn_id`、`call_id`、`tool_name`）与审批决策记录、初始/终态/期望 DB 哈希自动对账；
   - 显式产出 `ghost_resolution`（`claimed_resolved and not db_matched`）与 `evidence_chain_complete`（DB 哈希匹配且全部成功写操作均有对应批准记录）。

3. **高信噪比受控对照（`t0_single` vs `t1_single_plus_verifier`）与原生 `pass^k`。**
   - 不硬拆 5 种牵强的多 Agent 学术拓扑，只对比单 Agent（`t0_single`）与单 Agent + 干净上下文只读审计验证器（`t1_single_plus_verifier`）；
   - `summarize_arm_trials()` 与 `compare_retail_arms()` 统一输出 `pass@1`、`pass^k`、`ghost_resolution_rate`、`evidence_chain_complete_rate`、缓存感知 `cost_per_resolution` 与 `coordination_overhead_pct`。

## 备选方案

- **在短链路客服对话上强行实现 5 种多 Agent 拓扑**：3–8 轮客服对话缺乏天然并行子任务，容易退化为稻草人对比；聚焦“有无独立验证节点”是 arXiv:2512.08296 中信噪比最高的单一杠杆。拒绝。
- **把客服工具或 DB 逻辑放进 `src/pi_agent_py/`**：核心包应保持领域无关，业务域适配器放在 `evaluation/domains/` 并只消费公开 API。拒绝。

## 后果与边界

- 默认离线单测与示例 71 使用内置零售 DB 与 `FakeProvider`，零网络、零 Docker、零付费 API；后续接入外部 `tau2-bench` 冻结任务集时只需把外部任务映射为 `RetailTicketTask` 即可复用全部证据链与 `pass^k` 统计。

## 验证方式

- `tests/test_tau2_domain_adapter.py`：AST 公开 API 导入守卫、幽灵解决检出、可审计证据链对账、`t0` vs `t1` 受控对照与 `pass^k` / `coordination_overhead_pct` 校验。
- `python examples/71_tau2_offline_auditable_ticket.py`：零网络离线运行通过。
