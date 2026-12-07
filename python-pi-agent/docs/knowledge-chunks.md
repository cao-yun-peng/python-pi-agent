# Knowledge Chunks（知识组块）

读这个仓库时"绊住"，通常不是缺业务知识，而是缺**某个可以独立补齐的小知识块**。本文把这些块列全，并标出每块在仓库里的落点、缺它时会卡在哪、以及 30 分钟内可完成的自测。

**组块 ≠ 教程章节。** 教程教你"做一个功能"；组块是"读懂一个功能所需要的前提"。一章通常要用到 3–5 个组块；反过来，补一个组块能让好几章同时变简单。

## 0. 使用方式

1. 先看 §5「症状 → 组块」，按你此刻卡住的那一行定位。
2. 补 A / B 层时读 §2 / §3（逐块详解，这两层是"读代码绊倒"的高发区）。
3. C–F 层直接用 §4 的索引表，需要细节再跳对应教程。
4. 用 §6 的 20 道自测确认"补上了"，而不是"看过了"。

约定：本文只引用**文件、符号与章节**，不引用行号。行号会漂移；按 AGENTS.md §3，冲突时以可执行测试与公开契约为事实来源。

## 1. 全景

| 层 | 块数 | 解决什么 | 缺了会怎样 |
|---|---|---|---|
| A 语言 | 7 | Python 类型与值语义 | 看不懂类为什么这样写，只能整段跳过 |
| B 异步 | 11 | asyncio 的取消、并发、背压 | 一遇 `await` 密集处就失去控制流 |
| C 设计 | 6 | 端口、装配、资源所有权 | 觉得"绕"，其实是没看见接缝 |
| D 状态 | 8 | 事件溯源、并发控制、恢复 | 分不清"事实"和"投影" |
| E 协议 | 8 | 模型与工具的线路协议 | 把 wire 细节误当业务逻辑 |
| F 工程 | 5 | 测试替身与静态守卫 | 不知道哪些结论已被证明 |

依赖很浅：A 是底座；B 属于 Python 本身（与项目无关，但项目把每种用法都用到了）；C 依赖 A2 / A3；D 依赖 A1 与 B11；E 依赖 B1 / B2；F 依赖 B 与 C。

## 2. A 层：Python 语言组块

### A1 · 不可变值对象

- **是什么**：对象创建后不可改；"修改"等于用 `dataclasses.replace` 造一个新值；跨边界传值时 `deepcopy` 防止别名共享；跨字段的不变量放在 `__post_init__` 里校验。
- **锚点**：`domain.py`（`Message`、`ToolCall`、`ToolOutput`、`AgentEvent` 全是 `@dataclass(frozen=True, slots=True)`，`Message.__post_init__` 校验"只有 assistant 才能带 thinking / provider_state"）、`ports.py::ProviderCandidate`、`runtime/tool_scheduler.py::PreparedToolCall`。
- **误解**：以为 `frozen` 只是"禁止赋值"。它同时给了可哈希、结构化相等和"可安全共享"的语义——这正是 durable 事件能存快照而不存引用的前提。
- **自测**：构造一个 `Message`，分别试直接赋值 `role`、用 `replace()` 改 `thinking`、以及给非 assistant 的 role 传 `thinking`；解释 `frozen` 挡住了哪一步、`__post_init__` 又挡住了哪一步。

### A2 · 封闭联合类型

- **是什么**：`TypeAlias = Literal[...]` 把状态、原因、通道建模成有限集合，类型检查器能做穷尽性检查，落到 JSON 里就是普通字符串。
- **锚点**：`domain.py::SessionState`、`EventChannel`、`FinishReason`、`SessionEventKind`；`execution_domain.py::RunState`、`GrantPurpose`；`tools/mcp/connection.py::ConnectionState`。
- **误解**：以为等价于 `Enum`。这里刻意不用 Enum：值要能直接落进 JSONL、能跨版本比较、不引入运行时导入成本；代价是没有 `.value`。
- **自测**：把 `SessionState` 的四个值按生命周期排序，并指出 `aborting` 为什么必须与 `running` 分开。

### A3 · Protocol 结构化契约

- **是什么**：不靠继承声明"像什么"，只靠方法集合匹配；实现类不需要知道端口存在。
- **锚点**：`ports.py`（`ModelProvider.stream` 返回 `AsyncIterator`，`Tool`、`SessionStore`、`EventSink` 同形）、`application/evaluation/tasks.py`（`@runtime_checkable`）。
- **误解**：以为 `isinstance(obj, ModelProvider)` 等价于类型检查。`runtime_checkable` 只查方法名，不查签名和返回类型。
- **自测**：写一个不继承任何基类、但满足 `Tool` 的类，说明测试替身为什么能直接替换真实实现。

### A4 · 泛型：TypeVar / Generic / ParamSpec

- **是什么**：`ManagedResource(Generic[T])` 表达"任意资源配上所有权"；`ParamSpec` 让包装函数保留被包装函数的完整签名。
- **锚点**：`application/lifecycle.py::ManagedResource`、`runtime/lease_heartbeat.py::_WorkResult`、`storage/_writer.py`（`ParamSpec` + `TypeVar`）。
- **误解**：把 `ParamSpec` 当噪音跳过。它正是"writer 包一层但不改变调用签名"的类型表达；跳过它就读不懂为什么这里不用 `*args: Any`。
- **自测**：解释 `_writer.py` 为什么用 `ParamSpec` 而不是 `Callable[..., Awaitable[R]]`。

### A5 · 从函数签名生成 schema

- **是什么**：运行时读 `get_type_hints` / `get_origin` / `Annotated`，把 Python 类型翻译成模型可见的 JSON Schema；`@overload` 只服务类型检查器，不影响运行时。
- **锚点**：`tools/decorator.py`、`tools/schema.py`、`tools/validation.py`。
- **误解**：以为类型标注只给 mypy 看。这里工具的参数 schema 是**从标注生成**的：标注写错，模型就会传错参数。
- **自测**：给一个带 `Annotated[...]` 和 `Optional[list[str]]` 的函数加 `@tool`，打印生成的 schema，区分哪些信息来自标注、哪些由装饰器补齐。

### A6 · TypedDict / Unpack / Self

- **是什么**：用 `**kwargs: Unpack[SomeOptions]` 给"关键字参数包"定类型；`Self` 表达"返回自身类型"。
- **锚点**：`runtime/components.py`。
- **误解**：以为 TypedDict 是 dataclass 的弱化版。它描述的是"别人给的 dict 长什么样"，不实例化、不校验、不提供默认值。
- **自测**：说明同一模块里为什么既需要 frozen dataclass（组件本身），又需要 TypedDict / Unpack（构造入口）。

### A7 · 上下文管理器与退出栈

- **是什么**：`with` / `async with` 的退出顺序就是资源释放顺序；`AsyncExitStack` 把数量不定的清理动作登记成一个栈。
- **锚点**：`application/lifecycle.py`（逆序清理）、`application/benchmark_cli.py`（`AsyncExitStack`）、`tools/mcp/sdk.py`、`testing_clock.py`（`@asynccontextmanager`）、`cli/entrypoint.py`（`redirect_stdout` 捕获终端输出）。
- **误解**：以为 `async with` 只是语法糖。它决定了"中途抛异常时还关不关"——这是资源泄漏的首要来源。
- **自测**：写一个 `asynccontextmanager`，在 `yield` 之后打印，再用一个在块内抛异常的调用验证 finally 是否执行。

## 3. B 层：asyncio 组块

这一层独立于本项目，但项目把每种用法都用到了；补完它，读并发相关代码会明显变快。

### B1 · 异步生成器 = 一次性的流

- **锚点**：`ports.py::ModelProvider.stream`、`providers/_sse.py::iter_sse`、`providers/_openai_compat.py`。
- **误解**：以为流可以重放或多次消费。异步生成器只能消费一次；消费方取消时，取消从 `yield` 点注入生成器内部——这就是"为什么 assistant 消息必须等 `Finish` 才提交"的物理原因。
- **自测**：写一个 yield 三次的异步生成器，第二次之后 `break`，观察生成器被关闭时 `finally` 是否执行。

### B2 · asyncio.timeout（3.11+）

- **锚点**：`runtime/tool_execution.py`、`runtime/middleware.py`、`tools/sandbox.py`、`plugins.py`、`tools/mcp/`；`lease_clock.py` 把它抽象成可注入的 `timeout()` 以便假时钟接管。
- **误解**：与 `wait_for` 混为一谈；以为超时只抛 `TimeoutError`，不知道它内部靠取消实现，因此被超时的协程可能在 `finally` 里看到 `CancelledError`。
- **自测**：给 `await asyncio.sleep(10)` 套 `timeout(0.01)`，分别观察 `TimeoutError` 与 `CancelledError` 出现的顺序和 `finally` 的时机。

### B3 · CancelledError 是 BaseException

- **锚点**：全仓上百处；`cli/assembly.py` 的清理路径显式区分 `asyncio.CancelledError` 与 `BaseException`。
- **误解**：`except Exception` 抓不到取消，这是刻意的——否则"取消"会被当成普通失败吞掉。捕获后必须重新抛出，除非此处就是要终止清理。
- **自测**：写 `try: await task / except Exception: print("caught")` 再 cancel，解释为什么没打印；把 `Exception` 换成 `BaseException` 并重新 raise 后再看。

### B4 · asyncio.shield

- **锚点**：`runtime/control.py`、`runtime/run_handle.py::result`、`storage/model_requests.py`、`tools/mcp/connection.py`、`observability/events.py::aclose`。
- **误解**：以为 shield 让任务"不可取消"。它只做一件事：外层的取消不向内传播。被 shield 的协程仍需自己的所有者负责收尾，否则就是泄漏。
- **自测**：解释为什么 `RunHandle.result()` 被取消后 run 还在跑，以及谁负责取消它。

### B5 · TaskGroup 与 ExceptionGroup

- **锚点**：`runtime/tool_scheduler.py`（`TaskGroup` 加 `_leaves` / `_wave_failure` 展平异常组）、`runtime/lease_heartbeat.py`、`runtime/recovery.py`、`application/evaluation/docker.py`、`tools/mcp/connection.py`。
- **误解**：以为"一个子任务失败、其他被取消、抛出一个普通异常"。实际抛的是 `BaseExceptionGroup`（3.11+）：`except Exception` 和 `except ValueError` 都抓不到，必须先展平或用 `except*`。
- **自测**：读 `tool_scheduler._wave_failure`，说明它为什么要把 `SessionConflictError` / `SessionStorageError` 从异常组里"捞"出来原样抛出。

### B6 · Semaphore 限流

- **锚点**：`runtime/tool_scheduler.py::execute_ordered_waves`。
- **误解**：以为限流只是"同时最多 N 个"。真正的设计点是**限流边界**：它的 docstring 说明信号量覆盖工具执行与结果中间件，但不含 durable 落盘——持锁写盘会让并发退化成串行。
- **自测**：说明如果把 `commit()` 也放进 `async with semaphore`，并发度为什么实际变成 1。

### B7 · 分段 Lock

- **锚点**：`runtime/session.py`（`_run_lock`、`_durable_lock`、`_restore_lock`）、`runtime/control.py`、`storage/jsonl.py`。
- **误解**：觉得"一把大锁更简单"。三个名字对应三种粒度的事实；合并会让"恢复"阻塞"新输入"。
- **自测**：指出哪把锁保证"同一 session 不并行两次 run"，并说明恢复锁为什么不能与它合并。

### B8 · 有界队列与丢弃策略

- **锚点**：`observability/events.py`（默认 `max_queue_size=256`，`QueueFull` 记为 `dropped=True` 的失败，`flush()` 用 `queue.join()`）、`observability/event_hub.py::OverflowPolicy`。
- **误解**：以为"观察者慢就背压主循环"。这里相反：丢弃，并保留可查询的丢弃计数——UI 或日志不该拖慢模型调用，但"丢了什么"必须能查。
- **自测**：说明 `aclose()` 为什么要 drain 队列，而不是直接丢弃。

### B9 · Event 作信号，sleep(0) 作让出点

- **锚点**：`runtime/control.py`（`_idle_event`、`await asyncio.sleep(0)`）、`observability/event_hub.py::_ready`、`testing.py`（用 `asyncio.Event()` 造永久阻塞点模拟"卡死的工具"）。
- **误解**：把 `sleep(0)` 读成"延时 0 秒"。它唯一的作用是让出一次事件循环；读到它时要问的是"它在让谁先跑"。
- **自测**：解释 `testing.py` 里 `await asyncio.Event().wait()` 为什么能精确模拟"工具永不返回"。

### B10 · to_thread 卸载阻塞 I/O

- **锚点**：`storage/jsonl.py`（文件读写全程走线程）、`observability/events.py`（同步 sink 的 `emit`）、`storage/model_requests.py`。
- **误解**：以为 `async def` 里的文件操作就是非阻塞的。`fsync` 会阻塞整个事件循环，所以要 `to_thread`；反过来，线程里不能碰 loop 上的对象。
- **自测**：说出 `jsonl.py` 为什么读和写都进线程，而 `InMemorySessionStore` 不需要。

### B11 · create_task 的所有权

- **锚点**：`runtime/tool_scheduler.py`（命名为 `tool-call:<id>`）、`runtime/recovery.py`、`runtime/lease_heartbeat.py`、`cli/entrypoint.py`。
- **误解**：`create_task` 之后不 await 不会立刻报错，异常要等任务被回收才警告——"悬空任务"是最常见的静默泄漏。项目里每个 `create_task` 都应能指出所有者（Session、close 路径或心跳）。
- **自测**：随手挑一处 `create_task`，说出它由谁 await 或 cancel；找不到所有者的那处就是风险点。

## 4. C–F 层索引

这三层不需要逐块详解：每块都有对应教程把"为什么"讲透。先用表格建立"在哪、卡什么"，需要时再跳章节。

### C 设计范式

| 组块 | 锚点 | 卡点 / 误解 |
|---|---|---|
| C1 端口与组装根 | `ports.py`、`application/builder.py`、`api.py` | 觉得"绕"：中间隔着一层端口。`runtime/` 不许 import 具体供应商，由 `application/` 组装 |
| C2 显式装配、禁止 import 副作用 | `runtime/components.py`、`plugins.py::PluginHost` | 找不到"注册表"：项目没有全局 registry，注册必须显式传入并返回句柄 |
| C3 资源所有权 owned / borrowed | `application/lifecycle.py::ManagedResource` | 不知道谁该 close；构造到一半失败怎么回滚 |
| C4 事务化插件 | `plugins.py`、`application/builder.py` 的 `_rollback` | 插件初始化到第三个失败时，前两个谁负责清理 |
| C5 中间件链与"观察 vs 拦截" | `runtime/middleware.py` | 为什么观察型订阅不能改结果，而 Hook 能 |
| C6 配置三阶段 | `application/configuration.py`、`provider_catalog.py`、`capability_catalog.py` | YAML 里为什么只写 `api_key_env`；三阶段各自防住了什么 |

### D 状态与持久化

| 组块 | 锚点 | 卡点 / 误解 |
|---|---|---|
| D1 事件溯源 | `storage/transitions.py`、`architecture.md` 的状态模型节 | 分不清 durable log 与 snapshot 谁是事实 |
| D2 纯转换函数 | `transitions.py`、`storage/execution_transitions.py` | 这些函数为什么不碰 I/O（为了可重放、可单测） |
| D3 版本化 + 严格解码 + checksum | `storage/_codec.py`、`storage/jsonl.py`、`storage/postgres/migrations.py` | 为什么旧格式直接报错，而不是"尽力兼容" |
| D4 落盘语义 | `jsonl.py`（flush 加 `os.fsync`）、`application/configuration.py`（临时文件加 `os.replace`） | `flush` 不等于落盘；原子发布靠 rename |
| D5 乐观并发 | `storage/postgres/session.py`、`transitions.py` 的 append 校验 | 两个写者如何发现冲突 |
| D6 幂等与 unknown | `runtime/tool_execution.py`、`runtime/tool_recovery.py` | 超时或失租后到底算成功、失败，还是 unknown |
| D7 租约与 fencing | `execution_domain.py`、`storage/redis_lease.py`、`runtime/lease_heartbeat.py` | 旧许可为什么必须被拒绝，即使它"看起来"还在工作 |
| D8 假时钟 | `testing_clock.py::ManualLeaseClock` | 测试为什么不 sleep；不等真实时间怎么测超时 |

### E 领域协议

| 组块 | 锚点 | 卡点 / 误解 |
|---|---|---|
| E1 Chat Completions codec | `providers/_openai_compat.py` | 流式 tool call 是分片拼出来的，不是一次给全 |
| E2 SSE framing | `providers/_sse.py` | 多行 `data`、注释行、keep-alive 各自是什么 |
| E3 Responses API 与 provider-owned state | `providers/timicc_responses.py` | 为什么要保存 output item；`store: false` 意味着什么 |
| E4 thinking 的边界 | `Message.thinking`、`Message.provider_state`、`observability/_session_events.py` | 为什么必须持久化，却不能进普通日志 |
| E5 usage / cache 记账 | `observability/usage.py` | 缓存命中怎么计 token；不同供应商的 usage 怎么归一 |
| E6 JSON Schema 子集 | `tools/validation.py`、`tools/schema.py` | 为什么默认不用全量 jsonschema |
| E7 MCP | `tools/mcp/`（contracts / connection / sdk / plugin / tool） | 发现、调用、预算、取消分别由谁负责 |
| E8 沙箱 | `tools/sandbox.py`、`tools/workspace/sandbox_backend.py` | 为什么文件内容走 stdin；为什么工作目录固定在 `/workspace` |

### F 工程实践

| 组块 | 锚点 | 卡点 / 误解 |
|---|---|---|
| F1 脚本化测试替身 | `testing.py` | 怎么造"流中断""工具不返回""发现失败" |
| F2 AST 架构守卫 | `tests/test_architecture.py` | 为什么依赖方向写成测试而不是文档 |
| F3 部分 strict mypy | `pyproject.toml` 的 `[tool.mypy] modules` | 为什么只检查一列模块，其余靠测试 |
| F4 脱敏与 payload 边界 | `observability/events.py`、`_session_events.py` | 哪些字段永远不能进日志 |
| F5 离线可复现 | `README.md`、集成用例默认跳过 | 默认测试为什么不能联网、不能花钱 |

### 组块 → 章节

只有存在明确对应时才列出；教程按功能组织，比本文更细。

| 组块 | 章节 |
|---|---|
| A1、B1、E1、E2 | 第 1、2 章（最小循环、Provider 适配） |
| A2 | 第 16 章（控制状态机） |
| A3、E6 | 第 35 章（通用工具接缝） |
| A5 | 第 33 章（类型化工具声明） |
| A6 | 第 30 章（SessionSpec） |
| A7、C1、C2、C3 | 第 25 章（AgentRuntime 与生命周期） |
| B5、B6、B11 | 第 55 章（并发工具波次） |
| B8、F4 | 第 13 章（安全事件观察） |
| B10、D3、D4 | 第 6、48 章（JSONL 持久化、共享 codec） |
| C4 | 第 12 章（插件系统） |
| C5 | 第 34 章（Middleware） |
| D5 | 第 49 章（PostgreSQL 会话存储） |
| D6 | 第 52 章（分布式 Runtime 恢复） |
| D7、D8 | 第 51 章（Redis 租约与心跳） |
| E7 | 第 36–38 章（MCP 三段） |
| E8 | 第 20、26、27 章（沙箱与 Bash） |

## 5. 症状 → 组块

| 你此刻的卡点 | 先补 |
|---|---|
| 看到 `await` / `async with` 密集处就想跳过 | B1–B11 |
| 不知道"卡在这里"到底在等什么 | B2、B5、B7 |
| 取消之后状态不对，或取消"没生效" | B3、B4 |
| 为什么这里要 `deepcopy` / 为什么不能直接改字段 | A1 |
| `Literal` 和 `Enum` 到底怎么选 | A2 |
| `Protocol` 和 `ABC` 怎么选；`isinstance` 为什么不能信 | A3 |
| 泛型、`ParamSpec` 读不懂就跳过了 | A4 |
| 装饰器怎么变成模型能看到的工具 schema | A5 |
| 为什么有 owned / borrowed，谁该 close | C3 |
| 为什么不能直接 import 一个 provider 来用 | C1、C2 |
| replay 和 snapshot 到底谁说了算 | D1、D2 |
| 为什么测试里从不 sleep | D8 |
| unknown 的工具结果是什么意思 | D6 |
| epoch / fencing 是什么，旧许可为什么要拒绝 | D7 |
| 为什么 JSONL 读到旧版本直接报错 | D3 |
| 真实请求在线上到底传了什么 | E1、E2 |

### 三条最小启动包

不必补完 45 块才开始读。

- **只想读最小循环**：A1、A2、A3、B1、B2、B3、B5、B9、D1、D2 → 然后 `runtime/loop.py`。
- **要读并发工具波次**：上一组加 B4、B6、B7、B8、B11 → `runtime/tool_scheduler.py`。
- **要读分布式恢复**：上一组加 C3、D3、D4、D5、D6、D7、D8、B10 → `runtime/recovery.py`、`storage/postgres/`。

## 6. 自测 20 题

答不上来的，就是还没补的那一块。

**A / B 层**

1. `frozen=True` 除了禁止赋值，还给项目带来了什么？（A1）
2. 为什么 `SessionState` 用 `Literal` 而不是 `Enum`？（A2）
3. `isinstance(x, Protocol)` 能证明什么、不能证明什么？（A3）
4. `ParamSpec` 出现在 `_writer.py` 里是为了表达什么？（A4）
5. 工具的 JSON Schema 从哪里来？标注写错会怎样？（A5）
6. 异步生成器能消费两次吗？为什么这也决定了提交时机？（B1）
7. `timeout()` 和 `CancelledError` 是什么关系？（B2）
8. 为什么全仓大量 `except BaseException` 后重新抛出？（B3）
9. `shield` 保护的是谁不被谁取消？被 shield 的东西谁负责关？（B4）
10. 一个子任务失败时，`TaskGroup` 抛出的到底是什么？怎么才能只拿到原始异常？（B5）
11. 信号量为什么不能包住 durable 提交？（B6）
12. `sleep(0)` 在 `control.py` 里让的是谁？（B9）
13. 观察者跟不上时，项目选择丢弃还是背压？证据是什么？（B8）

**C–F 层**

14. 为什么 `runtime/` 不 import `providers/deepseek.py`？谁负责把它们接起来？（C1、C2）
15. 三个 `Lock` 分别保护哪三条不变量？（B7）
16. 构造到一半失败时，已经创建的资源怎么处理？（C3、C4）
17. durable log 与 `SessionSnapshot.messages` 谁是事实来源？为什么？（D1）
18. 为什么读 JSONL 时要 flush 加 `fsync`，还要 `os.replace`？（D4）
19. 一个工具超时后返回 unknown，和返回失败有什么本质区别？（D6）
20. 为什么默认测试可以离线跑完，而集成测试要显式打开？（F5）

## 7. 维护约定

- 只引用符号与章节，不引用行号；章节只在有明确对应时给出。
- 新增组块的条件：能独立自测、在仓库里有明确落点、缺它时会让人"跳过一段"。
- 组块在项目里消失时（例如端口合并、模块迁移），删除条目，而不是改写成空话。
- 增删组块后同步 `docs/knowledge-map.md` 与 `docs/learning-path.md` 的相关条目。