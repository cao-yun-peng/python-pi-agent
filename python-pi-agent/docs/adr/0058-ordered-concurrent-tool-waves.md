# ADR 0058 副作用感知并发工具波次

## 状态

Accepted，2026-11-24。增量替代 ADR 0002 的纯串行执行决定；默认并发度 1 的行为继续有效。

## 背景

连续只读工具的 I/O 可以重叠，但将全部 read 提前会破坏同一批次的读写因果。Phase 1 还要求工具结果通过同一 fenced writer 原子更新消息和 checkpoint，恢复时补 unknown，不能把工具完成事件当成持久事实。Phase 4 需要可切换的串行基线。

## 决定

- Components/Profile 新增正整数 `max_concurrent_tool_calls=1`，Builder 显式覆盖；SessionSpec 按值比较。默认逐调用校验、审批、执行、变换、提交的时序不变。
- N>1 按声明顺序预检并串行审批，预检错误暂存且不经过结果 Hook。连续 none/read 构成只读波次；write/external、未知副作用和预检失败条目构成单条边界。
- `runtime/tool_scheduler.py` 只管理批次局部任务、许可和波次。TaskGroup 拥有 worker，Semaphore 同时覆盖执行与结果 Middleware。原 Tool/Gate/Hook 由调用方拥有，不增加全局状态或资源 owner。
- 父协程在 TaskGroup 内按原调用位置 await 并提交，保留已就绪前缀，不等整波才落盘。所有提交仍经过 `_commit_tool_result` 与原 wiring；提交失败取消并等待在途任务，不派发后续屏障。
- 普通工具与 Hook 错误沿用既有 ToolOutput 语义；子任务取消通过内部信号触发组级清理。异常组在调度边界归一化，SessionConflict/StorageError 保留原类型及聚合诊断链，避免可恢复故障变成终态 InternalError。
- 租约检查在预检、创建任务、获得许可、工具执行及提交前生效。持久写权最终仍由 PG fencing 裁决；所有任务退出后才能释放资源。
- 不修改日志格式、存储协议或恢复算法。缺失结果一律走现有 unknown 补偿；声明只读不授权自动重放。

## 备选方案

全部工具并发会破坏副作用因果；按副作用全局排序会改变原调用含义；worker 各自提交会产生完成顺序历史。对整波 gather 后再提交虽然简单，但扩大崩溃时丢失真实结果的窗口。仅设置 Semaphore(1) 而仍做全批预检会改变默认审批时序，不能作为兼容模式。

路径锁需要额外定义规范化路径、符号链接、跨路径工具和外部效果冲突，本阶段保持写工具独占。持久化 in-flight 工具任务和自动重试会改变 unknown 恢复契约，另行设计。

## 后果

同波 capability 事件和结果 Hook 可以交错，durable 结果仍保序。Tool、自定义 Gate 与 Hook 实例必须可重入；有顺序依赖的审批继续选择 1。单波任务及未提交输出内存与批次大小相关，Semaphore 只限制活跃执行数。

恢复配置由应用显式注册，应用必须把并发度纳入 recovery_spec_ref/hash 的版本定义及重建工厂；框架没有自动 Components 哈希。默认 Gate 仍只允许 none，增加并发度不会授权 read/write/external。

Phase 4 可直接用 1 vs N 进行组装对照。本阶段不提供 P95 性能结论；既有工具 spans 及正式批次入口用于后续采样，Worker 并发与工具并发必须分别记录。

## 验证方式

`test_tool_scheduler` 验证保序波次、Semaphore、串行时序、审批预检、只提交前缀、共享实例/Hook 快照、业务失败隔离、父/子取消、租约错误和提交失败。Components、SessionSpec 和 Builder 测试验证配置传递。

`test_distributed_runtime` 验证部分提交、回包丢失及心跳失租后的 unknown 恢复；`test_recovery_worker::test_concurrent_prefix_is_taken_over_without_reexecuting_any_tool` 验证自动接管。`test_postgres_runtime::test_concurrent_tool_prefix_survives_real_commit_interruption` 使用实际 PG 事务及 Redis 租约验证中断前缀与同 Run 的请求预算。

运行[示例 58](../../examples/58_concurrent_tools.py)的 1、3、3 加 abort 三种模式；教程见[第 55 章](../../tutorials/55-concurrent-tool-waves.md)。完整测试矩阵与 Phase 4 计时边界见[开发规格](../design/phase-3a-concurrent-tool-scheduling.md)。

本地验收（2026-11-24，Windows/Python 3.12）：180 项聚焦离线测试全部通过；专用 Compose 的 PostgreSQL 16/Redis 7 环境中，8 项 Runtime 契约及 2 项旧 epoch/并发执行存储契约通过。示例三种模式、目标 Ruff、78 模块 strict mypy、文档相对文件链接与 git diff --check 通过。无付费模型调用；没有进行 Phase 4 性能测量或声称本地覆盖 CI 多版本矩阵。
