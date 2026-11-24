# 第 58 章：把工具挂起变成模型可以处理的反馈

## 问题与生命周期

模型发起工具调用后，要等工具结果才能继续推理。脚本死循环、锁等待和测试挂起都可能阻止这一步。周期性显示“仍在运行”只帮助观察；执行期限必须结束调用、完成清理、返回明确结果，模型才有机会调整。

一次局部验证失败也不应该带走正在编辑的代码。正式实现继续使用原 ShellExecutor、ToolOutput、ModelProvider 和 Agent loop，将进程监督、临时环境与派发检查放在评测应用。

## 最小可运行轨迹

从仓库根目录运行，无密钥、无网络、无真实等待：

```powershell
.\.venv\Scripts\python.exe python-pi-agent/examples/61_evaluation_timeout_recovery.py --output .tmp/evaluation/recovery-demo
```

FakeProvider 依次驱动四轮：创建文件的命令超时 → 验证脚本超时 → 收到反馈后使用修订脚本 → 正常结束。底层进程使用内存替身，正式 Runtime、工具、消息持久化、补丁记录和验证编排都来自包。

查看 session.jsonl 中的工具消息以及 requests 中下一次实际模型输入。verify 的结果包含：

```json
{"status":"timeout","phase":"candidate","timed_out":true,"accepted":false,"cleanup_status":"completed","workspace_status":"available"}
```

实际记录还包含执行期限、补丁指纹和输出尾部。最终 verification 的 current_patch_verified=true，证明之前的超时没有销毁工作区，且后续成功绑定到相同补丁。示例不会调用官方 grader，不代表 SWE 成绩。

## 命令超时：先监督，再决定是否保留环境

Docker adapter 使用 --init 回收孤儿进程，并在容器内启动 Python 监督器，由它启动 Bash 的独立进程组。期限覆盖 shell/conda 启动；到期 TERM、必要时 KILL，处理管道并保留每路 64 KiB 尾部。结果通过独立 JSON 包装返回，子命令的输出不能冒充监督器状态。

确认监督器结束时，ShellRunResult.timed_out=true；Bash 输出提醒“命令未完成，副作用可能部分发生，先检查再决定是否重试”。退出码、信号与 timeout 分别保留。监督器、传输、清理或输出协议失败时关闭自有容器，禁止把未知状态当成可用工作区。

这不是对抗性进程容器。故意脱离进程组的后台程序不在保证范围内，enforcement 仍为 partial；取消整个任务采用销毁其自有容器的兜底，且等待清理。

## 验证隔离：工作区只提供补丁

AssertionVerifier 在执行前导出补丁，依次创建两个相同镜像的临时环境：原始版本直接运行断言；候选版本恢复补丁后运行相同断言。它从不在工作容器执行验证脚本。每次执行拥有自己的 deadline，EvaluationPolicy.verification_timeout_seconds 默认 60 秒，整题仍受 timeout_seconds 约束。

Python helper 根据容器内监督器传入的实际期限尽力提前输出 faulthandler 堆栈；极短期限、启动失败或其他语言不保证有堆栈，输出尾部和稳定状态仍保留。工具只报告事实，不识别对象环、锁或具体业务算法。

临时环境在正常结束、失败和取消后关闭；重复取消也不能使清理脱离调用生命周期。只有原始版本失败、候选通过、断言实际执行、候选源码未被脚本改写且工作区补丁未变化，才接受验证。修改补丁会使之前的结果失效。

副本只恢复代码 diff。临时安装的依赖、缓存和其他未进入补丁的环境状态不会转移，应通过固定镜像提供依赖。

## 环境丢失：停止请求与保全证据

ManagedTaskEnvironment 在工具命令前后原子保存 last-known.patch.diff。并发只读工具共用一个实例，Git 补丁导出需要串行化，实际读取命令仍可并发。

当环境不可用、监督器无法确认清理或验证清理失败，WorkspaceProvider 在后续实际模型 I/O 前拒绝派发，包括等待限流后与物理重试路径。run_task 以 environment_lost 结束，记录最后已知补丁的 SHA-256 和可能过时的标志。

最后已知补丁用于诊断。若最终状态无法导出，不生成预测或恢复 checkpoint，也不自动重放原工具。它与官方 resolved、执行 completed、断言验证通过分别是不同事实。

## 显式真实 Docker 演示

先按第 45 章准备 tasks.json 和已有本地镜像，再运行：

```powershell
.\.venv\Scripts\python.exe python-pi-agent/examples/61_evaluation_timeout_recovery.py --tasks PATH/tasks.json --instance-id SELECTED_ID --output .tmp/evaluation/recovery-docker
```

仍使用 FakeProvider。示例创建一个合成文件，并让 Bash 与子进程忽略 TERM；监督器 KILL 后文件保留。随后候选验证挂起，临时容器被关闭，修订脚本在新副本中验证成功。不要把这个合成任务作为原 SWE 题的解题结果。

## 测试、映射与主动省略

test_evaluation_supervisor 用 fake clock 和受控进程 I/O 执行正式监督器代码；test_evaluation_recovery 验证模型可见反馈、补丁保留、并发导出、改写拒绝、取消和清理失败。原工作流、批次、续跑、Shell 与 Docker 替身测试保留。

设计沿用固定 Pi commit 56b25ff 的工具结果/循环概念，以及 DeepSeek Harness 的能力接缝，不宣称其有同名实现。不加入业务特例、自动工具重试、分布式进程迁移或文件系统快照服务。取舍见 ADR 0060。
