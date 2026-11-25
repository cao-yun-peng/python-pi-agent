# 第 55 章 副作用感知并发工具波次

工具调度发生在 assistant 的完整 tool_calls 已提交之后、下一轮模型请求之前。连续只读调用可以重叠等待 I/O，但写入前后的读取必须保持因果，工具结果还必须逐条进入原有持久提交链。

本章先阅读 `runtime/loop.py::_execute_tool_calls` 和 `runtime/tool_execution.py::ToolCallExecutor.prepare/execute`，再阅读 `runtime/tool_scheduler.py`，最后沿循环的 `_commit_tool_result` 到 `execution_writer.py::commit` 追踪一条结果。执行器不持有 writer，run/turn 身份与 ExecutionScope 显式传入，默认串行模式仍逐调用准备、执行和提交。教学示例只组装正式包，没有另一套调度实现。

先看 `tests/test_tool_execution.py`：无需创建 Agent、Provider 或 Store 即可证明 Gate 拒绝时工具未执行、零超时会完成取消清理并返回 unknown、失租传播原异常；批次因果和提交顺序继续由 `test_tool_scheduler.py` 验证。循环与执行器共用 `_emit_agent_event`，事件身份仍由各自调用处提供。

## 1 先运行串行基线

从仓库根目录执行，使用已安装本项目的虚拟环境：

```powershell
.\.venv\Scripts\python.exe python-pi-agent/examples/58_concurrent_tools.py --concurrency 1
.\.venv\Scripts\python.exe python-pi-agent/examples/58_concurrent_tools.py --concurrency 3
.\.venv\Scripts\python.exe python-pi-agent/examples/58_concurrent_tools.py --concurrency 3 --abort
```

示例工具只读写内存字符串，模型使用 FakeProvider。输入固定为 `read-a, read-b, write-a, read-after`，初值 old。N>1 时 read-a 等待 read-b 的事件，因此无需 sleep 就能稳定展示 read-b 先完成。

并发模式应观察到以下轨迹：

```text
start read-a
start read-b
finish read-b=old
finish read-a=old
write state=new
start read-after
finish read-after=new
```

最终提交仍是 `read-a=old, read-b=old, write-a=written, read-after=new`。事件中两个 read 的 execution span 重叠，而写调用只能在前两条结果提交后启动。ID 只是键；提交依赖数组位置，不能把 ID 排序。

## 2 配置改变哪些语义

使用 `AgentComponents.max_concurrent_tool_calls`、`AgentProfile.max_concurrent_tool_calls` 或 Builder 的 `with_max_concurrent_tool_calls()`。三者默认都是 1，Builder 显式值覆盖 Profile，配置只接受正整数且拒绝 bool。

1 保留逐调用的“校验 → 审批 → 执行 → transform → 提交”，并非先批量审批再用一个许可运行。N>1 先顺序预检整个批次，审批也顺序进行，再开始执行。因此依赖前序工具结果的审批策略应继续选择 1。

缺失工具、无效参数和审批拒绝在预检中生成错误输出，但不能立即越过前面的慢调用落盘。它们不调用 Tool 和结果 Middleware，并在原位置作为无需执行的边界提交。工具未获得授权时，提高 N 不会绕过默认 Gate。

## 3 为什么按波次切分

```text
[read A, read B] -> [write A] -> [read A] -> [external X]
     并发             独占        新波次          独占
```

只并发可信声明为 none/read 的连续工具。write、external 和未知声明保守独占；本阶段不做路径锁。不能把最后一个 read A 移到 write A 前面，否则它得到旧值。

一次只读波次用 TaskGroup 管理所有子任务，用 Semaphore 限制同时执行的 `ToolCallExecutor.execute`（`_run_tool + transform`）。同一个 Tool 实例及 Hook 实例可被多个调用共享，实现必须可重入。超时仍从实际 Tool 执行开始，不含等待许可；Hook 超时另行控制。

父协程按声明顺序等待 task 并调用原 committer。A 已就绪即可提交，不必等后面的 B；B 提前完成则在内存等待 A。整波全部提交成功才进入后续屏障。Semaphore 不限制等待输出的总内存，大批次仍有与调用数成正比的开销。

## 4 两类错误为何不能混在一起

工具普通异常、timeout、Gate 拒绝和结果 Hook 普通失败都会变成模型可见错误输出，其他只读调用继续。Hook 仍不能把失败工具改写成成功；结果处理失败沿用安全 unknown 文案。

用户 abort、worker 自身取消、失租或存储错误会中止批次。TaskGroup 对单个子任务取消不会自动失败，所以 worker 用内部信号触发整波退出，并在组外恢复取消语义。TaskGroup 还会组合异常；若直接把失租异常组交给 Agent.run，它可能被当成普通内部失败。因此调度边界保留 SessionConflict/StorageError 原类型，并将聚合异常作为诊断链。

许可获得后和实际派发前都检查租约，避免排队调用在失租后启动。提交前再检查一次，PG epoch 继续裁决最终写权。取消必须协作传播，所有子任务清理完后才能关闭工具连接与租约资源。

## 5 中断后的事实来源

`--abort` 在写入之后的 read-after 内阻塞，取消后不会生成它的真实结果。接着运行新 prompt，正式 Session 恢复逻辑先为未决尾部补 unknown，前三个真实结果保持不变。示例打印完整输出，只有 read-after 为错误恢复结果。

分布式路径使用同一个 committer 入口：`CommitToolResults` 和 `AppendExecutionMessages` 原子提交。如果 read-b 已完成但尚未提交就崩溃，恢复仍只能把它看作缺失，不能依赖 live span 猜测结果，更不能自动重跑。PG fencing 保护日志写入，不撤销文件或远端效果。

自动接管继续按应用注册的 recovery_spec_ref/hash 重建配置；应用需把 N 纳入自己的规格版本，不能在恢复工厂静默使用不同默认值。不会因为声明 read 就自动启用 replay_safe。

## 6 验证与练习

确定性测试见 `tests/test_tool_scheduler.py`：用 Event 控制完成顺序，用计数器确认峰值，用 durable 消息验证提交，用 TaskGroup 退出后无命名任务验证清理。零 timeout 沿用正式工具路径，不用真实等待模拟超时。

1. 将 read-b 的释放移到父协程，确认它先完成仍不能先落盘；然后让 read-a 先完成，确认它可在 read-b 阻塞时提交。
2. 把一个工具改成 external，解释它为何不能重叠；把一个工具替换为缺失名称，确认错误提交位置与 Hook 计数。
3. 对照分布式测试注入第一条结果提交后的中断，核验 checkpoint 只剩后缀，resume 和 RecoveryWorker 都不重跑工具。
4. 阅读[Phase 4 测量口径](../docs/design/phase-3a-concurrent-tool-scheduling.md#10-事件与-phase-4-测量接口)，解释为何总耗时、工具 span、排队耗时和恢复耗时必须分别统计。

掌握标准：能从源码和一次轨迹证明执行可乱序、提交保序、写前后因果成立，并说明任务完成与 durable 事实的区别。1 vs N 是压测入口；本示例的事件同步用于证明机制，不是性能样本，不能据此报告 P95 加速倍数。

本切片属于 Python runtime 演进，沿用已有 Pi 小核心/Session 概念映射与 DeepSeek Harness 的显式能力接缝及可回放证据；未新增上游同名 API 等价承诺。主动省略路径锁、外部效果去重、持久任务队列、自动重试和生产压测设施。设计取舍见 [ADR 0058](../docs/adr/0058-ordered-concurrent-tool-waves.md)。
