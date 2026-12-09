# ADR 0064：移除头部易变注入、缓存感知双口径计费与前缀破坏归因

## 状态

Accepted，2026-12-09。

## 背景

在固定十题千问 DeepSeek 评测（`formal10-qianwen-20261124/results.json`）的离线轨迹诊断中，7 道有效题、159 次模型请求平均每次输入 27,518 token，但其中 6 道题的缓存命中 token 恰好等于 `请求数 × 1024`，总缓存命中率仅 **3.70%**（96.3% 的输入每轮被重新 prefill）。

根因已经精确定位到两处叠加：

1. **前缀破坏缺陷**：`BudgetFeedback` 默认 `placement="after_system"`（以及 `TreeBudgetFeedback`）把包含 `requests_used_before_this`、`requests_remaining_after_this` 和墙钟字段 `seconds_remaining_at_preparation` 的易变 `system` 消息插入到 `messages[1]`。KV 前缀缓存要求从第 0 个 token 起严格一致，因此系统提示 + 工具 schema（约 1024 token）之后的整段对话历史每轮都会失效。
2. **度量失真**：
   - `evaluation/recipes/qianwen-swebench/run.py` 的 `Meter` 硬编码 `cache_discount_applied: False`，全部输入按未命中价估算，掩盖了 50× 缓存折扣（如 2 元/M vs 0.04 元/M）带来的最大成本杠杆；
   - `observability/inspection.py` 的 `TrajectoryDiagnostics` 仅统计 `prefix_breaks_by_reason` 次数，缺少**每次前缀破坏导致的未命中重算输入 token** 与**保守/缓存感知双口径成本**，无法直接量化不同上下文策略的真实经济差异。

## 决定

1. **移除 `after_system` 头部易变注入路径。**
   - `workflow.py::BudgetPlacement` 收敛为 `Literal["tail_inline", "late_only_tail"]`；`BudgetFeedback` 默认采用 `late_only_tail`，删除向 `messages[1]` 插入 `system` 提醒的分支，传入 `"after_system"` 时在构造期抛出 `ValueError`。
   - `d_trial.py::TreeBudgetFeedback` 同步改为尾部追加（优先附加到末尾 `user`/`tool` 消息副本，否则追加尾部 `user` 提醒），不再改写 `messages[1]`。
   - `runner.py`（`variant=None` 时）与 `ablation.py`（`EvaluationVariant` 默认值及 `g0_baseline`）统一默认使用 `late_only_tail`。

2. **引入缓存感知双口径计费。**
   - `observability/usage.py` 新增不可变 `DualCostEstimate(conservative, cache_aware)`，以及 `ModelPrice.estimate_conservative(usage)` 与 `ModelPrice.estimate_dual(usage)`。
   - 保守口径（忽略缓存折扣）继续作为硬预算护栏（`budget_accounted_cny`）与历史可比基准；缓存感知口径（按 `cached_input` 价格估算）作为跨臂成本分析的真实标尺。
   - 千问 SWE-bench 配方（`freeze.py` / `run.py` / `report.py`）新增 `--cached-input-price`（默认 `0.04` 元/M），`Meter` 逐请求记录 `estimated_busy_cny` 与 `estimated_cache_aware_cny`，汇总输出 `reported_cache_aware_estimate_cny` 与 `cache_hit_ratio`，但硬预算护栏仍只看保守口径 `budget_accounted_cny`。

3. **提升前缀破坏重算 token 与双口径成本为轨迹诊断与臂对比一级指标。**
   - `TrajectoryDiagnostics` 新增：
     - `prefix_break_recomputed_input_tokens: int`
     - `prefix_break_recomputed_tokens_by_reason: Mapping[str, int]`
     - `conservative_cost: float | None`
     - `cache_aware_cost: float | None`
   - `build_trajectory_inspection(..., price=...)` 与 `application/inspection.py` 的只读加载函数接受可选 `ModelPrice`，在不改变脱敏与只读约束的前提下产出双口径成本；在每个 `prefix_changed=True` 的轮次累计未命中输入 token（`max(0, input_tokens - (cached_input_tokens or 0))`）并按原因归类。
   - `application/evaluation/compare.py` 在臂汇总与 `trajectory_diagnostics_delta` 中透传上述字段；`report.py` 在 `REPORT.txt` 中并列输出缓存命中率、保守记账元与缓存真实元。

4. **缓存经济学动态掩码阈值（切片 1.2）。**
   - `context/observation_masking.py` 新增纯值对象 `CacheEconomicsPolicy`、`FoldEconomicsDecision` 与纯函数 `evaluate_fold_economics()`（不依赖 `observability/`，保持分层洁净）。
   - `ObservationMaskingContextStrategy` 支持可选 `cache_economics`：仅当 $\Delta T \cdot R \cdot c > T_{\text{suffix}} \cdot (1 - c)$ 或触及 `force_fold_above_tokens` 硬上限时才推进折叠边界，否则保持前缀冻结。
   - `application/evaluation/ablation.py` 新增 `g5_mask_stride_1`（滚动掩码对照组）与 `g6_cache_aware_masking`（动态缓存经济学臂），并将 `mask_cache_read_ratio` / `mask_expected_steps` / `mask_force_fold_tokens` 纳入严格 identity。

5. **教学与离线验证交付。**
   - 示例 65（`examples/65_cache_aware_cost_and_masking_curve.py`）使用离线合成轨迹展示头部注入 vs `late_only_tail` 在 1× / 10× / 50× 缓存折扣下的成本与重算 token 差异。
   - 教程 63（`tutorials/63-cache-aware-context-engineering.md`）解释 KV 前缀绑定机制、双口径计费的必要性，以及它为何是后续观测遮蔽/压缩/PTC 消融的前置标尺。

## 备选方案

- **继续保留 `after_system` 作为默认或历史兼容臂**：前缀破坏根因已由实测与代码定位完全证实，保留错误默认路径会让后续实验与新用户继续触发 96% 缓存浪费；历史实验的离线产物仍可通过 `TrajectoryInspection` 只读分析，无需在运行代码里保留错误注入分支。拒绝。
- **用缓存感知成本替代保守口径作为预算护栏**：KV 缓存命中受供应商 TTL、排队调度与突发重算影响，若按最乐观缓存价做硬停机护栏，缓存失效时会导致实际账单超预算。因此保留双口径并列输出，护栏走保守口径、分析走真实口径。拒绝单口径。
- **把计费和前缀归因塞进 `runtime/loop.py`**：计费价格表和评测成本口径属于观测与应用层，不应污染核心循环或领域对象。拒绝。

## 后果与边界

- `BudgetFeedback(..., placement="after_system")` 与 `EvaluationVariant(..., feedback_placement="after_system")` 会立即抛 `ValueError`；已保存的历史 `results.json` / `requests/` 仍可被 `inspect` 只读诊断。
- `prefix_break_recomputed_input_tokens` 统计的是“发生前缀破坏的轮次上实际未命中的输入 token”，它反映观测到的重算负担，不依赖任何特定供应商的私有 KV 分块大小。
- `ModelPrice` 使用调用方显式提供的单价与货币单位（USD 或 CNY），不内置随时间漂移的硬编码价目表。

## 验证方式

- `tests/test_evaluation_workflow.py`：`BudgetFeedback` 默认 `late_only_tail`、拒绝 `after_system`、保留 `thinking` 且不在 `messages[1]` 插入易变消息；端到端 `run_task` 快照验证反馈落在尾部。
- `tests/test_evaluation_ablation.py`：全部预设臂使用 `late_only_tail`，显式拒绝 `after_system`。
- `tests/test_evaluation_d_trial.py`：`TreeBudgetFeedback` 尾部注入不破坏角色与子 Agent 隔离。
- `tests/test_trajectory_inspection.py`：`prefix_break_recomputed_input_tokens`、按原因归因与 `conservative_cost` / `cache_aware_cost` 双口径校验。
- `tests/test_evaluation_compare.py`：双口径成本与前缀重算 token 的跨臂汇总与差值校验。
- `tests/test_swebench_ops_recipe.py`：50× 缓存折扣下 `Meter` 双口径记账与保守预算护栏校验。
- `tests/test_architecture.py`：确认 `observability` 与 `application` 改动未引入任何跨层反向依赖。
- `python examples/65_cache_aware_cost_and_masking_curve.py`：零网络、零费用离线运行通过。
