# Phase 3a 副作用感知并发工具调度开发方案

状态：Phase 3a 已实现，决策与实际接口见 [ADR 0058](../adr/0058-ordered-concurrent-tool-waves.md)、[教程 55](../../tutorials/55-concurrent-tool-waves.md)与[示例 58](../../examples/58_concurrent_tools.py)。以下保留开发规格及验收约束；Phase 4 压测及批次/波次新事件仍为后续计划，本阶段复用既有执行、变换和提交事件。

基线：外层仓库 `abcb8d115087a9471eb08e66c9190b9a148ce0d9`，Python 包 `0.8.0`，Python `>=3.11`。文件链接相对本文；实现前按符号复核基线差异。

要解决的问题：在保留 Phase 1 的持久提交、PG fencing、租约取消和未知结果恢复语义的前提下，让同一 assistant 批次中连续的无副作用及只读工具并发执行，并通过 `1 vs N` 配置为 Phase 4 提供可复现实验入口。

## 1 范围与设计结论

采用保序波次调度：连续 `none/read` 为并发波次，`write/external` 为独占屏障；结果始终由父协程按原始调用位置逐条提交。默认并发度为 `1`，保留现有逐调用处理时序；仅在 `N > 1` 时启用批量预检和波次调度。

本阶段不加入路径锁、相邻 write 并发、自动重试、持久任务调度队列、数据库迁移或新的恢复状态机。并发度是每个工具批次的上限，不是跨 Session、跨 Runtime 或跨 Worker 的总并发上限。

以下顺序是不同契约：

| 顺序 | Phase 3a 约束 |
| --- | --- |
| 调用声明顺序 | 以 assistant 的 `calls` 数组位置为准，`call_index` 保持从 1 开始 |
| 预检和审批顺序 | 并发模式按数组位置依次处理；审批不并发 |
| 执行顺序 | 波次间有屏障；同一只读波次内完成顺序不确定 |
| Middleware 顺序 | 每个调用内部按已有 priority 顺序；不同调用的链可交错 |
| 持久提交顺序 | 必须等于原始 `calls` 顺序；ID 是关联键，不能按 ID 字典序排序 |

## 2 当前实现与证据

### 2.1 工具生命周期

[runtime/loop.py](../../src/pi_agent_py/runtime/loop.py) 的 `Agent._execute_tool_calls()` 当前执行：

1. 每次循环先调用 `dispatch_gate()`。
2. 用 `self._tools.get()` 解析 Agent 构造时绑定的工具定义快照。
3. 对 schema 和 arguments 深拷贝后同步校验；校验器必须同步返回 `None`。
4. 构造 `ToolExecutionContext`；需要审批时依次调用 `_review_tool_call()`，批准后重新构造上下文，隔离审批代码的修改。
5. 执行前保存上下文快照，再依次调用 `_run_tool()`、`_middleware.transform()` 和 `_commit_tool_result()`。

工具缺失、参数无效、审批拒绝直接提交错误，不经过执行和结果 Middleware。未知校验器异常属于 `InternalError`，不会被当成普通参数错误。

`_run_tool()` 在异常捕获区外调用派发门，随后建立执行 span 和 timeout；普通工具异常、执行策略拒绝、超时和沙箱错误转为错误 `ToolOutput`，取消继续向上传播。保留这些分支及当前错误文案，不在调度器再包一层“所有异常转工具错误”。

### 2.2 提交与恢复

| 文件和符号 | 当前责任 | Phase 3a 要求 |
| --- | --- | --- |
| `loop.py::_commit_tool_result/_commit` | 构造 tool Message；先 await committer，再更新内存历史并发出 durable 通知 | 唯一结果提交入口不变 |
| [execution_writer.py](../../src/pi_agent_py/runtime/execution_writer.py) `::_ExecutionSessionWriter.commit` | `CommitToolResults((id,))` 与 `AppendExecutionMessages((message,), context)` 同一 fenced step | 逐条复用，不从 worker 调 writer |
| [execution_transitions.py](../../src/pi_agent_py/storage/execution_transitions.py) | 从未决集合删除已提交 ID，最后一个结果后进入 `awaiting_boundary` | 不增加“执行完成但未提交”持久状态 |
| [transitions.py](../../src/pi_agent_py/storage/transitions.py) `::find_unresolved_tool_calls` | 校验尾部未决批次，按原调用顺序返回缺失调用 | 崩溃后只以持久历史判断缺失 |
| [tool_recovery.py](../../src/pi_agent_py/runtime/tool_recovery.py) | 校验 checkpoint/history，构造 `interrupted/outcome=unknown` 补偿 | 不根据内存完成状态或 live 事件重跑工具 |
| [distributed_execution.py](../../src/pi_agent_py/runtime/distributed_execution.py) | 绑定 writer、dispatch gate、boundary 和 resume；补齐工具尾部后继续原 Run | 保留全部接线与预算语义 |

存储转换接受未决 ID 的子集，并未单独强制“结果必须为声明顺序前缀”。因此严格保序是调度器必须新增并测试的保证，不能假设 writer 的锁会自动完成排序。

### 2.3 租约与共享对象

[LeaseHeartbeat.ensure_active()](../../src/pi_agent_py/runtime/lease_heartbeat.py) 同步检查状态和单调期限，失败抛 `LeaseLostError`；它属于 `SessionConflictError`，不是 `CancelledError`。心跳监督器还会取消并等待工作任务。分布式编排对 `SessionStorageError/SessionConflictError` 向外抛出，避免把可恢复检查点持久结束成普通失败。

[DeclaredSideEffectGate](../../src/pi_agent_py/tools/gates.py) 的允许副作用和工具集合为 `frozenset`，`execute()` 只读取策略和调用上下文，没有跨调用可变的执行状态。它可在同一事件循环重入，但只信任声明，不提供 OS 隔离，也不保证底层 Tool 或自定义 Gate 的并发安全。

[MiddlewareChain](../../src/pi_agent_py/runtime/middleware.py) 的条目元组可共享，每次 transform 的中间值和名称列表是局部变量；每次传给 Hook 的上下文和输出被复制。但 Hook 实例本身仍共享，可变缓冲、累计预算和远端客户端需要实现者自行保证可重入。

现有 MCP 工具在 [tools/mcp/tool.py](../../src/pi_agent_py/tools/mcp/tool.py) 声明 `external`，本阶段仍串行。不能为了性能擅自把 MCP 或 Bash 改成 `read`。同一个只读 Tool 实例可能在一波中被调用多次，必须覆盖这一情形。

## 3 配置及兼容模式

### 3.1 公共配置

在 `AgentComponents` 字段末尾追加 `max_concurrent_tool_calls: int = 1`，同步增加 `_ComponentChanges` 对应键。字段追加避免改变既有位置参数含义；`replace()` 继续走构造验证。

校验采用 `type(value) is int and value > 0`，拒绝 `True/False`、0、负数、浮点、字符串和 `None`，沿用当前 `max_model_requests` 的 `ValueError` 风格。不要使用 Semaphore 的零许可来表示禁用，也不要给 N 自动生成线程。

为应用和压测提供完整传递路径：

- `AgentProfile` 默认同为 1，`build_components()` 显式传递。
- Builder 新增 `with_max_concurrent_tool_calls(value)`，保留 profile 默认与显式 override 的现有优先规则。
- `SessionSpec._matches()` 将该字段加入按值比较名单；当前未列出的字段按对象身份比较，整数不能依赖缓存或 `is` 判断。用独立构造的大整数验证等值规格仍匹配。
- 现有稳定 API 已导出 Components/Profile/Builder；仅新增字段和方法通常不需要新导出符号，必须以 `api.py` 契约测试复核。

本阶段优先交付 Python 组装接口。YAML 和压测 CLI 的具体字段如后续加入，必须走配置边界一次解析，不能读取进程级全局开关或让调度器临时读环境变量。

### 3.2 串行模式为何需要单独保留

`N=1` 不能仅理解为给批量预检后的调度器配置一个许可。旧模式是“校验 A → 审批 A → 执行 A → transform A → 提交 A → 校验 B”。全批预检会把 B 的审批提前到 A 执行之前，也会让 B 的校验器致命错误阻止 A 执行。

因此默认模式仍逐条执行完整生命周期，可抽取共享的单调用 prepare/execute 辅助函数，但必须维持原有事件、审批、取消和提交时序。并发模式的全批预检是显式 opt-in 行为；依赖前序执行结果的审批策略应继续使用 N=1。

这也意味着 Phase 4 的 `1 vs N` 测量必须固定无需人工审批的工具集，并单独记录预检耗时，防止把审批时序变化算成并发收益。

## 4 并发模式预检

按原始顺序创建准备条目，每个条目包含：原始位置、原始调用、可信定义快照、解析后的 Tool，以及“可执行上下文”或“已生成的错误输出”二者之一。推荐内部 dataclass 联合类型明确区分这两种状态，不用无约束 `Any` 和多个含糊的可空字段。

预检只做以下工作：

1. 逐项检查派发门，解析 Tool。
2. 继续使用现有 schema 深拷贝、同步返回值校验和异常分类。
3. 为有效调用构造上下文；串行 await 审批，拒绝则生成原有错误输出。
4. 批准后从原始调用和绑定定义重新构造上下文，隔离审批修改；完成后再次检查派发门。

缺失工具继续发 `tool_resolution_failed`，无效参数继续发 `tool_validation_failed`，审批继续发 requested/decided。预检错误输出只进入结果槽，**此时不落盘**：例如 `[慢 read, 未知工具]` 的第二个错误不能越过第一个结果提交。

拒绝审批不制造虚假的 execution started/finished；预检输出继续绕过结果 Middleware。校验器自身损坏依然终止批次。完整预检期间没有执行任务，取消时也不能补写“工具已失败”的 durable 结果。

审批可能等待用户，不属于有界本地 CPU 校验。不得把审批并发化，也不得宣称全批预检总是轻量；等待期间由已有心跳维持租约。

## 5 保序波次与结果提交

### 5.1 按原始条目切分

| 条目 | 分组 |
| --- | --- |
| 可信定义为 `none/read` 且预检通过 | 连续条目归入只读波次 |
| 可信定义为 `write/external` | 单条屏障，预检拒绝时也保留其位置 |
| 预检已生成错误，包括工具缺失 | 保守作为无需执行的单条边界；先提交前序，再提交该错误 |
| 运行时出现未知 side_effects 值 | 绝不能进入只读波次，保守独占并交由现有 Gate 判定 |

不要先过滤掉失败条目再把所有 read 聚合，否则位置和屏障难以审计。`ToolSideEffects` 是类型别名，当前 `ToolDefinition.__post_init__()` 没有穷举验证副作用字符串，调度器必须用明确的 `in ("none", "read")` 白名单判断并发资格。

```text
声明       read A    read B    write A    read A    external X    read C
波次       [   wave 1    ]    [barrier]  [wave 2]   [barrier]    [wave 3]
完成       B 可先于 A
提交       A -> B -> write A -> read A -> external X -> read C
```

`[read A, write A, read A]` 必须观察到旧值、写入、新值。屏障前的波次不仅执行完，还必须完成有序提交，才能派发写工具；写结果提交成功后才允许后续读波次启动。

### 5.2 TaskGroup 内只有一个提交者

独立模块建议为 `runtime/tool_scheduler.py`，负责波次规划、TaskGroup/Semaphore 和结果保序；Tool 解析、审批、既有事件、执行错误分类和 Message 构造仍留在 Agent 的生命周期辅助方法中。模块不直接依赖 PG/Redis，不持有 SessionStore，不建立全局 registry。

每个只读波次由一个 `asyncio.TaskGroup` 拥有任务，使用批次局部 `asyncio.Semaphore(N)`。worker 获取许可后重新检查派发门，再执行 `_run_tool()` 与 `_middleware.transform()`，两阶段都在同一许可内。工具 timeout 仍仅包住 Gate 执行，不把排队时间算成工具执行 timeout；Middleware 沿用自己的超时语义。

父协程在 TaskGroup 的作用域内，按原始位置 await 每个 worker 的结果，再调用 `_commit_tool_result()`。后面的快工具可以先完成，但只能在内存等待；前面的结果一旦就绪即可逐条落盘，不必等整波结束。

父协程 await 的 worker 可能尚未完成，此时其他 worker 继续运行。提交失败在 TaskGroup 作用域内抛出，组会取消并等待剩余 worker，之后才离开批次。不要把提交放入 worker，不用 `as_completed()` 顺序落盘，也不在组外等整批所有工具完成才开始提交。

TaskGroup 结束并成功提交整波后，父协程才进入下一波。单条写/外部屏障继续按“派发检查 → run → transform → 派发检查 → commit”执行，不与其他工具重叠。

执行前保存 `deepcopy(context)` 作为 `ToolResultContext.execution`，保留工具不能通过修改参数污染结果 Hook 证据的既有约束。调度分类使用可信绑定定义，不用审批或 Tool 修改后的对象重新判定是否只读。

大批次若为每个调用创建任务，Semaphore 只限制活跃执行数，任务和未提交结果的内存仍与批次大小相关。本阶段可沿用一个调用一个任务的清晰实现，显式记录这一限制；如改成固定 worker 池，应单独验证不会跨屏障派发。

## 6 异常和取消必须跨越结构化并发边界

### 6.1 保持单工具错误隔离

| 情况 | 单调用结果 | 同波任务 |
| --- | --- | --- |
| 工具普通业务异常、错误输出 | 现有 error ToolOutput | 继续 |
| 工具 timeout、Gate 拒绝、沙箱错误 | 保留既有 outcome 与文案 | 继续 |
| 结果 Middleware 普通异常或 timeout | 既有 `middleware_failed` 安全 unknown 输出 | 继续 |
| 用户 abort、父任务取消 | 向上传播取消 | 取消并 join |
| 任一 worker 的 `CancelledError` | 批次取消，不能转 error ToolOutput | 显式触发同波取消并 join |
| 派发门失租 | 保留 `LeaseLostError` 类型 | 停止新派发，取消并 join |
| 持久提交失败或不确定且无法确认 | 原存储异常向上传播 | 停止提交后缀与新派发，取消并 join |
| 调度器自身不变量损坏 | 致命错误 | 取消并 join |

上述业务异常隔离来自 `_run_tool()` 和 Middleware 的现有处理。调度器只处理结构化并发边界，不扩大其吞异常范围。当前 `_run_tool()` 的一般 `Exception` 捕获较宽，本阶段不顺手重定义工具错误分类；派发门仍必须处在该捕获范围之外。

### 6.2 两个容易遗漏的 asyncio 语义

**子任务取消不会自动让 TaskGroup 失败。** 仅在 `_run_tool()` 中重新抛出 `CancelledError` 不足以保证兄弟取消。建议 worker 将自身收到的取消转换成内部批次中止信号，令 TaskGroup 退出时取消其余任务，组外再还原为 `CancelledError`；父任务的外部取消仍保持原语义。该信号不能泄漏为模型可见错误或 `InternalError`。已取消任务的结果不能以空值当成成功。

**TaskGroup 会组合异常。** worker 抛出的 `LeaseLostError` 可能成为 `ExceptionGroup`；若原样到达 `Agent.run()`，会进入普通 Exception 分支被包为 `InternalError`，分布式层可能把原本可恢复的 Run 错误结束为 failed。

必须在调度器边界、全部子任务 join 后归一化内部取消信号和异常组。单个领域错误保留原异常实例及链；多个失败时，租约/Session 冲突或存储错误优先保留其可恢复分类，其他错误保留聚合诊断。纯取消还原取消。并发取消与失租竞争时不得把失租降级成普通业务失败；底层 heartbeat 的 lost_reason 仍是权威。用定向测试确定 Python 3.11–3.13 的实际表现，不依赖直接截取 `exceptions[0]`。

### 6.3 派发门检查点

至少保留或新增：逐条预检前、审批返回后、创建执行任务前、获取 Semaphore 后、`_run_tool()` 内部、提交前。获取许可后的检查可阻止排队任务在失租后进入 Tool。最终 durable 写权限继续由 writer 与 PG epoch 校验裁决，Python 检查不能替代 fencing。

所有子任务必须在退出 TaskGroup 时清理完成，之后才能释放 grant、Redis lease、工具连接或 Runtime 资源。不能用 detached task 或 shield 让工具在 Run settled 后继续。同步阻塞或吞取消的工具会阻塞心跳和清理，本阶段仍要求工具协作取消；不增加强制杀线程机制。

## 7 崩溃恢复不变量

并发只改变“哪些工具可能已运行”，不会把内存结果升级为事实来源。正常执行形成有序提交前缀；宕机后以下情形都交给已有恢复路径：

| 中断位置 | 已持久化内容 | 恢复行为 |
| --- | --- | --- |
| 全批预检中 | assistant calls，无结果 | 全部缺失调用补 unknown，不重新审批或执行原调用 |
| read B 完成、read A 尚未完成 | 无结果或更早前缀 | B 的内存完成不算事实；所有未提交调用补 unknown |
| A 已提交、B/C 运行中 | A 的真实结果 | 保留 A，仅补 B/C |
| 写工具完成、结果提交前 | 写之前的结果前缀 | 写的副作用可能已发生，补 unknown，禁止自动重试 |
| writer 的 COMMIT 成功但回包丢失 | 可能已有该条结果 | 沿用原 operation 查询回执；不能重跑工具或创建新提交假装重试 |
| 最后一个结果已提交 | `awaiting_boundary` | 继续原 boundary/request budget，不重跑整个工具批次 |

调度器失败时不在 `finally` 中提交已经完成的后缀，也不并发调用 writer 来“抢救结果”。恢复可能把实际上未执行的调用也标成 unknown，这是当前保守契约，不能擅自改成失败或重放。

PG fencing 保护日志写入，不能撤销已发出的文件或远端副作用；只读声明也不等于 `replay_safe=True`。不承诺外部效果 exactly-once。

配置恢复沿用应用提供的 `recovery_spec_ref/hash` 注册。并发度应计入应用的规范化规格摘要或版本，恢复工厂重建同值，不能自动退回 1 或使用新默认。当前框架不自动为 Components 计算此摘要，本阶段不能声称新增字段就自动解决配置身份问题。

## 8 修改清单与开发顺序

| 文件 | 必要改动或验证 |
| --- | --- |
| `runtime/components.py` | 字段、TypedDict、正整数验证、replace 行为 |
| `runtime/loop.py` | 兼容分支、共享 prepare/run-transform 辅助方法、调用调度器，保留所有既有事件和 committer |
| 新 `runtime/tool_scheduler.py` | 条目/波次类型、有界执行、父协程保序提交、取消与异常组归一化 |
| `runtime/session_spec.py` | 新配置按值比较 |
| `application/profiles.py`、`application/builder.py` | 默认、覆盖、build_components 传递；保持插件工具/Middleware 装配 |
| `runtime/middleware.py`、`ports.py` | 文档明确 N>1 时 Tool/Gate/结果 Hook 可重入要求；链内优先级不变 |
| `tools/gates.py` | 原则上无需实现改动；增加共享 Gate 并发执行证据 |
| `runtime/execution_writer.py`、`distributed_execution.py`、`tool_recovery.py` | 作为契约回归目标；除非测试证明必要，不改变持久协议 |
| `tests/` | 新调度测试，并扩展 Components、SessionSpec、Builder、分布式恢复测试 |
| `pyproject.toml` | 新 scheduler 加入当前显式 mypy modules 清单 |

建议按以下纵向顺序实施，保持同一当前分支：

1. 先补默认模式的完整时序回归和新配置测试，再接通 Profile/Builder/SessionSpec。
2. 用纯规划测试明确屏障切分，再实现 read 波次与单提交者，覆盖乱序完成和读写因果。
3. 补齐取消归一化、失租和提交失败故障注入，证明日志与 checkpoint 一致。
4. 加 FakeProvider 示例、教程与文档更新，聚焦验证后按完整意图提交。Phase 4 的压测执行单独交付。

不创建新的存储接口，不修改 `pi/`，不把路径锁或通用多 Agent 调度混入本次功能。

## 9 测试矩阵与验收证据

新 `tests/test_tool_scheduler.py` 用 `asyncio.Event`、计数器和显式释放屏障控制先后；工具输入固定、使用 FakeProvider，禁止 sleep 耗时断言。测试必须通过公开消息、事件、调用次数和存储回放验证行为。

| 场景 | 必须断言 |
| --- | --- |
| 默认 N=1，含审批的多调用 | 下一调用的校验/审批发生在上一结果提交后；全部既有事件和顺序不变 |
| N=2，同波 3 个 read/none | 前两个同时进入，第三个等待；峰值不超过 2；同一实例重复调用安全 |
| 完成顺序 B/C/A | 提交顺序仍 A/B/C，下一模型请求看到同一顺序 |
| `[read A, write A, read A]` | 前读旧值，后读新值；写独占且前后结果先提交 |
| `external` 和相邻 write | 各自独占，后续波不提前进入 |
| 中间未知工具/无效参数/审批拒绝 | 对应 Tool 从未执行，错误不越序提交，不调用结果 Hook |
| 修改参数的 validator/approval/tool | 原 calls、定义、持久消息与 Hook 执行证据保持快照隔离 |
| 单工具报错、Gate 拒绝、timeout=0 | 其他已启动及排队 read 正常完成，无连带取消 |
| Middleware 报错/timeout/取消 | 普通失败生成安全结果；取消触发批次中止；链内顺序不变 |
| 第一个或后续 worker 自身取消 | 同波全部 join，无成功假结果，无永远等待 |
| 用户 abort 时已有结果前缀 | 前缀保留，后缀不提交，按现有用户取消流程终结/修复 |
| 在创建任务前、等待许可时、运行时失租 | 不启动新的 Tool，所有在途任务退出；外层仍识别 LeaseLost/Conflict，Run 可接管 |
| 失租与其他失败同时出现 | 异常组不导致错误持久 failed；清理无任务残留 |
| 第 k 条提交失败或回包丢失 | 不提交 k 后缀，不启动下一波；原 operation 查询，不重执行工具 |
| 并发中断后 resume/RecoveryWorker 接管 | 完成前缀保留，缺失项顺序补 unknown，原工具计数不再增加 |
| 新旧 epoch 竞争 | 旧 worker 不能写入；新 epoch 恢复成功，原 Run 和预算连续 |
| Components/Builder/SessionSpec | 默认值、非法类型、replace、profile 覆盖、等值大整数和不同配置拒绝 |

既有证据优先复用：

- [test_tool_runtime.py](../../tests/test_tool_runtime.py)：审批、参数校验、零 timeout、取消和 Gate。
- [test_generic_tool_seams.py](../../tests/test_generic_tool_seams.py)、[test_tool_definition_snapshots.py](../../tests/test_tool_definition_snapshots.py)：同步校验端口和不可变定义。
- [test_middleware.py](../../tests/test_middleware.py)：结果错误、取消未决恢复、运行时生成结果的适用范围。
- [test_distributed_runtime.py](../../tests/test_distributed_runtime.py)：失租不留后台任务、部分结果恢复、原 Run/预算与资源关闭。
- [test_recovery_worker.py](../../tests/test_recovery_worker.py)：部分结果补偿、unknown commit 回执、旧 epoch 拒绝。
- [Phase 1 故障矩阵](phase-1-recovery-fault-matrix.md)：真实 PG/Redis 的并发、kill、回包丢失与 fencing 证据定位。

本阶段新增一次并发中的部分前缀持久化故障注入，并复用现有真实 PG/Redis 测试设施验证；不另造第二套恢复 fixture。真实服务用 FakeProvider，必须显式启用，不产生模型费用。

验证顺序：目标 scheduler 单测 → 上述受影响的包级回归 → 目标 Ruff/mypy → 必要真实服务契约。Windows 受限沙箱中异步/Proactor 和系统 Temp 测试按根 `AGENTS.md` 直接申请沙箱外离线运行，不先重复触发已知限制。不默认全仓库或全供应商测试。

交付检查包含 `git status --short`、`git diff --check`、完整 diff 与 staged diff；如只读 submodule 状态因权限失败，可用 `--ignore-submodules` 检查外层并用 gitlink 复核指针。不得把 submodule 权限错误当成工作区有改动。

## 10 事件与 Phase 4 测量接口

保留现有 `tool_execution_started/finished`、Middleware 事件和 `message_committed`。同波执行和变换事件允许交错，按 run/turn/tool_call_id/span 关联；durable 通知仍跟随有序提交。只有 durable log 和 checkpoint 能证明工具结果已落盘。

建议增加批次/波次 capability 事件，记录 batch ID、wave index、call index、配置 N、排队/波次/批次耗时和结果计数，不输出新的参数或工具结果原文。若增加新 kind，需同步 `domain.EventKind`、安全投影及事件契约测试；无需为调度顺序新增 durable schema。

Phase 4 压测建议使用独立数据集 `tool-scheduling-fake-v1` 和报告类型；现有 [recovery benchmark 方法](../benchmarks/recovery-methodology.md) 的采样/分位数逻辑可复用，但其 Worker 并发和恢复耗时不能直接改名当作工具并发指标。

| 指标 | 起止边界或计算 |
| --- | --- |
| tool_batch_latency_ms | `_execute_tool_calls` 入口至最后一个结果成功提交，包含预检、排队、transform、持久 I/O |
| run_completion_latency_ms | submit 前至持久终态被观察，沿用 Phase 1 完成口径 |
| tool_queue_wait_ms | worker 等待 Semaphore 的时间；与工具执行 timeout 分离 |
| tool_execution_duration_ms | 沿用 `_run_tool` span，Middleware/提交另计 |
| P95 speedup | 同场景 `P95(N=1) / P95(N=N)`；两边有效样本和完成率一起报告 |

比较 read-only、`read/write/read` 混合与全 write 三类工作负载。全 write 理应没有并发收益，用于观察调度开销和屏障正确性。默认离线单测只证明并发机制，性能测量可使用有明确版本的可控异步 I/O 延迟，不能用 CPU 忙等或单测真实等待替代。

两组仅改变工具并发度，固定模型脚本、工具/Hook、审批条件、结果大小、Session/Worker 并发、连接池、PG/Redis、Python、主机资源和租约参数；从独立初始状态运行，预热单列，多轮交替测试。报告数据集版本、code commit/dirty、配置 N、样本量、失败/取消数与正确性结果。

分位数沿用 nearest-rank，空样本为 null；失败样本不能伪装为低延迟成功或默默剔除。验收先核验结果和恢复契约，再解释性能；Phase 3a 不预设固定加速倍数，也不把 FakeProvider P95 推导为生产模型 SLO。

## 11 教学交付与架构记录

实现完成时同步更新以下材料，明确区分已实现和计划，不能只留下设计文档：

- `docs/architecture.md`：单批调度数据流、配置边界、单提交者与 TaskGroup 生命周期。
- `docs/learning-path.md`：从串行循环、Middleware、Phase 1 writer/lease/recovery 进入波次调度的阅读顺序与练习。
- `docs/knowledge-map.md`：副作用声明、屏障、取消、ExceptionGroup、保序提交、P95 方法及掌握标准。
- `docs/upstream-mapping.md`：记录 Python 新调度语义与既有 Pi 概念映射的差异。
- 新 ADR：实现时分配编号，记录对 ADR 0002 顺序执行决定的增量替代，默认串行继续有效；包含背景、决定、备选、后果及本测试矩阵。
- 新教程与可运行示例：导入正式包，运行 `[read A, read B, write A, read A]`；展示乱序完成、有序落盘和一次 abort/失租恢复轨迹，支持参数选择 1 或 N。

Pi gitlink 固定为 `56b25ff4ebbd8a119ef9185447c7b2416059dbcb`；本文以当前 Python 契约为依据，不声称上游具有同样的波次或分布式恢复实现。实现时若引用上游机制，须补具体文件/符号/commit。DeepSeek Harness 只沿用仓库已确立的显式能力接缝与可重放证据思想；本阶段不复制其包结构或新增未经核对的上游等价承诺。

完成标准：默认串行零回归；N>1 可观察重叠且不跨屏障；所有结果按声明顺序进入原 committer；业务失败相互隔离；取消/失租无残留任务且异常分类不变；崩溃只补缺失 unknown、不重执行原工具；完整配置传递和恢复身份可验证；示例、教程、映射及必要离线/服务证据齐备。
