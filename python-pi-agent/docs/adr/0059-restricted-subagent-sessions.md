# ADR 0059 受限子会话委派与父子运行关联

## 状态

Accepted，2026-11-24。承接 ADR 0028 的 Components/SessionSpec、ADR 0029 的运行观测、ADR 0054 的分布式恢复和 ADR 0058 的工具波次。

## 背景

父工具需要将子任务交给独立上下文，同时遵守父权限、审批、取消和租约。把新 Agent loop 塞进工具会造成重复实现；只根据 Profile 名称授权会扩大权限；把子 Session 放进父分布式 Runtime 又会隐含引入独立持久 Run 和恢复需求。现有 OTel 仅在同一 Run 内查找 parent_span_id，不会自动连接子 Run。

## 决定

- `application/subagents.py` 提供 `SubagentProfile`、不可变 `RestrictedSubagentFactory` 和实现 Tool 协议的 `SubagentTool`，均由应用显式组装。工厂接收父会话最终授权的 Components，不读 RuntimeSession 私有字段。
- 模型输入只有 prompt、可选 profile/max_steps。构造时声明 read/write/external 上界，注册 Profile 的副作用集合不得超过该声明；不允许模型动态改变调度分类。默认 read-only Profile，max_depth=1，max_steps=4。
- 子工具实例借用父工具并固定定义快照，取显式副作用/名称交集；执行需通过委派 ceiling、父 Gate 与 Profile Gate。Gate 通过 Tool continuation 嵌套授权，只执行一次真实工具。审批重新同时检查父与子策略，不继承父委派批准。
- Profile 复用 `build_components()` 的 prompt/context/权限构造，禁止安装新的工具、Middleware、压缩和 next-turn 能力。父结果 Middleware 保留，父会话历史不复制；子 next-turn/自动压缩关闭，避免把父状态带入临时会话。策略和共享工具仍须可信、可重入，Gate 不替代 OS 沙箱。
- 每次委派创建本地 AgentRuntime 和 InMemorySessionStore，使用原 StaticSessionSpecResolver、RuntimeSession、AgentSession 和同一 Agent loop；独立随机 Session/Run 身份，最终只向父返回一条 ToolOutput。子 Runtime 拥有控制器和内存存储，Provider/工具/策略借用，不关闭父资源。
- `ToolInvocationScope` 与可选 `InvocationBindableTool` 为调用绑定接缝。Agent 在工具 span 建立后生成调用局部 scope，绑定返回相同定义的新 Tool，不修改共享实例。`ExecutionScope` 显式贯穿 child Runtime → Session → loop，传递深度和祖先存活检查，不使用全局 ContextVar 或模型 metadata。
- 子模型通过已有 bind_model_dispatch 检查祖先作用域，子工具继续走 dispatch_gate；不复用父 ExecutionSessionWriter，因为它校验父 session/run/request 身份。父取消借助 RuntimeSession.run 的 abort 与 Runtime 关闭传播并等待清理。LeaseLostError 从工具执行内部继续传播，不能被普通业务错误分支吞掉。
- 默认子集移除 subagent。只有 Profile 显式把 subagent 放入 allowed_tools 时才安装受限递归工具；每层继续收紧父能力，深度累加，达到 max_depth 的调用在创建新 Runtime 前拒绝。max_steps 是该子 Run 的逻辑模型请求上限，并受父/Profile 上限约束；不等于工具次数、token 总预算或全树物理派发预算。
- `ToolExecutionContext.span_id` 与观察 envelope 可选的 `RunParent` 连接父工具和子 Run。子事件向同一观察链转发一次，保留更深层已存在的 parent；遥测投影仍清除自由 metadata。OTel 在子 run_started 时按父 session/run/span 查找实际 span，复用原 run/turn/model/tool 生命周期；没有父 span 时退回独立根，不影响执行。
- 子模型用量按子 Session/Run 进入原 UsageLedger/OTel；ToolOutput 中 usage 仅是结果摘要，不额外发 model_usage。父 AgentResult.usage 仍只表示父模型请求，调用方可按运行身份分别查看子用量。

## 持久与恢复边界

子 Session 是临时的，不写父 SessionStore，也不成为独立 RecoveryWorker 候选。父委派结果继续经原 committer/fenced writer 写入。已提交结果恢复后保留；未提交的子结果即使曾在内存完成，仍按原工具尾部契约补 unknown，不自动重跑子任务。PG fencing 不撤销子工具已经产生的外部效果。

父分布式配置注册必须包含委派 Profile/副作用/工具白名单、深度和步数的版本，恢复工厂重建相同授权。本阶段不新增 SQL、持久 codec、子 Run journal、持久化委派关系或独立子任务接管。观察 RunParent 不是恢复事实。

## 备选方案

直接执行独立 Agent 更短，但需要重复 Session 的取消和存储装配。复用父 Session 会混合上下文并与串行控制器形成等待依赖。每个子任务持久提交到父分布式 Runtime 则要求额外定义级联取消、孤儿接管、幂等和树预算，本阶段不隐式引入。

仅把 N 或 depth 放进模型参数不能形成可信限制。OTel ambient context 无法跨现有显式 Context() 和 dispatcher 保证关联；自由 metadata 也会被遥测投影清除。另建 tracer 会重复现有 span 和指标，因此选择类型化观察父引用。

## 后果

只读委派可参与父 Phase 3a 波次，write/external 委派独占。每次子 Runtime 的组装有额外开销，首版优先可解释的生命周期。没有进程级全局注册、SDK 硬依赖或跨 Session 隐式状态；Profile 工厂及父共享端口的资源由应用管理。

新增 envelope 字段是观察协议的可选扩展，与 durable Session/Run 日志格式独立。日志消费者需容忍可选字段；ID 不作为指标维度，prompt、工具结果和任意 baggage 不进入 Span 属性。父子事件共用已有观察链，应用应维持授权与日志脱敏边界。

## 验证方式

`test_subagents` 覆盖隔离历史、同波并发与父保序、工具交集和单次执行、父 Gate 不被替换、新审批、未知 Profile/非法上限、递归深度、逻辑请求预算、写委派、父取消/零 timeout、祖先失租和无残留任务。`test_otel` 验证同 trace 下子 Run 的父亲为委派 tool Span、无正文和无重复 token 计数。

`test_distributed_runtime::test_subagent_lease_loss_cancels_child_and_resume_does_not_reexecute` 验证失租取消与未提交结果 unknown。`test_postgres_runtime::test_subagent_result_survives_real_parent_commit_interruption` 验证真实 PG 提交子结果后中断，恢复保留真实结果与父预算，不重跑子任务。成功/abort 轨迹由[示例 59](../../examples/59_restricted_subagents.py)产生，详见[教程 56](../../tutorials/56-restricted-subagents.md)。

本地验收（2026-11-24，Windows/Python 3.12）：201 项聚焦离线回归全部通过；专用 PostgreSQL 16/Redis 7 环境中 9 项 Runtime 契约通过，含新增委派提交恢复。成功/abort 示例、目标 Ruff、80 模块 strict mypy 及 OTel 模块单独 strict 检查通过。测试均无付费模型调用；本地结果不表示已经运行 CI 多版本矩阵或独立子任务持久恢复。
