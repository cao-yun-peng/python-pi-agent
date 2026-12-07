# 个人源码阅读计划

> 本文是一次问答会话后整理的个人学习记录，**不属于项目官方文档**，也不承诺与代码同步。
> 行号会随代码变动失效，以函数名和文件为准。

---

## 一、会话纪要：你已经走过的路

| 主题 | 你当时的起点 | 现在的状态 |
|---|---|---|
| `boundary_turn` 与 `_request_model` | 完全看不懂这行三元表达式 | 知道"能重放就不重问"，但分布式细节仍是空白 |
| CLI 系统（check/chat/run） | 只知道三个命令名 | 掌握了退出码、stdout 纪律、审批差异 |
| 事件系统（EventHub） | 不知道事件去哪了 | 掌握了扇出、订阅、隔离、丢弃策略 |
| "先落盘再通知" | 不知道 `_commit` 顺序 | 能解释为什么事件丢了模型不受影响 |
| 存储与重放 | 未接触 | 读过一遍，有大致印象，未验证 |
| Session 编排 | 以为 handle 会执行 run | 知道是队列 dispatcher 调 `_run_once` |

**摸底成绩**：第一轮 4/16 → 补测 5/8。进步明显，但呈现同一个模式：

> **能判断"应该怎样"，说不清"凭什么能做到"。**

这不是记忆力问题，是还没建立"契约/时序"的阅读习惯。

---

## 二、被纠正过的误解（最值钱的部分，别忘）

1. **renderer 不是输入转换器**，它是输出渲染器。输入路径是 `LineReader → str`，输出路径是 `事件 → renderer → 终端`。
2. **`RunHandle` 不执行任何东西**。执行者是控制队列的 dispatcher → `_run_once` → `Agent.run`。
3. **工具不是"都在沙箱里跑"**。审批（要不要允许）、Gate（现在还能不能跑）、沙箱（跑的时候关在哪）是**三件不同的事**，沙箱只是某些工具自己选用的能力。
4. **`.replace()` 不是"复制一个新类"**，是"同一个类造一个新实例"，浅拷贝字段，只换你点名的那一格。
5. **`bind_dispatch` 的分支①（provider 自己绑）不是冗余**。会重试的 provider 若只在外层包一层，重试会绕过门卫。
6. **"宣布结束"不是 `return`**，是一次 durable 事务（`FinishRun`）：改 Run 状态、改检查点相位、交还执行权。
7. **事件丢了不影响模型**，因为模型读的是 `self._messages`（由 `_commit` 维护），事件只是提交之后的副本。

---

## 三、三条要反复找的设计模式

读任何模块时，先找这三个模式，找到就说明你理解了作者的意图：

| 模式 | 出现位置（示例） | 含义 |
|---|---|---|
| **先订阅再启动** | `_submit_handle`、`open_application` | 通知必须在"事情开始发生"之前挂好，否则漏开头 |
| **先记再做** | `DispatchModel` 先记预算再发请求、`_commit` 先落盘再通知 | 先写"我准备做什么"，崩溃后才知道死在哪 |
| **fail-open vs fail-closed** | 观察者失败只记账；审批/ Gate 失败即拒绝 | 有没有权力影响主流程，决定失败怎么办 |

---

## 四、能力画像

**已经稳的**

- CLI 三命令的分工、退出码语义、stdout/stderr 纪律
- `run` 与 `chat` 在审批、渲染上的差异
- 事件扇出、订阅生命周期、观察者隔离
- "事实 vs 观察"的区别

**半懂的**

- 存储与重放（读过，未验证）
- `_run_once` 的完整顺序（能说出大概，细节会漏）
- 压缩（知道有 `next_turn_hook`，不知道触发与生效细节）

**没碰的**

- 工具链（审批 / Gate / 沙箱 / 并发波次）
- provider 层（重试决策、错误分类）
- 分布式恢复（checkpoint、claim、`boundary_turn` 全链路）

---

## 五、阅读计划总览

| 阶段 | 主题 | 预算 | 状态 |
|---|---|---|---|
| P0 | CLI + 事件 + 提交顺序 | 已完成（约 4h） | ✅ |
| P1 | 存储与重放 + 一次 run 的生命周期 | 3h | ⬜ 当前 |
| P2 | 上下文、中间件与压缩 | 2h | ⬜ |
| P3 | 工具链（审批 / Gate / 沙箱 / 并发） | 3h | ⬜ |
| P4 | Provider 层（重试、错误分类） | 2h | ⬜ |
| P5 | 分布式恢复（可选，最后） | 6h+ | ⬜ |
| P6 | 评测：单题 → 批次 → 恢复 → 运维 | 4h | ⬜ |

**阶段之间不跳跃。** 每个阶段有明确的"完成标志"，达不到就回炉，不进入下一阶段。

---

## 六、P1：存储与重放 + 一次 run 的生命周期（现在做这个）

### 目标

把你说过的两句话变成一条没有黑盒的线：

> "磁盘上的一堆事件" → "一次 `Agent.run`"

### 只读这些

| 文件 | 看什么 |
|---|---|
| `src/pi_agent_py/storage/_codec.py` | 一条 `Message` 怎么编码成一行 |
| `src/pi_agent_py/storage/transitions.py` | `replay_session` 与 `prepare_session_append` |
| `src/pi_agent_py/storage/jsonl.py` | `load` / `append` / `fork` |
| `src/pi_agent_py/storage/_writer.py` | `_SessionWriter.commit` / `_refresh` |
| `src/pi_agent_py/runtime/session.py` | `_run_once`、`_load_recovered_writer`、`_recover_unresolved_tool_calls` |

### 只回答这 5 个问题

1. 一条 `Message` 变成一行 JSON，经过哪几个字段？
2. 为什么 `replay_session` 是纯函数（不碰 IO），而 `JsonlSessionStore.load` 要碰 IO？谁调谁？
3. 从"叫到号"到"`agent.run` 开始"，`_run_once` 依次做了哪几件事？
4. 一个 `tool_call` 没有对应的 `tool_result` 时，为什么必须在 loop 启动前补上？
5. `initial_messages` 和 `prompt` 是同一类东西吗？分别进到哪个位置？

### 练习

1. 跑 `examples/06`（seed 然后 resume），打开生成的 JSONL，**肉眼找出**你刚读过的字段。
2. 手写 5 行代码：调 `JsonlSessionStore.load`，打印 `snapshot.version` 和 `len(snapshot.messages)`。
3. 画一张 A4 时序图：`submit → 队列 → _run_once → load/replay → 补工具尾部 → Agent.run → _commit → settled`，**用两种颜色标出 durable 与 live**。

### 完成标志

不看代码，能对着那张 A4 图讲 5 分钟，且能回答上面 5 个问题中的任意一个追问。

### 别碰

`distributed_*`、`postgres/*`、`recovery*`、`evaluation/*`、`tools/mcp/*`。

---

## 七、P2：上下文、中间件与压缩

### 目标

搞清楚"给模型看什么"这条线：历史 → `ContextPlan` → 真正发出的请求；以及"历史被改写"是怎么发生的。

### 只读这些

- `src/pi_agent_py/context/strategies.py`（`ContextStrategy.prepare`）
- `src/pi_agent_py/runtime/middleware.py`（`_MiddlewareChain.prepare`）
- `src/pi_agent_py/runtime/loop.py` 的 `_prepare_context` 和 `_prepare_next_turn`
- `src/pi_agent_py/runtime/compaction_orchestration.py`（`next_turn_hook`、`maybe_auto_compact`）
- `src/pi_agent_py/context/compaction.py`（`prepare_compaction`）
- `src/pi_agent_py/ports.py` 的 `ContextStrategy` / `ProviderRequestHook` / `NextTurnHook`

### 只回答这 4 个问题

1. 历史消息到真正发出去的请求，中间有哪四道工序？各能改什么、不能改什么？
2. `Middleware` 和 `ProviderRequestHook` 都在改"给模型看的东西"，区别是什么？
3. 压缩为什么是一条**追加事件**而不是删掉旧行？replay 之后历史怎么变成压缩后的？
4. `next_turn_hook` 为什么只能挂在"工具结果已提交、下一次请求还没发"这个缝里？

### 完成标志

能解释"压缩之后重启进程，模型为什么看到的是摘要而不是原文"。

---

## 八、P3：工具链

### 目标

把"模型说要调工具"到"结果变成一条 durable 消息"的整条路走通。

### 只读这些

- `src/pi_agent_py/runtime/tool_execution.py`（`prepare` 与 `execute`）
- `src/pi_agent_py/runtime/tool_scheduler.py`（波次调度、保序提交）
- `src/pi_agent_py/tools/approval.py`、`src/pi_agent_py/tools/gates.py`
- `src/pi_agent_py/tools/sandbox.py` + 一个具体工具（如 `tools/shell.py`）
- `src/pi_agent_py/runtime/loop.py` 的 `_execute_tool_calls`

### 只回答这 4 个问题

1. 审批、Gate、沙箱分别管什么？谁在什么顺序上被调用？
2. 为什么 `prepare` 和 `execute` 要拆开？拒绝的调用为什么不进入 `execute`？
3. 并发执行时，为什么提交必须保序？乱序提交会破坏什么？
4. 工具执行失败、审批拒绝、Gate 拒绝，三者产生的 tool 消息有什么不同？

### 完成标志

能说出"一个工具调用最多可能经过几道关"，以及每道关拒绝时的后果。

---

## 九、P4：Provider 层

### 目标

理解"一次逻辑请求"如何变成"若干次物理尝试"，以及失败如何分类。

### 只读这些

- `src/pi_agent_py/providers/dispatch.py`
- `src/pi_agent_py/providers/runtime.py`（`DirectModelRuntime`、`ResilientModelRuntime`）
- `src/pi_agent_py/errors.py`（错误分类）
- 任选一个真实 provider：`providers/deepseek.py` 或 `_openai_compat.py`

### 只回答这 3 个问题

1. 重试决策有哪三种结果？分别对应什么情况？
2. 为什么"已经吐出 token"之后不许重试？
3. 一个 provider 异常最终怎么变成 `run_failed` 事件里的 `error_category`？

### 完成标志

能画出一条请求从 `Agent._request_model` 到 HTTP 字节的完整路径，并标出 hook 检查点。

---

## 十、P5：分布式恢复（可选）

**前置条件**：P1–P4 全部完成，且能独立画出 P1 的生命周期图。

如果要做，顺序是：`execution_domain.py`（`RunCheckpoint`）→ `storage/execution_transitions.py`（状态机）→ `runtime/execution_writer.py`（派发与终态）→ `runtime/distributed_execution.py`（恢复编排）→ 回到 `loop.py` 的 `boundary_turn`。

那时你会发现：那个最初看不懂的三元表达式，只是这张图上的一个分支。

---

## 十一、P6：评测

### 目标

把三个"通过"彻底分开，以后看到任何评测报告先问是哪一种：

| 证据 | 出处 | 能证明什么 | 不能证明什么 |
|---|---|---|---|
| `status=completed` | `run_task` 的 report | 环境、Runtime、工具链路跑完了 | 任务修好了 |
| `verification.status=red_green` | `AssertionVerifier` | 同一段断言在原始容器失败、在当前补丁通过，且补丁没被改动 | 官方隐藏测试能过 |
| `resolved=true` | 官方 grader 报告 | F2P 全过、P2P 不退化 | 我们的环境/预算没有作弊 |

评测代码在 `src/pi_agent_py/application/evaluation/`，是**应用的消费者**：它导入正式 Runtime、正式工具、正式存储，不反向修改 runtime。先记住这一点，否则容易误以为"评测另写了一套 Agent"。

### 只读这些（按顺序，不要跳）

| 文件 | 先看什么 | 要带走的概念 |
|---|---|---|
| `evaluation/tasks.py` | `CodingTask.from_row` 的字段白名单；`TaskEnvironment` 的 `start/export_patch/close` | gold/test_patch 从不进入模型可见的值 |
| `evaluation/runner.py` | `run_task` 开头的 report 字典 → 构建 Runtime → `finally` 里导出 patch | 一次评测的完整生命周期与失败分类 |
| `evaluation/policy.py` | `EvaluationPolicy` 字段；`SharedRequestLimiter.acquire` | 预算是"逻辑请求"；限流是墙钟 |
| `evaluation/workflow.py` | `AssertionVerifier.execute` 末尾的 `valid`；`BudgetFeedback.prepare` | 红绿验证的判定条件；预算如何注入下一次请求 |
| `evaluation/workspace.py` | `export_patch`/`execute` 前后 checkpoint；`WorkspaceProvider.stream` | 每步留痕；发请求前检查工作区还活着 |
| `evaluation/cases.py` | `run_case` 的 identity、segments、checkpoint、deadline | 续跑只认完整检查点，预算不重置 |
| `evaluation/batch.py` | gold preflight → `run_case` → `grader.evaluate`；`summarize` | 固定分母与状态机 |
| `evaluation/grading.py` | `write_linux_artifact`；`grade` 里临时替换的 `Path` | 判分是官方子进程，不是我们自己打分 |
| `evaluation/docker.py` | `start` 的 `docker create` 参数；`export_patch` 的 `git diff` | 环境隔离边界；patch 的唯一来源 |
| `evaluation/cli.py` | `prepare` / `infer` / `demo` / `main` | 入口顺序：先 gold，再模型 |

### 只回答这 7 个问题

1. 为什么 `run_task` 的 report 里 `resolved` 永远是 `None`？谁才有权改写它？
2. 一个 `CodingTask` 为什么装不下 gold patch？`grader-data.json` 为什么不能挂进执行容器？
3. `verify` 接受一次补丁的条件分别是什么（baseline / candidate），为什么还要求 `workspace_unchanged`？
4. `SharedRequestLimiter` 限的是什么？为什么 provider 重试也必须经过它？
5. `run_case` 续跑时 `checkpoint.json` 校验的是什么？为什么"没有 `report.json` 的 segment"必须拒绝重放？
6. gold control 失败后，为什么该题 `resolved=False` 且 `finished=True`，而不是重试或从分母里删掉？
7. `OfficialGrader.evaluate` 的进程退出码是 0，为什么不能直接当 resolved？

### 练习（全部零费用，已在本机跑通）

1. 单题纵向切片：

```powershell
.\.venv\Scripts\python.exe .\python-pi-agent\examples\47_swebench_evaluation.py demo --output .eval-study\demo-01
```

看 `report.json` 的 `status / resolved / verification / event_counts`；再打开 `requests\*.request.json`，确认里面有 `[Evaluation feedback ...]`，而 `session.jsonl` 里没有这条临时消息。

2. 串行批次：

```powershell
.\.venv\Scripts\python.exe .\python-pi-agent\examples\48_serial_evaluation.py --output .eval-study\batch-01
```

对照 `batch.json` 的 `identity_hash`、`state.json` 的 `rows`、`summary.json` 的 `selected_instances / resolved_fraction`，以及每个 case 的 `segments\segment-0001\checkpoint.json`。

3. 红绿验证：

```powershell
.\.venv\Scripts\python.exe .\python-pi-agent\examples\49_evaluation_workflow.py --output .eval-study\workflow-01
```

对照 `verification.attempts[0]`：`baseline` 必须 exit 1 + `AssertionError`，`candidate` 必须 exit 0 + `passed=true`。

4. 超时恢复（假环境复现生产容器语义）：

```powershell
.\.venv\Scripts\python.exe .\python-pi-agent\examples\61_evaluation_timeout_recovery.py --output .eval-study\timeout-01
```

解释 `bash_timeout_preserved_patch=true`，以及它和 `environment_lost` 的区别。

5. 确定性测试（沙箱内可跑）：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s python-pi-agent\tests -p "test_evaluation_policy.py" -v
```

`test_evaluation_workflow.py`、`test_swebench_evaluation.py` 中依赖 `tempfile` 或本地 socket 的用例，在受限沙箱会 `PermissionError`，按 AGENTS.md 用沙箱外命令跑。

6. 真实 gold（要 Docker 和已准备的任务，不调用模型）：按第 45 / 59 章先 `prepare`，再 `grade --gold`。只有 gold 为 `resolved=true`，才说明"环境 + 判分"这把尺子是准的，之后才允许花模型的钱。

### 完成标志

- 不看代码能画出：`prepare → CodingTask → DockerTaskEnvironment → Runtime(bash/read/edit/verify) → patch.diff → predictions.jsonl → OfficialGrader → summary.json`。
- 能解释三种"通过"的证据等级，并说出 `status=completed` + `resolved=null` 能证明什么、不能证明什么。
- 能指出一次 `--resume` 复用了哪些文件、拒绝了哪些变化、为什么不会重置预算。

### 别碰（这一阶段）

`d_trial.py`（D 变体父子 Agent 实验）、`evaluation/recipes/qianwen-swebench`（真实付费运维）、`storage/postgres`、`runtime/distributed_*`。先把单题 → 批次 → 恢复走直，再看运维配方。

---

## 十二、每 45 分钟的固定动作

1. **先找调用者**：用 `rg "函数名"` 找出谁调它，再读实现。没有调用者的函数先跳过。
2. **先读签名和 docstring**，读不懂再看函数体。多数函数的第一行注释已经说清意图。
3. **一次只回答一个问题**。读的过程中冒出别的问题，记在旁边，不追。
4. **读完写三行**：它解决什么问题 / 关键函数是谁 / 我的一句话总结。
5. **卡住就画图或口述**。说不出来 = 没懂，不是"大概懂了"。

---

## 十三、进度表

```
P1  存储与重放
  [ ] _codec 读完
  [ ] replay_session 读完
  [ ] jsonl load/append 读完
  [ ] _run_once + _load_recovered_writer 读完
  [ ] 跑通 examples/06
  [ ] 画出 A4 生命周期图
  [ ] 通过 5 问自检

P2  上下文与压缩
  [ ] _prepare_context 四道工序
  [ ] next_turn_hook 两个挂点
  [ ] 压缩事件的追加语义
  [ ] 通过 4 问自检

P3  工具链
  [ ] prepare 全流程
  [ ] 审批 / Gate / 沙箱 分工
  [ ] 并发波次与保序提交
  [ ] 通过 4 问自检

P4  Provider
  [ ] bind_model_dispatch 递归
  [ ] 重试三种决策
  [ ] 错误分类链路
  [ ] 通过 3 问自检

P6  评测
  [ ] 跑通 4 个离线示例
  [ ] 三种"通过"的证据等级
  [ ] verify 的两个接受条件
  [ ] run_case 的 checkpoint 与预算
  [ ] gold control 与固定分母
  [ ] 画出端到端证据链
  [ ] 通过 7 问自检
```

---

## 十四、风险与对策

| 风险 | 表现 | 对策 |
|---|---|---|
| 信息过载 | 读着读着开始头痛、跳读 | 单次 45 分钟上限，到点就停 |
| 假懂 | "大概懂了"但说不出来 | 用口述/画图验证，不通过不算过 |
| 被分布式吸引 | 跑去读 PG/Redis | 明确标记"P5 前不碰" |
| 文档漂移 | 行号对不上 | 以函数名和文件为准，不以行号为准 |
| 只读不写 | 读完什么都没留下 | 每模块强制三行笔记 |

---

## 十五、这套计划为什么这样排

项目的复杂度分两层：

- **本质复杂度**：循环、事件/事实分离、上下文、工具、错误语义。这部分几千行，是真正值钱的。
- **偶然复杂度**：执行日志、租约、心跳、PG 事务、恢复 worker、评测适配。为了"不死、不重复、不撒谎"而加，对理解 Agent 本身没有增量。

P0–P4 只覆盖本质复杂度。**先把发动机学会，再看厂房管理。**

P6 是个例外中的例外：评测本身也属于"厂房管理"，但它是唯一能回答"这套 Harness 到底行不行"的模块。放在最后读，是因为它同时依赖 Runtime、工具、存储和错误语义——前面任何一条契约没稳住，读它都会变成看天书。