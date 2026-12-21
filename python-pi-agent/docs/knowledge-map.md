# Knowledge Map

P0.7 见[适配器](../src/pi_agent_py/application/repair/swebench_runner.py)和[第 75 章](../tutorials/75-repair-shadow-grading.md)。掌握标准是能区分容器健康、基线红绿断言、工单放行和官方解决，并指出只有最终判分时无法确认的反事实。R1/R2 真实模型结果待验证。

P0.6 见[工单解析](../src/pi_agent_py/application/repair/config.py)、[离线报告](../src/pi_agent_py/application/repair/reporting.py)和[命令演示](../tutorials/74-repair-cli.md)。掌握标准是能解释未知费用、复建报告并区分质检失败和测试失败。已核对离线 CLI 与重建摘要，真实服务和安全专项待验证。

P0.5 见[判分器](../src/pi_agent_py/application/repair/grading.py)、[产物管理](../src/pi_agent_py/application/repair/artifacts.py)和[第 73 章](../tutorials/73-independent-grade.md)。掌握标准是解释 T20、隐藏用例拒绝、Docker 故障和报告丢失的区别。已运行本地示例，专项测试和官方判分待验证。

P0.4 见[适配器](../src/pi_agent_py/application/repair/review.py)和[离线演示](../tutorials/72-fresh-repair.md)。掌握标准是能按补丁摘要关联测试与质检，区分可返工缺陷、质检故障及全局预算耗尽。演示已覆盖双轮修改，专项测试由测试人员负责。

验收套件配置与框架一致性见 [ADR 0073](adr/0073-acceptance-profile.md) 和[示例 75](../examples/75_local_red_green.py)。应能解释相同数量但不同 ID 的证据为何无效，以及配置调整如何使旧摘要失效。静态检查覆盖，双框架运行验证待完成。

P0.3 的[本地执行器](../src/pi_agent_py/application/repair/testing.py)和[门禁](../src/pi_agent_py/application/repair/patch_checks.py)配合[第 71 章](../tutorials/71-local-red-green.md)与[示例 75](../examples/75_local_red_green.py)。掌握标准是能识别零用例、过期摘要与受保护路径，并解释修复和回归的区别。运行验证待完成。

真实工具与 Git 补丁由 [SessionRepairExecutor](../src/pi_agent_py/application/repair/executor.py) 和 [Git 测试](../tests/test_repair_git.py) 覆盖。完成[第 70 章](../tutorials/70-real-git-repair.md)后，应能说明文件版本、补丁摘要、可应用性和行为正确性分别证明什么。

单工单验收由 [RepairWorkflow](../src/pi_agent_py/application/repair/workflow.py) 和 [离线测试](../tests/test_repair_workflow.py) 覆盖。按[第 69 章](../tutorials/69-single-ticket-repair.md)练习，掌握标准是能解释会话结束、评审通过和终验通过的区别，并用过期补丁证据构造拒绝路径。真实工作区与判分留待后续阶段。

[写前审批与冻结回放](../evaluation/domains/tau2_retail/PREWRITE.zh.md)由 test_tau2_prewrite_pair、test_tau2_verifier、test_tau2_amounts 和 test_tau2_recovery 验证。掌握标准是能解释价格更正、重新授权、协议失败与最终写入的关系，区分单次判定和任务成功率。

[客户答复与转人工](../evaluation/domains/tau2_retail/resolution.py)由 `test_tau2_resolution` 验证。掌握标准是能区分工具成功、客户收到通知和任务达成，并用脚本化裁判检验任一证据缺失的情况。

[参考答案修订](../evaluation/domains/tau2_retail/references.py)由 `test_tau2_references` 验证。掌握标准是能从订单和库存推导所有允许款式，用退款金额、超预算和错误换货构造反例，并说明语义断言的作用。

[批量修改](../evaluation/domains/tau2_retail/batch.py)由 `test_tau2_batch` 验证。掌握标准是能用原始商品行解释重复 ID 和交叉替换，验证重排不改终态、失败不改余额、成功只结算一次。

[任务质量审计](../evaluation/domains/tau2_retail/AUDIT.zh.md)由 `audit.py` 回放，`audit_facts.py` 逐项查证，`test_tau2_audit` 验证修订范围。掌握标准是能区分参考失败、商品目录不一致、多解和主分漏判。

英文零售对照实验的知识点包括场景选择、开场白角色、语义裁判和断点续跑。实现见 [retail_en_114](../evaluation/domains/tau2_retail/README.md) 的 `prompts.py`、`grading.py` 与 `manifest.py`。掌握标准是能通过 `test_tau2_prompts`、`test_tau2_protocol` 和 `test_tau2_traces` 区分数据库匹配、断言通过、转人工匹配与质检结论，并解释预检中第 64、105 题的风险。

CLI 审查练习（2026-11-26）：用 `test_cli` 的 durable follow-up 重开、恢复取消和存储故障注入，证明新输入不会与后台审批重叠；用 `test_cli_console` 检查长参数完整可见、未知/复合/超预算参数拒绝和模型轮次隔离；用 `test_run_observation` 区分订阅关闭后丢弃与排空。掌握标准是解释为什么界面等待、会话持久性和流式消息边界是三个独立契约。见第 60 章与 ADR 0061。

## 循环与工具执行边界

| 理论 | 正式实现 | 测试 | 教程与掌握标准 |
| --- | --- | --- | --- |
| 共享协作契约与循环实现分离 | `runtime/loop_contracts.py` | `test_architecture`、`test_session_control`、`test_distributed_runtime` | 控制面教程；能沿 steering/resume 说明值的来源与回调所有者，区分包内协作与公开端口 |
| 单次工具执行与历史提交分离 | `runtime/tool_execution.py`、`runtime/loop.py`、既有 scheduler | `test_tool_execution` 直接验证 Gate 拒绝/零超时/失租；`test_events` 验证共享事件关联字段；`test_tool_runtime`、`test_tool_definition_snapshots`、`test_tool_scheduler` 覆盖集成与跨 run 身份隔离 | 第 3、34、55 章，示例 03、58；能解释构造时快照、审批隔离、取消、unknown、有序提交及为何执行器不持有 writer |

## SWE-bench 操作与费用证据

| 理论 | 实现与证据 | 掌握标准 |
|---|---|---|
| 数据、模型、镜像和评分职责分离；gold 量尺；固定分母；物理请求费用预留 | evaluation/recipes/qianwen-swebench、test_swebench_ops_recipe、第 59 章；复用正式 Runtime、TaskEnvironment 和 OfficialGrader | 能从新目录离线冻结和自检，再显式运行真实题；解释 UTF-8/LF、containerd ID、401/Range/OCI、预检失败、超时恢复和执行限制后补丁仍通过；不把小样本当全量分数 |

## 领域模块与护栏同步

| 理论 | 实现与测试 | 教程 / 掌握标准 |
|---|---|---|
| 架构层不等于单个文件；基础事实与执行事实；精确实现例外 | execution_domain 与 domain 保持现有定义；test_architecture 扩大检查覆盖并保留严格反例 | 第 41 章、ADR 0043/0049；能解释 Message 与 RunCheckpoint 的区别，证明 ports 可消费执行契约而领域仍不能引用 Runtime/后端；能拒绝未授权消费者和具体供应商 |

## 评测超时恢复（ADR 0060）

| 理论 | 正式实现 | 测试 | 教程 / 掌握标准 |
|---|---|---|---|
| 执行期限、进程组清理、诊断反馈、工作区与验证隔离、派发权 | Docker supervisor + 一次性 AssertionVerifier + ManagedTaskEnvironment/WorkspaceProvider | test_evaluation_supervisor 的 fake clock；test_evaluation_recovery 的恢复、失效、并发导出、清理与重复取消；原评测/Shell 回归 | 第 58 章、示例 61；能从模型实际输入看到 timeout，解释为什么可继续修改，以及为何环境丢失后不能继续花费或把旧补丁当最终结果 |

| 知识点 | 理论 | 最小实现 | 完整实现 | 测试 | 教程 | 掌握标准 |
|---|---|---|---|---|---|---|
| 千问平台模型适配 | 平台协议与模型身份分离、SSE 尾部、思考回传 | QianwenConfig/Provider + 既有 Chat codec | 默认 Catalog/Builder、单一 YAML、现有工具和事件链 | YAML 换模型、工具闭环、usage/cache、截断/鉴权/超时/取消/关闭 | [第 57 章](../tutorials/57-qianwen-provider.md)、示例 60 | 能仅改 YAML 切换兼容模型，解释参数差异与真实服务验证边界 |
| 受限子会话 ADR 0059 | 能力交集、上下文隔离、调用树取消、跨 Run Span | SubagentTool / RestrictedSubagentFactory / Invocation scope | Part B 本地子 Session 完成；父保持原 fenced 提交与 unknown，子无独立恢复 | 并发/保序、单次执行、审批/深度/步数、失租/取消、真实 PG 提交恢复与 OTel 用量 | [第 56 章](../tutorials/56-restricted-subagents.md)、示例 59 | 能证明子权限不扩大、无孤儿任务，区分 scope/观察 parent 与 durable 事实，以及子请求和全树预算 |
| 工具并发波次 ADR 0058 | 副作用因果、结构化并发、保序提交、未知结果 | tool_scheduler + 同一 Agent loop | Phase 3a 完成；1 vs N 显式配置，write/external 独占；Phase 4 P95 测量另行交付 | 默认时序、限流/Hook 快照、取消/失租、部分提交恢复与接管、真实 PG/Redis Runtime | [第 55 章](../tutorials/55-concurrent-tool-waves.md)、示例 58 | 能证明乱序完成仍保序落盘，解释 ExceptionGroup 分类与 unknown，区分单批 N 和跨 Session 并发 |
| 存储后端归组 ADR 0057 | 共享规则与后端 I/O、不同存储能力的边界 | storage 共享模块 + postgres 子包 | PG 归组完成，旧入口删除，稳定 API 不变 | AST/SQL 等价、共享契约、资源打包与真实存储回归 | [目录导航](../src/pi_agent_py/storage/README.md)、教程 49–54 | 能定位 PG 事务与共享转换，解释 Redis 与 PG 的配合，确认迁移内容未变 |
| 统一环境与 benchmark ADR 0056 | 可重复实验、统计口径、正确性与性能边界 | Compose / distributed_dev / benchmark_report / recovery_benchmark / benchmark_cli | 阶段 8 完成；显式四场景 FakeProvider 测量，无生产 HA 承诺 | 纯统计、手动时钟超时/重复取消、脱敏；真实双 pool/client 与统一 verify | [第 54 章](../tutorials/54-distributed-dev-benchmark.md)、示例 57 | 能解释计时边界、复核版本/配置/样本，改变并发并保存报告，不把小样本 p99 当生产 SLO |
| 自动接管 ADR 0055 | 候选与许可、注册配置、Session 串行、结构化生命周期 | RecoveryDispatcher / SessionRecoveryWorker / RegisteredRecoveryDispatcher | 阶段 7 完成；统一环境与 benchmark 见 ADR 0056 | 离线故障矩阵；两个独立 pool/client、Redis 重启与子进程硬终止；零付费模型 | [第 53 章](../tutorials/53-session-recovery-workers.md)、示例 56 | 能按原 Run 接管并拒绝旧许可；证明不重复 prompt/最终推理/原工具，解释 unknown 与配置授权边界 |
| Runtime 接线与恢复 ADR 0054 | 持久 admission、检查点续跑、物理派发预算、受限工具补偿 | Builder / distributed_control / distributed_execution / execution_writer 与同一 loop | 显式 Run 恢复完成；自动候选/配置重建/接管见 ADR 0055 | 离线同 Run、最终消息/部分工具/续轮崩溃、重试预算、所有权；真实 PG+Redis 重开和维护互斥 | [第 52 章](../tutorials/52-distributed-runtime-resume.md)、示例 55 | 能证明不重复 prompt/最终推理，解释两种预算与 unknown 工具结果，复现同一 Run 的连续序号 |
| Redis 租约与心跳 ADR 0053 | 协调与 fencing、单调期限、结构化取消和未知结果 | InMemoryLeaseManager / RedisLeaseManager / LeaseHeartbeat / ManualLeaseClock | 独立作用域完成；Runtime 与自动恢复已接线 | 离线超时/取消/清理/零泄漏；真实互斥、强制过期、键丢失与 PG epoch | [第 51 章](../tutorials/51-redis-leases-heartbeat.md)、示例 54 | 能解释清空后双重许可、取消边界与资源责任，证明失租不能返回假成功 |
| PG 执行存储 ADR 0052 | 原子检查点、epoch、完整幂等请求与提交不确定性 | PostgresExecutionStore / execution_mutations / v1 journal codec | 独立存储完成；Redis/心跳见 ADR 0053，Runtime 见 ADR 0054，自动恢复编排见 ADR 0055 | 默认摘要/codec/纯转换；真实并发、历史回执、丢 COMMIT 回复、回滚、维护/steer/预算及升级 | [第 50 章](../tutorials/50-postgres-execution-storage.md)、示例 53 | 能查询不确定提交的原结果，拒绝伪造摘要/旧 epoch，并解释存储原子性不保证工具副作用 exactly-once |
| PostgreSQL 基础存储 ADR 0051 | 乐观版本、行锁、事务、迁移和投影 | 六方法 Store、显式 migration CLI、借用 pool | local 模式完成；执行日志/租约由独立端口提供 | 三种 Store 共享契约；独立池并发、rollback、超时/取消、迁移并发/checksum | [第 49 章](../tutorials/49-postgres-session-store.md)、示例 52 | 能区分 CAS/唯一约束/行锁与执行权，证明失败无半批次并解释迁移版本与事件 schema 的区别 |
| 共享事件 Codec ADR 0050 | 格式契约与 I/O 分离 | storage/_codec.py | JSONL 与请求快照复用，v6 行为不变 | 固定字节、全部载荷、字段错误、既有持久与取消回归 | [第 48 章](../tutorials/48-shared-session-codec.md)、示例 51 | 能列举 content 之外的持久字段并复现严格解码拒绝 |
| Run 执行契约 ADR 0049 | 指令交付与执行终态、检查点、fencing、幂等及预算 | execution_domain / execution_transitions；可持久化计划与 replay | 契约完成；PG/Redis/Runtime 已接线，自动接管见 ADR 0055 | test_execution_contracts：状态矩阵、取消、到期接管、旧许可、去重、预算与损坏日志 | [第 47 章](../tutorials/47-execution-journal-contracts.md)、示例 50 | 能重建普通 prompt Run，解释 delivered 不等于 completed，并指出纯转换不证明 SQL 原子性或副作用 exactly-once |
| MCP 配置（E1 阶段 4） | 纯解析、秘密引用、显式装配与目标授权 | McpCapabilitySettings、SecretResolver、mcp_capability_registration | YAML/稳定 API 完成，复用插件与 owner | 零连接预检、Catalog 双端、Fake 续轮、真实 YAML HTTP、缺 SDK 导入 | [第 38 章](../tutorials/38-mcp-configured-capability.md)、ADR 0039 | 能证明配置不自动授予启动/工具权限，秘密不入 Settings/log |
| MCP HTTP（E1 阶段 3） | 原始接收与解析后预算、HTTP 所有权和凭据边界 | 受限 httpx2 transport、SDK Streamable HTTP | HTTP 已完成；YAML/凭据引用后续 | 字节流停止、401/断流/超限、modern/legacy、无重发和正常关闭 | [第 37 章](../tutorials/37-mcp-sdk-transports.md)、ADR 0038 | 能证明解析前拒绝，并区分 unknown 与资源清理失败 |
| MCP SDK owner/stdio（E1 阶段 2） | 同任务上下文、有界队列、取消隔离、真实进程释放 | OwnedMcpEndpoint、SdkMcpConnector、分页 DTO 边界 | stdio 已实现；HTTP/wire 预算后续 | owner/SDK 脚本测试；显式 modern/legacy、远端取消、断连、Windows 树退出 | [第 37 章](../tutorials/37-mcp-sdk-transports.md)、ADR 0037 | 能证明跨任务关闭不泄漏且失败不重发 |
| MCP Fake 切片（E1 阶段 1） | 发现映射、连接授权、一次调用、结果投影与事务释放 | SDK 无关 DTO/端口、mcp_plugin、McpTool、FakeMcpConnector | 离线端到端完成；真实 SDK/传输、队列和 YAML 后续 | 权限零调用、输入/输出 schema、预算、回滚、取消恢复、并发隔离、JSONL/B5、OTel | [第 36 章](../tutorials/36-mcp-fake-tools.md) | 能追踪发现到 durable 续轮，证明失败不重发且构建失败关闭连接 |
| 通用远端工具接缝（E1 阶段 0） | 校验端口、观察借用、显式身份、未知结果 | SchemaValidator、Subset/JsonSchemaValidator、PluginAPI.event_sink、context run/turn | 通用接缝完成；MCP Fake 发现见阶段 1，真实传输待后续 | 完整 schema、离线引用、审批前顺序、快照、替换、可选依赖、worker 身份、超时/取消 | [第 35 章](../tutorials/35-generic-tool-adapter-seams.md) | 能替换校验器并证明观察和取消不改变安全边界 |
| Middleware 链（B5） | 顺序变换、投影与 durable 结果、两种失败策略 | Middleware、ProviderRequestHook、ToolResultHook、ToolResultContext | standalone/Session/Builder/Profile/Plugin；TruncateToolResults | 排序、深拷贝、失败、超时、取消恢复、插件回滚、OTel 与脱敏 | [第 34 章](../tutorials/34-middleware.md) | 能证明检索不进 replay、截断结果持久化，失败不泄漏原文且不诱导重试 |
| 类型化工具声明（B6） | 签名与 schema 同源、显式组装 | DecoratedTool、tool、ToolError；Optional 列表校验 | 装饰器与可插拔校验器完成；复杂类型推导待后续 | schema 映射、拒绝、返回值、审批、Gate、超时、取消 | [第 33 章](../tutorials/33-tool-decorator.md) | 能从签名推导模型契约并证明普通异常文本不泄漏 |
| 按功能组织模块 | 稳定入口、定义位置和显式依赖 | application、storage、context、observability、tools 目录及 providers/runtime、runtime 规格和句柄 | 应用组装、资源管理与配置归组；工具按职责拆分；迁移后删除原具体模块 | API/根包对象身份、原模块移除与既有行为回归 | 教程路径由后续任务更新 | 能从公开 API 定位新定义，并解释配置、组装、资源关闭、请求与执行的依赖 |
| 配置驱动能力 | 配置定义、运行初始化、显式注册和资源归属 | CapabilitySettings、CapabilityRegistration、不可变 CapabilityCatalog | PluginAPI/PluginHost 承接工具、Hook、Session 插件及 cleanup；Bash 新旧配置统一消费 | src 外适配器、B3/B4 组合、参数校验、冲突、取消、逆序回滚与 fail-closed Bash | [第 32 章](../tutorials/32-configured-capabilities.md)、ADR 0031 | 能从配置定义新工具，验证初始化和关闭轨迹，并说明资源何时移交 Host |
| Provider 配置扩展 | 原始字段、类型化 Settings、凭据解析与资源工厂 | ProviderRegistration.parse_settings、开放 Settings/Config Protocol | 显式不可变 Catalog、内置/外部统一解析、Builder 生命周期 | src 外独立包、凭据优先级、非法配置、运行事件、取消与回滚 | [第 31 章](../tutorials/31-registered-provider-settings.md)、ADR 0030 | 能在下游包注册供应商，通过 YAML 启动并解释每个阶段的数据和资源所有权 |
| Session 规格解析 | caller hints、完整组件选择、controller 固定规格与观察上下文 | SessionOpenRequest、SessionSpec、StaticSessionSpecResolver | Builder resolver/factory、池外解析和锁内冲突检查、深层 metadata 快照与事件传播 | 能力隔离、同 ID 冲突、并发、取消、失败、回滚、驱逐恢复及 metadata 可见性 | [第 30 章](../tutorials/30-session-spec.md)、ADR 0028 | 能按角色选择工具和 Provider，说明能力实例为何必须复用，并验证 metadata 的观察范围 |
| Run 失败分类 | 调用边界、异常链、取消和 run 终态 | Provider、SessionStore 与 runtime 分别分类 | 已覆盖入队后准备、模型流、提交和控制调度失败，事件携带稳定分类 | 原生 Store/Provider 异常、协议、内部错误、取消和 dispatcher 恢复 | [第 13 章](../tutorials/13-safe-event-observation.md#8-run-失败分类) | 能从 live 事件定位故障子系统，并从异常链取得原始诊断 |
| Agent 组装规格 | 默认 factory、解析后配置、资源所有权 | `AgentProfile.build_components()` 与冻结的 `AgentComponents`；`Agent`/`AgentSession`/`AgentRuntime` 只接收组件对象 | 已贯通 Builder → Runtime → Session → Agent | 全字段实际消费、覆盖跳过原 factory、配置验证、旧参数与接线关键字被拒绝、prompt 与初始历史冲突、插件和压缩路径 | [第 25 章](../tutorials/25-application-runtime-assembly.md) | 能独立构造组件对象、解释哪些字段影响模型行为，并用 FakeProvider 证明下游实际使用 |
| 稳定应用入口 | 公开导入面、对象身份与扩展契约 | `pi_agent_py.api` 和显式 `__all__` | 覆盖组装、主要能力端口和配套事件及错误类型 | 导出清单、旧入口对象身份、下游 Provider 和插件端到端测试 | [第 25 章](../tutorials/25-application-runtime-assembly.md) | 能仅从稳定入口导入运行时类型，接入 Provider、Tool、Store 和 EventSink |
| 运行时职责 | 执行循环、Session 生命周期、控制队列与压缩编排 | `runtime/` 四个职责模块和共享存储边界 | Session 显式组装 run，控制模块统一维护队列与 idle，压缩与 loop 经 Hook 衔接 | 旧导入身份、FIFO、失败终态、取消、durable 恢复及自动压缩回归 | [第 25 章](../tutorials/25-application-runtime-assembly.md) | 能定位一次 run 的入队、恢复、请求、提交和终态，并指出每个状态由谁拥有 |
| 消息模型 | 已覆盖 | 已完成文本、tool call、assistant thinking 与 provider-owned opaque state | 待扩展多模态和跨模型 state 转换 | 已完成 runtime/JSONL v6 回放与观察面不泄漏测试 | 第 1、2、23 章 | 能解释为何只提交完整 assistant message，以及 reasoning item 为何必须持久化但不能进入普通日志 |
| Provider 端口 | 已覆盖统一流、请求身份、purpose、attempt 与协议/供应商策略分层 | 已完成 ProviderRequestContext、Chat Completions codec 与通用 SSE framing | DeepSeek、Kimi、GLM、TiMi Responses、compaction 与 resilience 组合层已接入 | 已覆盖 standalone/session/compaction、四供应商 MockTransport、超时与取消 | 第 1、2、18、22、23、24 章 | 能独立写适配器，判断两种 API 只应共享 framing 还是可以共享完整 codec |
| Provider resilience | 已覆盖错误分类、幂等边界、总预算、路由兼容性与逻辑/物理请求身份 | 已完成 RetryPolicy、BackoffStrategy、RoutePolicy、ProviderCandidate 与 attempt trace | 已完成 pre-output retry、full jitter/Retry-After、capability/state-owner fallback；待 circuit breaker、健康/成本加权和 partial reset 协议 | 已覆盖 retry/fallback、partial output fail-closed、认证失败、opaque state、tool capability、预算、取消、脱敏与单次 settled | 第 24 章、ADR 0023 | 能预测每类失败会 retry、fallback 还是 fail，并用 request/attempt trace 证明没有重复提交模型可见状态 |
| 流式事件 | 已覆盖 | 已完成 | 已有 text/thinking/usage/tool call | 已完成 | 第 1、2、3 章 | 能区分 live、capability event 与 durable state |
| OpenAI-compatible Provider 适配 | 已覆盖 Chat Completions 与 Responses | 已完成共享 SSE framing、Chat Completions codec，以及 TiMi typed event/output item codec | retry/fallback 已由上层组合；wire 层待 server-side conversation 与更多停止原因 | 已完成四供应商 MockTransport 回归 | 第 2、3、22、23、24 章 | 能解释 function call、usage、完成事件和 reasoning continuity 在两种 API 中为何不可强行统一为同一 wire codec |
| Provider 配置与凭据 | 已覆盖配置/秘密分离、显式路径、优先级、原子写入和脱敏诊断 | 已完成强类型 YAML spec、override/process env/dotenv 解析及安全 writer | 待 Provider 显式 override schema、外部 secret store、OAuth 与多租户 credential port；CLI 已提供显式 `--config`/`--env-file` 边界 | 已覆盖三 Provider、优先级、无父目录搜索、未知/重复字段、缺失密钥、覆盖保护和 secret-safe repr | 第 21、22、60 章 | 能在 app 边界解析一次配置，证明密钥不进入 YAML、全局环境、诊断或提交历史 |
| Agent Loop | 已覆盖 | 已完成 | 已支持顺序工具循环、会话提交和 next-turn 拦截接缝，待并行 | 已完成 | 第 1、3、4、11 章 | 能画出文本、工具、会话恢复及工具续轮前 Hook 路径 |
| 取消传播 | 已覆盖 | 已完成 | 已传播到 Provider 与工具 | 已完成 | 第 1、3 章 | 能证明工具取消后 run 一定 settled |
| 工具系统 | 已覆盖 schema、上下文快照、审批、声明式副作用 Gate、超时与取消 | 已完成 ToolExecutionContext → ApprovalPolicy → ToolExecutionGate → Tool 管线 | 待身份化 RBAC/ABAC、并行、完整 schema 与 durable approval | 已覆盖成功、拒绝、策略失败关闭、默认 Gate 拒绝、显式 allowlist、参数快照隔离、超时和取消 | 第 3、14 章 | 能实现 validate/approve/gate/execute 管线，并说明 Gate 为何不构成系统隔离 |
| Bash 执行接缝 | 已覆盖 Consumer、request/spec、命令结果与基础设施失败分离 | 已完成 ShellExecutor Definition、BashTool Consumer 与 Fake Provider 示例 | 已完成 SandboxedBashExecutor、workspace 路径规范化、超时封顶、固定 Bash argv、YAML/Builder 组装与 coding Profile；待完整输出 spill 与单次权限升级 | 已覆盖安全 schema、配置验证、resolve/execute、非零退出、超时、每流截断、沙箱事实、partial enforcement、网络副作用声明、取消和 Runtime 工具管线 | 第 26、27、28 章，ADR 0025、0026、0027 | 能从 YAML 追到 Docker argv，并区分命令失败、Provider 失败与 run 取消 |
| Workspace 进程沙箱 | 已覆盖控制面/执行面、fail-closed、精确 argv、workspace mount、enforcement evidence 与清理责任 | 已完成 ProcessSandbox、Docker Provider 和兼容期 SandboxedShellTool | 已接入 ShellExecutor；待文件 read/search/patch 统一端口、单次权限升级及 OS-native/远程 Provider | 已覆盖 argv/命令构造、成功、runtime 失败、每流有界尾部、超时、取消、partial enforcement 拒绝，以及显式 Docker 写入/只读/逃逸集成测试 | 第 20、27 章，ADR 0020、0026 | 能证明 Shell 不回退宿主执行，并解释何时必须隔离整个 Harness |
| 会话与回放 | 已覆盖会话、纯状态转换、日志序号、event/run/turn/provenance、格式版本、控制队列、恢复、分叉、替换事件和未决工具调用 | 已完成共享 transition、schema v6 内存/JSONL 日志、assistant thinking/provider state replay、跨进程恢复、steer/follow-up enqueue/claim/deliver/cancel、尾部未决工具结果修复、fork 与 compaction replay | 待 Store 级多进程锁、durable tool-started 事实和数据库 Provider；CLI 已提供协议级 sidecar 占用保护 | 已覆盖纯函数、仅 v6 解码、非当前格式拒绝、必需字段校验、metadata/control round-trip、恢复、未决工具批次、fork、compaction、损坏日志、I/O、并发冲突、失败与取消 | 第 4、5、6、7、10、15、17、23、60 章 | 能解释 transition 与 Provider 的边界，用 run/turn/provenance 追踪 durable facts，并从日志恢复控制意图和模型上下文 |
| Session 控制面 | 已覆盖 prompt/steer/follow-up/abort、run settled 与 session idle | 已完成 FIFO dispatcher、durable control transition、claim lease、安全边界 steer 和 idle barrier | 待 retry queue、图片输入与 Store 级跨进程锁；CLI sidecar 已提供协议级占用 | 已覆盖 abort、FIFO/reopen follow-up、工具中 steer、idle 拒绝和 durable cancel | 第 16、17、60 章 | 能区分 steer/follow-up/abort，并从日志证明控制意图只投递给目标 run |
| 上下文策略 | 已覆盖 durable history、请求投影、预算和完整 turn 边界 | 已完成 ContextPlan、异步策略、全历史/预算实现、TokenEstimator 和 capability event | 待精确 tokenizer、资源加载和 provider-aware budget | 已覆盖投影隔离、连续后缀、工具 turn 原子性、预算失败、取消与 AgentSession | 第 8、9 章 | 能替换估算器与选择策略，且不修改 durable history 或拆断工具链 |
| 上下文压缩 | 已覆盖临时投影、完整 turn 边界、触发/摘要端口、追加式替换和乐观并发 | 已完成手动/阈值自动 durable compaction、工具续轮前触发、模型/假摘要策略、Provider purpose、JSONL v5 与 replay | 待增量摘要、精确 tokenizer、overflow 恢复和质量 eval 实现 | 已覆盖阈值决策、跳过、选择、模型协议、request context、Store 重启、失败与取消原子性 | 第 10、11、18 章 | 能分离 when/how/persist/replay，并解释为何 Hook 位于 tool result 与下一次请求之间 |
| 插件系统 | 已覆盖 factory/API/host、Session lease、原子注册、顺序、超时、观察/拦截与释放 | 已完成 Tool + NextTurnHook + SessionPlugin request projection/settled observer + cleanup | 待 durable control port、资源发现与安全热重载 | 已覆盖双 Session 隔离、投影不污染 replay、顺序、冲突回滚、超时、取消、活动 lease 卸载保护与逆序释放 | 第 12、19 章 | 能实现插件注册与 Session 实例生命周期，解释请求拦截/后台观察错误语义，并证明关闭不会遗留监听任务或跨 Session 状态 |
| 应用组装与生命周期 | 已覆盖 facade、Builder/Profile、显式 Catalog、资源所有权、Session lease、容量与关闭顺序 | 已完成 AgentRuntime/RuntimeSession、单次 Builder、代码 Profile、owned/borrowed scope 和内存 Session 池 | 已接入配置驱动 Docker Bash 与文本 CLI 参考应用；待多租户 SessionRef 与 Web/SSE | 已覆盖配置驱动 resilience/Bash、复用/持久历史、容量拒绝与驱逐、构造回滚、逆序关闭、取消和幂等关闭 | 第 25、28、60 章，ADR 0024、0027、0061 | 能从 Profile 与显式依赖组装 Runtime，说明每个资源由谁关闭，并证明 transport 不需要拥有 AgentSession |
| Run 订阅、遥测和用量 | 有界背压、定向取消、数据投影、低基数、用量估算 | EventHub、RunHandle、LoggingTelemetrySink、UsageLedger | 可选 OTel span/指标，独立应用管理 SDK；账本保留 Runtime 内的 Session 汇总；错误投影、投递健康与外部关联见[补充设计](design/observability-evolution.md)，尚未实现 | FakeProvider 并发隔离、慢订阅、关闭/取消、失败计量；内存 span exporter 与指标读取 | [第 29 章](../tutorials/29-run-observation.md)、ADR 0029 | 能独立消费 run 与结果，验证日志不含正文，并说明 session 用量何时不完整 |
| 安全事件观察 | 已覆盖观察/拦截分离、失败隔离、数据最小化、统一 envelope、span、背压与生命周期 | 已完成 versioned AgentEventEnvelope、固定 JSON record、Isolated/Redacting/Buffered EventSink、model/tool/compaction/Hook span 及 durable event link | 待审计型 durable sink 与跨线程压力测试 | 已覆盖 envelope 校验/序列化、Agent/Session/Plugin 隔离、started/terminal 配对、duration、durable identity join、脱敏不变性、顺序投递、下游失败与关闭后丢弃 | 第 13 章、ADR 0021 | 能从 envelope 还原一次 run 的模型/工具/压缩/Hook 时间线，并解释 observer span 为何仍不能承担恢复事实 |
| 评测 | 已完成 compaction 的结构、probe QA、模型裁判和 trace 分层方案 | 待实现离线 eval case 与 deterministic grader | 待数据集、真实模型 judge、持续评测与报告版本化 | 当前只有 runtime 契约测试 | `docs/compaction-evaluation.md` | 能用版本化数据比较摘要 prompt/模型/策略，并让 judge 与人工标签校准 |


## 工具默认值契约补充

| 知识点 | 理论 | 最小实现 / 完整实现 | 测试 | 教程 | 掌握标准 |
|---|---|---|---|---|---|
| Python 工具默认值校验与隔离 | 类型注解不自动验证默认值，可变默认对象会复用 | tools/decorator.py：定义期 schema 校验、私有快照、逐调用深拷贝与转换 | test_tool_decorator：错误默认值、嵌套隔离、并发、失败、取消 | 第 33 章 / 示例 34 / ADR 0034 | 能解释省略与显式值、schema 标注与执行快照、adapter 与原函数调用的区别 |


## 工具定义快照补充

| 知识点 | 理论 | 最小实现 / 完整实现 | 测试 | 教程 | 掌握标准 |
|---|---|---|---|---|---|
| 工具契约隔离与运行时绑定 | frozen 外壳不能冻结嵌套 JSON，多次读取定义可能漂移 | domain.ToolDefinition + runtime.loop 私有 Tool 绑定 | test_tool_definition_snapshots：嵌套隔离、定义替换、Provider、审批/Gate/超时、重名、取消 | 第三章 / 示例 41 / ADR 0040 | 能证明模型与执行使用同一契约，并解释新 Agent 生效及活资源不复制 |


## Workspace 文件读取补充

| 知识点 | 理论 | 最小实现 / 完整实现 | 测试 | 教程 | 掌握标准 |
|---|---|---|---|---|---|
| WorkspaceFiles 与 read | 路径边界、no-follow、有限读取、UTF-8 完整行分页、版本和借用生命周期 | 领域 DTO + WorkspaceFiles + tools/workspace/ 下的 ReadTool/沙箱后端；内存替身共用投影 | test_workspace_read：字节/行预算、EOF、编码、Gate/审批、取消、POSIX/Docker 集成 | 第 39 章 / 示例 42 / ADR 0041 | 能替换 backend，解释只读挂载与路径检查、页截断与完整文件版本；write/edit 与查询见第 40 章 |


## Workspace 修改与查询补充

| 知识点 | 理论 | 最小实现 / 完整实现 | 测试 | 教程 | 掌握标准 |
|---|---|---|---|---|---|
| write/edit | 版本冲突、精确唯一匹配、原子发布与未知结果 | DTO + 可选 WorkspaceMutations + 工具/双 backend；stdin、实例锁、受控临时清理 | test_workspace_tools/test_sandbox，显式 Docker 故障注入 | 第 40 章 / 示例 43 / ADR 0042 | 能区分取消、提交成功但结果丢失、重放与重试；不把实例锁当作跨进程事务 |
| ls/find/grep | 可替换读取、glob、字面量匹配、有限扫描与结果 | WorkspaceQueries + QueryLimits + 专用工具，共用规则 | 结果/扫描/深度/字节/行长、链接与文件类型 | 第 40 章 / 示例 43 / ADR 0042 | 能解释 incomplete/skipped，不把有限结果当作全量扫描；regex/.gitignore 待后续 |


## 契约归属与架构护栏（ADR 0043）

| 知识点 | 理论 | 最小实现 | 完整实现 | 测试 | 教程 | 掌握标准 |
|---|---|---|---|---|---|---|
| 契约与静态依赖 | 接口拥有输入/输出，类型依赖也是维护依赖 | ports 的模型策略契约；runtime/session_spec 的 resolver | AST 解析绝对/相对/类型分支/局部导入，精确默认实现例外；扩展四个 mypy 模块 | test_architecture、test_port_contracts，模型/会话/API 回归 | 第 41 章、ADR 0043，示例 23/31 | 能解释 ProviderCandidate 为何不进 domain；违规导入会失败；旧模块属性消失且执行与取消语义不变 |

## 模型请求持久化与离线还原

| 知识点 | 理论 | 最小实现 / 完整实现 | 测试 | 教程 | 掌握标准 |
|---|---|---|---|---|---|
| 模型请求快照 | 长期会话历史与单次实际输入分别保存；提交成功后发送；prepared 不代表 delivered | ModelRequestStore、RecordingModelProvider、内存/文件实现，独立 v1 请求记录与明确 message codec v6 | RAG/工具续轮、完整消息与定义、重试尝试、失败与取消、并发排他、损坏/预算、两个独立进程恢复 | 第 42 章、示例 44、ADR 0044 | 删除检索源并结束记录进程后，能仅凭快照重建标准 Provider 输入；解释显式设置、HTTP 请求和模型输出可复现性的区别 |


## 静态系统提示词

| 知识点 | 理论 | 最小实现 / 完整实现 | 测试 | 教程 | 掌握标准 |
|---|---|---|---|---|---|
| 提示词与工具规则 | 产品文案与运行机制分离；最终工具决定规则 | SystemPromptSpec、工具贡献、纯渲染、Builder 覆盖和 durable 复用 | test_system_prompts、SessionSpec、API、快照 v1/v2 | 第 43 章、示例 45、ADR 0045 | 能解释插件时序、无角色默认、恢复不迁移，以及 FakeProvider 的验证边界 |


## 结构化压缩模板

| 知识点 | 理论 | 最小实现 / 完整实现 | 测试 | 教程 | 掌握标准 |
|---|---|---|---|---|---|
| 任务恢复摘要 | 分开事实、计划、验证证据和未知结果 | 既有 ModelCompactionStrategy 的八章节模板与自定义替换 | test_compaction、test_system_prompts、Session 失败/取消回归 | 第 44 章、示例 46、ADR 0046 | 能追踪摘要请求到 durable checkpoint，解释无工具边界与提示词要求，以及 FakeProvider 无法证明语义质量 |


## 代码任务端到端评测

| 理论 | 最小实现 | 完整实现边界 | 测试 | 教程与掌握标准 |
|---|---|---|---|---|
| 模型+工具+Harness 的组合评测；执行完成不等于修复成功 | CodingTask、TaskEnvironment、Docker Provider、正式 Runtime Consumer、CLI 和输入/轨迹/预测证据 | 单题适配已实现；真实任务分数待固定环境与模型实测，多题汇总/持续评测待实现 | FakeProvider、固定 revision、gold 隔离、持久环境、非零退出、失败、取消、截断；显式进程集成 | 第 45 章 / 示例 47 / ADR 0047；能解释 F2P/P2P、gold baseline 和固定分母，依据 trace 定位失败 |


Windows 判分传输补充：已实现 eval.sh/patch.diff 的 UTF-8/LF 写入与作用域恢复回归；开发题 marshmallow-1359 的官方参考补丁 resolved=true、77 tests passed。仅证明环境有效，真实 Agent 成绩仍待运行。


## 串行评测与续跑契约（ADR 0048）

| 理论 | 实现 | 测试 | 教程与掌握标准 |
|---|---|---|---|
| 每次派发限流、逻辑请求与物理尝试、按题续跑 | BudgetConfig、SharedRequestLimiter、run_task、run_batch、OfficialGrader | test_evaluation.py 覆盖重试、取消、累计用量及判分数据变更 | 第 46 章 / 示例 48，能解释何时跳过、重新执行或拒绝续跑 |

上文“多题汇总待实现”由本切片补齐串行范围；并行、分布式租约、token 硬限额和持续评测平台仍未实现。

2026-11-23 已运行固定三题 dev-smoke-001：两题调用模型（一个空补丁、一个官方 76 通过 / 1 失败），一题 gold control 因旧式 setup 与镜像 pytest 不兼容被拦截，固定分母 0/3。已验证正式 summarize 和结束后的 batch --resume 不新增请求或判分；本批未触发真实 API 重试或运行中断，二者仍由确定性测试覆盖。题目、模型参数、版本、镜像身份、诊断和证据读取见第 46 章。

pydicom 兼容环境已独立验证：固定 pytest 7.4.4 的镜像让旧 hooks 探针通过，官方参考补丁 41 项全过；未修复对照的 P2P 38 项全过、F2P 3 项仍失败。准备脚本固定解题/判分一致的 image ID，并保留原始输入；掌握标准是能用两个对照区分环境故障和功能缺陷。见 evaluation/images/pydicom-1139-pytest7 与第 46 章补充。

| 工作流知识点 | 实现与证据 | 掌握标准 |
|---|---|---|
| 预算反馈、可靠编辑、回归断言 | workflow.py / Middleware / read-edit-verify；test_evaluation_workflow、示例 49、真实 Docker 语法拒绝与红绿对照 | 能解释请求投影与 durable history、剩余额度与限流墙钟、脚本执行成功与补丁正确的差异；能复现 stale/语法/取消路径和验证后的补丁失效 |

2.7 新组合已固定原两题实测：24/31 次逻辑请求，官方 25/77 项测试全过，2/2 resolved；第二题最后请求三次限流，仍记录 runtime_error。自建断言分别执行 5/26 个且红绿证据绑定最终补丁。实测后补齐 workdir 与修改位置回显的接口回归；结果边界、用量和证据见第 46 章，不能从单次双因素变更推导独立因果或全量分数。

## 文本 CLI 参考应用（ADR 0061）

| 理论 | 最小实现 | 完整实现 | 测试 | 教程与掌握标准 |
|---|---|---|---|---|
| 下游应用接线、终端输入所有权、进程级占用、即时审批边界 | `cli/entrypoint.py` 的 argparse/退出码、`assembly.py` 的显式组装与回滚、`console.py` 的 `LineReader`/渲染 | 可安装 `pi-agent-py` 的 check/chat/run；JSONL 每会话独立文件与 sidecar 锁；有界 RunHandle 事件流；`prompt_toolkit` 可选 extra 与 SIGINT 路由；`ConsoleApprovalPolicy` | test_cli（help/check/两轮/run 输出/工具/失败/事件丢失/重开/损坏日志/配置 capability Gate/取消/EOF）；test_cli_console（脱敏、渲染、审批状态机）；test_cli_sessions（ID/路径/锁/子进程竞争） | [第 60 章](../tutorials/60-agent-cli.md)、示例 62、ADR 0061；能说明 CLI 为何不提交 durable 消息、sidecar 锁不等于 JSONL 多写者安全、`boundary_turn` 不能承载持久审批，以及后续 durable 审批必须复用执行检查点与恢复 Worker |

## 离线轨迹对齐与 Time-Travel 检视器（ADR 0062）

| 理论 | 最小实现 | 完整实现 | 测试 | 教程与掌握标准 |
|---|---|---|---|---|
| 持久历史与单次请求投影分离、KV 前缀稳定性、遗忘重读 vs 修改后核验、不可信文本离线渲染安全 | `observability/events.py::deserialize_agent_event`、`storage` 只读 `list_session_ids`、`observability/inspection.py` 纯函数对齐与 `TrajectoryDiagnostics` | `application/inspection.py` 多拓扑只读加载（显式文件、CLI 会话、单段/多段 `segments/segment-*` 评测目录）、防 XSS 零外联 CSP 单文件 HTML 渲染、`pi-agent-py inspect` CLI 与 `pi_agent_py.api` 导出 | `test_trajectory_inspection`（乱序请求、重试、悬空取消请求、头/尾注入前缀保留率、编辑后重读 vs 裁剪后重读、脱敏指标不变性）；`test_application_inspection`（多段合并、`</script>` 防注入与 JSON 无损还原）；`test_cli_inspect` | [第 61 章](../tutorials/61-trajectory-inspection.md)、示例 63、ADR 0062；能从离线产物定位 KV Cache 击穿位置与原因，区分合法核验重读与裁剪遗忘重读，并证明不可信任务代码在 HTML 报告中无法触发脚本注入或外联请求 |

## 观测遮蔽与前缀稳定（Slice 2A）

| 理论 | 实现 | 测试 | 教程与掌握标准 |
|---|---|---|---|
| 工具历史增长与请求前缀缓存冲突；遮蔽旧观测而不删除规范历史 | `context/observation_masking.py::ObservationMaskingContextStrategy`：仅改写模型投影，保留最近轮次、按 `min_content_chars`/`stride` 遮蔽旧工具输出，规范会话不变 | `test_observation_masking` 覆盖边界参数、最近轮保护、前缀稳定性与 FakeProvider 端到端；`test_context_strategy` 回归 | 第 62 章、示例 64、ADR 0063；能说明为何投影可丢内容而 durable 历史不能丢，并用请求快照比较前缀保留率 |

## 受控消融变体、公平计费与臂对比（ADR 0063）

| 理论 | 实现 | 测试 | 教程与掌握标准 |
|---|---|---|---|
| 一次只改一个请求投影杠杆；实验身份与恢复隔离；摘要请求必须计入成本；失败归因与臂间可比性 | `application/evaluation/ablation.py`（五预设、严格 JSON、条件 identity、`CompactionBilling`）、`taxonomy.py` 固定优先级分类、`compare.py` 只读臂汇总与差值、`cli.py compare` | `test_evaluation_ablation`（预设经 run_task/run_case/run_batch、legacy identity 不变、跨变体续跑拒绝、摘要 150/15/165 token 与 `purpose="compaction"`）；`test_evaluation_compare`（分类优先级、gained/lost、category 转移、harness-valid 分母、identity/题目集合/篡改拒绝、CLI 打印与落盘一致）；`test_evaluation_workflow` 回归尾部反馈 | [第 62 章](../tutorials/62-controlled-ablation.md)、示例 64、ADR 0063；能解释 g0→g1 与 g2–g4→g1 的隔离假设，证明摘要调用不隐形免费，区分固定分母与 harness-valid 诊断分母，并在 identity 不一致时拒绝比较 |

## 缓存感知上下文工程与双口径计费（ADR 0064）

| 理论 | 实现 | 测试 | 教程与掌握标准 |
|---|---|---|---|
| KV 前缀缓存严格前缀绑定；头部易变注入导致 96%+ 重算；保守预算护栏与缓存感知真实成本分离；前缀破坏重算 token 归因；缓存折扣下观测掩码收益反转 | 移除 `after_system`（`workflow.py` / `d_trial.py` / `runner.py` / `ablation.py` 默认 `late_only_tail`）；`observability/usage.py::ModelPrice.estimate_dual()`；`observability/inspection.py::TrajectoryDiagnostics` 新增重算 token 与双口径成本；`context/observation_masking.py::CacheEconomicsPolicy` & `evaluate_fold_economics()`；`ablation.py` 新增 `g5_mask_stride_1` / `g6_cache_aware_masking` | `test_evaluation_workflow`、`test_evaluation_ablation`、`test_evaluation_d_trial`、`test_observation_masking`、`test_trajectory_inspection`、`test_evaluation_compare`、`test_swebench_ops_recipe`、`test_architecture` | [第 63 章](../tutorials/63-cache-aware-context-engineering.md)、示例 65、ADR 0064；能解释为何 `messages[1]` 一个易变字段会击穿整段历史缓存、为何必须同时保留保守护栏与缓存真实口径，并能用离线示例复现 1×/10×/50× 折扣下的掩码成本反转与自适应阈值 |

## Programmatic Tool Calling（PTC）只读脚本编排（ADR 0065）

| 理论 | 实现 | 测试 | 教程与掌握标准 |
|---|---|---|---|
| 上游上下文降噪：在沙箱脚本内批量检索、过滤与聚合，只把精简结论回传主上下文，同时压低步数与输入 token；状态感知分段压缩与缓存门控 | `tools/ptc.py`（`PtcLimits`、`PtcExecutor` 协议、`validate_ptc_script` AST 护栏、`PtcScriptTool`、三类 Executor）；`ablation.py` / `runner.py` 接入 `g_ptc_read_batch`；`context/segment_compaction.py`（`extract_working_state`、`SegmentCompactionStrategy`、`CacheAwareCompactionPolicy`） | `test_ptc`、`test_segment_compaction`、`test_compaction`、`test_evaluation_ablation`、`test_architecture` | [第 64 章](../tutorials/64-programmatic-tool-calling.md)、示例 66/67、ADR 0065；能说明 PTC 相对事后观测掩码的上游优势、只读沙箱主边界与 AST 纵深防御的分工，以及分段压缩为何要确定性保留工作集并受缓存经济学门控 |

## 离线停滞检测与架构级熔断（ADR 0066）

| 理论 | 实现 | 测试 | 教程与掌握标准 |
|---|---|---|---|
| 检测与拦截分离；基于 durable log 确定性识别重复动作、零进展报错与编辑震荡；尾部换路提示升级为架构级熔断且不破坏 KV 前缀 | `observability/stall_detection.py`（`StallDetectionConfig`、`detect_stall_from_messages`、`detect_stall_from_events`、`StallCircuitBreakerHook`） | `test_stall_detection`（三类停滞、健康轨迹零误报、durable 回放、提示注入→硬熔断升级）；`test_architecture` | [第 65 章](../tutorials/65-stall-detection-and-offline-replay.md)、示例 68、ADR 0066；能零成本离线回放历史轨迹测检测器 P/R，并解释为何停滞治理必须通过架构层熔断而非只靠改 Prompt |

## Fresh-Context 独立验证与 Default-FAIL 契约（ADR 0067）

| 理论 | 实现 | 测试 | 教程与掌握标准 |
|---|---|---|---|
| 对抗提前交卷与自我评分偏差；默认失败（fail-closed）；干净上下文只读独立验证 + 确定性补丁卫生检查 + 有界返工；子 Agent 产物落盘隔离 | `application/verification.py`（`check_patch_review_ready`、`parse_verifier_verdict`、`FreshContextVerifier`、`run_with_fresh_verifier`）；`application/subagents.py`（`ArtifactHandoffPolicy`、`SubagentArtifactStore`、`ReadSubagentArtifactTool`） | `test_fresh_verifier`、`test_subagent_artifacts`、`test_subagents`、`test_architecture` | [第 66 章](../tutorials/66-fresh-context-verification.md)、示例 69/70、ADR 0067；能说明为何独立验证器必须隔离父对话历史、确定性卫生检查为何要覆盖模型自评，以及产物落盘如何阻断子 Agent 原始探索报告污染主上下文 |

## 跨域基座验证与可审计解决证据链（ADR 0068）

| 理论 | 实现 | 测试 | 教程与掌握标准 |
|---|---|---|---|
| 严格经公开 API 迁移非编码业务域；确定性 DB 终态哈希判分（`reward_basis=["DB"]`）；幽灵解决计量治理；`pass^k` 与独立验证协调开销权衡 | `evaluation/domains/tau2_retail/domain_env.py`（`RetailDatabase`、`RecordingApprovalPolicy`、`build_retail_tools`）与 `harness.py`（`ResolutionEvidenceBundle`、`run_retail_ticket`、`compare_retail_arms`） | `test_tau2_domain_adapter`（AST 公开 API 导入守卫、幽灵解决检出、可审计证据链对账、`t0` vs `t1` 与 `pass^k`） | [第 67 章](../tutorials/67-domain-portability-and-auditable-outcomes.md)、示例 71、ADR 0068；能证明不改核心代码即可接入带副作用业务域，用 durable log 量化幽灵解决率，并权衡验证器增益与协调开销 |
| 原生输出契约与语义校验 | StructuredOutputSpec、QianwenProvider | test_qianwen_provider、test_model_request_recording、test_tau2_verifier | [第 68 章](../tutorials/68-native-structured-output.md)，能从请求快照解释模式和失败阶段 |
