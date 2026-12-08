# ADR 0063：受控消融变体、公平计费与离线臂对比

## 状态

Accepted，2026-12-07。

## 背景

评测已经能保存冻结任务、请求投影、durable 轨迹、补丁与官方判分，但上下文与预算反馈策略的实验仍缺三件事：

1. **可归因**：一次只改变一个请求投影杠杆，并把它写入实验 identity；否则无法区分“尾部预算提醒”“滑动窗口”“自动压缩”“观测遮蔽”各自的收益。
2. **可恢复且不串臂**：同一输出目录换策略续跑必须失败；旧实验的 identity 不能被新字段悄悄改写。
3. **成本可见**：自动压缩会额外调用摘要模型。若摘要请求不落盘、不计 token，压缩臂会显得比实际更便宜。

同时必须遵守既有分层：评测变体属于应用编排，不应把实验开关塞进 `domain/`、`ports/` 或 `runtime/` 主循环。比较也只应消费已保存证据，不能在分析阶段重新调用模型或改写判分。

## 决定

1. **应用层 `EvaluationVariant` 值对象。**
   - 字段仅包含请求投影杠杆：`feedback_placement`、`context_mode`、`token_budget`、观测遮蔽参数、压缩阈值与保留轮次。
   - 五个预设 `g0_baseline`、`g1_cache_friendly`、`g2_sliding_budget`、`g3_auto_compaction`、`g4_observation_masking`；`g1` 只移动反馈位置，`g2–g4` 相对 `g1` 各改一种上下文机制。
   - JSON 输入必须提供完整键集；未知模式、缺失阈值或非法类型在 Provider 调用前失败。
   - 只通过既有端口组装：`ContextStrategy`、`ProviderRequestHook`、`CompactionPolicy`、`CompactionStrategy`；不新增运行时分支。

2. **条件 identity 与恢复隔离。**
   - `variant=None` 时不写任何 variant 键，`case.json`、`batch.json` 与 `identity_hash` 保持历史兼容。
   - 选择变体时把 `variant.record()` 写入 case/batch identity；跨臂 `--resume` 因 identity 改变被拒绝。
   - 同一变体、同一配置仍可续跑；旧实验继续按旧 identity 恢复。

3. **摘要请求公平计费。**
   - 自动压缩的 `ModelCompactionStrategy` 复用同一 `RecordingModelProvider`、批次共享限流器与 `requests/` 快照，摘要请求标记 `purpose="compaction"`。
   - `CompactionBilling` 在流结束（含异常/取消前已获得的用量）用最后一个 `TokenUsage` 补发 `model_usage` live 事件，使 `reported_usage` 与轨迹检视包含摘要 token。
   - 摘要请求进入 `consumed_requests` 与续跑前的已用请求统计，避免下一段隐形透支。
   - 明确边界：`max_requests` 约束 Agent loop；同段摘要调用不受该计数器直接封顶，但必须落盘并计 token。

4. **确定性失败分类与归因。**
   - `taxonomy.py::classify_outcome` 只读持久字段，按固定优先级输出 `category`、`attribution`、`detail`。
   - 归因取值 `success/model/policy/harness/external/operator/pending`。
   - 固定分母 `resolved_fraction` 仍是主指标；`harness-valid` 分数仅排除 harness/external/operator/pending，保留 `success/model/policy`，作为环境噪声诊断而非替代分母。

5. **只读、严格可比的 `compare` 子命令。**
   - 读取各臂 `batch.json` 与 `state.json`，在 OS 输出锁内取快照（复用 `output_lock`，必要时在臂根目录创建 `.lock` sidecar）；不改写臂内 manifest/state/summary。
   - 题目集合必须一致；identity 除 `variant` 外必须一致，否则拒绝比较。
   - Swe-bench 配方在实验目录根部生成覆盖整批题目的标准 `batch.json` 与 `state.json`，不让 compare 只能看到逐题子批次。
   - 配对 identity 不含实验目录名或含 variant/时间戳的 selection 哈希；模型、commit、题集、policy、费用护栏与计价参数仍须一致。
   - 输出缓存 token/命中率，以及已保存的 Inspector `prefix_breaks_by_reason` 和 `post_trim_duplicate_read_count`；缺少 Inspector 记录时明确报告已检视题数。
   - CLI 支持重复 `--arm NAME=PATH`、可选 `--baseline` 与 `--output`；无 Provider、Docker 或网络调用。

6. **教学材料。**
   - 教程 62 解释杠杆层级、resume 隔离、摘要计费、分类与比较口径。
   - 示例 64 用合成证据离线演示 compare、gained/lost、category 转移与 harness-valid 分母。

## 备选方案

- **在 `ports`/`runtime` 增加消融开关**：会让核心契约承载评测实验概念，并扩大主循环分支；拒绝。
- **摘要使用独立的未录制 Provider**：实现简单，但隐藏 token 与实际请求，破坏“任何可见状态都能从 durable log 重建”的原则；拒绝。
- **只比较 `resolved` 数量**：无法区分空补丁、预算停止、Provider 故障与环境故障，也无法解释一个臂为何“赢”；拒绝。
- **允许任意 identity 不同的臂比较**：模型、commit、policy 同时变化时差异不可归因，容易产生错误结论；拒绝。
- **比较时改写或补齐臂证据**：破坏原始证据与可审计性；拒绝。

## 后果与边界

- `g2`/`g3` 的真实效果依赖多轮或续跑历史：单用户轮次时压缩会 skipped，token 预算无法裁掉唯一一轮并可能抛 `ContextBudgetExceededError`。报告必须同时记录轮次结构，不能把“未触发”解释为“无收益”。
- 摘要调用在同段内是额外物理请求；成本比较应使用 `reported_usage` 与 `consumed_requests`，不能只看 `max_requests`。
- 比较汇总输入/输出/缓存 token 与轨迹诊断，不计算货币、缓存折扣或平台预留；正式费用仍由配方 Meter 负责。
- 配方按所选题集长度计算固定分母；当前默认单题护栏为 ¥6，严格配对时费用护栏与计价必须在所有臂保持一致。
- 配方冻结前要求运行时代码与指定 commit 一致；它不会把未提交的 `src/` 改动放进 `git archive` 快照。
- 失败分类是持久字段的启发式投影；未识别异常归入 harness，需回到 `report.json`/`trace.jsonl` 核对 `detail`。
- `g0_baseline` 与 `variant=None` 行为一致但 identity 不同，属于两个恢复组；这是显式选择变体时必须接受的隔离成本。
- compare 要求 `batch.json` 与 `state.json`；单 case 或缺少状态文件的目录不在比较范围。

## 验证方式

- `tests/test_evaluation_ablation.py`：五预设经 `run_task`/`run_case`/`run_batch`；JSON 往返与严格键；legacy identity 不含 variant；跨组续跑拒绝；g3 摘要请求落盘、`purpose="compaction"`、150/15/165 token 汇总与对应 `model_usage` 事件。
- `tests/test_evaluation_compare.py`：分类优先级与 attribution；gained/lost、category 转移、缓存 usage 与 Inspector 诊断差；harness-valid 分数；identity/题目集合/标签/篡改状态拒绝；CLI 打印与落盘一致；无 `summary.json` 时仍可比较。
- `tests/test_swebench_ops_recipe.py`：7/24 题动态分母、根批次 identity 可严格配对、未提交运行时代码拒绝冻结。
- `tests/test_evaluation_workflow.py`、`tests/test_observation_masking.py`：尾部反馈不制造中间 system 轮次、观测遮蔽边界与前缀稳定性。
- 静态门禁：新增 `ablation.py`、`taxonomy.py`、`compare.py` 与 `context/observation_masking.py` 纳入 strict mypy 模块列表；Ruff 保持既有规则。
