# Architecture

P0.7 将 run_repair_task 注入 run_batch。工单只做自验和质检，正式计费、镜像与官方判分由低预算配方控制。影子提交的 patch.diff 与工单是否放行独立。见[第 75 章](../tutorials/75-repair-shadow-grading.md)。

P0.6 通过显式组装入口 application/repair/assembly.py 连接 CLI、模型目录和可信 profile。演示只执行内置脚本。真实模型生成的源码只能在隔离容器内运行。报告离线读取证据和已脱敏的轨迹投影。见[第 74 章](../tutorials/74-repair-cli.md)。

P0.5 在质检通过后关闭受管 Docker 环境，核对候选字节，再交给独立判分器。GradeSpec 在复现后固定最终套件，RepairArtifacts 将判定和报告状态分开。见 [ADR 0074](adr/0074-independent-repair-grade.md)。

P0.4 的 SessionRepairExecutor.budgeted 在创建会话前将 Builder 和压缩策略绑定到同一 RepairBudgetTracker。FreshVerifierReviewer 使用独立组件、空工具集和同一计数器。路径和卫生检查、真实测试、独立质检、最终复验依次执行。详见[质检与预算](../tutorials/72-fresh-repair.md)。

工单验收由 [AcceptanceProfile](../src/pi_agent_py/application/repair/contracts.py) 定义用例与异常契约，子进程记录结构化结果，父进程核对配置、套件摘要与用例身份。Git 预检拒绝与环境错误分开处理。见 [ADR 0073](adr/0073-acceptance-profile.md)。

P0.3 在 application/repair 内先核验路径和卫生，再从基础提交构造独立目录执行目标用例与回归套件。RepairBudget 通过现有 dispatch hook 显式共享，TestEvidence 绑定补丁、提交和套件摘要。见 [ADR 0072](adr/0072-local-repair-evidence.md)。

P0.2 将 SessionRepairExecutor.repair 注入原工单流程。临时仓库提供 ReadTool、EditTool 和 PatchSource，模型回复不参与拼接补丁。基线索引检查可应用性，候选摘要决定可交付字节。见 [ADR 0071](adr/0071-disposable-git-repair.md)。

单工单 P0.1 由 application/repair 编排。RepairTicket → 复现 → 修复回调 → 测试 → 独立评审 → 终验。工单事件单独写入 JSONL，回放复用 RunEvent.advance。调用方持有 Builder 会话和检查适配器。见 [ADR 0070](adr/0070-single-ticket-workflow.md)。

[零售 V10 写前审批](../evaluation/domains/tau2_retail/PREWRITE.zh.md)通过 ApprovalPolicy 接入。SharedPrefix 在首次写入前核对两组提案、对话和数据库。正式审批与冻结回放共用 verifier.verify，依次执行结构化请求、业务证据验证和安全检查。只有正式审批持有工具执行上下文，回放只读冻结输入。

英文零售 v4 通过 `resolution.py` 修订 12 题的计分副本。语义裁判只在这 12 题读取客户实际收到的对话。转人工及物流检查独立核验工具结果与客服答复，失败原因进入试验记录和评分事件。

英文零售 v3 由 `references.py` 在预检时生成可接受的参考动作。`Gold.matches` 对比每个允许终态的完整数据库哈希，语义裁判读取修订后的断言。参考任务与客服、模拟用户的提示词分开。

`retail_en_114_fixed_v2` 在 `environment_for` 创建的独立实例上安装批量修改逻辑。参考回放和各实验分组使用相同工具，原始工具清单及排列保持一致，运行时核心无需感知零售规则。

英文零售的[数据集选择](../evaluation/domains/tau2_retail/README.md#任务质量审计与第-105-题修订版)在评测适配器创建独立环境时生效。参考回放、T0、T1 和代码模式共用同一初态规则。清单记录选择与覆盖值，默认保留原版。

英文零售实验 [retail_en_114](../evaluation/domains/tau2_retail/README.md) 通过公开 API 组装模拟用户、客服、只读质检器与语义裁判。运行前在独立数据库回放参考动作，按任务冻结提示词并核对清单。客服和用户从同一开场白开始，质检只影响 T1，语义裁判仅看到对话及对话中的工具消息。预算按本次启动共享，任务和分组之间不共享可变数据库。

循环共享的包内协作类型集中在 `runtime/loop_contracts.py`，由 loop、control、Session 与分布式恢复编排共同消费。控制器不再为 steering 类型导入循环实现；该模块不执行 I/O，也不属于稳定 API。单次工具调用的策略与执行集中在 `runtime/tool_execution.py`，循环保留批次调度和唯一的历史提交入口。两者的事件薄包装共用 `observability/_session_events.py::_emit_agent_event` 组装 Agent envelope，身份由各自调用方显式提供；观察隔离仍由已有 sink 边界负责。详见[小规模重构方案](design/agent-core-small-refactor.md)。

本文描述**当前**结构：分层、一次 run 的路径、模块职责与关键不变量。每项设计的取舍、备选方案与验证方式见 [docs/adr/](adr/)；历次变更见 [CHANGELOG](../CHANGELOG.md)。文末「决策摘要」按主题记录历史决策，不属于当前架构说明。

## 分层与依赖方向

```text
domain.py / execution_domain.py <- ports.py <- runtime/ <- application/ <- api.py <- cli/
                                      ^                        |
                                      |                        v
                    context/ storage/ observability/ tools/ providers/ plugins.py
```

箭头表示导入依赖，图中展示主要契约与组装方向，不是完整导入图。`domain` 不依赖 ports 或 runtime，`execution_domain` 可依赖 domain 与稳定 errors；`ports` 只依赖这两个领域模块。`runtime` 通过端口消费能力，禁止引用 application、api、根包聚合对象和具体供应商客户端；具体 Provider、Store 与配置由 application 组装。

当前 runtime 也直接使用包内协作模块：storage 的 writer、纯转换与校验，observability 的事件辅助，plugins 的插件容器，以及供应商无关的 providers.runtime。默认策略、派发辅助和时钟的额外导入按模块精确列在测试的 `_DEFAULTS` 中。能力目录不是一个统一禁止依赖 runtime 的层，例如 `plugins.py` 使用 `runtime.middleware.Middleware` 契约。

`tests/test_architecture.py` 用 AST 检查 domain.py、_metadata.py、execution_domain.py、errors.py、ports.py、lease_clock.py、providers/dispatch.py 和 runtime/ 的静态导入，覆盖 `TYPE_CHECKING` 与函数内导入。它不扫描全部能力目录，也不追踪动态导入或传递依赖；具体允许项与例外见该测试和文末 ADR 0043 摘要。

## 每层做什么

| 层 | 目录 | 职责 | 依赖约束 |
|---|---|---|---|
| domain | `domain.py`、`execution_domain.py` | 消息、事件、Run、检查点、许可等值对象 | 禁止依赖 ports、runtime 或任何 I/O |
| ports | `ports.py` | `ModelProvider`、`Tool`、`SessionStore`、`EventSink`、Context/Compaction/Approval/Sandbox 等协议 | 只依赖领域模块，不引用具体供应商或存储实现 |
| runtime | `runtime/` | Agent loop、Session、控制队列、压缩编排、工具调度、run 句柄 | 禁止依赖 application、具体 Provider 或具体 Store；包内协作和精确例外见上文 |
| capabilities | `context/`、`storage/`、`observability/`、`tools/`、`providers/`、`plugins.py` | 上下文策略、存储、事件与遥测、工具与沙箱、Provider 适配、插件容器 | 按模块约束；`plugins.py` 使用 runtime 的 Middleware 契约，不能统一视为禁止依赖 runtime |
| application | `application/` | YAML 解析、Provider/Capability Catalog、Profile、Builder、Runtime facade、资源所有权 | 禁止被 runtime 反向依赖，或把配置传进核心 |
| cli | `cli/` | 文本命令、终端输入/输出、会话文件与 sidecar 锁、即时审批适配器 | 只依赖 `pi_agent_py.api` 与 CLI 子模块；核心不得反向依赖 CLI |
| api | `api.py` | 稳定导出面，`__all__` 有契约测试 | 不导出内部接线或未定型的对象 |

## 一次 run 的九个阶段

| # | 阶段 | 代码位置 | 可观察证据 |
|---|---|---|---|
| 1 | 接收输入并入队 | `runtime/control.py`、`runtime/session.py` | `run_started`、durable `control_*` |
| 2 | 组装模型上下文 | `context/strategies.py` | `context_prepared`（只含计数） |
| 3 | 发起模型请求 | `providers/runtime.py` | `model_request_started`、request/attempt |
| 4 | 消费流式事件 | `runtime/loop.py` | `text_delta`、`thinking_delta` |
| 5 | 完成并提交 assistant | `runtime/loop.py` | durable `message_committed` |
| 6 | 校验与调度工具 | `runtime/tool_execution.py` 消费校验、审批与 Gate；`runtime/tool_scheduler.py` 调度波次 | `tool_execution_*` |
| 7 | 执行工具并回填结果 | `runtime/tool_execution.py` 执行并变换结果；`runtime/loop.py` 提交 | durable tool message |
| 8 | 判断继续、重试或压缩 | `runtime/compaction_orchestration.py`、`NextTurnHook` | `compaction_evaluated`、`context_compacted` |
| 9 | 进入 settled | `runtime/session.py`、`observability/_session_events.py` | `run_completed` / `run_failed` / `run_cancelled`，随后 `run_settled` |

## 读代码的五个入口

1. `runtime/loop.py`：一次 run 的模型与工具循环。
2. `storage/transitions.py`：durable event 如何纯计算出新的 Session 状态。
3. `runtime/session.py` 与 `storage/_writer.py`：历史恢复与逐消息提交。
4. `application/builder.py`：配置、Catalog、Profile、Provider 与 Store 如何组成 Runtime。
5. `testing.py`：没有真实模型时如何确定性地验证上面四层。

## 核心模块职责

以下是最先需要读的模块。分布式执行、评测、MCP 与 workspace 传输等专题模块列在文末决策摘要及对应 ADR 中。

- `domain.py` 只包含无 I/O 的值对象。
- `ports.py` 定义核心运行时所需能力，不提供供应商实现。
- `api.py` 是下游应用和扩展的稳定导入入口。`__all__` 显式声明组装入口、能力端口、领域类型、事件与错误。它直接导出定义模块中的对象，根包为已有调用提供兼容导入。
- `runtime/middleware.py` 定义 Middleware 和两阶段顺序链：ContextStrategy → provider_request → Session 插件；执行工具 → tool_result → durable 提交。请求失败抛 MiddlewareError，结果处理失败提交固定 unknown 错误，取消继续传播；压缩摘要不经过请求链。
- `runtime/loop.py` 执行单次 Agent run，消费模型流、提交消息，通过 tool_scheduler 执行可选并发波次并发布 run 事件；默认逐调用串行。
- `runtime/tool_execution.py` 的包内 ToolCallExecutor 在 Agent 构造时捕获工具契约，消费 SchemaValidator、ApprovalPolicy、ToolExecutionGate 和既有 Middleware 链。它不持有 Agent、Session 或 writer；run/turn 身份和 ExecutionScope 每批显式传入。执行器只返回结果，循环决定提交时机；不新增任务或资源关闭所有者。
- 架构护栏禁止 loop_contracts 反向依赖运行实现，禁止 tool_execution 依赖 loop、Session、分布式编排或存储；沿用已有跨层允许项，不增加默认实现例外。
- `runtime/session.py` 管理单个 Session 的组件、插件 lease、历史恢复与 run 装配。它通过 `storage/_writer.py` 逐消息写入 `SessionStore`。
- `runtime/control.py` 独占 FIFO 队列、活跃任务和 idle 状态，负责 steer、follow-up、取消、durable claim 和恢复。Session 向它提供 run 执行与插件终态回调。
- `runtime/run_handle.py` 提供单个排队 run 的身份、事件流、结果等待和定向取消。结果等待者取消或关闭事件流不会自动取消 run。
- `runtime/compaction_orchestration.py` 执行手动和自动压缩，通过同一 Session writer 提交摘要。自动压缩接入 run 准备和工具续轮前的 Hook。
- `pi_agent_py.runtime` 提供 `Agent` 与 `AgentSession` 的兼容导入。run 订阅在入队前绑定，应用层通过 SessionSpec 选择每个 controller 的组件。
- `application/runtime.py` 提供长生命周期 `AgentRuntime` facade、引用计数 `RuntimeSession` lease，以及有界且可惰性驱逐的 Session controller 池。
- `application/profiles.py` 保存代码拥有的产品默认值和零参数 factory，不持有密钥、HTTP client 或其他活 I/O；`coding_profile()` 提供默认拒绝审批与显式内置工具 allowlist Gate，不创建 Docker 或文件 backend。
- `AgentProfile.build_components(provider)` 解析出冻结的默认 `AgentComponents`。Builder 应用显式覆盖，并组合 Provider、部署配置和插件能力。SessionSpecResolver 选择组件后交给 Session 与 Agent 消费。Store、EventSink、PluginHost 及资源所有权由应用组装层独立管理。
- `runtime/session_spec.py` 定义冻结的 SessionSpec 和默认静态 resolver，`domain.SessionOpenRequest` 表达调用方 hints。Runtime 每次打开均在池锁外调用 resolver，再在锁内比较已有规格。能力实例、prompt、上限和 metadata 固定至 controller 实际退出池。Builder 支持显式 resolver 或从完整默认组件创建的 owned factory。
- `CompactionComponents` 始终携带摘要策略，可选自动触发策略。Session 通过模块内接线连接 durable 提交、steer 和 per-session Provider Hook。`Agent`、`AgentSession`、`AgentRuntime` 只接收 `AgentComponents`，旧的分散构造参数与接线关键字已移除（ADR 0028 第 5 节）；公开 `Agent` 拒绝同时提供 `initial_messages` 与 system prompt。
- `application/lifecycle.py` 明确区分 owned/borrowed 资源，在关闭或构造回滚时逆序尝试全部 cleanup。
- `application/builder.py` 使用显式 Catalog 和单次 Builder 把配置、Profile、Provider、Store、Plugin 与 observer 事务化组装成 Runtime。
- `application/provider_catalog.py` 把每个 Provider 的纯 Settings parser、构造工厂和路由能力放在不可变 ProviderRegistration 中。配置层按名称调用注册解析器，把原始 YAML 转为开放的 ProviderSettings/ProviderRuntimeConfig 协议值，Builder 再创建活的 Provider。默认四家的解析也使用此接缝，稳定 API 直接引用 Catalog 的定义模块。
- `application/capability_catalog.py` 定义配置驱动能力的 Settings、parser 和 factory。YAML capabilities 按名称解析为 ConfiguredCapability，Builder 按顺序通过 PluginHost.load 初始化，再从 snapshot 组装工具、Hook 和 Session 插件。资源归入既有 cleanup/rollback 管线，`application/capabilities/bash.py` 拥有 Bash 的 `DockerBashSettings`、parser、字段校验和内置注册，通用配置模块不识别 Bash 字段；配置根出现顶层 `bash` 键（包括 `null`）即报错。
- `context/strategies.py` 提供全历史与 token budget 两种 `ContextStrategy`、字符估算器及完整 turn 分组逻辑。
- `context/compaction.py` 提供 token threshold policy、选择可安全替换的完整旧 turn，并通过可替换模型 Provider 生成摘要。
- `storage/transitions.py` 集中实现 replay、append 与 fork 的校验和事件生成，不执行 I/O 或修改调用者状态。
- `storage/memory.py` 提供 `InMemorySessionStore`，只负责内存事件容器。
- `storage/jsonl.py` 提供带格式版本、严格解码和刷盘语义的 `JsonlSessionStore`。
- `observability/events.py` 提供同步观察适配器、runtime 失败隔离、日志脱敏和显式关闭的有界后台投递。
- `application/configuration.py` 是应用组装边界：把显式 YAML 解析成不含密钥的强类型 spec，再按 override → process env → 指定 dotenv 解析凭据；可选 Bash 节只保存 Docker workspace、镜像、资源边界和网络开关。它不搜索父目录、不修改进程环境，并只暴露脱敏诊断。
- `providers/runtime.py` 在原始 `ModelProvider` 之上提供一次调用且保留原始错误的 `DirectModelRuntime`，以及组合 `RoutePolicy`、`RetryPolicy` 和 `BackoffStrategy` 的 `ResilientModelRuntime`。它不解析供应商 wire protocol，也不改变 Agent loop 的逻辑请求计数。
- `testing.py` 是确定性 Provider 实现，也是 Provider 契约的第一份证据。
- `providers/_sse.py` 只处理 SSE event/data framing；`providers/_openai_compat.py` 只处理 OpenAI-compatible Chat Completions 的消息/工具序列化、tool call 分片与 usage 归一化。二者都不拥有认证、URL 或模型能力。
- `providers/_provider_support.py` 集中一等 Provider 的默认模型/端点、基础配置校验和通用 HTTP 状态分类；它不读取配置文件、不拥有流式控制流，也不形成 Provider 基类。
- `providers/deepseek.py`、`providers/kimi.py` 与 `providers/glm.py` 分别隔离各自 HTTP 认证、模型参数、完成判据、错误体解析和供应商特例，并组合共享 wire codec/support；它们不是继承同一个可变大基类。GLM 适配器还负责标准 API 的 `request_id`、`tool_stream`、模型级 thinking/reasoning 约束和业务错误码映射。
- `providers/timicc_responses.py` 独立实现 Responses API 的 typed SSE、扁平 function tool、output item 与 usage 语义，只复用 SSE framing 和基础配置/HTTP 分类。它固定发送 `store: false`，将 completed output item 保存为 provider-owned opaque state，以支持 Codex/GPT/Grok reasoning/tool 续轮；不把两套 wire format 塞进 Chat Completions codec，也不引入 `BaseOpenAIProvider`。
- `tools/result_truncation.py` 按字符限制 content，标记计入预算；不改变 structured_content/is_error。
- `tools/schema.py` 提供默认子集和可选离线 Draft 2020-12 校验器。SchemaValidator 由 AgentComponents → Profile/Builder 显式组装，在审批前执行；完整实现限制 dialect/vocabulary/关键字和引用来源，错误不回显参数。
- `tools/decorator.py` 从 async 函数签名生成 DecoratedTool，显式注入 context、映射 JSON 返回与 ToolError；不承担注册、审批或执行调度。
- `tools/function.py` 提供 `FunctionTool` 和 `ToolHandler`，把异步 Python 函数适配为 Tool。
- `tools/approval.py` 提供默认拒绝和显式静态审批策略。
- `tools/gates.py` 提供声明式副作用与工具名 allowlist Gate，以及显式信任的 Gate。
- `tools/validation.py` 实现当前支持的 JSON Schema 子集校验，不执行工具或审批。
- `tools/shell.py` 提供模型侧 `BashTool` Consumer 和 `SandboxedBashExecutor` Provider；前者只投影命名后的 `command/workdir/timeout_seconds`，后者把工作目录限制在 `/workspace`、施加超时上限，并以固定 `/bin/bash -lc` argv 消费 `ProcessSandbox`。直接消费 `ProcessSandbox` 的 `SandboxedShellTool` 也位于本模块。
- `tools/sandbox.py` 提供真正的 `ProcessSandbox` Provider；首个实现通过 Docker 隔离 workspace Shell。
- `plugins.py` 提供显式、事务化的 `PluginHost`，把 Tool、Hook 与 cleanup 组合成不可变能力快照。
- `cli/` 是参考应用，不是核心层。`entrypoint.py` 解析命令（`check/chat/run/inspect`）与退出码，`assembly.py` 按“会话锁 → 配置/Profile → Store/Builder → Runtime → Session”显式接线，`console.py` 独占终端输入/输出与事件渲染，`approval.py` 只实现进程内 `ApprovalPolicy`，`sessions.py` 管理 CLI ID、文件路径和 sidecar 占用锁。`inspect` 子命令完全只读，经 `pi_agent_py.api` 调用 `application/inspection.py` 与 `observability/inspection/`，不构建 Runtime、不获取 `.lock`、不操作 JSONL 内部结构。

## 目录约束

应用配置、Catalog、Profile、Builder、Runtime facade、观察接线与资源清理集中在 `application/`，Bash 注册位于 `application/capabilities/bash.py`。`application/__init__.py` 与 `application/capabilities/__init__.py` 仅提供目录说明；导入不会隐式注册能力。组件规格位于 `runtime/components.py`，Session 规格位于 `runtime/session_spec.py`，由运行时和应用层共同消费。旧根模块已删除，稳定 API 和根包导出直接引用新定义；API 过渡逻辑仍按原契约保留，后续独立清理。

存储实现、回放转换和逐消息 writer 集中在 `storage/`。上下文投影和摘要机制集中在 `context/`。事件、订阅、遥测和用量记账集中在 `observability/`。三个子包的初始化文件仅提供目录说明，具体能力由定义模块显式导入。

工具适配、审批、执行 Gate 和参数校验分别位于 `tools/function.py`、`tools/approval.py`、`tools/gates.py` 和 `tools/validation.py`；Shell 语义与 Docker 进程隔离分别位于 `tools/shell.py` 和 `tools/sandbox.py`。`tools/__init__.py` 仅提供目录说明。`application/capabilities/bash.py` 在应用组装边界解析 Settings 并通过 PluginAPI 注册工具；工具实现只依赖领域对象和端口，运行时负责调用顺序、超时与取消传播。

模型请求的路由、重试与 attempt 观察归入 `providers/runtime.py`，消费 run 的句柄归入 `runtime/run_handle.py`。迁移后原具体模块与临时归组模块 `tools/core.py` 已删除，稳定入口 `pi_agent_py.api` 与根包公开对象直接引用新定义。路径映射列在 CHANGELOG，教程、示例和下游示范代码在后续任务调整。

## 关键不变量

### 状态模型

当前 durable event log 是会话事实来源，`SessionSnapshot.messages` 是通过 replay 得到的模型可见状态投影。用户消息在请求前提交；assistant 消息只有在收到明确的 `Finish` 后才提交。流式文本和 thinking delta 立即通过 live event 暴露；完成后的 thinking 单独保存在 `Message.thinking`。`Message.provider_state` 保存 provider-owned JSON item，用于 `store: false` 的协议续接；runtime 深拷贝并持久化它，但不把它放入 observer payload，避免 encrypted reasoning content 进入普通日志。其他 Provider 必须忽略不属于自己的 state。

每个 durable event 具有稳定的 `event_id=<session_id>:<sequence>`、可选 `run_id`、可选 `turn_id` 和强类型 `EventProvenance`。一次排队任务对应一个 run；每次模型请求及其工具结果对应 `<run_id>:turn:<request_number>`。user/model/tool/recovery/compaction 的来源在提交边界声明。fork 为目标会话重新生成 event ID，并用 `copied_from_event_id` 保留源事件关系。

每个 best-effort `AgentEvent` 使用独立的 `AgentEventEnvelope`，固定保存 schema version、event/time/source、session/run/turn、request/attempt、span、duration 和可选 `durable_event_id`；事件专有数据才进入 payload。模型请求、工具执行、compaction 与 plugin Hook 使用 started/terminal span，耗时由 monotonic clock 计算。`NextTurnContext` 把目标 run/turn 显式传入 Hook，避免 run-scoped 插件事件断链。`AgentSession` 成功提交 message 后，通知 envelope 的 `durable_event_id` 指回实际 durable fact；standalone Agent 没有 Store 时该字段为空。Envelope 只建立观察关联，不能替代 durable log。

工具调用以带 `tool_calls` 的 assistant message 持久存在，工具结果以引用 `tool_call_id` 的 tool message 回填。schema 错误、审批拒绝和执行失败也是模型可见结果；外部取消则终止整个 run。

工具安全管线固定为 resolve → validate → approval context → ApprovalPolicy → execution context → ToolExecutionGate → Tool。`ToolExecutionContext` 携带 call/definition、session id、模型请求序号、批次位置和可选审批决定。审批与执行分别从原始 committed call 建立深拷贝快照，防止 policy 或 handler 修改嵌套 JSON 后污染 transcript，或把审批参数偷换成执行参数。受保护工具在审批异常、错误返回值或无策略时 fail-closed。

runtime 只通过 `ToolExecutionGate.execute()` 调度工具，不再直接调用 `Tool.execute()`。默认 `DeclaredSideEffectGate` 只允许 `side_effects="none"`，应用必须显式允许 read/write/external，并可叠加工具名 allowlist；Gate 还会二次确认受保护调用携带批准决定。`TrustedToolExecutionGate` 只适用于已经信任的 Python Tool。两者都不构成 OS 隔离，拒绝产生 `tool_execution_denied` 和模型可见 error tool result；timeout 包围 Gate/Tool 调用，取消继续传播。

Shell 语义与进程隔离是两个 capability。`BashTool` 消费 `ShellExecutor`，调用方先把可选 request 解析成默认值和上限完整的 spec，Executor 才能执行。正式 `SandboxedBashExecutor` 把模型工作目录作为 workspace 相对 POSIX 路径解析，拒绝绝对路径、`..` 和 Windows 反斜杠，再固定生成 `("/bin/bash", "-lc", command)`；`ProcessSandbox` 本身只接收精确 argv，不再偷偷决定 Shell。兼容期 `SandboxedShellTool` 仍直接消费该端口，并显式生成 `/bin/sh -lc`。`DockerProcessSandbox` 把规范化 workspace 作为唯一宿主挂载，容器根只读、默认网络关闭、不向容器转发未显式声明的宿主环境变量，并施加 capability、CPU、内存、进程数、tmpfs 和每流输出捕获限制。stdout/stderr 超限时分别保留有界尾部并报告截断，不因日志量改变命令控制流。Docker 或镜像不可用时 fail closed，不回退到宿主 Shell；timeout/取消由 Provider 强制删除容器并终止客户端。当前只支持 `read-only` 与 `workspace-write`，不把 `danger-full-access` 伪装成沙箱模式。

应用配置与产品策略不合并。可选 `agent.yaml::capabilities.bash` 使用 `DockerBashSettings` 声明 workspace、镜像、超时、输出预算和网络；相对 workspace 以配置文件目录为基准。`AgentRuntimeBuilder.from_loaded_config()` 在构建事务中创建 Sandbox/Executor/Tool，缺省配置不注册 Bash。`coding_profile()` 允许显式注册的 bash/read/write/edit/ls/find/grep 进入 Gate，并继续使用默认拒绝审批；网络开启时工具声明 `external`，不能伪装为普通文件写入。

逐消息提交允许取消或进程退出发生在一个工具批次中间。`AgentSession` 每次继续运行或手动压缩前都会校验工具调用/结果序列：若会话尾部存在未决调用，就为每个缺失结果追加一个 `is_error=True` 的恢复 tool message，明确记录“外部副作用结果未知，不得自动重试”，然后才允许追加新的用户消息。已经完成的 tool result 不会重复生成。若未决调用之后已经存在其他 user/assistant 消息，append-only 日志无法在原位置安全修补，session 会以 `SessionValidationError` 拒绝继续，而不是把错误结果追加到错误位置。恢复消息本身是普通 `message_committed` durable fact，因此内存、JSONL、fork 和 replay 使用同一语义；`tool_call_recovered` capability event 提供恢复证据。

`AgentSession` 通过 `SessionStore.load()` 恢复历史，并在每条完整消息进入 Agent 内存和触发 `message_committed` 前先调用 `SessionStore.append()`。两个 Store 都调用 `prepare_session_append()` 获得不可变 `SessionAppendPlan`，其中包含待保存事件和保存后的 snapshot；Provider 只负责提交计划。序号断裂或混入其他 session 的事件会导致 `SessionReplayError`，避免从损坏日志静默恢复。`SessionSnapshot.version` 始终表示已应用 durable event 数量，不等于压缩后消息数量。

每次模型调用都显式携带不可变 `ProviderRequestContext`。普通请求以 `purpose="agent_turn"` 关联 session/run/turn/request number；压缩请求使用 `purpose="compaction"`，没有活动 run 的手动压缩允许 run/turn 为空。`request_id` 表示逻辑请求；`ResilientModelRuntime` 为每次物理调用分配独立 `attempt_id` 并递增 attempt，同一逻辑请求只占一个 Agent model-request budget。Context 不携带凭据、header 或 prompt 副本；messages/tools 仍是独立参数。

Provider resilience 是显式组合层。`CapabilityRoutePolicy` 先按 purpose、tool capability 和最近 provider-owned state 的 owner 过滤候选；`DefaultRetryPolicy` 只重试 rate limit、timeout、transport 和明确 retryable 的 HTTP 错误；`FullJitterBackoff` 支持有上限的指数 full jitter 与数字 `Retry-After`。只要某次 attempt 已交付任意流事件，就立即 fail closed，不自动 retry 或 fallback。候选耗尽后抛出只含脱敏 `AttemptSummary` 的 `ProviderExhaustedError`，真实末因保留在异常链中。route/attempt/retry/fallback 通过 capability events 观察，不成为 durable session facts。

`AgentSession` 的控制面使用显式 FIFO dispatcher，而不是把并发请求隐式阻塞在互斥锁上。公开状态为 idle/running/aborting/settled；`run()` 等待自己的排队任务，`follow_up()` 返回新 run ID 并在前序 run settled 后执行，`wait_until_idle()` 等待活动任务和 follow-up 队列都清空。`steer()` 只在活动 run 的接收窗口开放时成功，在当前模型/工具 turn 的安全边界提交为 user message后继续同一 run。最终 turn 检查空队列与关闭接收窗口共用控制锁，保证成功入队的 steer 不会因结束竞态丢失。`abort()` 默认取消活动任务、清理 steer/follow-up 并等待 idle；已提交 durable facts 不回滚。

`AgentRuntime` 位于单 Session 编排之上，不复制 Agent loop。`open_session()` 为同一 session ID 复用一个 `AgentSession` controller，并返回必须释放的 `RuntimeSession` lease；容量或 TTL 驱逐只选择无 lease、已 restore 且 idle 的 controller，durable history 仍留在 `SessionStore`。Runtime 关闭时依次拒绝新工作、在 grace period 内等待 idle、关闭所有 Session、逆序关闭 PluginHost/Provider/Store，发出 `runtime_closed` 后最后关闭 observer。Builder 构造失败使用相同所有权规则回滚，borrowed 资源永远不由 Runtime 关闭。

每次模型请求前，runtime 把完整 committed history 交给 `ContextStrategy`，并只把返回的 `ContextPlan.messages` 发送给 `ModelProvider`。默认策略不省略消息。`context_prepared` capability event 暴露源消息数、选中数和省略数，但不复制消息正文。策略投影不会删除或改写 `Agent.messages` 与 durable log。

预算策略通过可替换 `TokenEstimator` 计算投影大小。system 消息固定保留；从 user 到下一个 user 之前的 assistant tool call、tool result 与最终回答组成不可拆分 turn。策略保留连续的最近 turn，mandatory context 超预算时显式失败，不截断当前输入或工具链。

durable compaction 可由 `AgentSession.compact()` 显式触发，也可在配置 `CompactionPolicy` 后自动触发。run 前，`TokenThresholdCompactionPolicy` 估算 persisted history 加 incoming prompt；同一工具循环内，Agent 在所有 tool result 提交后、下一次模型请求前调用 `NextTurnHook`，`AgentSession` 的适配器再次估算当前 durable snapshot。达到阈值后，`prepare_compaction()` 保留 leading system messages 与指定数量的近期完整 turn，`CompactionStrategy` 只为旧前缀生成摘要。摘要成功后，Store 以乐观版本检查追加一个 `context_compacted` event；replay 将指定前缀替换为带标记的 summary message，Hook 再把 replay 后的 canonical history 返回给 Agent。旧消息事件不删除，所以失败与取消不会产生半成品，重启与 fork 仍走同一 replay 规则；compaction 仍不减少日志磁盘占用。

`SessionStore.fork()` 从源日志的指定 version 创建一个新的目标 session。两个 Store 都调用 `fork_session_events()` 复制经过 replay 校验的历史前缀，拒绝覆盖已有目标，并允许源和目标在分叉后独立追加。当前事件模型没有 `session_created` 元数据，因此持久化 fork 必须至少包含一个事件。

`JsonlSessionStore` 把多个 session 的事件写入同一个 JSONL 文件，每行包含 `schema_version` 和一个完整事件。读写仅支持当前 schema v6，包含 assistant thinking、message/compaction 互斥 payload、event/run/turn/provenance、typed control transition 和 provider-owned opaque state。开发阶段不保留历史格式兼容或自动迁移；旧版与未知版本日志直接报 `SessionReplayError`，需使用当前版本重新生成日志。读取、反序列化和 replay 使用相同领域对象，因此 runtime 无需感知存储变化。append、compact、record_control 与 fork 都通过实例内锁串行执行，写入后调用 `flush()` 与 `fsync()`；它支持进程重启后的恢复和分支恢复，但尚不支持多个进程同时写入同一文件。

steer/follow-up 不再把内存 deque 当事实来源。接受控制意图先写 `control_enqueued`，dispatcher 写带 lease 的 `control_claimed`，安全边界用一个携带 user message 的 `control_delivered` 同时完成消息提交与消费；abort 或失效目标写 `control_cancelled`。Replay 由这些事实重建 `SessionSnapshot.pending_controls`。steer 绑定原 run，重启后没有活动目标就取消；follow-up 预留独立 run ID，未 claim 或 lease 已过期时由 `AgentSession.restore()` 恢复。该语义保证 durable history 中同一 control 只投递一次，但不把外部工具副作用宣传为 exactly-once。

插件系统采用显式 assembly，而不是目录扫描或 import 副作用。`PluginFactory` 通过受限 `PluginAPI` 注册工具、有序 `NextTurnHook`、session plugin factory 和 cleanup；`PluginHost.load()` 先 staging，factory 与冲突校验全部成功后再原子发布。工具重名会拒绝整个插件。Hook 按 priority 与注册顺序串行组合，带独立超时，失败关闭并保留取消传播。卸载先撤销注册，再反向执行 cleanup。`PluginCapabilities` 是组装时快照，当前不支持运行中的热重载。

`AgentSession` 第一次 restore 时通过 `PluginHost.open_session()` 获得固定的 `PluginSessionLease`。每个 factory 只接收 session ID，并为每个 Session 返回独立实例。请求 interceptor 接收 `ProviderRequestContext + ContextPlan`，只能返回新的请求投影，不能改 `source_message_count`、访问 Store 或修改 canonical history。run-settled observer 作为隔离后台任务执行，lease close 会等待观察任务并逆序释放实例。有活动 lease 时 host 拒绝单独 unload；host close 先关闭 lease。插件若未来需要发送 steer/follow-up，必须通过复用 durable control transition 的受限端口实现。

观察与拦截使用不同错误语义。`Agent`、`AgentSession` 和 `PluginHost` 自动把应用的 `EventSink` 包进 `IsolatedEventSink`；sink 异常只产生有界 `EventSinkFailure`，并保留失败事件的 envelope event ID，不改变模型、工具、持久化或插件控制流，也不会覆盖原始错误。失败诊断不保存异常消息，避免把密钥或用户数据从异常文本二次写入日志。正常同步 sink 仍保持立即、有序投递，已有 UI 和测试不需要异步化。

运行错误按调用边界分类。Provider 流的原生异常转成 `ProviderError`，SessionStore 调用的原生异常转成 `SessionStorageError`，运行编排中的未分类异常转成 `InternalError`。既有领域错误原样传播，原生异常保留在 `__cause__` 中。live `run_failed` 记录异常类名和稳定的 `error_category`，随后发出 `run_settled`。已入队的 run 在 Agent loop 之前失败时，由 Session 发出这一对事件。取消沿调用链传播并发出 `run_cancelled` 和 `run_settled`。follow-up 领取失败后，已持久化的控制意图仍可在重新打开 Session 时恢复。运行结束后的 steer 清理若写入失败，Session 发出 `session_control_cleanup_failed` 并继续调度。

日志安全由应用显式组装，而不是破坏原始事件。`RedactingEventSink` 复制 payload 并保留原 envelope identity，默认隐藏 message/text/thinking、工具参数、结构化结果和嵌套敏感键；token 用量元数据保留。`serialize_agent_event()` 把 envelope 与脱敏 payload 写成固定 JSON record。慢 I/O 可放入 `BufferedEventSink` 的有界队列，由单 worker 顺序送往同步 logger。推荐顺序是 `Isolated(runtime) -> Redacting -> Buffered -> logger`，使数据在入队前已脱敏。队列满或 logger 失败允许丢失并记录诊断，因此 EventSink 仍是 best-effort 观察通道，不能替代 `SessionStore` durable log。后台 worker 必须通过 `aclose()` 显式排空和关闭。

### Runtime 观察消费面

当前实现的能力核对、可信边界与后续验收方案见[可观测层补充设计](design/observability-evolution.md)。其中错误分类投影、投递健康、性能指标与外部 trace 关联均为待实现建议，不改变下述当前契约。

SessionSpec 的 metadata 保存为独立 JSON 快照，暴露在 RuntimeSession.metadata 和观察 envelope。Runtime 私有 ContextVar 随调度器、模型组合层和插件子任务传播上下文，controller sink 绑定目标 metadata 以支持外部定向取消。序列化输出 metadata，RedactingEventSink 递归处理敏感键，TelemetrySink 接收清空自由 metadata 后的投影。SessionSpec 在重启时重新解析，模型上下文仍从 SessionStore 中的消息和显式组件构造。

`AgentRuntimeBuilder` 为 Runtime、Session、插件和模型组合层提供同一个观察入口，先统计用量，再向有界 `EventHub`、应用 `EventSink` 和仅含投影字段的 `TelemetrySink` 分发。应用 sink 与遥测异常分别隔离。它们属于 Runtime 基础设施，沿用 ADR 0028 的边界，不进入 `AgentComponents` 或模型上下文。关闭时先结束 Session 和生产者，发送 `runtime_closed`，再关闭 Hub 与 owned observer。

`RuntimeSession.submit()` / `follow_up()` 在 FIFO 入队前用 run ID 绑定 `RunHandle` 订阅，分派开始时发出 `run_started`。`events()` 是有界单流；`result()` 独立等待；`abort()` 只取消目标。`UsageLedger` 从最终 `model_usage` 报告计算 Runtime 生命周期内的 Session 及近期 run 合计。durable log 仍是恢复事实来源；事件流与用量观察不在重启后复原。见 [ADR 0029](adr/0029-run-scoped-event-stream-and-telemetry-sink.md)。

### CLI 参考应用

`pi_agent_py.cli` 只通过 `pi_agent_py.api` 组装现有能力。`check` 只解析 YAML、Profile/capability 与凭据，不构建 Runtime、不启动 MCP/Docker、不调用模型；`run` 缓冲最终答案并只写 stdout，使用默认拒绝审批；`chat` 顺序接收输入并流式显示文本，工具状态、审批、会话信息和错误走 stderr。未知事件可忽略，渲染失败不得伪装成模型失败。

每轮 Run 先 `RuntimeSession.submit()` 得到 `RunHandle`，同时消费有界事件流并等待 `handle.result()`；成功只由结果与异常判定，不以事件迭代结束代替。`dropped_count > 0` 时明确提示并展示 `AgentResult.message.content` 的权威最终答案。chat 运行期间不接收新的聊天消息，只接受取消或当前审批输入；关闭订阅、取消 Run、释放 Session 租约、关闭 Runtime、释放 CLI 锁的顺序固定。

每个 CLI Session 使用独立 `<data-dir>/sessions/<id>.jsonl`，新建以排他方式创建、绝不复用或截断；显式 `--session` 必须已存在。CLI ID 模式是应用边界规则，不修改核心 Session ID 契约。整个 CLI 生命周期持有 `<id>.lock` sidecar 锁（`O_CREAT | O_EXCL`）；硬终止遗留的锁只提示人工确认后删除，不按 PID/时长自动清理。该协议只约束遵守它的 CLI，JSONL 仍不是通用多写者存储。

`ConsoleApprovalPolicy` 借用同一 console 实现既有 `ApprovalPolicy`，只形成进程内即时决定；不写配置、sidecar 或 durable log。审批取消传播为 Run 取消，不转成批准。`run` 永不等待隐藏审批。后续 durable 审批必须扩展执行检查点、调用级审批记录、许可/epoch 与既有恢复 Worker；`boundary_turn` 不是审批状态，不能用于继续尚未派发的工具调用，见开发文档第 12 节与 [ADR 0061](adr/0061-cli-reference-application.md)。

## 依赖规则

- domain 不依赖 ports 或 runtime。
- ports 只依赖 domain。
- runtime 依赖 domain 和 ports，不依赖具体 Provider。
- app_runtime 依赖 runtime 与 ports，只编排会话、租约和生命周期，不解释供应商 wire protocol。
- profiles 只依赖稳定端口并保存 factory；不得持有密钥、连接、后台任务或可变进程级注册表。
- assembly 可以依赖具体 Provider/configuration，但只能在应用边界解析与创建它们，并向内组装为稳定端口。
- OpenAI-compatible codec 只依赖 domain 与稳定错误；具体 Provider 可以组合它，但 codec 不反向识别供应商配置或认证。
- Provider support 只依赖稳定错误，集中无状态默认值、校验和状态码映射；供应商响应体解析、配额特例及 stream 生命周期仍留在具体适配器。
- model_runtime 只消费 `ModelProvider` 与三个策略端口；它不依赖具体供应商类，候选及 capability/state-owner 元数据由 apps 显式组装。
- runtime 消费 `ContextStrategy` 端口；默认实现位于 context，策略不得反向修改 durable history。
- runtime 消费 `CompactionStrategy` 端口；策略只生成摘要，持久化由 `SessionStore` 控制。
- runtime 消费 `CompactionPolicy` 端口；policy 只决定何时触发，不生成摘要或写存储。
- Agent loop 消费 `NextTurnHook` 端口；Hook 可以在安全边界替换下一轮 canonical history，但 SessionStore 与 compaction 细节只存在于 `AgentSession` 适配器。
- session_transitions 只依赖领域对象和稳定错误，不依赖存储 Provider。
- session_transitions 校验 tool call/result 批次，只把尾部缺失结果暴露为可追加恢复项；非尾部缺口显式失败。
- session 与 session_jsonl 实现 ports 中的 `SessionStore`，ports 不依赖具体存储。
- apps 从 `pi_agent_py.api` 导入 `AgentRuntimeBuilder` 和 `AgentRuntime`，并显式选择 Profile、Catalog 与资源所有权。能力注册发生在组装阶段。
- CLI 只从 `pi_agent_py.api` 导入应用契约与领域/错误类型；`runtime`、`domain`、`ports` 不导入 `cli/`、`argparse` 或 `prompt_toolkit`。`prompt_toolkit` 只在 `[cli]` extra 中，并在 chat 命令运行时惰性导入。
- CLI 不读取 Runtime 私有字段、不直接调用 `SessionStore.append/record_control`、不代替 Runtime 调度工具；它只用公开 `RuntimeSession`、`RunHandle`、`ApprovalPolicy` 与 `JsonlSessionStore`。
- CLI sidecar 锁属于应用协议，不是 `SessionStore` 能力；不要把它宣传为 JSONL 的通用多写者安全。即时审批决定不进入 durable state，也不授权重启后的工具执行。
- 配置文件只在 apps 边界解析一次；runtime/ports/Provider 不读取 YAML 或 `.env`。YAML 只引用密钥变量名，原始密钥只进入冻结的 Provider config 且不进入 repr/诊断。
- PluginHost 只组合端口实现，Agent/runtime 不反向依赖插件容器。
- 插件拦截 Hook 失败关闭；观察型 EventSink 由 runtime 隔离失败，不得改变控制流。
- 日志适配器只能消费事件副本；脱敏不得修改模型可见消息或 durable state。
- BufferedEventSink 是可丢失的观察队列，不能承载恢复、审计或业务提交事实。
- runtime 默认逐调用串行执行工具；`max_concurrent_tool_calls` 显式开启只读波次，write/external 保持独占（ADR 0058）。
- ApprovalPolicy 只作决定，ToolExecutionGate 消费声明式策略；用户批准不会自动扩大 effect/tool allowlist。
- ProcessSandbox 只运行进程请求，不接收任意 Python Tool；隔离 Provider 不可用时必须 fail closed。
- ToolExecutionContext 是运行时快照而非 durable fact；跨进程人工审批需要独立持久状态机。
- steer/follow-up 已有 durable enqueue/claim/deliver/cancel；JSONL 仍缺少跨进程文件锁，因此 claim lease 目前主要提供可验证的恢复契约，而不是完整的分布式队列。

Middleware 通过 Profile factory、Builder.with_middleware 或 PluginAPI.register_middleware 显式组装。Builder 替换 Profile 项并追加插件快照；SessionSpec 按每项身份比较。资源由应用或插件 cleanup 管理，无运行中热重载。middleware span 与 tool_result_transformed 只包含身份、阶段、计数和分类，不承载恢复状态。

PluginAPI.event_sink 只读借用 Host 的隔离观察端口，插件不拥有其关闭权。ToolExecutionContext 的 run_id/turn_id 从活动 run 显式传给审批、Gate、handler 和结果 Hook，可跨 worker 任务传递；它们不是新增 durable fact。工具外层超时明确提示结果可能未知，不授权自动重试。详见 ADR 0035。

## 决策摘要

按主题分组的历次设计决策。取舍、备选方案与验证方式见对应 ADR；这不是当前架构说明。

**执行、恢复与分布式（ADR 0049–0060）**

### 评测超时、验证隔离与派发停止 ADR 0060

评测 Docker adapter 在容器内启动独立监督器：Bash 子进程组有单调时钟期限，TERM/KILL 与有界输出尾部；结构化超时转为原 ShellRunResult，不销毁工作区。监督器、传输或清理无法确认时关闭自有容器，取消也等待清理。进程组机制不承诺约束故意脱离进程组的对抗程序，enforcement 仍为 partial。

AssertionVerifier 导出当前补丁，依次拥有原始和恢复补丁的临时环境，核对 image ID；验证结束或取消都关闭临时环境。每段执行期限由 EvaluationPolicy.verification_timeout_seconds 配置，默认 60 秒。超时结果包含阶段、期限、输出尾部、清理和工作区状态及补丁指纹；Python helper 尽力在监督器期限前输出堆栈。验证不允许改写候选副本，接受前再次比较工作区补丁，防止旧结果覆盖新状态。

ManagedTaskEnvironment 在命令前后原子保存 last-known.patch.diff，锁住会写 Git index 的补丁导出；WorkspaceProvider 在逻辑记录前和实际物理调用前检查可用性，保持 bind_dispatch 的原 Hook。任务环境丢失或验证清理失败使派发门关闭，run_task 输出 environment_lost，保存最后已知补丁指纹而不生成假预测或恢复 checkpoint。标准工具结果仍通过原 durable 消息日志保存，不改 Agent loop、会话格式或分布式执行语义。见[ADR 0060](adr/0060-evaluation-timeout-recovery.md)与[教程 58](../tutorials/58-evaluation-timeout-recovery.md)。

### 千问平台 Provider

`provider.name: qianwen` 经原 YAML loader → QianwenSettings/Config → 默认 ProviderCatalog → Builder 进入原 Runtime。`model` 独立选择平台托管模型；所有平台共用原 `agent.yaml` 入口。适配器复用 Chat codec，将 thinking 转为 enable_thinking，回传历史思考并消费尾部 usage。严格检查 Finish/DONE；取消退出响应上下文，Builder 关闭自有客户端。循环、工具执行、durable log 与恢复格式不变。范围及离线证据见[教程 57](../tutorials/57-qianwen-provider.md)、[示例 60](../examples/60_qianwen_runtime.py)与 test_qianwen_provider.py。

### 受限子会话 ADR 0059

`application/subagents.py` 将委派封装为普通 Tool，使用最终授权的父 Components、SubagentProfile 和固定副作用上限收紧能力。每次创建本地内存 child Runtime，复用 StaticSessionSpecResolver、AgentSession 和同一 loop；父只持久化最终 ToolOutput。Profile 不能安装新能力，Gate continuation 依次执行 ceiling/父/子策略且只调用真实工具一次；子审批独立。

可选 InvocationBindableTool 在实际工具 span 建立后得到调用局部 ToolInvocationScope；显式 ExecutionScope 贯穿子 Runtime/Session，传递深度与祖先 guard。模型通过原 bind_model_dispatch 检查，工具通过 dispatch_gate 检查；取消 abort 并等待子 Runtime，LeaseLostError 不转业务 ToolOutput。子不借父 writer，不成为独立分布式 Run；父恢复保留已提交结果，缺失项仍补 unknown。

观察 envelope 的可选 RunParent 由委派事件转发器设置，现有 OTel 在 run_started 解析跨 Run 父工具 Span；子 usage 仅转发一次，父 AgentResult.usage 口径不变。默认只读、depth=1、steps=4，支持显式受限递归和 write/external 屏障；不含全树预算、子任务独立恢复或 OS 隔离。见 [ADR 0059](adr/0059-restricted-subagent-sessions.md)、[教程 56](../tutorials/56-restricted-subagents.md)和[示例 59](../examples/59_restricted_subagents.py)。

### 工具并发波次 ADR 0058

Components/Profile/Builder 显式配置 `max_concurrent_tool_calls`，默认 1 保留逐调用生命周期；SessionSpec 按值比较。N>1 顺序预检和审批，`runtime/tool_scheduler.py` 将连续 none/read 归为只读波次，write/external、未知声明和预检失败为单条边界。TaskGroup 拥有任务，Semaphore 同时限制执行与结果 Middleware；Tool/Gate/Hook 必须可重入。

父协程在 TaskGroup 内按声明位置逐条通过原 committer 提交；可持久化已完成前缀，后续屏障须等待整波提交成功。单工具业务失败仍生成错误结果；取消、失租和存储错误取消并等待全部任务，异常组归一化保留可恢复错误分类。任务退出后才释放租约/工具资源。

消息与 checkpoint 仍通过 `CommitToolResults + AppendExecutionMessages` 原子更新；不修改 schema、epoch fencing 或 unknown 恢复。未提交的内存结果不是事实，不自动重跑。应用恢复规格版本需包含 N。当前提供 1 vs N 配置与执行轨迹，P95 压测另属 Phase 4。见 [ADR 0058](adr/0058-ordered-concurrent-tool-waves.md)、[教程 55](../tutorials/55-concurrent-tool-waves.md)和[开发规格](design/phase-3a-concurrent-tool-scheduling.md)。

### 存储后端归组 ADR 0057

storage/ 保留共享格式、纯状态机与写入协调；PostgreSQL 的 Session/执行适配器、驱动、迁移器、CLI 和 SQL 归入 storage/postgres/。Memory、JSONL、内存租约与 Redis 租约保持单文件，各能力仍由原端口定义。

旧 PG 模块和 CLI 直接删除，仓库导入与命令统一迁移；公开 API 不变。SQL 内容、版本/checksum、事务和运行语义保持不变，package-data 与资源定位同步调整。见 [ADR 0057](adr/0057-storage-backend-layout.md)和[目录导航](../src/pi_agent_py/storage/README.md)。

### 统一开发环境与测量 ADR 0056

Compose 提供带健康检查的回环 PG/Redis，仓库脚本 distributed_dev 显式编排启动、迁移、集成、示例与 benchmark。默认单测不启动服务，Redis 真实重启额外 opt in，默认 down 保留开发 PG volume。

application/benchmark_report 定义强类型设置、样本与纯统计；recovery_benchmark 通过正式 Worker/Dispatcher/Builder/loop 注入四种 FakeProvider 故障；benchmark_cli 拥有独立 pool/client、随机 schema 与原子报告。计数和 trace 不参与执行授权，清理 shield/join 后才释放基础设施。核心 loop/SQL/schema 不变，PG bind_writer 的返回标注对齐 ExecutionWriter 端口。

报告分开记录正确性、吞吐、完成/恢复延迟、冲突与失败，包含代码/驱动/服务版本、数据规模、资源和租约参数。恢复计时针对会释放许可的检查点中断，不包含进程死亡后的 TTL 等待；真实 kill/restart 正确性仍见故障矩阵。详见 [ADR 0056](adr/0056-distributed-dev-and-recovery-benchmark.md)、[教程 54](../tutorials/54-distributed-dev-benchmark.md)与[测量方法](benchmarks/recovery-methodology.md)。

### 自动接管编排 ADR 0055

`runtime/recovery.py::SessionRecoveryWorker` 通过执行存储、租约和 RecoveryDispatcher 端口进行有界候选扫描、同 Session 串行与跨 Session 并发。冷却/活跃排除在候选 LIMIT 前生效。每次取得 Redis 后仅 claim_next 一次，已领取回执交给 dispatcher；持久终态校验后报告完成。PG epoch 继续裁决跨 Worker 写权限。

`application/recovery.py::RegisteredRecoveryDispatcher` 在心跳保护下按不可变 ref/hash 注册表重建新 Runtime，验证基础设施绑定，复用 Session 的 claimed 接缝与同一 loop。共享 checkpoint 校验/unknown 补偿防止重复 prompt、最终推理或原工具；配置拒绝持久失败，失租/瞬时错误保留可接管状态。临时 Runtime 关闭保留新接受的 queued follow-up。

Builder.with_recovery 显式装配 dispatcher 和资源所有权，根 Runtime 拥有 Worker。关闭先扫描/接管，再 Session/基础设施；重复取消仍等待心跳与清理。事件只含安全关联信息，后台 failure 可查询并在关闭时报告。见 [ADR 0055](adr/0055-session-recovery-orchestration.md)、[教程 53](../tutorials/53-session-recovery-workers.md)、[故障矩阵](design/phase-1-recovery-fault-matrix.md)。配置身份/权限/workspace 的有效性由应用工厂验证；生产 HA 仍省略，条件化 benchmark 见 ADR 0056。

### 分布式 Runtime 接线 ADR 0054

Builder.with_distributed_execution 将显式执行存储、租约、配置与资源所有权传到 AgentSession。_DistributedSessionControl 复用 FIFO dispatcher/RunHandle，替换 admission、控制写入与恢复入口：普通 prompt/follow-up 均先持久接受，打开 Session 不再启动旧 follow-up 恢复路径。RuntimeSession.resume(run_id) 显式恢复；自动接管见 ADR 0055。

`runtime/distributed_execution.py` 协调 Redis/PG 定向 claim_run、心跳和终态，`runtime/execution_writer.py` 绑定每次提交的 grant/完整摘要；同一 Agent loop 通过 assistant Finish、boundary、dispatch gate 与内部 resume 接缝继续原 Run。PG 锁内检查目标优先顺序，拒绝消耗其他 Run 的 attempt；旧 claim_next 不变。before_prompt 原子保存 system/user，awaiting_model 不重写 prompt，awaiting_boundary 使用已提交 assistant，终态结果按历史前缀重建。

ModelDispatchHook/bind_dispatch 将检查带到实际重试前，作用域绑定不改变共享 provider；工具审批后再次检查。请求编号、总派发数与 attempt 持久连续；用量只覆盖当前 attempt。工具恢复共用 unknown 结果生成器，RepairToolTail 只授权新 Run 在 before_prompt 关闭旧终态的完整未决尾部。自动压缩使用 Run grant，手动压缩使用维护 grant 和相同心跳；模型压缩重试也检查派发门。

完成通知在持久终态之后；失租/提交不确定保留可恢复检查点。配置摘要与数据源配对由应用注册，客户端由应用按所有权关闭。见 [ADR 0054](adr/0054-distributed-runtime-resume.md)、[教程 52](../tutorials/52-distributed-runtime-resume.md)和示例 55。

### Redis 租约与受监督心跳 ADR 0053

`storage/lease.py` 与 `storage/redis_lease.py` 实现 SessionLeaseManager，Redis 单 key Lua 比较 session/owner/claim/nonce 后续期或释放；PG 继续裁决最终 epoch。`lease_clock.py` 与 `testing_clock.py` 分离系统和手动时钟；客户端派发截止线使用单调时钟，跨服务 expires_at 只是 Unix 时间包络。驱动属于可选 redis extra，适配器借用客户端，不产生隐式连接和任务。

`runtime/lease_heartbeat.py` 只依赖租约、窄 ExecutionGrantManager 和时钟端口。run 启动前重新验证 Redis → PG，随后 TaskGroup 拥有工作和心跳；失租/超时/异常关闭派发门、取消并等待工作。finalize 在心跳退出后有界提交终态，避免与清除 grant 竞争。最后有界比较释放 PG → Redis，重复取消也等待清理结束；清理错误进入事件和 cleanup_failures。应用拥有客户端资源，工作必须协作取消且每次新派发前 ensure_active。

Redis 清空不允许绕过 PG 当前许可。心跳不自动产生 Run 终态，不撤销外部副作用；AgentRuntime 注入与显式 resume 由 ADR 0054 提供，自动恢复编排由 ADR 0055 提供。见 [ADR 0053](adr/0053-redis-leases-and-supervised-heartbeat.md)、[教程 51](../tutorials/51-redis-leases-heartbeat.md)和示例 54。

### PostgreSQL 执行存储 ADR 0052

`storage/postgres/execution.py` 实现 SessionExecutionStore 与绑定 writer。002 增加 Run journal、Run/检查点投影、幂等回执、队列计数和 active_run 外键。Session → Run 锁顺序内更新事件、控制、进度和回执；PG 在取得锁后读取时间并裁决 epoch。`execution_mutations.py` 校验实际模型历史与检查点命令，`execution_codec.py` 提供 v1 journal 格式及完整请求摘要。

历史回执通过 Session 日志前缀、当时 Run record/grant 重建。COMMIT 回复失联时抛 SessionCommitUnknownError 并允许按操作身份查询；重试同 key 返回原结果，旧许可不能写新事实。执行存储和 ADR 0053 的独立租约/心跳已可使用；AgentRuntime 显式注入见 ADR 0054，自动恢复编排见 ADR 0055。见 ADR 0052、教程 50 和示例 53。

### PostgreSQL 基础存储 ADR 0051

`storage/postgres/session.py` 借用外部 pool 实现六方法 SessionStore；行锁、共享 prepare_* 和唯一约束保证同版本写入竞争，事件/版本/控制投影原子提交。读取与 fork 使用 repeatable-read，一份完整 v6 JSONB envelope 配合 generated columns 保持索引与内容一致。`postgres/migrations.py` 和显式 migrate CLI 使用 advisory lock、版本/checksum 与事务 DDL；SQL 随 wheel 发布，驱动属于可选 postgres extra。

基础存储仅提供 local 模式写入；distributed 标记拒绝无许可写及直接 fork。执行日志与 PG grant 由 ADR 0052 的独立端口提供，Redis/心跳已独立实现，Runtime 已显式接入，RecoveryWorker 由 ADR 0055 提供。见 [ADR 0051](adr/0051-postgres-session-store.md)、[教程 49](../tutorials/49-postgres-session-store.md)、示例 52 和三种 Store 的共享契约。

共享会话 codec（ADR 0050）：`storage/_codec.py` 独占 schema v6 事件/消息格式；JSONL 只处理文件 I/O，模型请求快照也改为依赖共享模块。字段、错误和编码字节语义保持不变。见教程 48、示例 51 与 test_session_codec。

### 分布式执行契约切片 ADR 0049

`execution_domain.py` 是与 domain 同层的纯领域模块，定义 RunSubmission、RunCheckpoint、ExecutionGrant、ExecutionAuthority、OperationIdentity 和独立 RunEvent。`storage/execution_transitions.py` 计算可持久化计划和 replay；Session sequence 与 Run revision 分开。普通 prompt 可生成 accepted 事实，control_delivered 不结束 Run；最终 assistant 后可从 boundary 完成，工具中断保留未决集合。

`ports.py` 新增 SessionExecutionStore、ExecutionWriter、SessionLeaseManager；现有六方法 SessionStore 和 JSONL schema v6 不变。PG 将维护 epoch 与执行原子提交，Redis 仅作协调；执行存储由 ADR 0052 落地，受监督心跳由 ADR 0053 提供，Runtime 注入由 ADR 0054 提供。基础会话数据库适配器由 ADR 0051 提供。新端口由资源所有者显式装配，纯模块无生命周期副作用。详见 [ADR 0049](adr/0049-execution-journal-contracts.md)、[教程 47](../tutorials/47-execution-journal-contracts.md)和[开发规格](design/phase-1-distributed-session-storage.md)。

**工具、工作区与评测（ADR 0034–0048）**

### MCP 工具适配（阶段 1）

`tools/mcp/contracts.py` 定义 SDK 无关 DTO、Connector/Endpoint 和连接策略；`plugin.py` 在 build 时先检查全部精确目标授权，再打开连接、立即登记 cleanup、发现目录并按显式原名 allowlist 预检。PluginHost 原子发布普通 McpTool；失败、冲突或取消逆序关闭。应用把同一 SchemaValidator 交给插件和 Builder，不修改 Agent loop。

McpTool 始终声明 external、要求审批且不可安全重试/重放。稳定摘要本地名映射回绑定原名，一项调用只提交一次；输出先校验原值和已解析数据预算，再经过 B5 变换进入 Store。结构化封装保留 schema 摘要、协议版本与 null presence；未知结果使用固定错误，取消交给 Session 恢复。连接与请求 capability 事件经隔离观察入口发出，OTel 显式配对，不含参数、输出、地址或凭据。

`testing.FakeMcpConnector/FakeMcpEndpoint` 验证发现至模型续轮、回滚与并发取消隔离，无 SDK/网络。SDK owner、stdio/HTTP、分页、有限队列、wire 预算、凭据解析及 YAML/facade 接线尚未实现；当前解析后预算不能替代原始读取限制。见 [ADR 0036](adr/0036-mcp-fake-tool-slice.md)。

### MCP SDK owner 与 stdio（阶段 2）

OwnedMcpEndpoint 在同一 owner 任务持有 SDK 上下文，以有界队列和请求子任务处理取消；build/run/close 可以来自不同任务。SdkMcpConnector 延迟加载固定 SDK 2.3.0，协商 modern/legacy；Session.send_request 单次提交工具操作，完整分页后固定快照。拒绝发生于发送前时结果为 not_started；协议/目录失效要求重建。stdio 精确 argv、显式 env、丢弃 stderr，owner Context 内的 SDK 日志过滤器在关闭时撤销。默认 cleanup grace 调整为 10 秒，owner 清理为 8 秒；实际 Windows 进程树退出有显式本地集成证据。HTTP 与 wire 预算仍待阶段 3，见 [ADR 0037](adr/0037-mcp-sdk-owner-and-stdio.md)。

### Streamable HTTP（阶段 3）

同一个 SDK owner 显式拥有独立 httpx2 client 与受限 transport。默认 HTTPS，loopback 明文开发另需许可；TLS 保持验证，不继承环境代理/认证。SDK 解码前限制 Content-Length、流累计字节和单 SSE event，拒绝压缩、重定向及网络恢复；解析后预算仍独立执行。预接收拒绝转成固定 SDK 错误响应，流错误转成 StreamError，再由本地 fault 恢复分类，避免污染 task group/关闭。JSON/SSE、modern/legacy 与失败后正常释放均由 loopback 集成验证，见 [ADR 0038](adr/0038-mcp-streamable-http-budgets.md)。

### YAML MCP capability（阶段 4）

application/capabilities/mcp.py 纯解析非秘密 Settings，显式注册 CapabilityCatalog。command/cwd 相对配置目录规范化，args 原样；env/header 只保存引用。应用借用 SecretResolver、共享 SchemaValidator 和精确连接策略，工厂先解析所有引用/验证头，再复用 mcp_plugin 的全部目标预检与事务。默认 Catalog 不变，无自动 SDK 导入或环境读取。稳定 api 导出 DTO/端口、SDK connector/options、Tool 和配置工厂，不暴露 SDK 类型，见 [ADR 0039](adr/0039-configured-mcp-capability.md)。

### Python 工具默认值绑定

`tools/decorator.py` 在定义时以生成的参数 schema 校验有限 JSON 默认值；失败为保留 cause 的 TypeError。DecoratedTool 保存与原函数/schema 标注分离的私有默认值快照，执行时只为省略参数复制默认值，再走已有类型转换。显式值、模型 ToolCall、审批上下文与 durable 参数不变；原函数直接调用和 MCP schema default 的语义不变。该绑定不引入新端口或主循环分支，见 ADR 0034、教程 33。

### 工具定义快照

ToolDefinition.input_schema 保存有限 JSON 的隔离 Mapping，嵌套读取值为独立副本。Agent 构造时通过私有 Tool 绑定捕获单一定义，供模型声明、校验、审批、Gate、context 和超时使用；执行委托原 handler，不复制活资源。捕获后的重名立即拒绝，更新需要新 Agent；AgentSession 继续在每个 run 的 Agent 组装点捕获契约。见 ADR 0040、第三章教程与示例 41。

### WorkspaceFiles 与 read

WorkspaceReadRequest/WorkspaceReadLimits/WorkspaceReadResult 是纯领域契约；ports.WorkspaceFiles 先提供 read_text。ReadTool 只依赖端口，testing.InMemoryWorkspaceFiles 与 tools.workspace.sandbox_backend.SandboxedWorkspaceFiles 复用有界 UTF-8 页投影，后者借用 ProcessSandbox 执行固定 argv、只读 /workspace、逐组件 no-follow 和有限读取。路径/页/文件预算及安全错误在能力边界落实，完整原字节版本和 next_offset 进入 tool result。借用服务无后台资源，插件注册由 Host 释放；无新 loop 分支或 YAML 自动注册。见 ADR 0041、第 39 章与示例 42。

### Workspace 修改与查询

WorkspaceFiles 保留 read_text；WorkspaceMutations/WorkspaceQueries 是可选端口，原只读适配器不被强制扩展。WriteTool/EditTool/LsTool/FindTool/GrepTool 与后端集中在 tools/workspace/；内存服务和固定 Linux helper 共用纯匹配/查询规则。修改需 allow_write 和审批，实例锁持有至执行/故障清理结束，同目录临时文件排他发布或原子替换；expected_version 不等于跨进程 CAS。ProcessSandbox 仅增加隐藏 repr 的 bytes stdin，Docker 并发发送与捕获，不改 loop/Store/Provider。查询默认有界 glob/字面量，截断与跳过数量进入 durable result。见 ADR 0042、教程 40、示例 43。

### 契约归属与可执行依赖边界（ADR 0043）

基础模型策略契约 ProviderCandidate、AttemptFailure、RetryDecision、RetryAction 与 RetryPolicy/BackoffStrategy/RoutePolicy 同在 ports.py。ProviderCandidate 持有 ModelProvider，因此属于端口契约而非纯领域对象。providers/runtime.py 只消费这些契约并实现请求组合；旧的同名模块属性已移除。SessionSpecResolver 与 SessionSpec、StaticSessionSpecResolver 同属 runtime/session_spec.py，应用组装层直接消费它们，ports 不再类型引用 runtime。

test_architecture.py 解析 domain.py、_metadata.py、execution_domain.py、errors.py、ports.py、lease_clock.py、providers/dispatch.py 和 runtime/ 的全部静态导入，包括 TYPE_CHECKING 与函数内导入。领域层可以有多个文件：domain 保存基础消息/会话契约，execution_domain 保存 Run/检查点/许可契约，后者只依赖 domain 与稳定 errors；基础 domain 不反向引用 execution_domain。ports 可消费这两个领域模块。拆文件不改变日志 schema，Session 与 Run 日志的独立语义见 ADR 0049。

runtime 不消费 application、api、根包聚合对象或具体供应商；providers.runtime 作为供应商无关组合层允许被引用。精确例外为：components → context.strategies、tools.policy.approval、tools.policy.gates、tools.policy.schema；compaction_orchestration → context.compaction；session/distributed_execution → providers.dispatch；lease_heartbeat/recovery → lease_clock。派发辅助模块自身仅可依赖 domain/ports，系统时钟模块仅可依赖 domain/ports/errors，防止其间接引入具体后端。其他消费者不能借用这些例外；Redis/PG/具体模型客户端仍不能被运行时直接引用。Store writer、事件辅助与 PluginHost 仍为显式包内协作。规则不追踪动态 importlib 或外部依赖的传递图，不声称消除全部循环依赖或证明无 I/O。

契约迁移不创建资源或改变 owned/borrowed、事件、重试、取消与 durable 语义。mypy 显式覆盖 session_spec、components、middleware、providers.runtime；其余 application/运行模块按后续独立基线扩展。见教程 41、test_port_contracts 与现有模型/会话回归。

### 模型请求快照（ADR 0044）

ModelRequestTarget 与 RecordedModelRequest 属于 domain；ModelRequestStore 属于 ports。providers/recording.py 在 ModelProvider.stream 入口捕获最终消息、工具定义与 ProviderRequestContext，必须先提交快照再调用借用的 Provider。它位于 ContextStrategy、请求中间件和 Session 插件的变换之后，既可接入 Agent/Session/Builder，也可包装压缩 Provider；不修改主循环或 SessionStore。

storage/model_requests.py 提供内存替身与每请求一个文件的 FileModelRequestStore。记录 v1 明确使用 message codec v6，保留 thinking、structured_content 与 provider_state；文件名由 request_id/attempt_id 摘要决定，fsync 后硬链接排他发布，取消等待底层文件操作结束。独立请求快照不进入对话历史，与 Session JSONL 共享当前版本的消息编解码器。读取只还原标准端口参数，不执行插件、工具或网络。

目标模型及公共参数由应用显式提供并与适配器配置保持一致；不读取凭据或推断 SDK/HTTP 默认值。包装组合 Provider 记录逻辑请求；包装各原始重试/回退候选记录各物理尝试。请求记录只说明输入已准备，不能证明远端收到请求或生成成功；父目录掉电持久性、自动请求目录清理和跨日志原子提交不在首版保证内。见教程 42、示例 44 与 test_model_request_recording。

### 静态系统提示词（ADR 0045）

SystemPromptSpec 是 domain 不可变配置，ToolDefinition.prompt_guidelines 贡献工具操作规则。coding 的文案归 application/prompts.py；共享 runtime 纯渲染器在插件合并与 SessionSpec 选择后解析，独立 Agent 使用冻结工具定义。完整字符串与 spec 互斥；Builder 显式字符串或 None 清除 spec。新 Session 首次提交最终 system 文本，恢复沿用历史，不热更新或迁移。SessionSpec 对 spec 按值比较。请求快照写 v2 并兼容读 v1（缺省空规则），Session schema 不变。见第 43 章、示例 45 与 test_system_prompts。

### 结构化压缩提示词（ADR 0046）

ModelCompactionStrategy 的默认 system 文本提供八个任务恢复章节，明确历史是数据、不继续执行指令、区分事实/计划/未知结果并保留关键证据。继续使用独立 Provider、空工具列表、serialize_conversation、完整结束检查、取消传播及原 durable compaction 流程。自定义文本完整替换；章节不是解析协议。系统消息仍固定保留，真实摘要质量不由 FakeProvider 测试证明。见第 44 章、示例 46 与 test_compaction。

### SWE-bench 单题评测应用（ADR 0047）

application/evaluation 在组装层消费正式 Runtime 和 ShellExecutor：CodingTask 白名单投影 → TaskEnvironment → BashTool → 实际 diff → 官方预测格式。DockerTaskEnvironment 独占持久容器，/testbed 文件跨调用保留，命令使用新 shell；不挂载宿主目录/凭据，默认禁网并记录 image ID。根可写，明确 partial enforcement，不改变正式 ProcessSandbox 契约。RecordingModelProvider 与 JsonlSessionStore 记录输入和执行事实；官方 grader 读取固定 revision 的独立原始数据，在干净环境判分。completed 与 resolved 分开；运行报告始终 resolved=null，评分以官方报告为准。


Windows 官方判分通过独立 grading 子进程调用 swebench 5.0.2 main，只替换该模块的 Path 构造器，确保 eval.sh/patch.diff 为 Linux LF 字节；finally 恢复，不改变全局 pathlib、第三方安装文件或官方判分规则。真实 gold baseline 已验证，见 ADR 0047 补充和第 45 章。

### 有预算的串行评测（ADR 0048）

application/evaluation/config.py 校验 YAML。runner.py 记录逻辑请求，并在每次实际派发前限流和计数。batch.py 依次执行可选 gold 预检、模型推理和独立判分。只有 batch 支持按题续跑，未完成题使用剩余预算和新会话，保存旧证据并累计用量。已完成题保持原结果。

任务测试依赖的兼容修复在镜像配方层完成，例如 evaluation/images/pydicom-1139-pytest7。准备脚本只替换任务和官方 grader 原始行的 image 字段为同一个不可变本地 ID，并保留 profile 与来源 hash；运行时和评分器沿用既有端口。旧实验不变，新环境使用独立输入和输出，通过 gold 与未修复对照验证。

评测工作流以 workflow.py 的 ProviderRequestHook 反馈预算，最终投影由请求快照保存；容器 read/edit/verify 复用 ShellExecutor。精确编辑先验证版本、唯一匹配和 Python 语法，再原子写入；verify 从工作区导出补丁，拥有独立原始基线与候选副本容器，验证同断言红绿结果并绑定 patch SHA-256，不在工作容器运行脚本。completed、verification 与官方 resolved 独立；新段重新验证，不修改主循环。Kimi 默认模型改为 kimi-k2.7-code，旧模型记录可读。

第 59 章的低预算配方位于 evaluation/recipes/qianwen-swebench，作为已有评测端口的运维 Consumer，额外提供 Git 源码快照、调用前金额预留和报告整理。人民币 Meter 不属于 EvaluationPolicy 的通用端口，官方镜像 HTTP/OCI 下载器也不进入 Runtime；两者只在显式执行配方脚本时工作。

### 受控消融、公平计费与离线臂对比（ADR 0063）

`application/evaluation/config.py` 中的 ContextConfig 通过 ContextStrategy、ProviderRequestHook 与压缩策略组装变体。批次记录完整变体并拒绝跨变体续跑。摘要请求复用记录器和限流器，CompactionBilling 汇总返回的 token。

`compare.py` 从 batch.json 和 state.json 读取结果，核对任务内容和判分数据摘要，允许模型与变体变化并列出差异。以固定题数为主分母，harness-valid 仅供诊断。见示例 64。

### 文本 CLI 参考应用（ADR 0061）

重开带 pending controls 的会话时，CLI 在 `open_session` 启动恢复任务前建立有界订阅，并等待现有队列 idle 后才读取新输入；恢复期间 Ctrl+C 通过公开 Session.abort 取消工作，恢复失败与已提交回答可见。订阅使用 `aclose(discard_pending=False)` 脱离生产者后排空；默认关闭行为不变。普通聊天将存储失败视为致命错误，模型失败仍允许重试。审批只接受能够完整展示的有界标量参数，敏感字段脱敏；未知字段、复合参数或超预算操作默认拒绝。渲染器在每次 model_request_started 清空当前消息的流式比较状态。

`pi_agent_py.cli` 是稳定 API 的应用 Consumer：`entrypoint.py` 用标准库 argparse 解析 `check/chat/run/inspect` 与退出码，`assembly.py` 按显式顺序完成会话锁、配置/Profile、JSONL Store、Builder、Runtime 与 Session lease，`console.py` 独占终端输入/输出和有界事件渲染，`approval.py` 实现进程内 `ApprovalPolicy`，`sessions.py` 管理 CLI ID、路径包含和 sidecar 锁。`chat` 使用可选 `[cli]` 的 prompt_toolkit 异步输入，并在 Run 期间用 `signal.signal` 路由 Ctrl+C 到定向 `RunHandle.abort()`；不使用 `asyncio.to_thread(input)`，不假设 `loop.add_signal_handler` 可用。`run` 缓冲最终答案、默认拒绝审批，保证重定向时 stdout 干净且不会等待隐藏输入。事件流仍有界，丢失时提示并展示权威结果；渲染失败不改变 Run 结果。每个 Session 的 JSONL 文件排他创建，sidecar 锁只约束遵守同一协议的 CLI，硬终止遗留锁不自动删除。即时审批不持久化；后续 durable 审批必须扩展既有执行检查点、许可和恢复 Worker，不能复用 `boundary_turn` 作为审批状态或另建工具恢复循环。见 ADR 0061、教程 60、示例 62。

### 离线轨迹对齐与 Time-Travel 检视器（ADR 0062）

`observability/inspection.py` 在无 I/O 边界把 `DurableSessionEvent`、`RecordedModelRequest` 与严格反序列化的 `AgentEvent`（`deserialize_agent_event`）按 `(run_id, turn_id, request_number)` 对齐为冻结的 `TrajectoryInspection`：分离 `purpose="compaction"` 请求、合并同一 `request_id` 的重试尝试、将中途取消/超时未提交 assistant 的请求显式归位为 `uncommitted_request`。通过有序子序列比对规范历史与请求快照，输出 `prefix_change_reason`、`prefix_divergence_index`、`prefix_preserved_ratio`、排除合法修改后核验的 `duplicate_read_count`/`post_trim_duplicate_read_count`、`edit` 失败分类与尾轮收敛指标，并支持先计算诊断指标再按 `EventRedactionPolicy` 脱敏载荷。`application/inspection.py` 只读适配显式文件、CLI 会话（不受 `.lock` 阻塞）、单段与多段 `segments/segment-*` 评测目录，渲染内嵌严格 `default-src 'none'` CSP、转义 `<`/`>`/`&`/`U+2028`/`U+2029` 且纯 `textContent` 构建 DOM 的单文件 HTML。`pi-agent-py inspect` 仅经 `pi_agent_py.api` 调用上述入口，不构建 Runtime 或访问网络。见 ADR 0062、教程 61、示例 63。

原生结构化输出由 AgentComponents 经 ProviderRequestContext 传到适配器。可选契约随请求记录持久化，业务判断留在调用方。详见 [ADR 0069](adr/0069-native-output.md)。
