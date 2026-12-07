# 外部 Agent 桥接（Codex / Qoder）设计草案

- 状态：**Proposed（草案）**，2026-11-30。尚未实现，也未接受为 ADR。
- 范围：让 `python-pi-agent` 里的模型通过一个受策略约束的工具，把任务派发给本机的 Codex CLI / Qoder CLI，并拿回最终结论；不改造主循环。
- 参考：`agent-autoloop` 的 Agent 插件、会话续接和 ACP 接法。

## 1. 一句话结论

**不要集成 GUI 客户端，集成它们的 headless CLI。** 在 `capabilities` 下新增 `external_agents` 能力，用一个 `external_agent` 工具把 Codex/Qoder 当作“外部工具型 Agent”调用；命令、工作目录、环境变量和权限都由应用配置决定，模型只能填 prompt、agent 名和受限的 access 级别。

## 2. 本机事实核查（2026-11-30）

| 对象 | 现状 | 结论 |
|---|---|---|
| Codex CLI | `codex-cli 0.147.0`，npm 装在 `C:\Users\86135\AppData\Roaming\npm` | 可直接用 |
| Codex 原生 exe | `...\@openai\codex\node_modules\@openai\codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe` | 子进程适配器应优先用它，避免 `.cmd` 需要 shell |
| Codex headless | `codex exec [PROMPT]`，支持 `--json`、`-C/--cd`、`-s/--sandbox`、`-m/--model`、`--skip-git-repo-check`、`--output-last-message`、`resume <SESSION_ID>`、`--ephemeral` | 主通道 |
| Codex MCP | `codex mcp-server`（stdio） | 可选快速验证，但不是零代码 |
| Codex app-server | `codex app-server`（实验性 JSON-RPC） | 后续更深的集成备选 |
| Qoder 桌面版 | 0.5.21，装在 `E:\BaiduNetdiskDownload\Qoder\Qoder CN`，只有 Electron 主程序和 Launcher，无 `bin/`、无 CLI | **GUI 不能被脚本直接指挥** |
| Qoder CLI | 独立产品，需另装：`irm https://qoder.com/install.ps1 \| iex` | 支持 `-p`、`--output-format json/stream-json`、`--permission-mode`、`--resume`/`--session-id`、`--cwd`、`--acp` |

> 本机实测：在 DSH 的 `workspace-write` 沙箱里启动 `codex mcp-server` 失败，原因是 `C:\Users\86135\.codex\state_5.sqlite` 只读。**外部 CLI 需要可写的自己的 home**，这是本方案最重要的运行前提，见第 8 节。

## 3. 三条路线与取舍

| 路线 | 覆盖 | 代码量 | 能力 | 结论 |
|---|---|---|---|---|
| A. 复用 MCP 客户端接 `codex mcp-server` | 仅 Codex | 小（但需把 MCP capability 接进默认 Catalog） | 拿最终答复、按 thread 续聊；无细粒度事件 | 适合先用一天做验证 |
| B. CLI 适配器（`codex exec --json` / `qoder -p`） | Codex + Qoder | 中 | 最终答复、session id、用量、工具/命令事件、权限映射 | **第一阶段推荐** |
| C. ACP 客户端（`qoder --acp`；Codex 走 ACP 适配器或 app-server） | 两者 | 大 | 流式消息、工具调用、权限请求回传审批、会话 load/fork、cancel | 终态，放到第三阶段 |

`agent-autoloop` 的做法正好对应：`plugins/codex/agent.ts` ≈ B；`plugins/acp/agent.ts` ≈ C；它的“挂起零消耗”属于后台任务模型，见第 9 节。

MCP 路线在本仓库不是“改 YAML 就能用”：`default_capability_catalog()` 目前只注册了 `bash`，MCP 需要显式传入带 `mcp_capability_registration(...)` 的 Catalog（或改 `cli/assembly.py`）。因此 A 路线也需要一次小改动，只是比 B 少。

## 4. 模块边界

遵循本仓库的 Definition → Provider → Consumer → Lifecycle → Evidence：

```text
runtime/loop.py
  └─ Tool: external_agent                    # 模型可见契约
       └─ tools/external_agents/tool.py      # Consumer：参数校验、结果投影
            ├─ tools/external_agents/registry.py   # 已配置 agent 的白名单与查找
            ├─ tools/external_agents/codex.py      # Provider：argv + JSONL 解码
            ├─ tools/external_agents/qoder.py      # Provider：argv + JSON 解码
            └─ tools/external_agents/process.py    # 子进程、超时、取消、输出上限
application/capabilities/external_agents.py       # Settings / parser / factory
```

新增文件（预计）：

| 文件 | 职责 | 约行数 |
|---|---|---|
| `tools/external_agents/contracts.py` | `ExternalAgentRequest/Event/Result`、`ExternalAgentAdapter` Protocol、稳定错误 | 150 |
| `tools/external_agents/process.py` | `create_subprocess_exec`、逐行读取、超时、取消、杀掉整棵进程树、输出截断 | 220 |
| `tools/external_agents/codex.py` | argv、JSONL 事件映射、thread id、usage | 140 |
| `tools/external_agents/qoder.py` | argv、`json`/`stream-json` 映射、session id | 140 |
| `tools/external_agents/tool.py` | `Tool` 实现、JSON Schema、结果汇总 | 160 |
| `application/capabilities/external_agents.py` | YAML 解析、注册、生命周期 | 180 |

不改 `runtime/`、`domain.py`、`ports.py`。如后续需要把“外部 Agent”抽象成端口，再把 Protocol 提升到 `ports.py`；首版保持在 `tools/` 内部，避免为单一实现扩核心。

## 5. 契约草案

```python
# tools/external_agents/contracts.py
Access = Literal["read-only", "workspace-write"]

@dataclass(frozen=True, slots=True)
class ExternalAgentRequest:
    agent: str                  # 配置里的名字，如 "codex"
    prompt: str
    workspace: Path             # 已解析、已确认在 workspace_root 内
    access: Access
    session_id: str | None = None
    timeout_seconds: float = 900.0
    model: str | None = None

@dataclass(frozen=True, slots=True)
class ExternalAgentEvent:
    kind: Literal["started", "text", "tool", "usage", "error"]
    text: str = ""
    data: Mapping[str, object] = field(default_factory=dict)

@dataclass(frozen=True, slots=True)
class ExternalAgentResult:
    agent: str
    session_id: str | None
    final_text: str
    events: tuple[ExternalAgentEvent, ...]
    usage: Mapping[str, int]
    exit_code: int
    output_truncated: bool

class ExternalAgentAdapter(Protocol):
    name: str
    def argv(self, request: ExternalAgentRequest) -> tuple[str, ...]: ...
    def decode(self, line: str) -> ExternalAgentEvent | None: ...
    def finish(self, exit_code: int) -> ExternalAgentResult: ...
```

工具契约（模型只能看到这些）：

```json
{
  "type": "object",
  "properties": {
    "agent": {"type": "string", "enum": ["codex", "qoder"]},
    "prompt": {"type": "string"},
    "access": {"type": "string", "enum": ["read-only", "workspace-write"]},
    "session_id": {"type": "string"},
    "timeout_seconds": {"type": "number"}
  },
  "required": ["agent", "prompt"],
  "additionalProperties": false
}
```

`ToolDefinition` 固定为：

```python
ToolDefinition(
    name="external_agent",
    description="Delegate one bounded task to a configured external coding agent.",
    input_schema=...,
    side_effects="external",
    requires_approval=True,
    retry_safe=False,
    replay_safe=False,
    timeout_seconds=None,   # 由 Tool 自己按配置上限管理，避免外层提前截断
)
```

配置里声明的 agent 名是唯一可选项；模型不能传可执行文件、参数、环境变量、cwd 或权限模式。

## 6. Codex 适配器

新会话：

```text
codex.exe exec --json --skip-git-repo-check -s <read-only|workspace-write> \
  -C <workspace> [-m <model>] -
```

续接：

```text
codex.exe exec resume --json [-m <model>] <session_id> -
```

要点：

- prompt 一律写 stdin（argv 用 `-`），不把用户/模型文本拼进命令行；这同时解决 Windows `.cmd` 的引号和注入问题。
- `resume --help` 没有 `-C`/`-s` 选项，续接沿用原 thread 的工作目录与沙箱。因此会话表必须记录 `(agent, session_id, workspace, access)`；不匹配时拒绝续接，避免把任务接到错误的目录。
- 事件（来自 `codex-rs/exec/src/exec_events.rs`）：
  - `thread.started {thread_id}` → 记录 session id
  - `item.completed {item.type="agent_message", text}` → 最终答复（可能多条）
  - `item.* {item.type="command_execution"} / "file_change" / "mcp_tool_call" / "web_search"` → 工具轨迹
  - `turn.completed {usage}` → token 用量
  - `turn.failed` / `error` → 失败
- 未知 `type` 必须容忍并计入 `unknown_events`，不能因为上游加字段就崩。
- `--json` 只输出 JSONL 到 stdout；stderr 单独有界收集，只用于诊断。

## 7. Qoder 适配器

新会话：

```text
qoder -p --output-format stream-json \
  --permission-mode <dont_ask|accept_edits|auto> \
  --cwd <workspace> [-m <model>] [--max-turns <n>]
```

续接：

```text
qoder -p --output-format stream-json --permission-mode <...> \
  --session-id <session_id>
```

要点：

- Qoder 在 headless 下**不会弹审批**：凡是需要确认的操作，要么按 `--permission-mode` 自动处理，要么被拒绝。映射见第 8 节。
- 新会话的 session id 需要从输出里取。官方没有给出稳定的 `stream-json` schema；实现前必须用一次真实运行把输出存成 fixture，再写解码器，并把它固定到 CLI 版本。首版建议先用 `--output-format json`（最终对象）降低不确定性，第二版再上流式。
- 续接用 `--session-id`；不要用 `--continue`（“最近一个会话”会跨任务串线）。

## 8. 权限、安全与运行前提

### 权限映射

| 工具参数 | Codex | Qoder | 语义 |
|---|---|---|---|
| `read-only` | `-s read-only` | `--permission-mode dont_ask` | 只读；需要确认的动作直接拒绝 |
| `workspace-write` | `-s workspace-write` | `--permission-mode accept_edits` | 可改工作区；Shell 仍受 Qoder 策略限制，需要时配 `auto` |
| 仅配置显式开启 | `--dangerously-bypass-approvals-and-sandbox` | `--permission-mode bypass_permissions` | 不做默认值，不暴露给模型 |

### 安全规则

1. **审批**：`requires_approval=True`，默认 `DenyByDefaultApprovalPolicy` 会拒绝；`chat` 可交互批准，`run` 需要显式策略。
2. **Gate**：`coding_profile()` 的 allowlist 目前是 `bash/read/write/edit/ls/find/grep`，不含 `external_agent`。要么给新 Profile 增加这一项，要么让用户在配置里显式允许；**不要**为了“能用”直接放宽默认 Gate。
3. **argv 固定**：可执行文件与参数来自配置，prompt 走 stdin；模型只能选已配置的 agent。
4. **cwd 固定**：`workspace_root.resolve()` 之下，禁止 `..` 和符号链接逃逸；续接还要匹配原会话目录。
5. **环境变量**：默认不继承整个 `os.environ`（避免把 `DASHSCOPE_API_KEY` 等父进程密钥带给子 Agent）。只透传 `PATH/PATHEXT/SYSTEMROOT/WINDIR/TEMP/TMP/USERPROFILE/HOME/APPDATA/LOCALAPPDATA/COMSPEC` 和显式列出的名字（如 `CODEX_HOME`、`OPENAI_API_KEY`）。
6. **超时与取消**：外层 `asyncio.timeout` + 内层终止；取消/超时必须杀掉子进程树（Windows 上 `process.kill()` 不一定杀孙进程，需要 Job Object 或 `taskkill /T /F`，首版可接受“主进程被终止、孙进程可能残留”并写进限制）。
7. **输出上限**：单行、总字节、事件数都有上限；超限置 `output_truncated` 并停止解析，不能无限吃内存。
8. **递归保护**：给子进程加 `PI_AGENT_EXTERNAL_DEPTH`，超过 1 层拒绝，避免 Codex 通过 MCP 再调回本 Agent 形成环。
9. **日志**：prompt、完整输出、token 不进入 telemetry/普通日志；只记录 agent、session id、耗时、exit code、事件计数。

### 运行前提（本机实测的硬约束）

DSH 当前以 `workspace-write` 运行，`~/.codex` 不可写，Codex 启动即失败。三种可行做法：

1. 用 `danger-full-access` 跑本功能（最简单，也最危险；必须配合人工审批）。
2. 把 `CODEX_HOME` / Qoder 配置目录放进工作区（例如 `.agent-home/codex`），并单独完成登录；注意 `auth.json` 是密钥，必须加入 `.gitignore`，不能提交。
3. 在宿主机上用独立的、非沙箱进程运行外部 Agent，主进程只通过文件/HTTP 通信（相当于把 agent-autoloop 的 worker 引进来，成本最高）。

首版建议：**默认关闭，配置启用时检测 home 可写；不可写就给出明确错误，不静默降级。**

## 9. 会话、并发、生命周期与可观测

- 会话表：`(agent, session_id) -> (workspace, access, last_used)`，有界 LRU（如 64 条）；只存在内存，重启后由模型重新提供 session id 才能续接。不要自动 `--last`。
- 并发：每个 agent 默认 1 个在跑；能力级 `max_concurrent`（1–4）。超出的调用直接返回可读错误，不排队阻塞主循环。
- 生命周期：能力初始化时创建 runner；`PluginAPI.register_cleanup` 里终止所有子进程并等待回收。插件卸载后不得残留进程或后台任务。
- 事件：首版把轨迹放在 `ToolOutput.structured_content`（`agent`、`session_id`、`exit_code`、`usage`、`event_count`、`duration_seconds`、`truncated`），正文只放最终结论 + 关键工具摘要。若要把轨迹变成实时事件，用 `PluginAPI.event_sink`，但当前 `ToolExecutionContext` 没有 sink，需要新增接缝或使用插件持有的 sink；不要为此改 loop。
- 用量：Codex 的 token 属于用户自己的账号，**不能**混入本会话的 `UsageLedger` 或父 `AgentResult.usage`；只作为结果摘要返回。

## 10. 与 agent-autoloop 的对应关系

| agent-autoloop | 本方案 | 说明 |
|---|---|---|
| `plugins/codex/agent.ts` | `adapters/codex.py` | argv、最后一条回复、session id |
| `plugins/acp/agent.ts` | 第三阶段 ACP client | 权限请求、流式、会话 load |
| 内核“挂起零消耗” | 暂不实现 | 本仓库工具调用是同步阻塞；后台任务需要 job store + 状态机 |
| 规则里的 `cwd`/`access` | 能力配置 + 工具枚举 | 都不让模型自由决定 |
| `ask` 卡片 | `ApprovalPolicy` + CLI 审批 | 首版只做进程内审批 |
| 指令/数据分离 | prompt 走 stdin、argv 固定 | 不把外部文本拼进命令 |

## 11. 分阶段实施

### Phase 0：验证（0.5 天，不写仓库代码）

1. 安装 Qoder CLI，完成登录；确认 `qoder -p --output-format json "..."` 的实际输出。
2. 用 `codex exec --json ...` 跑一个只读任务，保存 JSONL（脱敏）。
3. 确认 `CODEX_HOME`/`~/.qoder` 在当前 DSH 权限模式下是否可写。

### Phase 1：Codex 单适配器（1–2 天）

- `contracts.py` + `process.py` + `codex.py` + `tool.py` + 能力注册。
- 测试：fake runner 注入固定 JSONL；覆盖成功、非零退出、超时、取消、未知事件、输出截断、cwd 逃逸、未配置 agent、续接目录不匹配。
- 示例 + 教程 + 知识地图 + ADR 0062。

### Phase 2：Qoder + 会话续接（1–2 天）

- 用真实 fixture 固定 Qoder 解码器；补 session 表与并发限制。
- 测试：fixture 驱动，无真实付费调用。

### Phase 3：ACP / 后台任务（3–5 天，另立 ADR）

- ACP 客户端（JSON-RPC、`session/new`、`session/prompt`、`session/update`、`session/request_permission`、`session/cancel`）。
- 或先做后台 job：`start` / `check` / `cancel` 三个工具 + 文件型 job store，解决长任务阻塞模型轮次的问题。

## 12. 风险

- Qoder `stream-json` 没有稳定公开 schema，升级会漂移；必须 fixture + 版本记录。
- Codex 事件是 `exec` 的稳定输出，但仍是上游实现细节；未知事件要容忍。
- Windows 进程树终止不彻底，可能留下孙进程。
- 长任务会占住模型轮次并持续消耗外部账号额度；需要 timeout + 人工审批。
- 让子 Agent 拥有工作区写权限等于把审批权外包；默认只读，写权限必须显式开启。

## 13. 需要确认的问题

1. 是否安装 Qoder CLI？（桌面版无法被脚本调用。）
2. 外部 Agent 默认只读，还是允许 `workspace-write`？
3. 首版接受“同步阻塞到结束”，还是必须做后台任务？
4. 是否同意用 `danger-full-access` 运行本功能（否则需要把 Codex/Qoder home 放进工作区）？