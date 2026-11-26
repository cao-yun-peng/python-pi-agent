# ADR 0061：文本 Agent CLI、输入取消、会话占用与即时审批

## 状态

Accepted，2026-11-25。

## 背景

项目已有配置加载、Catalog/Builder、Runtime、RunHandle、JSONL SessionStore 与 ApprovalPolicy，但没有一个正式应用证明下游可以只通过稳定 API 组装出可安装、可连续对话、可保存会话并展示工具状态的终端程序。需要补齐应用接入链路，同时不复制 Agent loop、不新增 durable schema，也不把本轮扩大为 TUI、Web 或分布式平台。

一个关键边界是人工审批。CLI 首版提供进程内即时审批；它不能跨进程保存批准，也不能在进程退出后继续未执行的工具调用。后续 durable 审批必须复用执行检查点、许可和恢复 Worker，而不是把 `boundary_turn` 当作审批状态或另建一套工具恢复循环。

## 决定

1. **入口与命令**。使用标准库 `argparse`，固定 `prog="pi-agent-py"`，提供 `check`、`chat`、`run`。`main()` 返回退出码，`__main__.py` 才 `raise SystemExit(main())`。无子命令打印帮助并返回 2；成功 0、执行/存储/初始化失败 1、命令/配置输入错误 2、单次 run 被中断 130。`chat` 要求 stdin/stdout 都是终端，否则引导使用 `run`。

2. **组装与依赖方向**。`cli -> pi_agent_py.api -> 既有实现`。CLI 不读取 Runtime 私有字段、不自行提交 durable 消息、不调度工具、不操作 JSONL 内部结构。`assembly.py` 完成参数/路径/Profile 校验、取得会话锁、加载配置、构建 Runtime、打开 Session 的显式顺序；失败时逆序释放。`assistant` 使用无工具 Profile；配置含 capability 时明确要求 `--profile coding`，不静默启用或忽略。`coding` 复用 `coding_profile()` 和显式 capability 配置，不自动添加 Shell、MCP 或宿主文件工具。

3. **一个事件循环、一个输入所有者**。进程只由顶层建立一个 asyncio event loop，chat 的每轮 prompt 复用同一个 loop。`run` 使用有界 RunHandle 事件流并缓冲最终答案；`chat` 流式展示 `text_delta`，只把工具开始/结束/拒绝、审批和用法写到 stderr。事件丢失时提示并使用 `AgentResult` 的权威最终答案，不静默给出缺字回答。

4. **输入取消**。终端输入通过 `LineReader` 端口注入。安装版 chat 使用可选 `[cli]` extra 中的 `prompt_toolkit`，不在核心接口暴露第三方终端类型，也不使用 `asyncio.to_thread(input)` 或常驻输入线程。运行期间由 `RunCoordinator` 把进程级 Ctrl+C 路由为当前 `RunHandle.abort()`；审批中的 Ctrl+C/EOF 通过 `CancelledError` 传播并取消当前 Run。idle 的 Ctrl+C 只丢弃当前输入，EOF 或 `/exit` 正常关闭。`_sigint_scope` 使用 `signal.signal`，不假设所有平台支持 `loop.add_signal_handler`。

5. **会话文件与占用**。每个 CLI Session 使用独立 `<data-dir>/sessions/<id>.jsonl`，新建时以排他方式创建空文件，绝不复用或截断已有内容。CLI 边界把 ID 限定为 `[A-Za-z0-9][A-Za-z0-9_-]{0,63}`，并在拼接路径前验证；不改变核心 Session ID 契约。整个 CLI 生命周期持有 `<id>.lock` sidecar 锁，用 `O_CREAT | O_EXCL` 原子创建；正常/异常关闭释放，硬终止遗留的锁只提示人工确认进程已退出后删除，绝不按 PID 或时长自动清理。该协议只约束遵守同一规则的 CLI，不宣称 JSONL 具备通用多写者安全。

6. **即时审批**。`ConsoleApprovalPolicy` 实现既有 `ApprovalPolicy.review()`，借用同一个 console。显示工具名、副作用、用途与完整转义的有界标量参数，敏感字段脱敏；未知字段、复合值或超过展示预算的参数拒绝授权。仅明确 `y/yes` 批准，`n/no` 与空输入拒绝，其他输入重问。审批对象来自冻结的 `ToolExecutionContext`，批准后不替换参数。审批取消传播为 Run 取消，不转成批准。`run` 一律使用 `DenyByDefaultApprovalPolicy`，不提供 `--yes`，也不会在隐藏输入上等待。批准结果只存在于当前进程内存；不写 CLI 配置、sidecar 或 durable approval。

7. **CLI 边界与核心解耦**。`check` 只做 YAML、Profile/capability 与凭据解析，不构建 Runtime、不启动 MCP/Docker、不调用模型；诊断只输出脱敏信息。测试/示例通过 `CliServices` 注入 Provider、Tool、Catalog、LineReader 和内存流；安装命令不使用这些覆盖，也不允许 Provider 覆盖与 YAML capability 混用。

## 备选方案

- 直接实现 TUI 或 Web：超出本轮范围，且不能先证明最小应用接线；拒绝。
- 用 `asyncio.to_thread(input)`：取消外层协程不会终止阻塞输入线程，可能卡住退出或偷读下一行；拒绝。
- 自写跨平台原始终端框架：复杂度和维护成本高于可选成熟依赖；拒绝。
- 用平台文件锁而非 sidecar：也能实现，但跨平台手工验证与错误诊断更分散；选择可测试的原子 sidecar，并明确其协议边界。
- 本轮直接做 durable 审批：需要扩展执行检查点、派发标记、许可/epoch、Worker 候选和公开状态语义；会扩大 A–F 范围。拒绝在 CLI 首版用 sidecar 或内存 Future 冒充持久事实。
- 用 `boundary_turn` 继续未获准工具：该恢复数据面向已完成工具阶段的边界，不能承载“尚未派发”的调用；拒绝。
- 为持久审批另建工具恢复循环：会复制恢复系统并绕开既有副作用 unknown 规则；拒绝。

## 后果与边界

- 安装 base 包即可使用 `check`/`run` 与帮助；`chat` 需要 `pip install "pi-agent-py[cli]"`。未安装时给出可操作的安装提示。
- sidecar 锁只对遵守协议的 CLI 生效；JSONL 本身仍不是多写者存储，跨进程审批记录也未实现。
- 关闭 CLI 后不会保留任何可复用批准；未决工具调用仍遵循既有 unknown 恢复语义。
- 本轮不提供全屏 TUI、资源自动发现、扩展包分发、JSON/RPC 输出模式、多用户登录、后台守护进程或分布式执行 CLI。
- 真实终端 Ctrl+C/EOF 的平台差异需要 Windows 手工验收；离线测试使用注入 reader/coordinator 验证取消、审批、EOF 和清理路径。

## 验证方式

2026-11-26 审查修正：CLI 必须先等待已恢复的 durable controls 结束，期间让审批独占输入并支持 Session 级取消，之后才接收新 prompt。恢复观察订阅在打开会话前创建；EventSubscription 关闭时可显式保留有界积压，供确认 idle 后排空。存储错误终止聊天并返回非零。审批摘要不能作为完整授权依据：完整转义展示已知字段的标量参数（总长度最多 16384 字符，敏感键脱敏）；未知字段、复合值和超预算参数默认拒绝，后续可通过工具专用审阅界面扩展。模型轮次边界隔离流式比较，正常工具续轮不触发重复打印。

- `tests/test_cli.py`：help/参数错误不构建 Runtime；check 脱敏且不建 Runtime；两轮历史、空行/slash 不耗请求；run 只输出最终答案；失败不输出半成品；工具批准/拒绝/取消；事件丢失提示；会话重开；损坏日志不覆盖；配置 capability 仍经过 Gate。
- `tests/test_cli_console.py`：参数脱敏、未知 schema 值隐藏、流式不重复、丢失时权威答案、工具状态、审批状态机、EOF/Ctrl+C/取消事件。
- `tests/test_cli_sessions.py`：ID 模式、路径包含、文件排他创建、sidecar 冲突/陈旧锁/真实子进程竞争。
- `examples/62_agent_cli_offline.py`：安装包 CLI + FakeProvider/FakeTool 的两轮、工具审批、失败恢复与 run 输出。
- 静态检查：Ruff；strict mypy 覆盖新增 CLI 模块。wheel 安装到隔离环境后在仓库外验证命令/模块帮助一致和离线接入。

后续持久审批按开发文档第 12 节推进：先定义调用级审批记录与 Run 持久等待状态，再实现派发标记、原子决定、许可重取与同一 loop 的工具阶段恢复；在完成 ADR 与迁移前，不扩大 CLI 的即时审批语义。
