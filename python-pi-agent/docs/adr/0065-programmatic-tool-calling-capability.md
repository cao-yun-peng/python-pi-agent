# ADR 0065：只读 Programmatic Tool Calling（PTC）编排能力与 `g_ptc_read_batch` 消融臂

## 状态

Accepted，2026-12-09。

## 背景

切片 1.1–1.2 解决了 KV 前缀破坏与高缓存折扣下的观测掩码阈值问题，但这两项都属于**事后/被动优化**：原始工具输出仍然先进入对话历史，再通过保前缀或延后折叠来控制重读成本。

在多文件检索与排障场景中（借鉴 MiniMax Code 的 PTC 与 Anthropic Code Mode 实践），更上游的杠杆是**不让大量原始检索结果进入对话历史**：让模型写一段有界的只读 Python 脚本，在沙箱内批量调用 `find_files` / `grep` / `read_file` / `list_dir` 并在内存中过滤聚合，只把精简结论回传主上下文。

同时必须遵守本仓库边界（`AGENTS.md` §6、§7、§9）：
- 不修改 `domain.py`、`ports.py` 或 `runtime/loop.py`；
- PTC 必须声明清晰的能力契约（Definition / Provider / Consumer / Lifecycle / Evidence）与硬资源上限；
- 首版严格限制为 `side_effects="read"`，写入操作仍走显式 `edit`/`bash` + 审批/Gate。

## 决定

1. **Definition 与 Consumer（`tools/ptc.py`）。**
   - `PtcLimits`（不可变值对象）：强制校验 `timeout_seconds`、`max_script_bytes`（默认 16 KB）、`max_output_chars`（默认 8,000 字符）、`max_tool_calls`（默认 32 次内部只读调用）。
   - `PtcExecutor` 协议：`async def execute(self, script: str, *, limits: PtcLimits) -> PtcExecutionResult`。
   - `PtcScriptTool`（实现 `Tool` 端口，工具名默认 `ptc_run`）：声明 `side_effects="read"`、`retry_safe=True`、`replay_safe=True`，执行前先通过 `validate_ptc_script()` 做 AST 只读校验，超时与 `asyncio.CancelledError` 沿调用链传播，输出超限显式截断并标记 `output_truncated=True`。

2. **三类可替换 Provider。**
   - `ProcessSandboxPtcExecutor`：通过 `ProcessSandbox.run(..., mode="read-only")` 在只读隔离容器内以 `python3 -I` 执行受限脚本；默认 `require_full_enforcement=True`（部分隔离时 fail-closed 抛 `SandboxUnavailableError`）。
   - `ShellPtcExecutor`：供评测容器（`TaskEnvironment` 实现 `ShellExecutor`）复用，在同一受限 runner 与 AST 护栏下执行只读脚本。
   - `InMemoryPtcExecutor`：基于不可变内存文件映射的纯离线执行器，用于零 Docker / 零网络确定性测试与教学示例。

3. **纵深防御护栏（`validate_ptc_script`）。**
   - 生产容器内以 OS/Docker `mode="read-only"` 与断网作为主安全边界；
   - AST 层额外禁止非白名单模块导入（仅放行 `collections` / `functools` / `itertools` / `json` / `math` / `re` / `statistics`）、禁止 dunder 属性/名称访问、禁止 `open`/`eval`/`exec`/`compile` 等内置函数，并在所有文件 helper 内拒绝绝对路径、`..` 与符号链接逃逸。

4. **消融臂接入（`g_ptc_read_batch`）。**
   - `EvaluationVariant` 新增布尔字段 `enable_ptc: bool = False` 并纳入 `_RECORD_KEYS` / `record()` 严格 identity；
   - 新增预设 `g_ptc_read_batch`（`late_only_tail` + `full` + `enable_ptc=True`）；
   - `runner.py` 仅在 `variant.enable_ptc` 为真时显式注册 `PtcScriptTool`、将其加入 `DeclaredSideEffectGate` allowlist 并追加一段简短的 PTC 使用指引。

## 备选方案

- **在 `runtime/loop.py` 内置“代码执行模式”分支**：会让核心主循环耦合特定脚本语言与执行环境；PTC 本质上是一个标准只读工具，通过 `Tool` 端口显式组装即可。拒绝。
- **在首版 PTC 中允许直接写文件或调用任意工具**：会绕过现有 `ContainerFileTool` 的版本冲突检查、语法预检与 `DeclaredSideEffectGate` 写操作审计；首版聚焦只读批量探索，写入继续走显式工具。拒绝。
- **引入外部 QuickJS/Wasm 原生二进制依赖**：会增加 Windows/Linux 跨平台打包与教学复现门槛；当前以纯 Python 受限 runner + 已有 Docker `ProcessSandbox(mode="read-only")` 保持零额外二进制依赖。

## 后果与边界

- `InMemoryPtcExecutor` 仅用于离线测试与示例，不构成 OS 级进程隔离；任何面向不可信代码仓库的运行必须使用 `ProcessSandboxPtcExecutor(mode="read-only")` 或隔离评测容器。
- PTC 减少了模型请求步数与主上下文输入 token，但单次脚本错误（如语法错或超 `max_tool_calls`）会以 `is_error=True` 回填给模型，由模型修正脚本或退回常规 `read`。

## 验证方式

- `tests/test_ptc.py`：批量只读聚合 happy path；禁用导入/内置函数/dunder/超长脚本/语法错误拒绝；路径穿越、`max_tool_calls` 超限与输出截断；`ProcessSandboxPtcExecutor` 强制 `mode="read-only"`、部分隔离 fail-closed、超时与取消传播；`ShellPtcExecutor` 超时处理；`AgentSession` + `DeclaredSideEffectGate` 端到端。
- `tests/test_evaluation_ablation.py`：`g_ptc_read_batch` 预设经 `run_task`/`run_case`/`run_batch` 贯通。
- `tests/test_architecture.py`：确认 `tools/ptc.py` 仅依赖 `domain`/`errors`/`ports`，无跨层反向依赖。
- `python examples/66_ptc_read_orchestration.py`：零网络离线复现 ReAct 6 文件逐轮读取 vs PTC 单轮聚合。
