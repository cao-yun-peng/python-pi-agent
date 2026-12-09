# 第 63 章：缓存感知的上下文工程与双口径计费

> 对应 ADR：[0064](../docs/adr/0064-cache-aware-dual-basis-accounting-and-prefix-hygiene.md)。离线示例：[65_cache_aware_cost_and_masking_curve.py](../examples/65_cache_aware_cost_and_masking_curve.py)。前置阅读：[第 61 章（离线轨迹检视）](61-trajectory-inspection.md)、[第 62 章（受控消融）](62-controlled-ablation.md)。

## 1 要解决的问题

在多轮 Agent 执行中，模型每轮都会把截至当前的对话历史重新发给供应商，输入 token 远大于输出 token。主流推理引擎通过 **KV 前缀缓存（Prefix Caching）** 把已计算过的历史前缀复用为极低单价（例如 10× 甚至 50× 折扣）。

但 KV 前缀缓存有一个严格约束：**必须从第 0 个 token 开始逐 token 完全一致**。只要你在历史靠前位置改了一个随轮次变化的字段（比如墙钟剩余秒数或递增请求计数），改动点之后的全部历史缓存都会立即失效。

本项目在早期十题正式评测中就踩过这个坑：
- 旧版 `BudgetFeedback` 默认采用 `after_system`，把包含 `seconds_remaining_at_preparation` 的 `system` 提醒插在 `messages[1]`；
- 实测 7 题 159 次请求平均每次输入 27,518 token，但每次只命中 1,024 token（系统提示 + 工具 schema），**96.3% 的输入每轮被重新 prefill**；
- 更隐蔽的是，评测配方 `Meter` 当时硬编码 `cache_discount_applied: False`，只报“保守口径”，导致这个 4–5 倍的成本杠杆在报表里完全不可见。

## 2 机制与架构落点

本切片严格遵守 `domain <- ports <- runtime <- application/observability` 分层，不修改核心 `runtime/loop.py`：

```text
BudgetFeedback (late_only_tail) ──> 探索期零注入，收尾期只装饰尾部消息（不碰 messages[1]）
        │
        ▼
ModelPrice.estimate_dual()      ──> conservative（预算护栏） + cache_aware（跨臂真实成本）
        │
        ▼
TrajectoryDiagnostics           ──> prefix_breaks_by_reason + prefix_break_recomputed_input_tokens
        │
        ▼
compare.py / qianwen report.py  ──> 双口径成本 + 缓存命中率 + 前缀重算归因
```

### 2.1 删除 `after_system` 头部易变注入

`application/evaluation/workflow.py` 将 `BudgetPlacement` 收敛为 `Literal["tail_inline", "late_only_tail"]`，默认改为 `late_only_tail`，彻底删除向 `messages[1]` 插入易变 `system` 消息的分支；`d_trial.py::TreeBudgetFeedback`、`runner.py` 与 `ablation.py` 同步收敛。

如果调用方仍试图传入 `"after_system"`，会在模型调用前直接抛出 `ValueError`：

```python
from pi_agent_py.application.evaluation.workflow import BudgetFeedback

# 立刻失败，不再允许静默触发头部前缀破坏
BudgetFeedback(20, 1000, placement="after_system")
```

### 2.2 双口径计费：为什么两种口径都要保留

`observability/usage.py` 的 `ModelPrice` 现在提供两个互补方法：

- `estimate_conservative(usage)`：忽略 `cached_input` 折扣，全部输入按未命中价估算。它继续用于 `Meter` 的**硬预算护栏（`budget_accounted_cny`）**——因为缓存命中受供应商 TTL 与突发重算影响，护栏必须保守。
- `estimate(usage)` / `estimate_dual(usage)`：按 `cached_input` 折扣价计算真实成本。它用于**跨臂成本对比**与轨迹诊断，避免“总输入 token 相同就以为成本相同”的误判。

### 2.3 前缀破坏重算 token 归因

在 `observability/inspection.py` 中，`TrajectoryDiagnostics` 在原有的 `prefix_breaks_by_reason` 之外，新增：

- `prefix_break_recomputed_input_tokens`：所有 `prefix_changed=True` 轮次上未命中缓存的输入 token 之和；
- `prefix_break_recomputed_tokens_by_reason`：按 `dynamic_injection` / `observation_masking` / `compaction` / `context_window_trim` 等原因拆分重算量；
- `conservative_cost` 与 `cache_aware_cost`：传入 `ModelPrice` 后自动计算的双口径成本。

## 3 可观察执行轨迹（离线示例 65）

运行零网络、零费用的离线示例：

```bash
python examples/65_cache_aware_cost_and_masking_curve.py
```

示例构造了两条规范历史与每轮 token 增长完全相同的 5 轮轨迹（模拟旧版 `messages[1]` 头部注入 vs 当前 `late_only_tail`），在 1× / 10× / 50× 三档缓存折扣下的实测输出如下：

| 折扣档位 | 策略 | 缓存命中率 | 前缀破坏原因 | 破坏重算输入 token | 保守成本 | 缓存真实成本 | 真实成本降幅 |
|---|---|---:|---|---:|---:|---:|---:|
| 1×（无折扣） | `legacy_head_injection` | 3.41% | `dynamic_injection: 4` | 111,904 | 0.2680 | 0.2680 | — |
| 1×（无折扣） | `late_only_tail` | 60.00% | `{}` | 0 | 0.2680 | 0.2680 | 0.0% |
| 10× 折扣 | `legacy_head_injection` | 3.41% | `dynamic_injection: 4` | 111,904 | 0.2680 | 0.2606 | — |
| 10× 折扣 | `late_only_tail` | 60.00% | `{}` | 0 | 0.2680 | 0.1384 | **−46.9%** |
| 50× 折扣 | `legacy_head_injection` | 3.41% | `dynamic_injection: 4` | 111,904 | 0.2680 | 0.2600 | — |
| 50× 折扣 | `late_only_tail` | 60.00% | `{}` | 0 | 0.2680 | 0.1269 | **−51.2%** |

重点观察：**三条轨迹的 `conservative_cost` 都是 `0.2680`**。如果只看保守口径，你根本看不出前缀破坏造成了什么损失；引入双口径后，哪怕在只有 5 轮的短轨迹上，50× 折扣下就能看到超过 50% 的真实账单差距（在 15–40 轮的真实编码任务上会放大到 77%–83%）。

## 4 为什么这是后续上下文消融的前置条件

在高缓存折扣（10×–50×）下，**“缩短上下文就能省钱”不再自动成立**：
- 频繁触发观测遮蔽或摘要会移动前缀修改点，导致后续整段历史失去缓存命中；
- 如果评测体系没有双口径计费和 `prefix_break_recomputed_tokens_by_reason`，任何掩码（`g4`）、压缩（`g3`）或程序化工具调用（`g_ptc`）实验都无法回答“省下的 token 够不够抵消前缀重算代价”。

因此，本切片先立住**前缀卫生 + 双口径标尺**，下一切片再在此标尺上推进缓存经济学掩码阈值与 PTC 编排。

## 5 确定性测试与失败路径

- `tests/test_evaluation_workflow.py`：验证默认 `late_only_tail`、显式拒绝 `after_system`、保留 `thinking` 且端到端快照不再改写 `messages[1]`。
- `tests/test_evaluation_ablation.py`：验证全部预设臂使用 `late_only_tail` 且拒绝非法 `after_system` 变体。
- `tests/test_trajectory_inspection.py`：验证 `prefix_break_recomputed_input_tokens`、按原因分布与双口径成本，且脱敏不影响诊断指标。
- `tests/test_swebench_ops_recipe.py`：验证 50× 缓存折扣下 `Meter` 同时输出保守护栏与真实缓存估算。
- `tests/test_architecture.py`：验证分层依赖方向未发生倒置。

## 6 上游映射与主动省略边界

- **Pi**：固定上游 commit 侧重终端交互与会话树，未内置评测级 KV 前缀破坏重算统计与双口径计费；本项目将其放在 `observability/` 与 `application/evaluation/` 扩展。
- **DeepSeek Harness / MiniMax Code**：对应“Token Efficiency（消灭二次方前缀重读）”与“模型可见即落盘可审计”的工程原则；本项目主动省略了供应商私有 KV 块对齐预测器与在线账单自动拉取，只依赖显式注入的 `ModelPrice` 与离线可重放日志。
