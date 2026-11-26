# Agent CLI 参考应用开发任务

状态：已实施（2026-11-25）。交接对象：DeepSeek Harness 开发 Agent。实现记录见第 13 节。

日期：2026-11-25。评估基线：外层仓库 `a8dc620`，Python 包版本 `0.8.0`。实施时先核对当前源码；本任务不要求回退到该 commit。

目标：在现有 Harness 上实现一个可安装、可连续对话、可保存会话、可展示工具状态并收集人工审批的终端应用，证明下游可以通过公开 API 使用核心能力。

本文件是开发任务与验收契约，不表示功能已经实现。用户当前授权的是编写交接文档；执行本任务的 Agent 应在用户明确要求开始开发后落实以下工作。

## 1 概念与当前基础

CLI 是通过命令、参数和文本进行交互的程序接口。在终端执行 Python 脚本已经属于命令行使用；持续接收输入的聊天脚本属于交互式 CLI。TUI 则进一步提供全屏布局、面板和菜单。本任务先交付普通文字 CLI。

当前已有零散命令行入口和聊天示例，缺少统一的正式 Agent CLI。需要把应用接入流程补完整，不需要重新实现 Agent loop。

| 可复用能力 | 当前入口或证据 | 接手时注意 |
| --- | --- | --- |
| 配置解析与真实 Provider 组装 | `application/configuration.py::load_app_config`、`application/builder.py::AgentRuntimeBuilder.from_loaded_config` | 明确传入同一 Provider/Capability Catalog；密钥不进入命令参数或日志 |
| 已有交互聊天 | `examples/22_provider_configuration.py::chat` | 可参考流程；正式应用不导入 examples，不复制其仓库根目录假设 |
| Runtime 与 Session 生命周期 | `application/runtime.py::AgentRuntime`、`RuntimeSession` | Session 是租约，Runtime 管理实际资源；使用公开关闭路径 |
| 运行订阅与定向取消 | `RuntimeSession.submit`、`RunHandle.events/result/abort` | 见 `examples/30_run_observation.py` |
| JSONL 会话持久化 | `storage/jsonl.py::JsonlSessionStore(path)` | 参数是文件路径；实例锁不提供跨进程互斥 |
| 工具审批 | `ports.py::ApprovalPolicy.review` | 返回 `ApprovalDecision`，不在 CLI 直接执行工具 |
| 分布式执行与恢复 | `execution_domain.py`、`runtime/distributed_execution.py`、`runtime/recovery.py` | 已有检查点、执行许可、租约与恢复 Worker；持久审批应增量扩展这些机制，不能另造恢复系统，见第 12 节 |
| 工具权限 Profile | `application/profiles.py` | `coding_profile()` 不创建工具或 backend；工具仍需显式配置/注册 |
| 公开接口与下游测试 | `api.py`、`tests/test_api.py` | CLI 的 Harness 依赖从 `pi_agent_py.api` 导入 |

先读根目录 `AGENTS.md`、本文件和上表中的目标入口；再按具体问题读取相邻测试。不要全量扫描 `pi/`。允许查阅只读上游参考，不允许修改 submodule。

## 2 本轮交付范围

必须交付：

1. `pi-agent-py` 安装命令与 `python -m pi_agent_py.cli` 等价入口。
2. `chat` 交互模式、`run` 单次模式、`check` 无模型请求的配置检查。
3. 显式配置、环境文件和数据目录选择，复用原有 Catalog 与配置语义。
4. 连续对话、文本流式展示、工具开始/结束/拒绝状态和最终结果处理。
5. JSONL 保存历史、新建会话、按 ID 打开已有会话以及 CLI 进程间占用保护。
6. 即时终端审批、取消当前 Run、EOF/退出后的资源清理。
7. 离线确定性测试、可运行示例、教程、架构与知识地图等配套更新。
8. 安装产物验证：在仓库之外启动也能显示帮助并运行离线应用接入实验。

暂不实现：全屏 TUI、Web 服务、插件市场、自动发现/热重载 skills、多用户登录、durable 跨进程审批、后台守护进程、分布式执行 CLI、独立 inspect 平台、多 Agent 面板、模型热切换、自动任务规划。

这里将 durable 审批后置是范围选择，不代表项目缺少恢复基础。CLI 首版提供进程内即时审批；第 12 节明确后续持久审批如何复用现有执行机制。交付即时审批时不得宣称已经支持“关闭 CLI 后批准并继续原工具调用”。

第一版交互为顺序模式：运行期间不接收新的聊天消息，只接收取消或当前审批输入。不必提供 steer/follow-up 的终端命令；不得因此删改核心已有能力。

## 3 命令与输入输出契约

以下是待实现的命令，不是现有使用说明。统一将选项放在子命令后。

```powershell
pi-agent-py --help
pi-agent-py check --config agent.yaml --env-file .env
pi-agent-py chat --config agent.yaml --env-file .env --data-dir .cache/pi-agent
pi-agent-py chat --config agent.yaml --env-file .env --data-dir .cache/pi-agent --session <已有ID>
pi-agent-py run --config agent.yaml --env-file .env --data-dir .cache/pi-agent "解释这个项目"
python -m pi_agent_py.cli --help
```

选项约定：

- `--config` 默认 `./agent.yaml`，相对当前工作目录解释；不使用 examples 的 `REPOSITORY_ROOT`，不搜索父目录。
- `--env-file` 可选；未指定时只使用已有环境变量，不隐式搜索 `.env`。提供时显式交给现有加载器。密钥优先级沿用现有契约。
- `--data-dir` 默认 `./.cache/pi-agent`，启动时解析成绝对路径；该目录可包含私有会话内容，不进入 Git。
- `--session` 未提供时生成新 ID；提供时只打开已有会话，ID 不存在则明确失败，避免拼写错误悄悄创建新会话。
- CLI 生成/接收的 ID 限定为 `[A-Za-z0-9][A-Za-z0-9_-]{0,63}`，在拼接路径前验证；此限制是 CLI 边界规则，不修改核心 Session ID 契约。
- `--profile assistant|coding` 默认 `assistant`。assistant 使用无工具的基础组装；如配置含工具 capability，应明确提示改用 coding，不能静默启用或忽略。coding 使用已有 coding Profile 与显式 capability 配置，不自动添加 Shell、MCP 或宿主文件工具。
- `run` 接收一个非空位置参数 prompt；第一版不提供从 stdin 读取 prompt，避免与人工审批争用输入。
- 无子命令显示帮助并返回参数错误；`chat` 要求交互终端，非交互环境引导使用 `run`。

`chat` 首版只提供 `/help`、`/usage`、`/exit`（`/quit` 为别名）。空行不发起 Run，未知 slash 命令显示帮助而不发送给模型。历史搜索、切换会话和压缩命令均可后续扩展。

输出规则：

| 场景 | stdout | stderr |
| --- | --- | --- |
| chat | 对话提示符、流式回答 | 启动信息/会话 ID、工具状态、审批、用量和错误 |
| run 成功 | 仅完整最终答案及结尾换行 | 会话 ID、工具进度、诊断 |
| run 失败/取消 | 不输出半成品答案 | 稳定错误摘要，必要时提示已保存的会话 ID |
| check 成功 | 脱敏检查结果 | 可操作的诊断 |
| help | 帮助 | 无运行日志 |

`run` 第一版缓冲最终答案，不向 stdout 流式输出，保证可重定向给脚本使用。重定向时不输出 ANSI 控制序列。不默认展示 thinking、provider opaque state、完整工具参数或完整工具结果。

退出码：成功/正常退出为 `0`；执行、存储或初始化失败为 `1`；命令/配置输入错误为 `2`；单次运行被用户中断为 `130`。chat 内一次 Run 失败或取消后允许继续输入，不因此立即退出进程；致命存储或关闭失败应结束进程并返回非零。

## 4 代码结构与依赖边界

建议结构，可为保持内聚适当合并文件，不按文件数量验收：

```text
src/pi_agent_py/cli/
  __init__.py
  __main__.py       # 调用 main，不在 import 时启动 I/O
  entrypoint.py    # argparse、类型化 CLI 选项、退出码
  assembly.py      # Catalog/config/Profile/Store/Runtime 接线
  console.py       # 终端输入、交互状态、事件渲染与取消协调
  approval.py      # 借用同一 console 的 ApprovalPolicy 实现
```

依赖方向：`cli -> pi_agent_py.api -> 既有实现`。`runtime/domain/ports` 不导入 CLI 或终端库。CLI 不读取 Runtime 私有字段，不自行提交 durable 消息，不操作数据库内部表，也不代替 Runtime 调度工具。

在 `pyproject.toml` 增加：

```toml
[project.scripts]
pi-agent-py = "pi_agent_py.cli.entrypoint:main"
```

同步入口 `main()` 返回退出码，模块入口使用 `raise SystemExit(main())`。进程只由顶层管理异步事件循环，不为每轮 prompt 重建 loop。

参数解析可使用标准库 argparse。终端输入是否引入库，应先验证 Windows 取消/EOF/关闭要求；如选用 `prompt_toolkit` 等成熟异步输入库，将依赖放入 `[cli]` extra，记录版本与原因，不把第三方终端类型放进核心接口。普通包导入和非 CLI 测试不应因此新增强制依赖。不要为规避依赖而编写跨平台原始终端框架。

## 5 核心交互与生命周期

### 5.1 启动与组装

先完成参数/路径/Profile 校验，取得会话文件占用权，加载配置，构建 Runtime，最后打开 Session。构建失败必须释放已经取得的锁和资源。

Provider、工具、Store、审批与 Gate 沿用 Builder 接线。真实工具只使用已实现且显式配置的 capability；确认 YAML 当前支持的字段，不直接复制顶层 `agent.yaml.example` 中可能遗留的旧 Bash 注释格式。

工具审批不代替 Gate 或沙箱。未安装 Docker、镜像缺失或无授权的配置应保持已有 fail-closed 行为，不降级为宿主机直接执行。

### 5.2 对话与事件

每轮调用 `await session.submit(prompt)`，消费该 handle 的事件后调用 `await handle.result()`；只根据实际结果与异常判断成功，不将 `tool_execution_finished` 或事件迭代结束当成 Run 成功。

已有可参考事件包括 `text_delta`、`tool_execution_started`、`tool_execution_finished`、`tool_execution_denied`、`run_failed`、`run_settled`。具体 payload 必须按当前实现和相邻测试读取，不凭事件名猜测字段。未知事件可以忽略，渲染错误不能伪装成模型失败。

避免流式输出后再次完整打印同一答案。事件订阅是单消费者、有界队列，不承诺无损 token 流；检查 `dropped_count`，发生丢失时明确提示并展示权威最终答案，不能静默提供缺字回答。不要通过无限队列解决终端慢消费问题。

终端只有一个输入所有者；提示符、审批和输出应通过同一个 console 协调，避免提示符覆盖与竞争读取。输入状态至少区分 idle、running、awaiting_approval 和 closing，可用小型枚举/清晰分支实现，不需要通用状态机框架。

### 5.3 取消、EOF 与关闭

- idle 的 Ctrl+C 取消当前输入，重新显示提示符。
- chat running 的 Ctrl+C 对当前 handle 调用 `abort()`，等待取消与清理后回到 idle；不能在工具仍执行时接受下一轮。
- 审批中的 Ctrl+C 取消当前 Run；空输入/明确拒绝只拒绝该工具调用，由 Runtime 决定后续模型行为。
- idle 的 EOF 或 `/exit` 正常关闭；审批时 EOF 取消当前工作并退出；run 模式收到中断返回 `130`。
- 事件消费因异常/取消退出时，显式关闭订阅并处理中止的 Run；不能遗留执行任务。
- 先释放 Session 租约，再关闭 Runtime，最后释放 CLI 占用锁；关闭失败保留原因并返回非零，不捕获后静默丢弃。

不要把 `asyncio.to_thread(input, ...)` 当成完成取消支持：取消外层协程不会中止正在阻塞的 input 线程，可能导致退出卡住或继续偷读下一次输入。必须有真实 Windows 手工验证与可注入终端替身的离线测试。信号处理按 Windows 能力实现，不假设所有平台支持 `loop.add_signal_handler`。

## 6 会话文件与重新打开

每个 CLI Session 使用独立文件，例如 `<data-dir>/sessions/<id>.jsonl`，通过 `JsonlSessionStore(file_path)` 访问。解析后的文件路径必须保持在选定目录内；不接受 ID 中的路径分隔符、`..` 或绝对路径。

新建会话启动时打印 ID 与数据位置。显式打开已有 ID 时先确认文件存在；日志损坏沿用 Store 错误处理，禁止自动截断、覆盖或重建文件。

同一会话文件必须在整个 CLI 生命周期中持有独占占用保护。可以使用平台文件锁，或原子独占创建的 sidecar 锁文件；两者选一种并测试，不必实现通用租约系统。

若使用 sidecar：正常/异常退出可靠释放本进程拥有的锁；进程硬终止可能留下锁，显示人工确认进程退出后再清理的说明，不根据 PID 或时长自动删锁。两个进程竞争时第二个必须明确失败，不能都进入 JSONL 写入。该保护只约束遵守协议的 CLI，不宣称底层 JSONL 已具备通用多写者安全性。

“重新打开历史”与“恢复原 Run”不同。本轮不新增自动重发上次 prompt 或工具的逻辑，也不提供分布式 `resume(run_id)` 命令。已有 `AgentSession.restore()` 会恢复 durable controls，并可能启动符合条件的排队工作；未决工具尾部恢复也已有既定语义。读取相邻恢复测试，沿用这些行为，在界面/教程中解释，不承诺打开会话绝对无副作用，不绕过恢复逻辑或重复执行外部操作。

恢复会话时系统提示词遵循已有持久化规则；不要声称新 Profile 或模型配置会自动覆盖历史事实。发生不兼容时显示当前核心给出的错误，必要的新兼容契约另立设计。

## 7 终端审批

新增 `ConsoleApprovalPolicy` 实现现有 `ApprovalPolicy.review(context) -> ApprovalDecision`，借用同一个 console，不自行创建第二套 input 读取器。

审批显示工具名称、作用范围和经过筛选的关键参数。参数按工具定义提取与脱敏，不对所有工具直接打印完整 arguments；不认识的敏感字段采用保守展示，必要时拒绝无法可靠展示的操作。不把密钥、认证 header、完整环境变量写入终端诊断或测试 fixture。

仅明确的 `y/yes` 允许调用；`n/no` 和空输入返回拒绝；其他输入重新询问。审批对象必须来自当前不可变调用上下文，不在批准后替换工具参数。审批取消要传播到 Run，不能转成批准。

`run` 非交互或 stdout/stderr 重定向时不能卡在隐藏审批。第一版 run 统一使用默认拒绝策略；不提供 `--yes` 全放行。需要审批的工具按既有拒绝结果交回模型，因此工具被拒绝不必然等于整个 Run 失败。

本轮终端即时审批不形成跨进程审批记录；进程退出后不复用旧批准。

console 中的 `awaiting_approval` 只是界面输入状态，不是新增的 durable Run 状态。不得仅将批准结果写入 CLI 本地配置或 sidecar，然后在重启后直接调用工具；后续持久等待与恢复必须走第 12 节的核心契约。

## 8 分阶段开发顺序

| 阶段 | 工作 | 通过条件 |
| --- | --- | --- |
| A 命令骨架 | 入口、参数、类型化选项、check、装包 | 模块与安装入口帮助一致；check 不调用模型/工具，不启动 MCP/Docker |
| B 最小对话 | 显式组装、run、chat、注入 FakeProvider、事件渲染 | 离线两轮保留历史，单次模式 stdout 干净，失败不重复打印 |
| C 会话落盘 | JSONL、新 ID、已有 ID、占用保护与路径验证 | 关闭后新建 Runtime 能继续；两个进程不能占用同一文件 |
| D 输入与取消 | 统一 console、信号/EOF、订阅与资源关闭 | Windows 可取消流与阻塞工具、继续聊天、无悬挂输入线程 |
| E 审批与配置工具 | ConsoleApprovalPolicy、coding Profile 与 capability 接线 | FakeTool 批准/拒绝/取消；配置工具不绕过 Gate/沙箱；run 不等待审批 |
| F 交付 | 教程、离线示例、安装验证、聚焦回归与 diff 检查 | 下表全部必选验收通过，声明剩余限制 |

各阶段保持可运行，以单一意图组织变更；不要一开始实现整套终端框架。当前分支默认复用，不自动新建分支。用户要求提交时再按 Conventional Commits 做原子提交；不推送、不改写已有提交、不更新 Pi 指针。

## 9 离线验收与人工验证

建议测试文件为 `tests/test_cli.py`、`tests/test_cli_console.py`、`tests/test_cli_sessions.py`，可以按实际内聚性调整。注入 FakeProvider、FakeTool、脚本化 console、内存输出和可控制的取消点；不需要真实密钥，不通过真实等待模拟超时。

| 用例 | 必须断言的可观察结果 |
| --- | --- |
| help 与参数错误 | 不构建 Provider、不调用模型；返回约定退出码 |
| check | 有效/缺失配置和密钥都有明确结果；不构建网络连接或执行工具；输出脱敏 |
| 两轮 chat | 第二轮模型输入包含第一轮已提交历史；空输入不耗请求 |
| 流式与最终结果 | 文本可渐进展示，最终答案不重复；run 只输出完整最终答案 |
| 慢消费/事件丢失 | 有明确提示，最终答案可获得，队列有界 |
| 工具展示 | 开始、完成、拒绝可区分，工具失败不被误当成全局失败 |
| 审批 | 同意一次执行；拒绝/空输入零执行；取消传播；run 永不等审批 |
| Provider 错误 | 非零单次退出或 chat 可继续；错误不含密钥 |
| 取消模型/工具 | 当前任务结束并完成清理；下一轮可用，不产生重复调用 |
| EOF 与资源所有权 | 按约定关闭，连接和任务释放；关闭异常不被吞掉 |
| 持久化与进程边界 | 两个独立 Runtime/至少一个子进程实验共享同一文件后保持上下文 |
| 冲突与文件安全 | 第二进程被拒绝；正常释放后可重开；恶意 ID 被拒绝；损坏日志不覆盖 |
| 已有恢复语义 | 未决工具/控制队列沿用当前测试约定；不重新发送用户输入或擅自重试副作用 |
| 即时审批边界 | 审批期间退出/硬终止后不保存可复用批准，不将未决调用伪装成已批准或直接重跑；现有恢复结果仍遵循 unknown 规则 |
| 安装产物 | 构建 wheel 安装到隔离环境后，在仓库外执行模块/命令帮助；离线接入不依赖仓库路径 |

Windows 手工验收：idle Ctrl+C、流输出中 Ctrl+C、工具执行中 Ctrl+C、审批中 Ctrl+C、PowerShell 的 EOF、输出重定向、连续启动/退出。若引入终端库，按支持环境同时检查 Linux，必要集成测试显式标记。人工验证不使用付费 API，工具使用本地 fake/fixture。

验证按仓库规则由小到大。在仓库根目录执行的示例命令如下，测试文件随最终命名调整：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s python-pi-agent/tests -p "test_cli*.py" -v
.\.venv\Scripts\python.exe -m unittest discover -s python-pi-agent/tests -p "test_run_observation.py" -v
.\.venv\Scripts\python.exe -m unittest discover -s python-pi-agent/tests -p "test_session_runtime.py" -v
.\.venv\Scripts\python.exe -m unittest discover -s python-pi-agent/tests -p "test_api.py" -v
.\.venv\Scripts\python.exe -m ruff check python-pi-agent/src/pi_agent_py/cli python-pi-agent/tests/test_cli*.py
```

Ruff 的测试文件通配符若不被当前 shell/工具展开，显式列出文件。mypy 从 `python-pi-agent` 目录按当前配置运行，并把新增 CLI 模块纳入 strict 检查范围；不要只运行既有模块清单后声称 CLI 类型检查通过。

异步测试、系统 Temp 测试和子进程锁实验遵循根 AGENTS.md 的 Windows 受限沙箱约束，直接申请必要的沙箱外离线运行，权限仅用于本地 socket/Temp/进程能力。不得借此启用真实 Provider、外网或付费评测。先检查虚拟环境与依赖，不默认升级全部依赖或运行全仓测试。

## 10 文档与完成定义

新增一份教程和一个离线示例，编号按落地时实际目录选择。示例导入正式 CLI/正式包，通过显式 FakeProvider 和脚本输入演示两轮聊天、至少一个工具路径与一个失败/取消路径，不维护第二套聊天实现。测试替身可从 `pi_agent_py.testing` 导入。

同步 README 的安装与启动方式、`docs/architecture.md` 的应用依赖、`docs/learning-path.md`、`docs/knowledge-map.md`、`docs/upstream-mapping.md`、`docs/roadmap.md` 和 CHANGELOG。新增 ADR 记录入口、输入取消、文件占用、即时审批的取舍；遵循现有 ADR 编号，不随意提升包版本或改变 durable schema。

Pi 对照基线为 submodule `56b25ff4ebbd8a119ef9185447c7b2416059dbcb`。只按需要查看 `packages/coding-agent/docs/sdk.md`、`docs/cli.md`、`docs/usage.md`；记录实际引用的文件/符号。说明本项目本轮省略了全屏 TUI、资源发现和扩展包分发，不照搬 Pi 的包结构。

本轮完成必须同时满足：命令可安装；离线运行端到端通过；会话可重开；取消/审批/关闭有证据；CLI 不侵入核心循环；文档与示例一致；Git 变更仅含本任务内容。

提交或交付前执行 `git status --short`、目标测试和静态检查、`git diff --check`，阅读 `git diff` 与 `git diff --cached`；核对无密钥、缓存、会话数据、构建产物和 submodule 改动。新文件未跟踪时也需直接检查其内容，不能只读空的 git diff。

最终报告列出：实际命令与效果、关键文件、验证命令与结果、Windows 手工验证结果、未完成项及原因。没有验证的项目明确写未验证；不能仅凭已有大量测试宣称本任务通过。

## 11 可直接交给执行 Agent 的指令

> 请在 `E:\project\self-agent\pi-agent` 实施 `python-pi-agent/docs/design/cli-reference-application.md` 的 Agent CLI 任务。先遵守根 AGENTS.md，核对当前 commit 与目标 API，按 A 至 F 阶段完成实现、离线测试、示例和文档。复用当前分支与公开 API，不修改 pi submodule，不重写 Agent loop，不访问真实付费模型，不把本轮扩展成 TUI、Web 或分布式平台。特别阅读第 12 节：即时审批不等于持久审批；后续持久审批必须复用现有执行检查点和恢复机制，不能误用 boundary_turn 或另建工具恢复循环。第 12 节是后续阶段设计约束，不要求在 A 至 F 中提前修改执行 schema。遇到常规实现选择自行判断；发现当前契约确实阻塞交付时，先写最小复现与具体方案再说明。按开发文档的验收表交付实际证据和剩余限制。本次开始开发的授权不包含推送、发布或向他人发送消息。

## 12 后续持久审批与现有恢复机制的衔接

本节补充后续设计约束，不将持久审批自动加入本轮 A 至 F 范围。目标是让“工具调用尚未执行，等待用户决定，进程退出后仍可批准并继续”复用现有执行机制。实施前单独确定 ADR、数据迁移与公开契约；CLI 只负责展示、提交决定和订阅状态。

2026-11-26 审查修复：即时审批改为完整展示已知标量参数（总长不超过 16384 字符、敏感字段脱敏），未知/复合/超预算参数拒绝授权。重开已有 durable controls 时先建立有界订阅并处理恢复队列，结束后才读取新输入；支持恢复期间取消。存储故障终止聊天并返回非零；多轮渲染按 model_request_started 重置当前消息比较状态。以上未增加持久审批语义，回归见 test_cli、test_cli_console 和 test_run_observation。

### 12.1 当前检查点的真实语义

当前路径为：assistant 持久提交后，有工具调用则进入 `awaiting_tools`；全部工具结果提交后进入 `awaiting_boundary`；无工具调用的最终 assistant 回复直接进入 `awaiting_boundary`。

`boundary_turn` 是 `_LoopResume` 携带的包内恢复数据，不是一个审批状态。`Agent.run` 在该路径复用已持久化 assistant，跳过模型请求、assistant 再次提交与工具执行，直接处理续轮/steer/结束。它适用于已经完成工具阶段的边界，不能拿来继续执行尚未获准的工具。

当前代码依据（均位于 `src/pi_agent_py/`）：

| 文件与符号 | 不变量 |
| --- | --- |
| `runtime/loop.py::Agent.run` | `boundary_turn` 非空时不进入 `_execute_tool_calls` |
| `execution_domain.py::RunCheckpoint` | 只有 `awaiting_tools` 携带 unresolved tool IDs |
| `runtime/tool_recovery.py::validate_checkpoint_history` | `awaiting_model/awaiting_boundary` 不能绕过历史中的未决工具调用 |
| `runtime/distributed_execution.py::_DistributedSessionExecution._resume_claimed` | 对未决工具提交 unknown 补偿后，再重建边界并进入同一个 loop |
| `runtime/tool_recovery.py::interrupted_tool_result` | 未持久化工具结果不能推断调用失败，也不能自动重试外部副作用 |

现有记录不足以区分“还没有调用工具”和“工具已经产生副作用但没有持久结果”，所以当前统一 unknown 是保守策略。新审批机制必须引入额外证据后，才能对明确未派发的调用走不同恢复分支；旧记录继续采用原有保守语义。

### 12.2 复用范围与新增契约

| 已有机制 | 后续增量扩展 |
| --- | --- |
| Session/Run/Turn/ToolCall 身份、assistant durable 引用 | 审批绑定具体调用、工具定义版本与规范化参数摘要；参数变化必须重新审批 |
| PostgreSQL 执行记录、检查点和原子提交路径 | 保存请求、决定、有效期和明确的工具派发状态；确定审批事实与执行检查点的原子性或一致性约束 |
| operation identity、历史提交回执 | 决定提交去重；相同请求可返回原结果，冲突决定不得覆盖历史 |
| 租约、epoch 与 fencing | 等待时释放执行许可和心跳，批准后重新领取；旧执行者不能持旧批准继续派发 |
| RecoveryWorker、候选查询和现有恢复入口 | 待审批 Run 不被反复领取/执行；决定生效后可进入恢复候选，并通过同一 loop 继续工具阶段 |
| ToolCallExecutor、Gate、Sandbox、工具结果提交 | 批准后复验权限、批准有效性和工具定义，再执行原调用并沿既有路径提交结果 |

候选形态是“调用级审批记录 + Run 的持久等待状态”，但不在此冻结新增枚举和表名。工具并发已存在，不能用一个批次 bool 代表所有调用的授权。ADR 应确定部分批准、部分拒绝、审批先后顺序，以及是否允许已批准的无冲突调用先执行；必须保留现有副作用独占规则与结果提交顺序。

`ApprovalPolicy.review()` 当前只返回 approve/deny，不能靠一直 await 一个 Future 实现可关闭进程的等待，也不能把“待审批”映射成拒绝，否则 Runtime 会提交拒绝结果并向模型续轮。需要明确可恢复挂起的内部结果与控制路径，以及公开接口如何表达该能力；不得用异常名称暗中充当未经定义的状态机。

待审批是非终态。运行状态、UI 提示、`RunHandle.result()`、事件流关闭和 `run_settled` 的关系需要在 ADR 中一起定义；不把正常挂起报告成 completed、failed 或 cancelled。释放执行许可与关闭 CLI 的 Session 租约也不是同一件事，不混用两种生命周期。

审批决定提交与工具执行分开：决定通过明确的应用/存储接口记录，不要求保留等待期间的执行 epoch；实际派发必须重新取得当前有效许可，并检查取消、到期和并发决定。审批权限仍由宿主策略验证，不因知道 ToolCall ID 就自动获得批准权限。

### 12.3 工具派发边界与恢复分流

建议后续以以下语义制定状态转换和测试，具体名称由 ADR 决定：

```text
assistant 与 tool call 已持久化
    -> 调用校验与审批请求持久化
    -> 等待决定并释放执行资源
    -> 决定生效、重新领取执行许可
    -> 复验批准与 Gate
    -> 在副作用前持久记录派发标记
    -> 执行原工具、提交结果
    -> 全批次结果齐备后进入 awaiting_boundary
```

| 恢复时的持久证据 | 行为 |
| --- | --- |
| 明确待审批、没有派发标记 | 保持等待，不请求模型、不执行工具、不提前补 unknown |
| 已批准且未派发 | 重新取得许可并复验；有效时进入原调用的工具执行阶段，不重发模型请求 |
| 已拒绝或批准过期、尚未派发 | 按定义提交拒绝/到期结果或重新请求审批；ADR 必须固定选择，不自动批准 |
| 工具结果已持久提交 | 使用原结果，不重复执行 |
| 有派发标记但无持久结果，或旧记录缺少可信状态 | 沿用 unknown；除非工具提供专门的幂等/结果查询契约，否则不自动重跑 |
| Run 已取消 | 不能因迟到批准重新激活或派发 |

派发标记必须在副作用之前成功持久化；保存失败时零派发。先记录再执行仍存在“标记已保存但尚未真正调用”的崩溃窗口，所以 dispatched 无结果必须保守视为 unknown，不能据此声称外部操作一定发生。等待审批时已明确未派发的调用，才有证据安全续执行。

数据库 operation identity 只能证明其覆盖的提交幂等，不能单独保证发邮件、扣款等外部副作用 exactly-once。工具支持时传递稳定幂等键或查询原结果；否则保留 unknown 与人工处置。批准后也不能由 CLI 直接执行工具绕过这些边界。

### 12.4 后续阶段的实施与验收

按“纯状态转换/契约测试 -> 持久化 codec 和迁移 -> 同一 loop 的工具阶段恢复 -> Worker 候选与许可生命周期 -> CLI 接入”推进。先用内存 Store、FakeProvider、FakeTool 和可注入时钟完成确定性切片，再显式验证本地 PostgreSQL/Redis，默认命令不启用外部服务或付费模型。

至少覆盖：

1. 审批前退出与重开，保持等待，模型和工具请求数不增加。
2. 批准后、派发前崩溃，重新领取后执行原调用，assistant 不再次提交。
3. 派发标记前后、外部副作用后、工具结果提交前后的崩溃窗口与 unknown 分流。
4. 重复批准、批准/拒绝冲突、取消与批准竞争、到期、参数或工具版本变化。
5. 失租、旧 epoch、旧 worker 收到迟到批准、Worker 不对待审批 Run 热循环领取。
6. 同一批次部分结果已提交、部分待审批，恢复后已有结果与副作用均不重复。
7. 旧格式会话/执行记录仍按原 unknown 策略恢复，`awaiting_boundary` 不允许未决调用的校验继续有效。
8. 有幂等键的外部工具与不支持幂等的工具分别验证，不能用 fake 的计数结果证明真实 exactly-once。

持久审批落地后再增加列出待审批、提交决定、恢复订阅等 CLI 命令；它们调用公开应用接口，不读取 PG 内部表或通过本地 sidecar 替代 durable 审批事实。其实现需要显式开启这一后续阶段，不能在交付即时审批时顺手扩大范围。

## 13 实施记录（2026-11-25）

2026-11-26 审查修复验证：CLI 测试由初版 59 项增至 68 项，全部通过；运行观察测试 9 项通过（含新增的关闭后排空回归），本轮共新增 10 项回归。Ruff、strict mypy（93 个模块）及 `git diff --check` 通过。测试均离线；真实 Windows 终端手工验收仍保留下面的未验证说明。

已交付：

- `src/pi_agent_py/cli/`：entrypoint、assembly、console、approval、sessions；`[project.scripts] pi-agent-py` 与 `python -m pi_agent_py.cli`。
- `check` / `chat` / `run`；显式 `--config`、`--env-file`、`--data-dir`、`--session`、`--profile`；退出码 0/1/2/130。
- 每会话独立 JSONL 文件、CLI ID 校验、sidecar `O_CREAT | O_EXCL` 占用锁、陈旧锁人工处理；不覆盖损坏日志。
- 有界 RunHandle 事件流；`run` 缓冲最终答案；`chat` 流式文本、工具状态、审批、用量；事件丢失提示与权威答案。
- `ConsoleApprovalPolicy` 进程内即时审批；`run` 默认拒绝；Ctrl+C/EOF/取消/关闭顺序。
- `FakeTool`；`tests/test_cli.py`、`test_cli_console.py`、`test_cli_sessions.py`、`test_cli_architecture.py`（含真实子进程锁竞争，共 59 项）；`examples/62_agent_cli_offline.py`；`tutorials/60-agent-cli.md`；ADR 0061；README/architecture/learning-path/knowledge-map/upstream-mapping/roadmap/CHANGELOG 同步。
- 安装产物：editable 安装后的 `pi-agent-py --help` 与模块帮助一致；wheel 安装到隔离环境后的离线验证见最终交付报告。

未验证/限制：

- 真实终端 Windows 手工 Ctrl+C、审批中 Ctrl+C、PowerShell EOF、输出重定向与连续启动/退出尚未由自动化环境执行；离线测试使用注入 reader/coordinator，不能替代真实终端事件语义。
- 即时审批不持久化；关闭 CLI 后不能复用批准，也不支持“退出后批准并继续原工具调用”。
- sidecar 锁只约束遵守同一协议的 CLI；JSONL 本身仍不是通用多写者存储。
- 本轮未实现 TUI、Web/SSE、JSON/RPC 输出、inspect、多用户、后台守护或分布式执行 CLI。第 12 节仍是后续 durable 审批的设计约束，本轮未修改执行 schema。
