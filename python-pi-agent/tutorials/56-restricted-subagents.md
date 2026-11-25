# 第 56 章 受限子会话与委派工具

子 Agent 是父循环中的一次 Tool 调用。它有新的模型上下文和 Session 身份，但工具权限、深度、请求上限和存活时间受父调用约束。父模型最终只看到一条委派结果，而不是子模型的整个思考和工具轨迹。

本章依次阅读 `application/subagents.py` 的 SubagentTool → RestrictedSubagentFactory → Gate intersection，再沿现有 `AgentRuntime.open_session → AgentSession._run_once → Agent._execute_tool_calls → ToolCallExecutor._run_tool`（执行器位于 `runtime/tool_execution.py`） 追踪子运行。正式实现没有第二套模型/工具循环。

## 1 先运行成功和取消路径

从仓库根目录运行，使用已安装本项目的虚拟环境：

```powershell
.\.venv\Scripts\python.exe python-pi-agent/examples/59_restricted_subagents.py
.\.venv\Scripts\python.exe python-pi-agent/examples/59_restricted_subagents.py --abort
```

示例用 FakeProvider 和只读取内存字符串的 read 工具，不访问付费模型或网络。成功模式中，父模型调用 subagent，子模型调用 read，再返回摘要，最后父模型结束。

```text
parent run_started
parent tool_execution_started
  child run_started，run_parent 指向父工具 span
  child tool_execution_started
  child run_settled
parent run_settled
```

子第一次模型请求只有自己的任务输入，不包含父系统提示和历史。父持久消息中只有最终委派 ToolOutput；子 Session 内的 read result 不插入父 transcript。

abort 模式在子模型流中阻塞。父 handle.abort 取消父工具，RuntimeSession.run 随之 abort 子 Run，并等待子 Runtime 关闭。随后提交新父 prompt，Session 的正式尾部恢复逻辑先补 unknown，再继续；不会重新执行原子任务。

## 2 显式组装权限

示例从已授权的 base Components 创建工厂，再把 SubagentTool 加入父工具集。实际应用必须在 Profile/插件选择完成后，给工厂传入该会话最终授权的组件；不能用另一租户或默认角色的 Components 代替。

默认使用现有 read_only_profile，实际允许的工具为父工具中声明 read 的部分，且还要通过 read/ls/find/grep 名称 Gate。默认 Gate 原本只允许 none，因此启用 read 委派仍需应用显式授权。提高并发度或选择 Profile 名称不会扩大权限。

自定义 SubagentProfile 可声明 allowed_tools 和 allowed_side_effects，并使用现有 AgentProfile 提供额外策略。三层 Gate 顺序是委派 ceiling → 父 Gate → 子 Profile Gate，使用 continuation 把真实工具只调用一次。子工具需要审批时，父与子 ApprovalPolicy 都重新 review，任意拒绝就不执行。

工厂只借用父工具实现并复制定义。子 Profile 不可安装新工具、Middleware、压缩或 next-turn hook。父 Middleware 保留，子 next-turn/压缩关闭；新策略工厂和共享端口由应用拥有，不能借子 Runtime 的关闭释放父资源。

## 3 为什么副作用声明必须固定

父 Phase 3a 调度在执行前读取 ToolDefinition。如果 subagent 声明 read，却允许参数选择能写文件的 Profile，父调度器就会把写操作放进只读波次。因此注册时检查每个 Profile 的副作用上限不得超过工具固定声明。

read 包含 none/read，write 可包含 none/read/write，external 可包含全部四类；实际子权限仍与父权限及 Profile Gate 取交集。write/external 委派会自然成为父波次屏障。声明和 Gate 信任工具实现，不提供 OS 隔离；路径限制仍由原 workspace 后端或沙箱执行。

## 4 深度和步数来自哪里

模型输入只有 prompt、可选 profile 和 max_steps。max_steps 是子 Run 的逻辑模型请求数，实际不能超过工厂、父 Components 和子 Profile 三者上限；超额请求被拒绝，缺省值取三者最小值。SubsetSchemaValidator 不检查所有数值关键字，因此工厂再次做权威边界校验。

max_depth 默认 1，根 scope.depth 为 0，子为 1。深度通过显式 Runtime execution scope 传到 Session 和工具调用，不能从 JSON 参数或自由 metadata 设置。默认子工具集中没有 subagent；只有注册 allowlist 明确包含 subagent 才允许递归，且每层继续收紧权限并检查累计深度。

这些上限不等于 token 总额、工具调用次数或全树物理派发预算。父 Run 的持久 dispatches 仍只记录父模型派发，子调用具有自己的逻辑上限。全树预算与独立持久子 Run 留给后续能力。

## 5 取消与失租沿调用树传播

SubagentTool 模板共享配置，但每次由 InvocationBindableTool 生成独立 scope 绑定，不改共享实例。scope 借用父存活检查和 EventSink；child Runtime 拥有自己的内存存储和控制器。

子模型用原 bind_model_dispatch 在实际派发前检查祖先作用域，子工具仍走 dispatch_gate。不能借用父 writer，因为它要求父 session/run/request 身份。父失租通过心跳取消在途任务；即使失租在子派发门同步发现，LeaseLostError 也会穿过 Tool 异常边界到父分布式编排，不能变成普通业务错误输出。

父工具 timeout 沿同一取消路径结束子任务。RuntimeSession.run 已处理 RunHandle.result 的 shield 语义，不需要重写一套取消控制器。所有子任务退出后才释放子 Runtime；关闭 RuntimeSession lease 本身不等于销毁控制器。

## 6 父子 Span 和用量

工具执行时，运行时生成 span_id 并放入 ToolExecutionContext。子事件的类型化 RunParent 包含父 session/run/span 引用，送到同一个观察链；更深一层的引用不会被祖先转发器覆盖。

OtelTelemetrySink 在子 run_started 时找到父 Run 内尚活跃的工具 Span，将子 Run 作为其子 Span。其余 run/turn/model/tool 起止继续走原适配器；缺少父观察数据时允许退回独立 trace，不影响执行。无需在工具内导入 OTel SDK，也不依赖 ambient ContextVar。

自由 metadata 仍在遥测投影时清空，prompt 和结果正文不进入 Span 属性。子 model_usage 按自己的 Session/Run 进入父 Runtime 的原账本和遥测一次；ToolOutput 的 usage 只是摘要，不再发一遍 model_usage。父 AgentResult.usage 仍只涵盖父模型请求。

## 7 持久恢复与练习

首版 child Runtime 是本地临时会话。父日志仍通过原 `_commit_tool_result → message_committer → fenced writer` 提交。子已完成但父未提交的情况只能补 unknown；已提交的真实子结果恢复时保留，不能根据 live Span 自动重跑。PG epoch 不能撤销子工具的外部效果。

父分布式配置的恢复注册需包含工具白名单、Profile、深度和步数版本。typed RunParent 仅用于观察，不作为 durable 恢复事实；本阶段没有子 Session 独立接管或级联持久 Run。

练习：把两个只读委派放进父同一批次，沿 test_subagents 的 Event 屏障验证重叠且父结果保序；尝试选择未注册 Profile、伪造 depth、请求超额 max_steps；对照 test_distributed_runtime 的失租和 test_postgres_runtime 的提交中断，解释为何两种恢复结果分别是 unknown 和真实摘要。

掌握标准：能证明子上下文隔离、能力不扩大、真实工具只执行一次、取消后无孤儿任务，并区分父子 Span、用量和持久事实。对应 Pi/DeepSeek Harness 沿用既有小核心、工具、Session 和显式能力接缝映射；不宣称固定上游提供同名委派或分布式恢复 API，主动省略任务队列、树预算、独立子恢复和外部效果去重。决策见 [ADR 0059](../docs/adr/0059-restricted-subagent-sessions.md)。
