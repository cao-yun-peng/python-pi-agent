# 第 62 章：受控消融、公平计费与离线臂对比

> 对应 ADR：[0063](../docs/adr/0063-controlled-ablation-and-arm-comparison.md)。离线示例：[64_ablation_compare.py](../examples/64_ablation_compare.py)。前置阅读：[第 46 章（串行评测）](46-serial-evaluation.md)、[第 58 章（评测超时恢复）](58-evaluation-timeout-recovery.md)、[第 61 章（离线轨迹检视）](61-trajectory-inspection.md)。

## 1 要解决的问题

SWE-bench 的一个 `resolved` 数字无法回答：收益来自“把预算提醒从 system 头移到尾部”，还是来自“压缩旧工具输出”？如果两轮实验同时改了模型、提示词、请求上限和上下文策略，分数差异无法归因。

本章在**不修改 `domain.py`、`ports.py` 或 `runtime/`** 的前提下，只通过既有 `ContextStrategy`、`ProviderRequestHook`、`CompactionComponents` 和评测组装层，把消融臂变成可记录、可隔离、可离线比较的对象：

```text
EvaluationVariant ──> run_task 请求投影 ──> case.json / batch.json identity
        │                                              │
        ├── feedback_placement                         ├── 跨臂 resume 拒绝
        ├── ContextStrategy                            └── compare 子命令
        └── CompactionPolicy + Strategy                  ├── 失败分类
                                                         └── 固定分母 / harness-valid
```

## 2 五个预设臂与单一杠杆

`application/evaluation/ablation.py` 定义 `EvaluationVariant`：不可变 `dataclass`，全部字段参与 `record()`，JSON 文件必须提供完整键集。

| 名称 | `feedback_placement` | `context_mode` | 主要对比对象 |
|---|---|---|---|
| `g0_baseline` | `after_system` | `full` | 历史行为 |
| `g1_cache_friendly` | `late_only_tail` | `full` | g0：只移动预算反馈 |
| `g2_sliding_budget` | `late_only_tail` | `token_budget`（24k） | g1：只改上下文裁剪 |
| `g3_auto_compaction` | `late_only_tail` | `auto_compaction`（阈值 24k） | g1：只改压缩 |
| `g4_observation_masking` | `late_only_tail` | `observation_masking` | g1：只折叠旧只读输出 |

注意杠杆层级：`g0 → g1` 隔离反馈位置；`g2/g3/g4 → g1` 隔离上下文模式。不要把 `g2` 直接与 `g0` 的差异解释为“滑动窗口的净收益”，那同时包含了反馈位置变化。

```python
from pi_agent_py.application.evaluation.ablation import EVALUATION_VARIANTS, resolve_variant

variant = resolve_variant("g3_auto_compaction", None)
record = EVALUATION_VARIANTS["g4_observation_masking"].record()
```

自定义臂通过 `--variant-file variant.json` 提供，键集必须与 `record()` 完全一致；缺键、多键、未知 `context_mode` 或 `token_budget`/`compaction_token_threshold` 缺失都会在调用模型前失败。

## 3 Identity 与 resume 隔离

`run_task` 的 `report.json`、`run_case` 的 `case.json` 与 `run_batch` 的 `batch.json` 在 `variant is not None` 时记录 `variant.record()`；`variant=None` 时**不写该键**，旧实验的 identity 与 `identity_hash` 保持逐字节兼容。

- 旧实验可以继续 `--resume`。
- 同一目录换臂 `--resume` 会因 identity 改变被拒绝（case 报 `identity changed`，batch 报 `batch selection/configuration/code changed`）。
- 每臂必须使用独立输出目录；例如 `cases/g0`、`cases/g3`。

compare 的兼容性检查会暂时**排除 variant 键**后比较 identity，因此“旧实验 vs 新臂”可以比较，但不同 `code_commit`、target、policy、source 或 grader 数据仍会被拒绝。

## 4 Compaction 的公平计费

g3 的摘要请求不是 Agent turn，主循环不会为它生成 `model_usage` 观察事件。若不处理，`reported_usage` 会漏掉摘要 token，压缩臂看起来“更便宜”。

`CompactionBilling` 包在同一个 `RecordingModelProvider` 外：

1. 摘要请求仍经过批次共享限流器和 `requests/` 快照，`purpose="compaction"`；
2. 流结束后用最后一个 `TokenUsage` 补发一条 `model_usage` live 事件；
3. `reported_usage`、轨迹检视与 `consumed_requests` 都能看到摘要成本；
4. 续跑时 `run_case` 从 `requests/` 统计已用请求，摘要请求不会在下一段“隐形透支”。

边界要说清：`max_requests` 限制的是 Agent loop 的逻辑请求；同段内的摘要调用不受该计数器直接封顶，但每次都会落盘、计 token，并在续跑时计入冻结请求预算。因此比较成本应使用 `reported_usage` 与 `consumed_requests`，不能只看 `max_requests`。

## 5 失败分类

`taxonomy.py::classify_outcome(row)` 只读取已保存字段，按固定优先级给出一项 `category` 和一项 `attribution`：

| category | attribution | 典型触发 |
|---|---|---|
| `resolved` | success | 官方 `resolved=true` |
| `wrong_patch` | model | 已判分但未通过 |
| `empty_patch` | model | 官方空补丁 |
| `request_limit` | policy | Agent loop 请求上限 |
| `wall_clock_timeout` | policy | 墙钟期限 |
| `budget_exhausted` | policy | 续跑前预算已耗尽 |
| `context_budget_exceeded` | policy | g2 单轮超出 token 预算 |
| `compaction_failure` | harness | 压缩策略/策略评估失败 |
| `provider_failure` | external | 认证、限流、传输、协议等 `Provider*Error` |
| `environment_failure` | harness | 工作区丢失、镜像/预检环境失败 |
| `infrastructure_failure` / `runtime_failure` | harness | 未归类的执行期故障 |
| `grader_failure` / `gold_preflight_failed` | harness | 判分或 gold 对照失败 |
| `missing_prediction` | harness | 完成但预测文件缺失 |
| `interrupted` | operator | 取消或 batch 中断 |
| `not_executed` / `not_graded` | pending | 尚未执行或尚未判分 |
| `unknown` | harness | 未识别的持久状态 |

优先级从上到下：成功优先于后续 cleanup 故障；gold/grader 故障优先于执行状态；显式预算停止优先于补丁质量；然后才是上下文、压缩、Provider、环境与空/错补丁。

固定分母仍是主指标：`resolved_fraction = resolved / selected_instances`。compare 额外给出 **harness-valid 分数**：`success + model + policy` 留在分母，`harness/external/operator/pending` 排除。它用于诊断“环境噪声是否掩盖了臂间差异”，不能替换固定分母，也不能把 policy 停止当作可忽略噪声。

## 6 `compare` 子命令

save 完各臂后，离线运行：

```powershell
python -m pi_agent_py.application.evaluation.cli compare `
  --arm g0=.tmp\eval\cases\g0 `
  --arm g3=.tmp\eval\cases\g3 `
  --baseline g0 `
  --output .tmp\eval\comparison.json
```

参数与约束：

- `--arm NAME=PATH` 可重复；`PATH` 必须含 `batch.json` 与 `state.json`。
- 默认第一臂为 baseline；`--baseline` 必须是已列出的标签。
- 所有臂的题目集合必须一致；identity 除 `variant` 外必须一致，否则在读取阶段直接失败。
- `--output` 可省略；省略时只打印 JSON。

读取时会对每个臂取得 OS 输出锁（复用 `output_lock`，必要时在臂根目录创建 `.lock` sidecar），避免读到写入中的 `state.json`；不会改写臂目录内的 manifest/state/summary。

报告结构：

```text
schema_version / baseline / task_count / identity_sha256
arms.<label>     resolved、harness-valid 分数、自验证数、执行/判分/失败分类计数、usage
deltas.<label>   resolved 差、usage 差、gained/lost 实例、category 转移计数
instances[]      每题的逐臂分类、attribution、execution/grade、usage
```

`gained_instance_ids` 只统计“baseline 非 true、arm 为 true”；`lost` 反之。`category_transitions` 只列发生变化的题目。

每臂 `reported_usage` 还会包含 `cached_input_tokens`。若批次行带有 `trajectory_diagnostics`，compare 会汇总 Inspector 缓存命中率、`prefix_breaks_by_reason` 和 `post_trim_duplicate_read_count`，并给出相对 baseline 的差值。`inspected_instances` 显示实际有诊断数据的题数；一般评测批次若没有 Inspector 记录，这部分会是 `null`，不能把缺失当作零。

千问配方会在整批实验目录根部提供 compare 所需的标准 `batch.json` 与 `state.json`。配对 identity 排除实验目录名和含变体/冻结时间的 selection 哈希，但仍比较 commit、题集、模型、policy、费用护栏和计价参数。formal10 是旧 commit 与旧结果格式，只适合作为历史参考，不能冒充严格配对臂。

## 7 离线示例

```powershell
python examples/64_ablation_compare.py
```

示例用手写的两臂证据（不是模拟模型结果）演示：

- 同一题从 `wrong_patch` 变为 `resolved`，计入 gained；
- 同一题从 `request_limit` 变为 `wall_clock_timeout`，计入 category 转移；
- 两臂都有 gold 预检失败题：仍留在固定分母，但不进入 harness-valid；
- CLI 打印的 JSON 与写入磁盘的 `comparison.json` 必须完全一致。

整个过程无 Provider、Docker、网络或临时付费调用。

## 8 限制与常见误读

1. **单 prompt 任务可能触发不到 g2/g3 的机制。** `prepare_compaction` 按 user turn 分组；只有一个用户轮次时压缩会 skipped。g2 的 `TokenBudgetContextStrategy` 也无法裁掉唯一一轮，超预算会抛 `ContextBudgetExceededError`。要观察这两个臂，应使用多轮或续跑会话，并在报告中记录轮次结构。
2. **token 不等于账单。** compare 汇总 `input/output/total_tokens`，不应用缓存折扣、人民币单价或预留策略；真实费用仍由配方 Meter 计算。
3. **自验证不是官方判分。** `verification.current_patch_verified=true` 只说明红绿断言绑定补丁；最终是否 `resolved` 仍以官方 grader 为准。
4. **不要跨配置比较。** compare 拒绝不同 target、policy、commit、source 或 grader 数据；若确实要跨 commit 比较，应另行记录为不可归因的观察，而不是消融结论。
5. **分类是启发式。** 未识别的执行期异常归入 harness；应回到 `report.json`/`trace.jsonl` 核对 `detail`，不要把 `unknown` 直接解释为模型失败。

## 9 验证与掌握标准

- `tests/test_evaluation_ablation.py`：预设端到端、JSON 往返/严格键、跨臂 resume 拒绝、g3 摘要请求的录制与 150/15/165 token 计费。
- `tests/test_evaluation_compare.py`：分类优先级与 attribution、gained/lost、category 转移、harness-valid 分数、identity/题目集合拒绝、CLI 输出与落盘一致。
- `tests/test_observation_masking.py` 与 `tests/test_evaluation_workflow.py`：折叠边界、前缀稳定与尾部反馈注入不破坏前缀。

掌握标准：能给同一任务集跑出两个只差 `variant` 的臂，解释为什么 `g2` 必须与 `g1` 而不是 `g0` 比较；能从 `comparison.json` 区分“模型补丁错了”“预算停止了”“环境坏了”；并能说明摘要请求为何既计入 token 又在续跑时占用冻结请求预算。
