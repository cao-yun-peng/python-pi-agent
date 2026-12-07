# CLI 一次 run 的完整调用路径（阅读笔记）

> 性质：代码阅读笔记，不是设计决策，不改变任何契约。
> 入口：`pi-agent-py run "<prompt>"`，对应 `src/pi_agent_py/cli/entrypoint.py`。
> 对照：`docs/architecture.md` 的运行生命周期表、ADR 0061、教程 25/60。
> 目标：从进程入口一路读到模型 adapter 和工具执行，说明每个函数的职责与关键不变量；最后列出可以继续深挖的“钩子”。

---

## 0. 全景

### 0.1 分层与依赖方向

```text
┌──────────────────────────────────────────────────────────────┐
│ cli/            argparse、终端 I/O、会话文件锁、进程内审批         │
├──────────────────────────────────────────────────────────────┤
│ application/    AgentRuntime（池 + lease）、Builder、Profile、     │
│                 PluginHost 组装、Recovery Worker                 │
├──────────────────────────────────────────────────────────────┤
│ runtime/        AgentSession（生命周期/持久历史/插件 lease）        │
│                 _SessionControl（队列、串行派发、steer）           │
│                 Agent loop（模型回合 + 工具回合）                  │
│                 tool_execution / tool_scheduler / middleware     │
├──────────────────────────────────────────────────────────────┤
│ providers/      DirectModelRuntime / ResilientModelRuntime        │
│                 deepseek、kimi、glm、timicc、OpenAI-compatible     │
├──────────────────────────────────────────────────────────────┤
│ context/ tools/ storage/ observability/ domain.py ports.py       │
└──────────────────────────────────────────────────────────────┘
```

依赖单向向内：`cli → application → runtime → ports/domain`；`runtime` 不导入 `cli`/`application`，`domain` 不依赖 I/O。

### 0.2 一次 run 的九个阶段

架构文档把生命周期固定为九步，本笔记就是把这九步落到函数：

| # | 阶段 | 主责模块 | 关键产物 |
|---|---|---|---|
| 1 | 接收输入并入队 | `cli/entrypoint.py`、`runtime/control.py` | `RunHandle`、`_QueuedSessionRun` |
| 2 | 组装模型上下文 | `context/`、`runtime/middleware.py` | `ContextPlan` |
| 3 | 发起模型请求 | `runtime/loop.py`、`providers/` | `ProviderRequestContext`、attempt 事件 |
| 4 | 消费流式事件 | `runtime/loop.py`、`providers/_sse.py` | `ThinkingDelta/TextDelta/ToolCall/...` |
| 5 | 完成并校验 assistant | `runtime/loop.py` | `_ModelTurn`、durable assistant 消息 |
| 6 | 校验并调度工具 | `runtime/tool_execution.py`、`tool_scheduler.py` | `PreparedToolCall` |
| 7 | 执行工具回填结果 | `tools/`、`runtime/tool_execution.py` | durable tool 消息 |
| 8 | 继续 / 压缩 / 结束 | `runtime/loop.py`、`compaction_orchestration.py` | 下一轮或 `AgentResult` |
| 9 | settled | `runtime/control.py`、`runtime/session.py` | `run_completed/failed/cancelled` + `run_settled` |

---

## 1. 先整体走一遍

以 `pi-agent-py run "hi"` 为例，一次调用在时间轴上是这样的：

```text
[进程]
main()
 └─ run_cli()                       asyncio.run(run_cli_async(...))
     └─ _run_cli_async_impl()       argparse → CliOptions
         └─ _run_command()          选 approval、建 console、SIGINT scope
             └─ _open_application()
                 └─ assembly.open_application()
                     ├─ prepare_session_paths + SessionFileLock.acquire
                     ├─ parse_app_config / load_app_config
                     ├─ AgentRuntimeBuilder...build()
                     │    ├─ provider: 原生 adapter → DirectModelRuntime 或 ResilientModelRuntime
                     │    ├─ profile.build_components(provider) → AgentComponents
                     │    ├─ PluginHost.load(...) → snapshot 合并进 components
                     │    └─ new AgentRuntime(components, store, plugin_host, ...)
                     └─ runtime.open_session(session_id)
                          └─ AgentSession._for_runtime(...)
                          └─ AgentSession.restore()（后台 task，ready 后 await）
                               └─ PluginHost.open_session() → PluginSessionLease

[一次 prompt]
             └─ _execute_prompt()
                 ├─ app.session.submit(prompt)          # RuntimeSession.submit
                 │    └─ AgentSession._submit_handle()
                 │         ├─ run_id = uuid4()
                 │         ├─ EventHub.subscribe(filter=session+run, until_settled)
                 │         ├─ _SessionControl.submit() → _enqueue_run()
                 │         └─ RunHandle(run_id, events, future, abort)
                 ├─ asyncio.create_task(_consume_events(...))   # 流式渲染
                 └─ await handle.result()

[派发]
_SessionControl._dispatch_runs()          # 串行 while True
 ├─ emit run_started（observe_dispatch_start）
 ├─ create_task(_run_once(queued))       # AgentSession._run_once
 │    ├─ _load_recovered_writer()        # store.load + 补写中断的 tool tail
 │    ├─ commit system prompt（仅首次）
 │    ├─ _compactor.maybe_auto_compact() # run 前自动压缩
 │    ├─ Agent._for_session(... wiring ...)
 │    └─ await agent.run(prompt, run_id=...)
 │         └─ for request_number in 1..max_requests:
 │              ├─ _prepare_next_turn()        # 压缩 + 插件 next-turn hook
 │              ├─ _request_model()
 │              │    ├─ _prepare_context()     # ContextStrategy → middleware → plugin hook
 │              │    ├─ _stream_provider()     # Direct/Resilient → adapter
 │              │    ├─ 消费 delta / tool call / usage / finish
 │              │    └─ return _ModelTurn
 │              ├─ _commit(assistant, finish)
 │              ├─ _execute_tool_calls()      # 逐调用或只读波次
 │              └─ 判断 steering / boundary / 结束
 └─ future.set_result(result) → RunHandle.result() 返回

[收尾]
_execute_prompt finally: 等 consumer → events.aclose → coordinator.unbind
_run_command finally:    app.close()
                          ├─ session.close()  → lease.close() → 插件实例 close
                          ├─ runtime.aclose() → worker → sessions → lifecycle → hub → observers
                          └─ lock.release()
```

一句话概括：**CLI 只负责“把一个 run 提交进去并消费它的结果/事件”，真正的模型循环只有 `Agent.run` 一份实现**；`AgentSession` 负责持久历史与接线，`_SessionControl` 负责串行化，`Provider` 组合层负责重试与观测，工具执行器负责安全管线。

---

## 2. 按流程逐块拆解

### 2.1 进程入口与命令分发（`cli/entrypoint.py`）

| 函数 | 职责 | 关键点 |
|---|---|---|
| `main()` | 安装入口 | 只返回 int，不 `SystemExit`；import 期不启动 I/O |
| `run_cli(argv, services)` | 同步外壳 | `asyncio.run(run_cli_async(...))`；把 `CliError` 映射成退出码 |
| `run_cli_async()` | 异步外壳 | 捕获 `CliError` 写 stderr |
| `_run_cli_async_impl()` | 命令分发 | `check` 不建 Runtime；`chat` 需要 TTY；`run` 用 `DenyByDefaultApprovalPolicy` |
| `_parse_options()` | 参数 → `CliOptions` | 校验 session id、run 的 prompt 非空；路径 `resolve()` |
| `_run_command()` | 单次执行 | 建 `RunCoordinator`、`RunRenderer(stream_text=False)`；`_sigint_scope`；异常分类退出码 |
| `_chat_command()` | 交互循环 | `ConsoleApprovalPolicy`、`stream_text=True`；模型失败可重试，存储失败致命 |
| `_check_command()` | 只验证配置/凭据 | 不启动 MCP/Docker，不调用模型 |
| `_execute_prompt()` | 一次提交 + 消费 | `submit` 后**先**起 consumer task，再 `await handle.result()` |
| `_consume_events()` | 事件 → 渲染 | 单消费者；渲染异常只报告，不改变 run 结果 |
| `RunCoordinator` | Ctrl+C 路由 | `request_cancel()` → `loop.call_soon_threadsafe` → `handle.abort()`；不假设 `add_signal_handler` |
| `_sigint_scope()` | 临时 SIGINT handler | 非主线程/不支持时静默降级，finally 恢复原 handler |

`run` 与 `chat` 的差异不在核心，而在三个应用选择：审批策略（拒绝 vs 终端交互）、渲染方式（缓冲最终答案 vs 流式）、输入来源（argv vs `LineReader`）。

退出码：`0` 成功、`1` 运行失败、`2` 用法/配置错误、`130` 中断。

### 2.2 应用组装（`cli/assembly.py`）

`open_application()` 的顺序是刻意的资源获取顺序：

```text
prepare_session_paths()        # <data-dir>/sessions/<id>.jsonl + <id>.lock
SessionFileLock.acquire()      # O_CREAT|O_EXCL 的 sidecar 锁
parse_app_config()             # 只解析 spec / capabilities（用于 profile 校验）
validate_profile_choice()      # assistant 无工具；coding 加载显式能力
load_app_config()              # 解析凭据、构造 LoadedAppConfig
AgentRuntimeBuilder...
  .from_loaded_config(...)     # 或注入 provider 的离线路径
  .with_profile(profile)
  .with_session_store(JsonlSessionStore(paths.session_file))
  .with_approval_policy(approval_policy)
  .build()                     # ← 见 2.3
create_new_session_file()      # 仅新建会话
runtime.event_hub.subscribe()  # 有 pending controls 时，在 open_session 之前订阅恢复事件
runtime.open_session()         # ← 见 2.4
```

失败时 `_rollback()` 逆序释放 session / runtime / lock，并用 `add_note` 记录回滚失败，保留原始异常。

`OpenedApplication.close()` 的顺序固定：`recovery_events.aclose()` → `session.close()` → `runtime.aclose()` → `lock.release()`；任一阶段失败都会汇总成 `CliStorageError`，但取消信号优先重抛。

### 2.3 Builder：组件与 Provider 运行时如何成形（`application/builder.py`）

`build()` 的核心步骤：

1. 从配置注册的能力里收集 `configured_plugins`（`capability:<name>`）。
2. `_build_provider()`：按 catalog 构造原生 provider（`ProviderCatalog.build`）。
3. `_compose_model_runtime()`：
   - 关闭 resilience → `DirectModelRuntime(raw_provider)`；
   - 开启 → `ResilientModelRuntime((ProviderCandidate(...),), retry_policy, backoff, ...)`。
   两者都实现 `ModelProvider.stream(messages, tools, context=...)`，**Agent 只看到端口**。
4. `_effective_profile().build_components(provider)`：把 Profile 中的 factories 解析一次，得到不可变 `AgentComponents`（provider、tools、approval、gate、context strategy、compaction、next_turn hook、middleware、schema validator、上限）。
5. 如果配置了能力插件或显式插件：建 `PluginHost`，`load()` 全部插件，`snapshot()` 后把
   - `tools` 追加到 components，
   - `middleware` 追加到 components，
   - `next_turn_hook` 用 `_combine_hooks` 串起来。
   只有存在 session plugin 时，才把 `plugin_host` 交给 `AgentRuntime`。
6. 可选 resolver / recovery worker，最后构造 `AgentRuntime`。

这一步之后，运行时看到的只有 `AgentComponents` + `PluginHost`，不再理解 YAML、catalog 或具体供应商。

### 2.4 Runtime 与 Session lease（`application/runtime.py`）

`AgentRuntime` 是“池 + 资源所有权”层：

- `open_session(session_id)`：先解析 `SessionSpec`，再在池锁内复用或新建 `AgentSession`，为新 entry 起一个 `restore()` 的 `ready` task，最后 `await asyncio.shield(entry.ready)`。
- `RuntimeSession` 是租约门面：所有方法先 `_ensure_usable()`，不直接暴露 `AgentSession` 的私有状态。
- 容量/空闲 TTL 驱逐只挑“无 lease、已 ready、is_idle”的 controller；durable history 仍在 Store 里。

`RuntimeSession.submit()` → `AgentSession._submit_handle()`。**CLI 不走 `RuntimeSession.run()`**，因为 run 会包一层 submit + result，而 CLI 需要先拿到事件流。

### 2.5 提交与控制面（`runtime/session.py` + `runtime/control.py`）

`AgentSession._submit_handle()`：

```text
await self.restore()                        # 一次性：加载 snapshot、开插件 lease、恢复 pending controls
run_id = uuid4().hex
events = hub._subscribe(EventFilter(session_id, run_id), max_buffer, "drop_newest", until_settled=True)
queued = await self._control.submit(prompt, delivery="prompt", run_id=run_id)
return RunHandle(run_id, events, queued.future, cancel_submission)
```

订阅必须**先于**提交，否则可能错过 `run_started`。`until_settled=True` 保证即使没人消费，队列也为终止事件保留一个槽位。

`_SessionControl` 的职责：

| 结构/方法 | 含义 |
|---|---|
| `_queued_runs: deque` | FIFO 待跑队列，一个 Session 同时只跑一个 run |
| `_enqueue_run()` | `prompt` 不写 durable control；`follow_up` 会先写 `control_enqueued` 再入队；空队列时懒启动 dispatcher |
| `_dispatch_runs()` | 唯一派发循环：pop → `run_started` → claim control（若有）→ `create_task(self._run(queued))` → await → settle future → 清理 steer |
| `_run`（构造时注入 `session._run_once`） | 真正的单 run 执行 |
| `abort()` / `_cancel_submission()` | 取消活动 task 或从队列摘除；活动 run 取消会等 task 真正结束 |
| `steer()` / `receive_steering()` | 运行中的追加指令，在边界交给 loop |
| `restore_pending_controls()` / `resume_pending_runs()` | 重开 Session 时恢复 durable 的 follow-up 意图 |

`RunHandle`：

- `events()` 是**单消费者**流，消费过的不重放；
- `result()` 用 `asyncio.shield`，所以等待结果与消费事件互不干扰；
- `abort()` 只取消这个 run；`_result` 完成后自动 `_finish()` 事件流。

`EventSubscription`（`observability/event_hub.py`）：有界 deque + 溢出策略；`until_settled` 时 `run_settled` 一定会入队并关闭；`dropped_count` 供 CLI 提示“事件有丢失”。

`AgentSession._run_once()` 的顺序（单机路径）：

1. `_load_recovered_writer()`：`store.load()` 取 snapshot，`_recover_unresolved_tool_calls()` 给尾部缺失的 tool call 补 "unknown outcome" 结果。
2. 首次有历史时不再写 system prompt；空历史则 `writer.commit(system prompt, provenance=runtime/system-prompt)`。
3. `maybe_auto_compact(...)`：把即将提交的 user prompt 作为候选，按策略决定是否先压缩。
4. 若是 durable follow-up，`writer.deliver_control(...)` 提交 user 消息（`prompt_already_committed=True`）。
5. `Agent._for_session(...)`：把 writer、controller、plugin lease 接进 loop。
6. `await agent.run(...)`，最后用 **writer 的 snapshot** 构造 `AgentResult`（durable 才是权威）。

### 2.6 `_for_session`：一次 run 的接线（`runtime/loop.py`）

| wiring 字段 | 单机值 | 作用 |
|---|---|---|
| `message_committer` | `writer.commit` | user / tool / assistant 消息落盘 |
| `assistant_committer` | 仅分布式 | assistant 需要写成 checkpoint 引用 |
| `steering_committer` | `writer.deliver_control` | steer 指令作为 durable control 提交 |
| `provider_request_hook` | `plugin_lease` | 插件改写单次请求投影 |
| `steering_receiver` | `control.receive_steering` | 边界拉取 steer |
| `dispatch_gate` | `scope.ensure_active`（子 Agent） | 失租/取消时禁止派发 |
| `execution_depth` | 子 Agent 深度 | 递归控制 |
| `boundary` | 仅分布式 | 在 durable log 上原子追加 steer 并刷新历史 |
| `external_settlement` | 仅分布式 | 由外层发 settled 事件 |

`next_turn_hook` 由 Session 组合：`self._compactor.next_turn_hook(writer, components.next_turn_hook)`。若配置了自动压缩策略，会把 `_SessionNextTurnHook` 与用户 hook 链成 `_ChainedNextTurnHook`。

`initial_messages=writer.snapshot.messages`，并清空 components 里的 system prompt（已 durable 提交），避免重复注入。

### 2.7 `Agent.run`：主循环（`runtime/loop.py`）

入口处：`_run_lock` 串行化同一 Agent 实例；生成 `run_id`、`turn_id`；standalone 自己发 `run_started`。

循环体（`for request_number in range(first, max_requests + 1)`）：

1. **提交 prompt**（除非 `prompt_already_committed`）：`_commit(Message(user), provenance=user)`。
2. **续跑参数**：`_resume.request_number` / `boundary_turn` / `prepare_turn`（分布式恢复）。
3. **`_prepare_next_turn(...)`**：在请求前给 hook 一次机会替换 canonical history。
4. **`_request_model(request_number)`**：见 2.8。
5. `_merge_usage` 累计 usage。
6. **提交 assistant**：`_commit(turn.message, finish=turn.finish)`（分布式走 `assistant_committer`）。
7. **工具分支**：
   - `finish.reason == "length"` 且有 tool call → `_fail_truncated_tool_calls`（不执行，写固定错误结果）；
   - 否则 `_execute_tool_calls(...)`。
8. **边界/steer**：
   - 分布式：`_wiring.boundary()` 返回 `_BoundaryDecision`（是否继续 + 最新历史），steering 已在 durable log 中；
   - 单机：`_receive_steering(close_if_empty=not has_tool_calls)`，然后 `_commit_steering(...)`。
9. **继续或结束**：有 tool call 或 steer 且还有请求预算 → 下一轮；否则返回 `AgentResult`，发 `run_completed`。

异常/取消：`CancelledError` → `run_cancelled`；`AgentError` → `run_failed`；未知异常包成 `InternalError`；`finally` 发 `run_settled`。

### 2.8 `_request_model`：逻辑请求与流消费

```python
request_context = ProviderRequestContext(
    request_id=uuid4().hex, attempt_id=uuid4().hex,
    purpose="agent_turn", request_number=n,
    session_id=..., run_id=..., turn_id=...,
)
context = await self._prepare_context(n, request_context)
span_id = request_context.request_id      # 逻辑请求 span 的键
```

- `request_id` = 逻辑请求身份（跨重试不变）；`attempt_id` = 首次物理尝试身份，重试时由 resilience 层换新；`span_id` 复用 `request_id`，让 provider 的 attempt span 能挂到请求 span 下。
- 事件：`model_request_started` → `thinking_delta` / `text_delta` / `tool_call_received` / `model_usage` → `model_request_finished` 或 `model_request_failed`。
- 协议校验：finish 必须恰好一次；delta 不能出现在 finish 之后；tool call id 不能重复；`tool_calls` 与 finish reason 必须互相匹配。
- 产出 `_ModelTurn(message, finish, usage)`；assistant 的 `thinking`、`tool_calls`、`provider_state` 都从流里累积。

### 2.9 `_prepare_context`：投影三段式

```text
ContextStrategy.prepare(history)                 # 选择/裁剪，产出 ContextPlan
  → 校验 ContextPlan 与 source_message_count
  → middleware.provider_request 链（priority 升序）
  → _wiring.provider_request_hook（插件 lease）
  → emit context_prepared
  → provider.stream
```

不变量：

- `source_message_count` 必须等于 `len(history)`，且后续每一步都不能改它（只允许改 `messages`）。
- provider_request 阶段失败 → `ContextPreparationError`，run 失败（fail closed），因为带着未过滤/不完整的投影发请求可能泄密或丢上下文。
- 该投影**不 durable**：不进 `Agent.messages`，不进 Store，replay 不重建。

### 2.10 `_prepare_next_turn` 与压缩

`NextTurnContext(session_id, run_id, turn_id, next_request_number)` 交给 `next_turn_hook.prepare(self.messages, context=...)`，返回值成为**新的 canonical history**（`self._messages = list(prepared)`）。

调用时机：resume 时若 `prepare_turn`；分布式 boundary 要求继续时；有 tool call/steer 且继续下一轮时。

压缩通过这条路径接入：`_SessionNextTurnHook.prepare` 先检查 Agent 与 writer 历史一致，再 `maybe_auto_compact(writer, request_number=...)`，最后返回 `writer.snapshot.messages`。因此：

- 压缩发生在**所有 tool result 提交之后、下一次模型请求之前**；
- 摘要请求由 `CompactionStrategy.summarize` 直接调用 provider（`purpose="compaction"`），**不经过** `_prepare_context`，所以 provider_request 中间件/插件 hook 看不到摘要请求；
- 压缩只追加一个 `context_compacted` durable event，旧事件不删除，replay 时替换前缀。

### 2.11 Provider 组合层与适配器

```text
Agent._stream_provider
  └─ components.provider.stream(messages, tools, context=)
       ├─ DirectModelRuntime        # 一次尝试，不改错误
       └─ ResilientModelRuntime     # route → attempt → retry/backoff → fallback
            └─ 原生 ModelProvider    # deepseek / kimi / glm / timicc / openai-compatible
                 ├─ _sse.py          # 只做 SSE framing（event/data）
                 └─ _openai_compat.py# 消息与工具序列化、tool-call 分片、usage 归一化
```

- `DirectModelRuntime`：包一层 `provider_attempt_started/succeeded/failed`，`span_id=attempt_id`，`parent_span_id=request_id`。
- `ResilientModelRuntime`：额外 `provider_route_selected`、`provider_retry_scheduled`、`provider_fallback_selected`；每次 attempt 生成新 `attempt_id`；只要已经吐出任何流事件就 fail closed，不重试。
- `_stream_provider` 把非 `AgentError` 翻译成 `ProviderError`，保留 `__cause__`。
- 记录型 provider（`providers/recording.py`）是**装饰器**：在 `stream` 入口先写请求快照再转调；它位于所有投影变换之后，因此记录到的是“真正发给模型的内容”。

### 2.12 工具执行

`Agent._execute_tool_calls` 两种模式：

- `max_concurrent_tool_calls == 1`：逐调用 `prepare → execute → commit`，保持与旧语义完全一致的交错。
- `> 1`：先全部 `prepare`，再 `execute_ordered_waves`：连续只读调用（`side_effects in {"none","read"}`）组成并发波次，write/external/预检失败是独占边界；`TaskGroup` 拥有任务，`Semaphore` 覆盖执行 + 结果中间件。

`ToolCallExecutor.prepare`（安全管线的前半段）：

| 步骤 | 失败结果 |
|---|---|
| 查找工具 | 未知工具 → `RejectedToolCall`（固定错误文本） |
| schema 校验（`components.schema_validator`） | 校验失败 → 固定错误结果 |
| 建 `ToolExecutionContext` 快照 | — |
| `requires_approval` → `ApprovalPolicy.review` | 拒绝 / 策略异常 → 未见过的批准 → 拒绝（fail closed） |
| 生成 `PreparedToolCall` | `parallel_safe` 由 `side_effects` 决定 |

`execute`（后半段）：

```text
deepcopy(context)
  → _run_tool:
      bind_invocation(scope)（可选）
      timeout（若声明）
      execution_gate.execute(tool, arguments, context)
        → 审批二次确认 + 副作用/allowlist 检查
        → tool.execute(...)
  → 映射 outcome：success / error / timeout / execution_denied / sandbox_*
  → middleware.tool_result 链（deepcopy 输入，校验 is_error 不变）
```

提交：`_commit_tool_result` 生成 `role="tool"`、`tool_call_id`、`tool_name`、`is_error`、`structured_content`，provenance 为 `tool/<name>`，由 `writer.commit` 落盘。

**不经过工具管线的情况**：工具不存在、schema 失败、审批拒绝、`finish_reason="length"` 的未执行调用、Session 恢复补写的中断结果。它们都直接生成固定文本结果。

安全不变量：审批时看到的参数与执行时使用的参数来自两份独立快照；Gate 是策略层，不是 OS 隔离；写/外部工具默认独占。

### 2.13 插件怎么真正调到 hook

这是最容易“看文档以为调了、看代码找不到”的部分，实际链路有三条。

**注册阶段**（`plugins.py`）

```text
PluginHost.load(name, factory)
  ├─ _StagedPluginAPI 收集 register_tool / register_middleware /
  │   register_next_turn_hook / register_session_plugin / register_cleanup
  ├─ factory 成功且冲突校验通过后，原子发布到 host
  └─ PluginHandle / Registration.unregister() 可撤销
PluginHost.snapshot() → PluginCapabilities(tools, middleware, next_turn_hook, session_plugin_names)
```

**装配阶段**（`builder.py`）：tools/middleware/next_turn_hook 合并进 `AgentComponents`；只有存在 session factory 时 `plugin_host` 才传给 Runtime。

**运行阶段**：三条真实的 hook 调用点。

1. **`before_provider_request`（拦截型）**
   ```text
   Agent._prepare_context
     → self._wiring.provider_request_hook.prepare(context, plan)   # = PluginSessionLease
       → for plugin in lease._plugins（open_session 时按 priority/order 固定）:
            emit plugin_hook_started
            await plugin.before_provider_request(context, deepcopy(plan))
            timeout / 类型校验 / source_message_count 不允许变
            emit plugin_hook_finished | failed | cancelled
   ```
   失败 → `PluginExecutionError` → loop 包装成 `ContextPreparationError` → run 失败。

2. **`NextTurnHook`（拦截型）**
   ```text
   Agent._prepare_next_turn
     → components.next_turn_hook.prepare(messages, context=...)
       → _CombinedNextTurnHook（Builder 合并的多个 hook 链）
       → _PluginNextTurnHook（plugins.py:818）
            for hook in sorted((priority, order)):
                emit plugin_hook_started
                await hook.prepare(prepared, context=context)（带 timeout）
                校验返回项都是 Message
                emit plugin_hook_finished | failed | cancelled
   ```
   返回值会替换 canonical history，所以插件能“改写下一轮历史”；失败 → `ContextPreparationError`。

3. **`on_run_settled`（观察型）**
   ```text
   _SessionControl._dispatch_runs finally
     → session._notify_run_settled(run_id)
       → PluginSessionLease.notify_run_settled(run_id)
         → asyncio.create_task(_observe_run_settled)   # 不阻塞派发
            for plugin in ...: await plugin.on_run_settled(run_id)
   ```
   观察任务由 lease 持有；`lease.close()` 会 `gather` 等待它们，再逆序 close 插件实例。

三条之外的两种“插件能力”没有额外调用路径：

- 插件 `tools` 就是普通 `Tool`，走 2.12 的安全管线和提交；
- 插件 `middleware` 就是 `Middleware`，走 `_MiddlewareChain`（provider_request 在 2.9，tool_result 在 2.12）。

插件**不能**做的事：改 durable history（只能改请求投影）、改 `source_message_count`、绕过 approval/gate、在 `on_run_settled` 里影响 run 结果。

### 2.14 事件、错误与观测

- 所有事件经 `make_agent_event` 组装 envelope：`schema version / event_id / occurred_at / source / channel / session-run-turn / request-attempt / span / duration / durable_event_id`，事件专有字段才进 payload。
- `EventSink` 被 `ensure_isolated_event_sink` 隔离：观察者抛异常只记 `EventSinkFailure`，不改变控制流。
- `EventHub` 是 Runtime 的异步扇出；`RunHandle` 用带 `until_settled` 的订阅；`OTel` 投影把 `span_id/parent_span_id` 映射成父子 span；`UsageLedger` 从 `model_usage` 事件累计。
- 错误翻译边界：provider 流 → `ProviderError`；Store 调用 → `SessionStorageError`；loop 未分类异常 → `InternalError`；`run_failed` 的 payload 只有类名 + `error_category`，不带消息正文。

### 2.15 收尾与取消

正常收尾：

```text
Agent.run finally        → run_settled（单机）
_SessionControl finally  → notify_run_settled → 插件后台观察
future.set_result       → RunHandle._settled → events._finish()
CLI finally              → consumer 结束 → events.aclose() → coordinator.unbind
app.close()              → session.close（插件 lease）→ runtime.aclose（worker、graceful idle、
                            sessions、lifecycle 逆序、hub、observers）→ lock.release
```

取消：SIGINT → `RunCoordinator.request_cancel()` → `handle.abort()` → `_cancel_submission()` → `active_task.cancel()` → `CancelledError` 沿 loop → `run_cancelled` + `run_settled`；已排队但未进入 loop 的 run 由 `_fail_queued_run` / `_cancel_queued_run` 直接结算。

---

## 3. 模块速查表

| 文件 | 职责 | 先看什么 |
|---|---|---|
| `cli/entrypoint.py` | 参数、退出码、三个命令、SIGINT | `_run_command` / `_execute_prompt` / `RunCoordinator` |
| `cli/assembly.py` | 锁 → 配置 → Builder → Runtime → Session | `open_application` / `OpenedApplication.close` |
| `cli/approval.py` | 进程内即时审批 | `ConsoleApprovalPolicy.review` |
| `cli/sessions.py` | 会话路径与 sidecar 锁 | `prepare_session_paths` / `SessionFileLock` |
| `application/runtime.py` | Session 池、lease、Runtime 生命周期 | `open_session` / `run` / `aclose` |
| `application/builder.py` | 配置 → Components → Runtime | `build` / `_compose_model_runtime` |
| `application/profiles.py` | 产品默认值 factories | `build_components` / `coding_profile` |
| `plugins.py` | 插件加载、权限、session lease、hook 执行 | `PluginHost.load` / `PluginSessionLease` / `_PluginNextTurnHook` |
| `runtime/session.py` | 会话生命周期、恢复、单 run 装配 | `_run_once` / `restore` / `_recover_unresolved_tool_calls` |
| `runtime/control.py` | FIFO 派发、steer、取消、idle barrier | `_dispatch_runs` / `_enqueue_run` |
| `runtime/loop.py` | 模型/工具主循环 | `run` / `_request_model` / `_prepare_context` |
| `runtime/tool_execution.py` | 单调用安全管线 | `prepare` / `execute` / `_run_tool` |
| `runtime/tool_scheduler.py` | 有序并发波次 | `ordered_waves` / `execute_ordered_waves` |
| `runtime/middleware.py` | 两阶段变换链 | `prepare` / `transform` |
| `runtime/compaction_orchestration.py` | 手动/自动压缩、next-turn 适配 | `maybe_auto_compact` / `_SessionNextTurnHook` |
| `providers/runtime.py` | 重试、路由、attempt 观测 | `DirectModelRuntime` / `ResilientModelRuntime` |
| `providers/_openai_compat.py` | OpenAI 兼容协议 | `ToolCallAccumulator` / `normalize_chunk` |
| `context/strategies.py` | 投影策略 | `FullHistoryContextStrategy` / `TokenBudgetContextStrategy` |
| `storage/_writer.py` | 逐消息 durable 提交 | `commit` / `deliver_control` |
| `observability/events.py` | envelope、隔离 sink、redaction | `make_agent_event` / `IsolatedEventSink` |
| `observability/event_hub.py` | 有界异步订阅 | `EventSubscription` |

---

## 4. 留给你后续的钩子

下面每个主题都可以独立成章；按“先读什么 → 要回答的问题”记录。

### 4.1 durable control 与 follow-up / steer 协议
- 入口：`runtime/control.py` 的 `_enqueue_run`、`_claim_control`、`receive_steering`；`storage/transitions.py` 的 control 相关函数。
- 问题：`control_enqueued → control_claimed → control_delivered` 三段式在崩溃点分别如何恢复？`claim_id` 与 `lease` 的关系？
- 先读：`tutorials/17-durable-session-controls.md`、`examples/17_durable_controls.py`。

### 4.2 分布式执行与 resume
- 入口：`runtime/distributed_execution.py` 的 `_claim_and_run` / `_resume_claimed`；`_LoopResume`。
- 问题：`awaiting_model` / `awaiting_boundary` / `before_prompt` 三种 checkpoint 分别跳过什么？`boundary_turn` 为什么不能当审批状态？
- 先读：`tutorials/52-distributed-runtime-resume.md`、`examples/55_distributed_runtime.py`。

### 4.3 Recovery Worker 与 claimed 路径
- 入口：`application/recovery.py`、`runtime/recovery.py`、`AgentSession._begin_claimed/_work_claimed/_finish_claimed`。
- 问题：失租/崩溃后如何重建临时 Runtime 并复用同一 loop？为什么临时 Runtime 关闭时保留新接受的 queued follow-up？
- 先读：`tutorials/53-session-recovery-workers.md`、`docs/design/phase-1-recovery-fault-matrix.md`。

### 4.4 压缩的完整机制
- 入口：`context/compaction.py` 的 `prepare_compaction` / `build_summary_message`；`compaction_orchestration.py` 的 `_execute_compaction`。
- 问题：`replace_start` 与 `replaced_message_count` 如何保证 append-only？摘要失败为什么不会留下半成品？自动策略与手动压缩的 request number 差异？
- 先读：`tutorials/10-durable-compaction.md`、`tutorials/11-automatic-compaction.md`。

### 4.5 SessionStore 与 replay
- 入口：`storage/jsonl.py`、`storage/memory.py`、`storage/transitions.py`、`storage/_codec.py`。
- 问题：schema v6 的事件/消息互斥如何编码？版本断裂如何检测？fork 如何重新生成 event id？
- 先读：`tutorials/06-jsonl-persistence.md`、`tutorials/48-shared-session-codec.md`。

### 4.6 Provider 适配器细节
- 入口：`providers/_openai_compat.py`、`_sse.py`、`deepseek.py`、`glm.py`、`timicc_responses.py`。
- 问题：tool call 分片如何按 index 合并？thinking / provider_state 如何 round-trip？usage 与 finish 的归一化差异？
- 先读：`tutorials/02-deepseek-provider.md`、`tutorials/23-timicc-responses-api.md`、`tutorials/22-glm-standard-api.md`。

### 4.7 MCP 工具
- 入口：`tools/mcp/plugin.py`、`connection.py`、`tool.py`。
- 问题：为什么 MCP 工具一律 external + 需审批？连接预算与结果预算在哪一层？取消如何映射成恢复结果？
- 先读：`tutorials/36-mcp-fake-tools.md` 至 `38-mcp-configured-capability.md`。

### 4.8 Sandbox 与 workspace 工具
- 入口：`tools/sandbox.py`、`tools/shell.py`、`tools/workspace/`。
- 问题：`ProcessSandbox` 与 `ToolExecutionGate` 的职责边界？Docker 模式如何 fail closed？workspace 路径规范化在哪？
- 先读：`tutorials/20-workspace-process-sandbox.md`、`tutorials/26/27/28`、`tutorials/39/40`。

### 4.9 子 Agent
- 入口：`application/subagents.py`、`runtime/invocation.py`。
- 问题：`ExecutionScope` 如何传递取消？父为什么只持久化最终 ToolOutput？嵌套深度与工具 allowlist 如何收紧？
- 先读：`tutorials/56-restricted-subagents.md`、`examples/59_restricted_subagents.py`。

### 4.10 评测与 benchmark
- 入口：`application/evaluation/*`、`application/recovery_benchmark.py`。
- 问题：为什么评测复用正式 Runtime 与 loop？恢复 benchmark 如何注入故障？
- 先读：`tutorials/45` 至 `47`、`tutorials/58`、`docs/benchmarks/recovery-methodology.md`。

### 4.11 观测：OTel / telemetry / usage
- 入口：`observability/otel.py`、`telemetry.py`、`usage.py`、`_observation.py`。
- 问题：envelope 的 `span_id` 如何映射 OTel span？`run_parent` 如何让子 Agent 的 span 挂到父工具 span？usage ledger 如何定价？
- 先读：`tutorials/13-safe-event-observation.md`、`tutorials/29-run-observation.md`、`tutorials/24-provider-resilience.md`。

### 4.12 想亲手观察这条路径
- 离线跑真实 CLI：`python examples/62_agent_cli_offline.py`（FakeProvider，无网络）。
- 只跑 CLI 契约：`python -m pytest tests/test_cli.py -q`。
- 观察事件：用 `InMemoryEventSink` / `CallbackEventSink` 订阅 `runtime.event_hub`，或直接看 `tests/test_events.py` 的断言方式。
- 只想看 loop：`examples/01_minimal_loop.py` + `tutorials/01-minimal-agent-loop.md`。

---

## 5. 一页纸总结

1. **唯一模型循环**是 `Agent.run`；所有入口（CLI、Runtime API、评测、子 Agent、分布式恢复）最终都到 `AgentSession._run_once` 或 `_resume_claimed` 两处装配点。
2. **状态所有权**：durable 历史在 `SessionStore`（经 `_SessionWriter`）；Agent 只持快照；`AgentResult.messages` 来自 writer snapshot。
3. **串行化**在 `_SessionControl`：一个 Session 同一时刻只有一个 run；steer 是边界事件，不是并发写。
4. **投影与事实分离**：`ContextPlan`、middleware、provider hook 只改“发给模型的内容”；tool result middleware 改的是“要落盘的事实”。
5. **插件 hook 只有三条真实调用链**：`provider_request_hook.prepare`、`next_turn_hook.prepare`、`on_run_settled` 后台观察；其余“插件能力”复用普通 tools/middleware 路径。
6. **失败语义**：provider_request 失败 fail closed；tool_result 失败提交 unknown-outcome 固定结果；观察者失败被隔离；取消全程传播。
7. **可观测性不是事实来源**：事件只做关联，durable log 才能重建模型可见状态。
