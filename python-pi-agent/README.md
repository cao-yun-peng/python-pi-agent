# pi-agent-py

一个教学优先、模块化、可复用的 Python Agent Harness：从能完整看懂的最小循环开始，逐层加入工具、会话、上下文压缩、权限、沙箱、插件、观测、评测与多 Agent 协作。

| | |
|---|---|
| 版本 | `0.8.0`，0.x 期间稳定入口为 `pi_agent_py.api` |
| 环境 | Python 3.11 / 3.12 / 3.13，Windows 与 Linux |
| 验证 | 900+ 个离线测试（集成用例默认跳过）、Ruff、strict mypy；默认不联网、不产生 API 费用 |
| 材料 | 68 章教程 · 72 个示例 · 69 个 ADR |

[项目首页与实验结论](../README.md) · [V10 写前审批与冻结回放](evaluation/domains/tau2_retail/PREWRITE.zh.md)

安装后运行 `pi-agent-py repair demo`，可离线演示真实 Git 修改、质检返工和独立验收。详见[Repair CLI 与离线报告](tutorials/74-repair-cli.md)。

## 30 秒跑通

Windows PowerShell，在仓库根目录执行：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
Set-Location .\python-pi-agent
python -m pip install -e ".[dev,mcp,otel]"
python examples\01_minimal_loop.py
python -m unittest discover -s tests -q
```

Linux Bash，在仓库根目录执行：

```bash
python3.11 -m venv .venv
source .venv/bin/activate
cd python-pi-agent
python -m pip install -e ".[dev,mcp]"
python examples/01_minimal_loop.py
python -m unittest discover -s tests -q
```

已经安装 `httpx` 依赖时，也可以不安装包、直接用源码目录运行：

```powershell
$env:PYTHONPATH = (Resolve-Path .\python-pi-agent\src).Path
.\.venv\Scripts\python.exe -m unittest discover -s .\python-pi-agent\tests -v
.\.venv\Scripts\python.exe .\python-pi-agent\examples\01_minimal_loop.py
```

示例 01 的预期输出：

```text
你好，我是最小 Agent。

--- trace ---
live    run_started
durable message_committed
capability context_prepared
live    model_request_started
live    text_delta
live    text_delta
live    model_request_finished
durable message_committed
live    run_completed
live    run_settled
```

## 阅读路线

按目标选一条，不必从第一章顺序读到最后一章。

| 路线 | 你会得到什么 | 章节 |
|---|---|---|
| A. 最小核心 | 一次 run 如何消费流、提交消息、进入 settled | 01–03、14 |
| B. 状态与恢复 | durable event log、replay、控制面、压缩与恢复 | 04–13、15–19 |
| C. 组装与扩展 | 配置、Catalog、Builder、插件、Middleware、工具与沙箱 | 20–34、39–44、55–57 |
| D. 专题（可选） | MCP、分布式执行、SWE-bench 评测、离线轨迹检视、受控消融与运维 | 35–38、45–54、58–59、61–62 |

逐章链接见文末[附录](#附录逐章索引)。想直接读代码，可以从[架构文档的五个入口](docs/architecture.md#读代码的五个入口)开始。

读代码被某个语言特性或并发用法绊住时，先查[知识组块索引](docs/knowledge-chunks.md)：它按"缺哪个组块会在哪里卡住"列出 45 个可独立补齐的小块，并给出症状索引与最小启动包。

## 已经具备

- **模型**：DeepSeek / Kimi / GLM / 千问 Chat Completions、TiMi Responses，以及 route / retry / backoff / fallback 组合层。
- **工具**：schema 校验 → 审批 → 声明式 Gate → 执行，Docker 进程沙箱，六个 workspace 文件工具。
- **应用接入**：可安装的 `pi-agent-py` 文本 CLI，支持 `check`、交互式 `chat`、单次 `run`、只读离线检视 `inspect`（导出诊断 JSON 与零外联防 XSS 单文件 Time-Travel HTML）、JSONL 会话重开、进程占用锁、流式/工具状态与终端即时审批。
- **状态**：append-only durable log 作为唯一事实来源，支持 replay、fork、手动与自动 compaction、未决工具调用恢复。
- **扩展**：事务化 PluginHost、Session 级插件租约、两阶段 Middleware、类型化 `@tool` 装饰器、MCP stdio / HTTP。
- **观测**：run 级事件订阅、脱敏与隔离 sink、可选 OpenTelemetry、缓存感知双口径计费、基于 Durable Log 的离线停滞/死循环检测与会话级熔断 Hook。
- **效率与监督**：缓存经济学动态掩码、状态感知分段压缩、受限只读批量脚本工具（PTC）、独立只读质检 Agent（Fresh-Context Verifier · Default-FAIL）与产物落盘式 Subagent。
- **跨域评测**：通过 `pi_agent_py.api` 接入编码与零售场景，支持 SWE-bench 补丁验收、自建 20 题零售任务和基于 Sierra τ²-bench 的 114 题本地修订集。
- **可选分布式切片**：PostgreSQL 会话/执行存储、Redis 租约与心跳、受监督恢复 Worker（需显式接线，不承诺生产 HA）。

<details>
<summary>纵向切片一览</summary>

```text
用户输入 -> 消息历史 -> ModelProvider -> 流式事件 -> Assistant 消息 -> settled
逻辑模型请求 -> RoutePolicy -> retry/backoff -> compatible fallback -> attempt trace
DeepSeek/Kimi/GLM Chat Completions -> Provider adapter -> 通用模型事件 -> Agent Loop
TiMi Codex/GPT/Grok Responses -> typed SSE + opaque state -> Agent Loop
agent.yaml + api_key_env -> process env / .env -> 强类型 Provider config
Loaded config + AgentProfile -> AgentRuntimeBuilder -> AgentRuntime -> RuntimeSession lease
模型 ToolCall -> schema 校验 -> 权限审批 -> 工具执行 -> ToolResult -> 模型续写
SessionStore -> 加载历史 -> Agent Loop -> 逐消息提交 -> 下一轮恢复
消息提交 -> DurableSessionEvent -> 有序事件日志 -> replay -> SessionSnapshot
JSONL -> 严格反序列化 -> durable events -> replay -> 跨进程恢复
历史前缀 -> SessionStore.fork -> 独立 durable log -> 分支继续追加
完整历史 -> ContextStrategy -> ContextPlan -> 单次模型请求投影
完整历史 -> turn 分组 -> token budget -> 最近完整上下文投影
旧完整 turns -> 摘要策略 -> context_compacted event -> replay -> 重启后恢复
候选上下文 -> token threshold policy -> run 前/工具续轮前 durable compaction
PluginFactory -> 原子注册 -> Tool / 有序 Hook -> Agent 组装 -> 逆序释放
EventSink -> 异常隔离 -> 日志脱敏 -> 有界后台投递 -> 显式关闭
AgentEventEnvelope -> version/time/source/correlation -> spans -> durable event join
ToolCall -> ToolExecutionContext -> ApprovalPolicy -> ToolExecutionGate -> ToolOutput
DurableSessionEvent -> event/run/turn identity -> provenance -> schema v4 replay
AgentSession -> dispatcher -> steer / follow-up / abort -> settled / idle
agent.yaml -> coding_profile -> BashTool -> SandboxedBashExecutor -> Docker workspace
```

</details>

## 尚未提供

- 没有全屏 TUI、Web/SSE 参考应用或交互式 JSON/RPC 输出模式；CLI 是普通文字交互，日志检视由离线只读 `pi-agent-py inspect` 提供。
- JSONL 存储本身没有跨进程文件锁；CLI 只提供遵守同一协议的 sidecar 占用保护，不能当通用多写者存储。
- 沙箱是 Docker 进程隔离，不是 OS 级文件隔离，也没有 `danger-full-access` 模式。
- 工具并发默认关闭（`max_concurrent_tool_calls=1`）。
- 没有结构化输出、跨请求 durable 人工审批、多租户凭据隔离。
- 分布式能力是显式接线的切片，不承诺生产 HA 或外部副作用 exactly-once。

## 历史与决策

- 变更历史：[CHANGELOG.md](CHANGELOG.md)
- 当前架构：[docs/architecture.md](docs/architecture.md)
- 设计取舍：[docs/adr/](docs/adr/)
- 学习顺序：[docs/learning-path.md](docs/learning-path.md) · 覆盖度：[docs/knowledge-map.md](docs/knowledge-map.md) · 上游对照：[docs/upstream-mapping.md](docs/upstream-mapping.md)

## 下游如何接入

下游应用通过 `pi_agent_py.api` 导入 Builder、Runtime、组件规格和扩展端口。稳定导出清单见 [api.py](src/pi_agent_py/api.py)。应用可用 `AgentRuntimeBuilder.with_provider()` 注入自己的 `ModelProvider`，通过 `PluginAPI` 注册工具和 Hook，并通过 `EventSink` 观察运行。

[应用组装示例](examples/24_application_runtime.py) 演示同一 Session 的复用和独立 Agent。离线测试替身由 `pi_agent_py.testing` 提供。CLI 参考应用见[第 60 章](tutorials/60-agent-cli.md)与[离线示例 62](examples/62_agent_cli_offline.py)。

`RuntimeSession.submit()` 和 `follow_up()` 返回可订阅、可定向取消的 `RunHandle`；`session.usage` 汇总本 Runtime 中该 Session 的用量。参见[观测示例](examples/30_run_observation.py)和[教程](tutorials/29-run-observation.md)。OpenTelemetry 适配器可通过 `pip install ".[otel]"` 安装。

按角色或租户选择 Session 组件时，注册 `SessionSpecResolver` 并向 `open_session(..., request=SessionOpenRequest(...))` 传递选择信息。组件规格包含工具、Provider、prompt 和观察 metadata，运行入口及事件可通过[双角色示例](examples/31_session_spec.py)和[第 30 章](tutorials/30-session-spec.md)学习。

通过 YAML 启用自定义工具或 Hook 时，可注册 CapabilityRegistration，并把 capability_catalog 传给加载器与 Builder。[配置驱动能力示例](examples/33_configured_capability.py)展示初始化、工具调用、关闭和失败回滚，[第 32 章](tutorials/32-configured-capabilities.md)解释完整契约。

通过 YAML 接入自定义模型供应商时，为 ProviderRegistration 提供 `parse_settings` 和 `factory`，并把同一 Catalog 传给配置加载器与 Builder。[外部 Provider 示例](examples/32_registered_provider.py)和[第 31 章](tutorials/31-registered-provider-settings.md)可离线运行。

## 接入远端工具（MCP）

MCP tools 支持显式插件或 YAML capability 接入，包含真实 stdio、Streamable HTTP、独立连接 owner、输入/输出校验及结果预算。安装 `.[mcp]` 后运行 [stdio 示例 38](examples/38_mcp_stdio_tools.py)、[HTTP 示例 39](examples/39_mcp_http_tools.py)或 [YAML 示例 40](examples/40_mcp_yaml_tools.py)；三者使用本地 fixture 和 FakeProvider。学习顺序为 [Fake 切片](tutorials/36-mcp-fake-tools.md) → [SDK/传输](tutorials/37-mcp-sdk-transports.md) → [配置与秘密边界](tutorials/38-mcp-configured-capability.md)。默认 Catalog 不自动启用 MCP；应用需显式提供连接策略、秘密来源、审批与 Gate。真实进程/loopback 集成通过 `PI_AGENT_MCP_INTEGRATION=1` 单独开启，不访问付费模型。

## Agent CLI 参考应用

安装基础包即可使用帮助、配置检查和单次运行；交互式 `chat` 需要可选终端依赖：

```powershell
python -m pip install -e ".\python-pi-agent[cli]"
pi-agent-py --help
pi-agent-py check --config agent.yaml --env-file .env
pi-agent-py run --config agent.yaml --env-file .env --data-dir .cache\pi-agent "你好，请介绍一下你能做什么"
pi-agent-py chat --config agent.yaml --env-file .env --data-dir .cache\pi-agent
pi-agent-py inspect --data-dir .cache\pi-agent --session <SESSION_ID> --html .tmp\inspect.html
```

`chat` 使用 `--profile assistant|coding`；默认 assistant 不启用工具，配置含 capability 时会明确要求改用 coding。`--session <ID>` 只打开已有会话，不存在直接失败；会话文件位于 `<data-dir>\sessions\<ID>.jsonl`，CLI 生命周期内持有 sidecar 占用锁，第二个进程会明确失败。数据目录可能包含私有会话内容，不应提交到 Git。

审批是**进程内即时审批**：只接受明确的 `y/yes`，`n/no` 和空输入拒绝；`run` 使用默认拒绝策略，不会在重定向场景卡在隐藏输入。退出 CLI 后不能复用批准，也不存在跨进程 durable 审批。完整命令、退出码、输入取消、锁和恢复边界见[第 60 章](tutorials/60-agent-cli.md)、[ADR 0061](docs/adr/0061-cli-reference-application.md)；离线演示运行[示例 62](examples/62_agent_cli_offline.py)。离线轨迹对齐、KV Prefix 破坏诊断与 Time-Travel HTML 检视器见[第 61 章](tutorials/61-trajectory-inspection.md)、[ADR 0062](docs/adr/0062-offline-trajectory-inspection.md) 与[离线示例 63](examples/63_trajectory_inspector.py)。

## 连接真实模型

以下命令在仓库根目录执行。

连接 DeepSeek：

```powershell
$env:DEEPSEEK_API_KEY = "你的密钥"
.\.venv\Scripts\python.exe .\python-pi-agent\examples\02_deepseek_chat.py
```

默认使用当前官方模型名 `deepseek-flash`，可通过 `DEEPSEEK_MODEL` 修改。详见[第二章：DeepSeekProvider](tutorials/02-deepseek-provider.md)。

千问平台已接入默认 ProviderCatalog：在同一份 `agent.yaml` 中设置 `name: qianwen`、`model: deepseek-v4.1-flash` 和 `api_key_env: DASHSCOPE_API_KEY`，既有配置入口即可运行。`agent.yaml.example` 提供配置，兼容文本模型可修改 model 与适用选项；平台专属能力仍受适配范围限制。见[第 57 章](tutorials/57-qianwen-provider.md)和[默认离线示例 60](examples/60_qianwen_runtime.py)。

使用仓库顶层 YAML + `.env` 统一配置 DeepSeek/Kimi/GLM/TiMi：

```powershell
Copy-Item .\agent.yaml.example .\agent.yaml
$env:PYTHONPATH = (Resolve-Path .\python-pi-agent\src).Path
python .\python-pi-agent\examples\22_provider_configuration.py set-key
python .\python-pi-agent\examples\22_provider_configuration.py check
```

YAML 只保存 `api_key_env`，真实密钥写入被 Git 忽略的 `.env`；`check` 只打印脱敏值和来源。TiMi 使用 `name: timicc`、`TIMI_CC_API_KEY`，并要求显式填写 key 分组实际可用的 Codex/GPT/Grok 模型名。详见[顶层 Provider 配置教程](tutorials/21-provider-configuration.md)、[GLM 标准 API 适配教程](tutorials/22-glm-standard-api.md)与 [TiMi Responses API 适配教程](tutorials/23-timicc-responses-api.md)。

## 最小 HTTP SSE 客户端

想先看清"线路上到底传了什么"，可以运行不依赖 Agent 框架的最小客户端：

```powershell
# 离线 fixture，不访问网络
.\.venv\Scripts\python.exe .\python-pi-agent\examples\21_minimal_http_sse.py
# 真实调用
$env:DEEPSEEK_API_KEY = "你的密钥"
.\.venv\Scripts\python.exe .\python-pi-agent\examples\21_minimal_http_sse.py --live
```

## 开发与 CI

在仓库根目录创建并激活开发用虚拟环境。Windows PowerShell 使用 `py -3.11 -m venv .venv` 和 `.\.venv\Scripts\Activate.ps1`，Linux 使用 `python3.11 -m venv .venv` 和 `source .venv/bin/activate`。进入 `python-pi-agent` 后运行：

```sh
python -m pip install -e ".[dev,mcp]"
python -m unittest discover -s tests -v
python -m ruff check src tests
python -m mypy
```

GitHub Actions 在 Linux 和 Windows 上用 Python 3.11、3.12、3.13 安装包并执行离线测试。静态检查使用 Python 3.11，Ruff 检查源码与测试。直接运行 `python -m mypy` 会以 strict 模式递归检查整个 `src/pi_agent_py`，新增和迁移模块无需维护名单。开发依赖包含 YAML 和 JSON Schema 的类型声明。常规 CI 中 Docker 集成测试保持跳过，本地可通过 `PI_AGENT_DOCKER_IMAGE` 显式启用。

## 专题说明

类型化工具声明见[第 33 章](tutorials/33-tool-decorator.md)与[示例 34](examples/34_tool_decorator.py)；组合检索投影和结果截断见[第 34 章](tutorials/34-middleware.md)与[示例 35](examples/35_middleware.py)。两者均离线运行。

远端工具接入前的通用契约见[第 35 章](tutorials/35-generic-tool-adapter-seams.md)和[示例 36](examples/36_generic_tool_seams.py)：可替换 schema 校验、插件观察借用、工具 run/turn 身份与未知超时结果。完整校验器需可选安装 `[jsonschema]`，基础 API 无该依赖仍可导入。

workspace 文件端口和 `read` 工具见[第 39 章](tutorials/39-workspace-read.md)与[示例 42](examples/42_workspace_read.py)。默认以内存文件和 FakeProvider 离线展示分页、版本、错误与事件；显式选择本地 Docker Python 镜像可读取真实 workspace。`read_only_profile()` 放行已注册的 read/ls/find/grep，`coding_profile()` 支持显式注册的 Bash 与六个文件工具。

`write/edit/ls/find/grep` 见[第 40 章](tutorials/40-workspace-file-tools.md)和[示例 43](examples/43_workspace_file_tools.py)。写入需显式 allow_write 与审批，覆盖检查版本，结果未知不自动重试；查询具有扫描与输出预算，grep 首版为字面量搜索。文件内容通过沙箱 stdin 传输，不拼接 Shell。

工具并发（[第 55 章](tutorials/55-concurrent-tool-waves.md)）与受限子会话（[第 56 章](tutorials/56-restricted-subagents.md)）默认关闭，需要显式配置；分布式执行、租约与恢复 Worker 同样是可选接线，默认 Runtime 保持本地模式，阅读顺序见第 47–54 章，设计见 ADR 0049–0056。

### 模型请求持久化与离线还原

显式用 `RecordingModelProvider` 包装 Provider，可把请求变换后的消息、工具定义、请求身份和显式公共模型设置保存到独立 `FileModelRequestStore`。记录成功后才调用 Provider；读取不运行模型、工具或原检索插件。Session 消息日志继续保存长期会话状态，请求快照独立保存临时 RAG 输入；已有 Session JSONL 格式不变。

运行[示例 44](examples/44_request_recording.py)完成记录进程退出、删除检索源、另一个进程离线还原。用法、失败/取消语义、重试包装位置与数据保留责任见[第 42 章](tutorials/42-recorded-model-requests.md)；设计见 [ADR 0044](docs/adr/0044-recorded-model-requests.md)。

### 静态系统提示词

`coding_profile()` 提供短基础说明，并按最终工具集组合 `ToolDefinition.prompt_guidelines`；minimal 默认无角色。用 `AgentProfile(prompt_spec=SystemPromptSpec(...))` 提供结构化配置；Builder 的 `with_system_prompt(text)` 完整替换，`with_system_prompt(None)` 禁用。新会话持久化最终文本，恢复沿用历史。见[第 43 章](tutorials/43-static-system-prompts.md)、[示例 45](examples/45_static_system_prompt.py)和 [ADR 0045](docs/adr/0045-static-system-prompts.md)。请求快照写 v2 并继续读取 v1。

`ModelCompactionStrategy` 的默认摘要模板提供八个任务恢复章节，区分已完成、计划、阻塞和关键证据；自定义 system_prompt 仍可完整覆盖。见[第 44 章](tutorials/44-structured-compaction-prompts.md)、[离线示例 46](examples/46_structured_compaction.py)与 [ADR 0046](docs/adr/0046-structured-compaction-prompts.md)。

## SWE-bench Lite 评测适配

从零上手和本次完整运维经验见[第 59 章 SWE-bench 低预算测评操作手册](tutorials/59-swebench-operations.md)：软件分工、数据与镜像、千问 DeepSeek、gold 预检、真实修复、红绿和官方判分、超时反馈、费用护栏、Windows 排障及证据读取。可复用配置和冻结/运行脚本在[测评配方](evaluation/recipes/qianwen-swebench/README.md)；先执行无费用自检，再显式开始真实模型。

应用入口 `examples/47_swebench_evaluation.py` 提供 demo、固定 revision 的 prepare、单题 run 和官方 grade。先运行 `demo --output ../.tmp/swe-demo-001`（在包目录中）；它只用 FakeProvider，生成请求快照、会话、trace 和补丁，不代表真实任务成功率。真实 Docker/模型接入与 gold baseline 步骤见[第 45 章](tutorials/45-swebench-evaluation.md)。可选 `[eval]` 安装数据下载依赖和固定版本的官方判分器；Windows LF 传输兼容与真实 gold baseline 证据见同章。

正式评测使用仓库根目录的 `eval.yaml.example` 和应用配置中的 `resilience`。单题 `run` 要求新目录，串行 `batch --resume` 跳过已完成题，未完成题用剩余预算重新执行。可选 `--gold-preflight` 和 `--verify`。先运行[离线批次示例 48](examples/48_serial_evaluation.py)，再阅读[第 46 章](tutorials/46-serial-evaluation.md)。

受控消融用固定变体（`g0`–`g4`）一次只改一个请求投影杠杆，并把变体写入 case/batch identity 以阻止跨臂续跑；自动压缩的摘要请求复用同一录制 Provider 与限流器，按 `purpose="compaction"` 落盘并计入 token 与已用请求。离线 `compare` 只读各臂 `batch.json`/`state.json`，校验题目集合与除变体外的 identity 后输出固定分母 resolved、harness-valid 诊断分母、gained/lost、category 转移与逐题矩阵。见[第 62 章](tutorials/62-controlled-ablation.md)、[ADR 0063](docs/adr/0063-controlled-ablation-and-arm-comparison.md) 与[离线示例 64](examples/64_ablation_compare.py)。

## 附录：逐章索引

**A. 最小核心**：[01 最小循环](tutorials/01-minimal-agent-loop.md) · [02 DeepSeek Provider](tutorials/02-deepseek-provider.md) · [03 工具调用](tutorials/03-tool-calling.md) · [14 审批与执行 Gate](tutorials/14-tool-execution-security.md)

**B. 状态与恢复**：[04 会话存储](tutorials/04-session-runtime.md) · [05 Durable Event Log](tutorials/05-durable-event-log.md) · [06 JSONL 持久化](tutorials/06-jsonl-persistence.md) · [07 会话分叉](tutorials/07-session-fork.md) · [08 ContextStrategy](tutorials/08-context-strategy.md) · [09 Token Budget](tutorials/09-token-budget-context.md) · [10 Durable Compaction](tutorials/10-durable-compaction.md) · [11 自动压缩](tutorials/11-automatic-compaction.md) · [12 插件系统](tutorials/12-plugin-system.md) · [13 安全事件观察](tutorials/13-safe-event-observation.md) · [15 Provenance](tutorials/15-durable-event-provenance.md) · [16 控制状态机](tutorials/16-agent-session-control.md) · [17 Durable Controls](tutorials/17-durable-session-controls.md) · [18 ProviderRequestContext](tutorials/18-provider-request-context.md) · [19 Session 插件](tutorials/19-session-aware-plugins.md)

**C. 组装与扩展**：[20 进程沙箱](tutorials/20-workspace-process-sandbox.md) · [21 Provider 配置](tutorials/21-provider-configuration.md) · [22 GLM](tutorials/22-glm-standard-api.md) · [23 TiMi Responses](tutorials/23-timicc-responses-api.md) · [24 Retry/Backoff/Router](tutorials/24-provider-resilience.md) · [25 AgentRuntime 与生命周期](tutorials/25-application-runtime-assembly.md) · [26 Bash 契约](tutorials/26-bash-tool-contract.md) · [27 Docker Bash](tutorials/27-docker-bash-executor.md) · [28 配置化 Bash Runtime](tutorials/28-configured-bash-runtime.md) · [29 运行观察](tutorials/29-run-observation.md) · [30 SessionSpec](tutorials/30-session-spec.md) · [31 注册外部 Provider](tutorials/31-registered-provider-settings.md) · [32 配置驱动 capability](tutorials/32-configured-capabilities.md) · [33 类型化工具](tutorials/33-tool-decorator.md) · [34 Middleware](tutorials/34-middleware.md) · [39 workspace read](tutorials/39-workspace-read.md) · [40 文件工具](tutorials/40-workspace-file-tools.md) · [41 契约归属](tutorials/41-contract-ownership-and-dependencies.md) · [42 请求记录](tutorials/42-recorded-model-requests.md) · [43 系统提示词](tutorials/43-static-system-prompts.md) · [44 压缩提示词](tutorials/44-structured-compaction-prompts.md) · [55 并发工具波次](tutorials/55-concurrent-tool-waves.md) · [56 受限子会话](tutorials/56-restricted-subagents.md) · [57 千问 Provider](tutorials/57-qianwen-provider.md) · [60 Agent CLI](tutorials/60-agent-cli.md)

**D. 专题**：[35 通用工具接缝](tutorials/35-generic-tool-adapter-seams.md) · [36 MCP Fake 切片](tutorials/36-mcp-fake-tools.md) · [37 MCP 传输](tutorials/37-mcp-sdk-transports.md) · [38 MCP YAML](tutorials/38-mcp-configured-capability.md) · [45 SWE-bench 评测](tutorials/45-swebench-evaluation.md) · [46 串行评测](tutorials/46-serial-evaluation.md) · [47 执行日志契约](tutorials/47-execution-journal-contracts.md) · [48 共享会话 codec](tutorials/48-shared-session-codec.md) · [49 PostgreSQL 会话存储](tutorials/49-postgres-session-store.md) · [50 PostgreSQL 执行存储](tutorials/50-postgres-execution-storage.md) · [51 Redis 租约与心跳](tutorials/51-redis-leases-heartbeat.md) · [52 分布式 Runtime 恢复](tutorials/52-distributed-runtime-resume.md) · [53 恢复 Worker](tutorials/53-session-recovery-workers.md) · [54 开发环境与 benchmark](tutorials/54-distributed-dev-benchmark.md) · [58 评测超时恢复](tutorials/58-evaluation-timeout-recovery.md) · [59 SWE-bench 运维](tutorials/59-swebench-operations.md) · [61 离线轨迹检视](tutorials/61-trajectory-inspection.md) · [62 受控消融与臂对比](tutorials/62-controlled-ablation.md)
