# 第 60 章：文本 Agent CLI 参考应用

本章说明一个下游应用如何只通过 `pi_agent_py.api` 使用现有 Agent Harness：显式加载配置、组装 Runtime、提交 Run、消费事件、保存 JSONL 会话、展示工具状态，并在终端里做即时人工审批。它不重写 Agent loop，也不把 CLI 变成新的核心层。

> 对应 ADR：[0061](../docs/adr/0061-cli-reference-application.md)。离线示例：[62_agent_cli_offline.py](../examples/62_agent_cli_offline.py)。开发契约：[cli-reference-application.md](../docs/design/cli-reference-application.md)。

## 1 它解决什么问题

已经有 Builder、Runtime、Session、RunHandle 和 JSONL Store，但“能调用”不等于“能交付一个应用”。一个参考 CLI 必须回答：

- 配置、凭据、Profile 和 capability 在哪个边界解析，失败时谁清理？
- 一次 Run 的事件怎样显示，最终答案怎样避免重复或缺失？
- 会话文件放在哪里，两个进程同时打开同一文件会怎样？
- Ctrl+C、EOF、审批输入和后台订阅怎样共用一个终端，不留下悬挂任务？
- 哪些状态只是终端 UI，哪些必须进入 durable log？

本章的答案是：CLI 只是 `application` 层之上的**应用适配器**。依赖方向固定为：

```text
cli/ -> pi_agent_py.api -> 既有 application/runtime/domain/ports 实现
```

`runtime/domain/ports` 不导入 CLI、`argparse` 或 `prompt_toolkit`。

## 2 安装与三条命令

基础包即可使用帮助、`check` 和 `run`：

```powershell
python -m pip install -e ".\python-pi-agent"
pi-agent-py --help
python -m pi_agent_py.cli --help
```

交互式 `chat` 需要可选终端依赖：

```powershell
python -m pip install -e ".\python-pi-agent[cli]"
```

`prompt_toolkit>=3.0,<4` 放在 `[cli]` extra 中，原因是它提供可取消的异步行输入与 Windows 终端事件处理；核心包和非 CLI 测试不会因为普通导入新增这个依赖。CLI 不假设平台都支持 `loop.add_signal_handler`，也不使用 `asyncio.to_thread(input)`。

命令形态：

```powershell
pi-agent-py check --config agent.yaml --env-file .env
pi-agent-py chat  --config agent.yaml --env-file .env --data-dir .cache/pi-agent
pi-agent-py chat  --config agent.yaml --data-dir .cache/pi-agent --session <已有ID>
pi-agent-py run   --config agent.yaml --data-dir .cache/pi-agent "解释这个项目"
```

选项统一放在子命令后：

| 选项 | 默认值 | 语义 |
|---|---|---|
| `--config` | `./agent.yaml` | 相对当前工作目录解析；不搜索父目录 |
| `--env-file` | 未指定 | 只使用已有环境变量；显式提供时才交给现有 loader |
| `--data-dir` | `./.cache/pi-agent` | 启动时解析成绝对路径；可能含私有会话内容 |
| `--session` | 生成新 ID | 只打开已有文件；不存在则明确失败 |
| `--profile` | `assistant` | `assistant` 无工具；`coding` 使用 coding Profile 与显式 capability |

`check` 只解析 YAML、Profile/capability 和凭据，**不**构建 Runtime、不启动 MCP/Docker、不调用模型。诊断中的密钥始终是脱敏值。

## 3 代码分层

```text
src/pi_agent_py/cli/
  __main__.py     # raise SystemExit(main())
  entrypoint.py   # argparse、退出码、run/chat 编排、SIGINT 路由
  assembly.py     # 配置/Profile/Store/Runtime/Session 接线与回滚
  console.py      # 输入状态、流式输出、工具/审批渲染、事件渲染
  approval.py     # ConsoleApprovalPolicy（即时审批）
  sessions.py     # ID、路径、JSONL 文件、sidecar 占用锁
```

阅读顺序建议：

1. `entrypoint.py::_parse_options`：命令行输入只在边界解析一次。
2. `assembly.py::open_application`：加锁 → 校验已有会话 → 解析配置 → 选择 Profile → 构建 Runtime → 打开 Session。
3. `entrypoint.py::_execute_prompt`：`session.submit()` 后同时消费有界事件流与等待 `handle.result()`。
4. `sessions.py::SessionFileLock`：为什么 sidecar 锁必须原子创建、为什么不自动删除。
5. `approval.py::ConsoleApprovalPolicy`：审批是进程内交互，不是新的 durable 状态。

## 4 一次 Run 的显示与生命周期

`chat` 和 `run` 都调用 `RuntimeSession.submit(prompt)` 拿到 `RunHandle`，再：

```python
handle = await session.submit(prompt)
consumer = asyncio.create_task(consume(handle.events()))
try:
    result = await handle.result()
finally:
    await consumer
    await handle.events().aclose()
```

关键点：

- **只根据 `handle.result()` 判断成功**，不把 `tool_execution_finished` 或事件迭代结束当成 Run 成功。
- 事件流是单消费者、有界队列；`dropped_count > 0` 时明确提示，并用 `AgentResult.message.content` 展示权威最终答案。
- `run` 缓冲最终答案，只把完整答案写到 stdout；工具进度和会话信息写 stderr。这样 `pi-agent-py run ... > answer.txt` 得到干净结果。
- `chat` 流式显示 `text_delta`；不展示 thinking、provider opaque state、完整工具参数或完整工具结果。
- 工具事件只显示粗粒度状态：开始、完成（含 outcome）、执行策略拒绝。工具失败是模型可见的 tool result，不等同于整个 Run 失败。
- 渲染异常只记录为显示错误，不伪装成模型失败；最终答案仍可显示。

stdout/stderr 约定：

| 场景 | stdout | stderr |
|---|---|---|
| chat | 提示符、流式回答 | 会话 ID、工具状态、审批、用量、错误 |
| run 成功 | 完整最终答案 + 换行 | 会话 ID、工具进度、诊断 |
| run 失败/取消 | 不输出半成品答案 | 稳定错误摘要 |
| check 成功 | 脱敏检查结果 | 可操作诊断 |
| help | 帮助 | 无运行日志 |

退出码：成功 `0`；执行/存储/初始化失败 `1`；命令/配置输入错误 `2`；单次 run 被中断 `130`。chat 内一次 Run 失败或取消后继续接受输入，只有致命存储/关闭失败或 EOF 才退出进程。

## 5 会话文件与跨进程占用

每个 CLI Session 使用独立文件：

```text
<data-dir>/sessions/<id>.jsonl
<data-dir>/sessions/<id>.lock
```

规则：

- `--session` 未提供时生成新 ID；提供时先确认文件存在，不存在直接失败，避免拼写错误悄悄创建新会话。
- CLI ID 必须匹配 `[A-Za-z0-9][A-Za-z0-9_-]{0,63}`。这是 CLI 边界规则，不修改核心 Session ID 契约；在拼接路径前验证，拒绝分隔符、`..` 和绝对路径。
- 新建会话以排他方式创建空文件，绝不覆盖已有内容；损坏日志沿用 `JsonlSessionStore` 的严格解码错误，不自动截断或重建。
- 整个 CLI 生命周期持有 sidecar 锁。锁文件用 `O_CREAT | O_EXCL` 原子创建；第二个进程会收到明确失败。
- 正常/异常关闭都会释放本进程拥有的锁。硬终止可能留下锁：CLI 只提示“确认没有 CLI 正在运行后手工删除”，绝不根据 PID/时长自动删除。
- 该锁只约束遵守同一协议的 CLI，不宣称 JSONL 已具备通用多写者安全。

“重新打开历史”不等于“恢复原 Run”。`runtime.open_session()` 会调用既有 `AgentSession.restore()`，可能恢复 durable controls 或处理未决工具调用尾部。CLI 不新增自动重发 prompt 或重试工具的逻辑；打开已有会话可能有既有恢复副作用，不能承诺绝对无副作用。新 Profile 或模型配置也不会改写历史中的系统提示词或已提交消息。

## 6 输入、取消与关闭

终端只有一个输入所有者。`Console` 维护 `idle`、`running`、`awaiting_approval`、`closing` 四种界面输入状态；它们不是 durable Run 状态。

- **idle Ctrl+C**：取消当前输入并重新显示提示符。
- **chat running Ctrl+C**：`RunCoordinator` 对当前 `RunHandle` 调用 `abort()`，等待清理后回到 idle；工具仍在执行时不接受下一轮。
- **审批中 Ctrl+C**：取消当前 Run，不转成批准。
- **idle EOF 或 `/exit`**：正常关闭；审批时 EOF 取消当前工作并退出。
- **run 模式中断**：返回 `130`，不输出半成品答案。
- **事件消费异常/取消**：关闭订阅并中止 Run，不遗留执行任务。

关闭顺序固定为：释放 Session 租约 → 关闭 Runtime → 释放 CLI 占用锁。关闭失败保留原因并返回非零，不静默吞掉。

安装版 `chat` 使用 `prompt_toolkit` 的异步输入；`handle_sigint=False` 让 CLI 的 `_sigint_scope` 在 Run 期间接管 Ctrl+C，改为“取消当前 Run”而不是终止进程。`PromptToolkitLineReader` 只在 CLI 命令内部构造，不在包导入时启动 I/O。测试和示例通过 `LineReader` 注入脚本输入，因此默认测试不需要真实终端或第三方终端库。

> Windows 手工验收（真实终端 Ctrl+C、PowerShell EOF、输出重定向、工具执行中取消、审批中取消）仍应由宿主操作者执行。离线自动化测试覆盖了注入输入和 coordinator 取消路径，但不能替代真实终端事件语义。

## 7 即时审批不是持久审批

`chat` 使用 `ConsoleApprovalPolicy`：

- 显示工具名、`side_effects`、用途和完整转义的有界标量参数；敏感字段脱敏，无法完整展示的参数默认拒绝。
- 仅 `y/yes` 批准；`n/no` 和空输入拒绝；其他输入重问。
- 敏感键（`api_key`、`token`、`password`、`authorization` 等）显示 `<redacted>`；不在 schema 中的键隐藏值；嵌套对象/数组只显示形状。
- 审批对象来自冻结的 `ToolExecutionContext`，批准后不能替换参数。
- 审批取消传播为 Run 取消。

`run` 永远使用默认拒绝策略，不提供 `--yes`，不会在 stdout/stderr 重定向时卡在隐藏审批。受保护工具被拒绝会作为模型可见的 tool result 交回模型，因此工具被拒绝不必然等于整个 Run 失败。

**本轮只提供进程内即时审批。** 批准结果不写 CLI 配置、不写 sidecar、不进入 durable log；进程退出后不能复用旧批准，也不能“关闭 CLI 后批准并继续原工具调用”。

后续 durable 审批必须按开发文档第 12 节复用既有执行机制，而不是修改本适配器：

- 调用级审批记录绑定 ToolCall、工具定义版本与规范化参数摘要；
- Run 的持久等待状态、决定去重、许可/epoch、派发标记和结果提交必须与执行检查点一致；
- 等待时释放执行资源，批准后重新领取许可并复验 Gate/批准/工具定义；
- 恢复时明确区分“待审批未派发”“已批准未派发”“已派发无结果”“结果已提交”；后者继续遵循 unknown，不自动重跑外部副作用；
- `boundary_turn` 只适用于已完成工具阶段的边界，不能用来继续尚未获准的工具；不能另建工具恢复循环；
- CLI 后续只展示状态、提交决定和订阅恢复，不读取存储内部表，也不用本地 sidecar 替代 durable 审批事实。

## 8 离线测试与示例

默认测试不访问付费模型。测试替身：

- `pi_agent_py.testing.FakeProvider`：脚本化模型流。
- `pi_agent_py.testing.FakeTool`：记录调用、可阻塞到取消、可返回错误。
- `pi_agent_py.cli.ScriptedLineReader`：脚本化终端输入。
- `io.StringIO`：捕获 stdout/stderr。

重点测试文件：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s python-pi-agent/tests -p "test_cli*.py" -v
.\.venv\Scripts\python.exe python-pi-agent/examples/62_agent_cli_offline.py
```

覆盖内容：

- help/参数错误不构建 Provider/Runtime；
- check 有效/缺失配置与密钥、输出脱敏、不构建 Runtime；
- 两轮 chat 第二轮看到第一轮历史，空行/未知 slash 不耗请求；
- run 只输出完整最终答案，失败/取消无半成品；
- 流式不重复、事件丢失有提示且显示权威答案；
- 工具开始/完成/拒绝可区分，工具失败不等于 Run 失败；
- 审批批准/拒绝/空输入/重问/取消；run 永不等待审批；
- Provider 错误后 chat 可继续；
- 模型/工具取消后完成清理，下一轮可用；
- EOF、关闭失败、锁冲突、陈旧锁、真实子进程竞争；
- 损坏日志不覆盖，已有恢复语义不被绕过；
- 配置 capability 经过 coding Profile 的 Gate，不会自动放行。

`examples/62_agent_cli_offline.py` 直接调用正式 `run_cli`，只注入 FakeProvider/FakeTool 和脚本输入，不维护第二套聊天实现；它在临时目录创建配置与数据，可从任意工作目录运行。

## 9 审查后补充的边界

`--session` 可能恢复已有 follow-up。CLI 会在启动恢复任务前订阅其提交/失败事件，等待恢复队列结束后再显示 `you>`，避免后台审批与普通聊天争用输入。恢复期间可取消，已提交的 assistant 内容会显示；`run` 期间取消恢复会返回 130，不再提交命令行里的新 prompt。

模型错误之后仍可继续聊天；SessionStorageError 等会话存储错误则终止接收输入，释放资源并返回非零。两者的区别是能否继续信任下一轮的会话持久化。

审批展示不能只截取长命令的前 80 个字符。当前审批会完整转义展示已知字段的标量参数并脱敏，显示总长度限制为 16384 字符。未知字段、复合值和超预算参数拒绝批准，且不会读取一个隐藏的 yes；摘要函数仅作摘要用途，不能承担授权。流式渲染按模型轮次比较，因此工具前的说明和最终答案分别显示，不会把两条 assistant 消息误判成输出不一致。

## 10 本轮主动省略

- 全屏 TUI、面板、菜单和键位方案；
- Web 服务、JSON/RPC 输出模式和远程传输；
- 插件市场、资源自动发现、skills 热重载、扩展包分发；
- 多用户登录、租户凭据隔离、后台守护进程；
- durable 跨进程审批、待审批列表/决定 CLI、分布式执行 CLI；
- 独立 inspect 平台、多 Agent 面板、模型热切换、自动任务规划。

这些不是“核心做不到”，而是本轮参考应用不扩大范围。核心恢复、执行检查点与 Worker 仍保持原契约；后续 durable 审批按 ADR 0061 与第 12 节增量扩展。

## 11 练习

1. 用 `check` 分别验证：环境变量密钥、显式 `--env-file`、缺失密钥、assistant + `capabilities.bash`。解释为什么 `check` 不启动 Docker。
2. 运行两轮 chat，检查第二轮 FakeProvider 请求中的消息序列；再删除会话文件，观察 `--session` 的明确失败。
3. 手动制造 `.lock` 文件，确认 CLI 不会自动删除；再模拟第二个 CLI 进程竞争。
4. 使用 `FakeTool(block=True)` 和 `RunCoordinator.request_cancel()` 观察取消后锁、事件订阅和下一轮输入是否正常。
5. 让 FakeProvider 在一次 Run 中产生超过 `event_buffer` 的 delta，解释为什么最终答案仍完整，以及为什么不能用无限队列解决终端慢消费。
6. 阅读 `runtime/tool_recovery.py` 和 `execution_domain.RunCheckpoint`，说明为什么“待审批”不能被当作“已派发”或“可自动重试”。
