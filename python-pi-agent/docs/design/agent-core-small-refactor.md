# Agent 核心小规模重构开发方案

状态：两步均已实施，聚焦离线验证通过。

日期：2026-11-25。代码基线：外层仓库 `c3dd321`。实现前按符号复核差异；本文不改变现有公开契约或已接受的 ADR。

要解决的问题：减少理解和修改 Agent 主循环时必须同时掌握的工具执行细节与跨模块协作细节，保留现有协议校验、持久提交、取消和恢复语义。

本轮只做两项结构调整：提取循环共享协作类型，提取单次工具调用执行管线。保持单一 Python 包，通过两次独立验证判断重构是否真正降低理解成本。

## 1 现状与问题判断

当前语义基础值得保留：durable log 是会话事实来源，工具未知结果不自动重试，观察失败隔离，取消传播和有序提交均有明确约束。重构应减少协作负担，不能削弱这些约束。

| 现象 | 判断与证据 | 本轮处理 |
| --- | --- | --- |
| Agent 同时承担模型流、工具审批执行、历史提交与恢复接线 | 职责集中。见 [loop.py](../../src/pi_agent_py/runtime/loop.py) 的 `Agent` | 提取工具执行管线，保留模型与提交编排 |
| 控制器依赖循环实现文件中的数据类型 | `control.py` 导入 `_SteeringInstruction`；`distributed_execution.py` 导入 wiring、resume、模型轮结果和边界决定 | 把实际共享类型移到独立协作模块 |
| `_AgentWiring` 混合多个关注点 | 当前是 6 个回调和 4 个状态字段，属于显式依赖注入，不是服务定位器 | 先迁移定义，保持字段和行为；本轮不重建接线体系 |
| 包内跨模块使用私有符号 | 下划线本身不是缺陷；关键是消费者是否依赖提供方的实现细节 | 只处理循环共享类型，不全面改名 |
| domain、plugins、configuration 文件较大 | 行数是探索线索，不能单独证明边界错误 | 本轮不拆分 |
| 分布式执行约束密集 | fencing、幂等回执、未知提交结果具有真实语义成本 | 保留实现和端口，不迁出主包 |
| restore 失败后的清理异常被忽略 | `application/runtime.py::_discard_failed_session` 捕获 `BaseException` 后忽略；正常关闭另有汇总路径 | 另立 bug fix，先补回归测试，不混入本轮重构 |

基线定向统计：`loop.py` 1146 行，`Agent` 有 21 个直接方法；`domain.py` 1266 行，`plugins.py` 972 行，`application/configuration.py` 1091 行。统计用于定位阅读成本，不作为重构验收指标。

## 2 设计原则与范围预算

### 2.1 按知识边界组织模块

工具定义快照、校验、审批、Gate、执行和结果变换是一组内聚知识，集中封装。主循环继续负责何时请求模型、何时执行工具和何时提交历史，不把九个阶段机械拆成九个类。

Ousterhout 的[模块设计讲义](https://web.stanford.edu/~ouster/cgi-bin/cs190-winter18/lecture.php?topic=modularDesign)强调简单接口应隐藏较多实现知识，并提醒过度增加小类会扩大接口学习成本。本项目据此要求：新增边界必须减少调用者需要知道的细节。

### 2.2 保留显式组装

保留强类型对象和回调注入，不引入依赖注入容器、服务定位器或通用执行框架。Fowler 对[依赖注入与服务定位器的区分](https://martinfowler.com/articles/injection.html)可用于判断依赖如何提供；参数数量本身不决定模式优劣。

### 2.3 只为当前问题付出复杂度

遵循 [YAGNI](https://martinfowler.com/bliki/Yagni.html)：本轮改善现有代码的可修改性，不为假设中的扩展提前增加机制。

| 项目 | 本轮预算 |
| --- | --- |
| 新增生产模块 | 最多 2 个 |
| 新增主要实现类 | 1 个包内工具执行器 |
| 新增公共 API、Protocol、第三方依赖 | 0 |
| durable log schema、数据库结构 | 不变 |
| 新包、独立发行单元、配置开关 | 0 |
| 调度算法、错误文案与分类 | 保持现有行为 |

暂不提取事件发射器：当前 `_emit()` 主要承担事件包装，已有 EventSink 和观察隔离设施，尚无必要增加转发层。

## 3 目标结构与责任

```text
runtime/
  loop.py              Agent 主循环、模型流、历史提交和工具批次编排
  loop_contracts.py    包内共享的循环协作类型
  tool_execution.py   单次工具调用准备、执行和结果变换
  tool_scheduler.py   现有并发波次和有序提交算法
  control.py          控制队列和 steering
  session.py          Session 生命周期与显式组装
  distributed_execution.py  现有分布式恢复与执行编排
```

以上是本轮实施后的结构。后四个现有模块继续承担原职责。

依赖方向：`loop` 使用 `loop_contracts`、`tool_execution` 和现有 scheduler；控制器只为共享类型依赖 `loop_contracts`；Session 和分布式编排仍可为构造 Agent 依赖 `loop`。

`tool_execution` 不导入 `loop`、`session` 或 `distributed_execution`，不读取 Agent 私有属性，不直接访问 SessionStore。协作类型模块不反向导入这些实现模块。

## 4 步骤一 提取循环协作类型

### 4.1 迁移内容

把以下定义及其必要的类型别名从 `loop.py` 移到 `runtime/loop_contracts.py`：

- `_ModelTurn`：一次模型轮的完整消息、finish 与 usage。
- `_SteeringInstruction`：已领取 steering 的内容与关联身份。
- `_BoundaryDecision`：恢复编排的边界决定与历史。
- `_LoopResume`：从检查点进入同一个循环所需的信息。
- `_AgentWiring`：Session 与循环之间的现有接线值。

保留现有类型名、字段、默认值和运行语义。它们属于包内协作接口，不进入 `api.py` 或根包公开导出。

### 4.2 修改消费者

1. `loop.py` 从新模块导入定义。
2. `control.py` 不再为了 steering 类型导入循环实现。
3. `session.py` 和 `distributed_execution.py` 分别从定义模块导入协作类型，从 `loop.py` 导入 Agent。
4. 检查测试是否引用旧位置；内部引用改到新定义位置，不保留无必要的兼容转发。

本步骤不修改 `_for_session` 的构造方式，也不把 wiring 重写为多层策略或新的 Protocol。收益应来自依赖方向变清楚，而非名称变化。

### 4.3 验收条件

- 控制器不再为了 `_SteeringInstruction` 依赖 `loop.py`。
- 新模块只包含共享类型及其必要依赖，不成为杂项工具箱。
- 本地 Session、steering、分布式恢复行为和稳定 API 导出不变。
- 架构测试无需放宽现有跨层允许项。

建议提交意图：`refactor: extract internal loop collaboration contracts`。

## 5 步骤二 提取工具调用执行管线

### 5.1 执行器负责什么

在 `runtime/tool_execution.py` 增加包内 `ToolCallExecutor`，迁移以下职责：

| 原位置 | 目标职责 |
| --- | --- |
| `_BoundTool` 与构造时工具快照逻辑 | 捕获并绑定工具契约，保留重复名称检查和定义快照语义 |
| `_prepare_tool_call` | 查找、参数校验、审批及执行上下文构造 |
| `_review_tool_call` | 审批事件与 fail-closed 处理 |
| `_execute_prepared_tool` | 执行调用并应用已有结果 Middleware |
| `_run_tool` | invocation binding、Gate、timeout、取消、错误转换和执行事件 |
| `_tool_execution_context` | 隔离审批与执行的嵌套 JSON 快照 |

执行器对循环提供工具定义快照、准备单次调用和执行已准备调用的窄协作面。优先复用现有 `PreparedToolCall`、`RejectedToolCall`、`ToolExecutionContext` 和 ExecutionScope，不为每一阶段新增接口。

### 5.2 循环继续负责什么

`Agent` 保留 `_execute_tool_calls`、`_fail_truncated_tool_calls`、`_commit_tool_result` 和 `_commit`，负责串行或并发的批次编排以及唯一的历史提交入口。执行器返回 ToolOutput，不直接构造和持久化会话历史。

模型上下文准备和请求 Middleware 仍由当前循环路径负责。结果 Middleware 复用已有链实例与顺序，不创建另一套链或新的资源所有者。

### 5.3 状态与生命周期

- 工具定义仍在 Agent 构造阶段捕获，不能延迟到每轮 run，否则外部工具定义变更可能影响已有 Agent。
- 执行器由对应 Agent 显式创建，不持有 Agent 引用，不成为全局注册表。
- 运行身份、请求编号、调用位置和 invocation scope 显式传入；不复制一套可变的“当前 run”字段。
- 事件通过既有隔离观察设施发布；复用现有回调或事件对象，不新增事件框架。
- 执行器借用工具、策略、观察与 Middleware 资源，不负责关闭它们，不启动常驻后台任务。
- 并发子任务继续由现有 TaskGroup 所有者负责取消和 join。

### 5.4 必须保留的行为

1. 默认串行模式逐调用完成“校验 → 审批 → 执行 → 结果变换 → 提交”，再处理下一调用。
2. 并发模式按原位置依次准备，通过现有 scheduler 执行连续只读波次，保留独占屏障和有序提交。
3. 缺失工具、参数错误、审批拒绝不执行工具，也不意外进入结果 Middleware。
4. 审批与执行分别使用 committed call 的快照，审批不能替换实际执行参数。
5. timeout 包围 Gate 与工具执行；取消继续传播，失租不被转换为普通 ToolOutput。
6. 调度层继续保留存储与冲突错误的优先级，提交失败阻止后续屏障并清理任务。
7. 不基于内存完成状态或观察事件自动重试未知结果。
8. durable 提交成功后才更新内存历史并发出对应通知。

建议提交意图：`refactor: isolate tool call execution from agent loop`。

## 6 验证与教学材料

### 6.1 聚焦验证

优先复用下列行为测试，缺失时再补充回归用例，不为新类机械复制测试。

| 契约 | 现有测试入口 |
| --- | --- |
| 最小循环、模型协议 | `tests/test_minimal_loop.py` |
| 校验、审批、Gate、失败、timeout、取消 | `tests/test_tool_runtime.py` |
| 定义捕获与嵌套参数隔离 | `tests/test_tool_definition_snapshots.py` |
| 波次、提交顺序、许可范围、失租、任务清理 | `tests/test_tool_scheduler.py` |
| Session 与 steering | `tests/test_session_runtime.py`、`tests/test_session_control.py` |
| 分布式检查点与恢复 | `tests/test_distributed_runtime.py`，以及受影响的现有恢复测试 |
| 包内依赖约束 | `tests/test_architecture.py` |

按受影响测试 → 相关包级测试 → Ruff 与 strict mypy 的顺序验证。第一步重点验证控制与恢复，第二步重点验证工具管线和调度，再覆盖相关 Session 路径。新增模块必须纳入当前显式 mypy 检查范围。

使用 FakeProvider 对比模型可见消息、durable log 和事件。串行路径比较顺序；并发路径验证顺序约束，不要求不同 worker 的 live 事件具有固定总顺序。随机 ID 和时间戳验证身份关联及语义，不硬编码字面值。

明确依赖 asyncio Proactor、socketpair 或系统 Temp 的测试，按仓库 Windows 沙箱约束直接使用已批准的沙箱外离线命令执行。默认不运行真实模型、数据库或付费评测。

### 6.2 实施时同步材料

本轮已按实际实现同步以下材料；后续调整也应维护这些入口：

- `docs/architecture.md`：实际模块职责、依赖与运行路径。
- `docs/learning-path.md`：循环与工具执行的阅读顺序。
- `docs/knowledge-map.md`：对应实现和测试位置。
- `docs/upstream-mapping.md`：保留现有上游 commit 对照，更新本项目代码位置；新增上游论据时记录具体符号与 commit。
- 受影响教程和示例：导入正式实现，仍能离线运行，不建立另一套教学循环。

既有 [并发工具调度开发方案](phase-3a-concurrent-tool-scheduling.md) 保留历史开发规格；相关职责迁移以当前 architecture 和实际定义位置为准。若实施中改变稳定语义或资源所有权，应另作设计决定，不能以文件迁移名义混入。

## 7 完成条件与停止条件

- [x] 两步均保持公开 API、持久格式、错误分类与取消语义。
- [x] 控制器的共享类型依赖不再指向循环实现。
- [x] 工具执行器不反向访问 Agent，不持有会话写入器。
- [x] 工具策略修改主要落在执行模块，批次调度和历史提交仍有明确单一责任。
- [x] happy path、拒绝、超时、取消、失租与提交失败通过相关离线验证。
- [x] 新增生产模块不超过 2 个，主要实现类不超过 1 个；没有新增 Protocol、公共 API 或依赖。
- [x] 当前架构与教学材料已更新，示例仍可运行。
- [x] Git diff 只包含本轮结构调整与必要测试、文档；`git diff --check` 通过，上游 submodule 不变。

若执行器需要把 Agent 大部分字段原样转交，或通过更多回调重新拼回整个 Agent，应缩小提取范围，而不是增加容器或抽象层。若只减少行数却增加调用跳转和跨模块理解成本，应调整或撤销该步。

两步完成后重新阅读主循环并评估收益，再决定是否需要收缩 wiring。分布式迁包、domain 拆分、事件发射器和清理异常修复均不自动成为后续实施项。


## 8 实施结果与验证记录

以下为最初两步完成时的记录，后续收尾见第 9 节。

步骤一提取共享协作类型，提交为 `20a7227`。步骤二提取工具执行器，保留 `_for_session`、现有 wiring 字段、调度器算法和历史提交所有权。新增生产模块仅为 `loop_contracts.py` 与 `tool_execution.py`，新增主要实现类仅为包内 ToolCallExecutor；`_BoundTool` 是迁移而非新增的适配类型。

`loop.py` 从基线 1146 行降至 765 行，Agent 从 21 个直接方法降至 17 个。执行器 468 行，包括原有工具契约绑定、校验、审批、执行、结果变换和事件包装。行数只记录职责迁移，不作为质量结论；模型流校验、批次调度、steering、恢复入口与提交仍集中在原循环中。

| 验证 | 结果 |
| --- | --- |
| 重构前聚焦基线 | 125 个离线测试通过 |
| 步骤一控制、Session、恢复与架构 | 76 个测试通过；strict mypy 覆盖 86 个源文件 |
| 步骤二相关包级回归 | 253 个离线测试通过，覆盖工具、调度、子会话、Session、恢复、Middleware、观察、公开 API、prompt、组装和架构 |
| 差分实验 | 在内存加载 `c3dd321` 的原循环，与当前真实 AgentSession 对比；并发度 1 和 3 下消息、durable log、规范化完整事件轨迹和模型请求一致 |
| 差分场景 | 成功、参数校验失败、审批拒绝、工具缺失及零超时；只归一化随机身份和时间，保留身份关联与顺序 |
| 新增回归 | 同一 Agent 连续两次 run 的执行上下文、审批/执行/缺失事件、span 关联和模型可见工具结果身份隔离 |
| 依赖护栏 | 正反例与实际源码扫描约束共享类型及执行器的依赖方向，不扩大既有默认实现例外 |
| 静态检查 | 受影响 runtime 与测试的 Ruff 通过；strict mypy 覆盖 87 个源文件通过 |
| 正式示例 | 01、03、58 的串行/并发/取消、59 的成功/取消，共 7 种离线模式通过 |

所有运行均离线，异步测试与示例遵循 Windows 沙箱约束。不以本轮验证替代全供应商集成、真实数据库、Docker 或付费评测。下一步是否收缩 wiring 仍需独立判断，本轮没有自动扩展该范围。


## 9 事件组装与执行器测试收尾

收尾范围仅含两项：在现有 `observability/_session_events.py` 增加包内 `_emit_agent_event`，供 Agent 和 ToolCallExecutor 的薄包装共用；新增 `tests/test_tool_execution.py` 直接测试执行器。Agent 构造、`_for_session` 与 `_AgentWiring` 接线保持原样，不新增生产模块、主要实现类、Protocol 或依赖。

共享函数只集中 Agent source 与 envelope 组装。sink、session/run/turn 身份和 request/attempt/span/durable 关联字段显式传入；它不读取运行状态，也不新增观察隔离机制。`test_events` 的新增用例验证 payload 与全部关联字段保留，原有观察隔离测试继续覆盖调用方边界。

直接测试借用空 Middleware 链和确定性 schema/审批实现，使用 fake gate/tool，不创建 Agent、模型或 SessionStore：

- Gate 拒绝：返回 execution_denied 错误结果，工具未执行，拒绝事件关联 execution span。
- 零超时：fake 工具在 Event 等待处取消，执行器返回前完成 finally 清理；结果明确 unknown 且不可自动重试，Gate 与工具均只调用一次。
- 失租：fake Gate 抛出的同一 LeaseLostError 实例向上传播，不转换为 ToolOutput，不执行工具；终态事件为 cancelled。

聚焦验证：134 个离线测试通过，覆盖直接执行器、事件、工具循环、并发、主循环、观察、Middleware、分布式恢复、公开 API、架构及 OTel；Ruff 与 strict mypy（87 个源文件）通过。超时由零时限与 Event 驱动，无真实等待或付费请求。正式示例 03 和示例 58 的并发取消模式通过，分别验证成功与取消轨迹。
