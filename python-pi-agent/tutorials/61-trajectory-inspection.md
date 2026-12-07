# 第 61 章：离线轨迹对齐、诊断指标与 Time-Travel 检视器

> 对应 ADR：[0062](../docs/adr/0062-offline-trajectory-inspection.md)。离线示例：[63_trajectory_inspector.py](../examples/63_trajectory_inspector.py)。前置阅读：[第 42 章（模型请求快照）](42-recorded-model-requests.md)、[第 60 章（Agent CLI）](60-agent-cli.md)。

## 1 要解决的问题与生命周期位置

当一个长程 Coding Agent 在第 35 轮触发预算护栏停止，或者在 SWE-bench 中消耗了 400 万输入 token 却只有不到 4% 的缓存命中率时，单看最终回答或 `session.jsonl` 往往找不到根因：

- `session.jsonl` 保存的是**长期持久历史**，不包含 `ContextStrategy` 当轮临时裁掉了哪些旧消息，也不包含 `Middleware`（如 RAG 检索或评测预算倒计时）临时塞进了什么系统提示。
- `FileModelRequestStore` 保存的是每次发给 `ModelProvider.stream` 的**真实输入快照**，但文件名是哈希摘要，且只有请求输入、没有最终提交的工具结果。
- `trace.jsonl` 保存了每次调用的 `input_tokens`、`cached_input_tokens` 与工具执行耗时，但它是最佳努力（best-effort）观察流。

本章在不侵入 `runtime/` 主循环的前提下，在离线分析阶段把三份产物按统一身份对齐成一条可回放、可量化的**时间旅行轨迹（Trajectory Inspection）**：

```text
session.jsonl (Durable Log v6) ──┐
requests/*.request.json        ──┼──> build_trajectory_inspection() ──> TrajectoryDiagnostics
trace.jsonl / resilience-trace ──┘                                  └── pi-agent-py inspect (--html / --json)
```

## 2 核心机制：三源对齐与两个反直觉诊断设计

### 2.1 为什么头部动态注入会击穿 96% 的 KV Prefix Cache？

模型服务商的 Prefix KV Cache 依赖**相邻两轮请求的 `messages` 前缀完全一致**。`observability/inspection.py` 用有序子序列（LCS）对齐某轮提交前的持久历史 `canonical_messages` 与实际发送的 `recorded_request.messages`，并同上一轮请求逐条比对前缀：

- 如果中间件把每轮变化的实时状态（例如 `request_number=2, seconds_remaining=580`）插在 `messages[1]`（紧跟 `SYSTEM_PROMPT` 之后、所有历史消息之前），那么第 2 轮起在 `prefix_divergence_index=1` 处就会发生 `prefix_change_reason="dynamic_injection"`，30 轮对话的前缀保留率 `prefix_preserved_ratio` 跌至 `1 / 62 ≈ 1.6%`。
- 反之，若将动态状态放在请求尾部，历史前缀保持不变，前缀保留率维持在 `61 / 62 ≈ 98.4%`。

把 `prefix_change_reason` 细分为 `initial`、`none`、`compaction`、`dynamic_injection`、`context_window_trim`、`history_mutation` 六类后，一眼就能区分“为了省窗口主动裁剪”与“中间件位置放错意外击穿缓存”。

### 2.2 区分“遗忘重读”与“修改后合法核验”

评估上下文压缩（Compaction）或滑动窗口（Token Budget）的质量时，不能只看省了多少 token，还要看模型是否因为丢失关键上下文而陷入**重复读同一文件（Re-read Loop）**。

但简单按文件名去重会产生误报：模型编辑 `src/parser.py` 后再次 `read` 确认修改后的行号与上下文，是完全合理的工程动作。因此检视器的规则是：

1. 仅统计未报错的 `read`，规范化工作区路径并提取实际行号区间，重叠比例 `>= 80%` 视为重复读取（`duplicate_read=True`）。
2. 一旦某个文件发生了成功的 `edit` 或 `write`，立即清空该文件的历史已读区间与历史 `grep`/`find` 集合——修改后的重读与重搜不计入冗余。
3. 若被重复读取的原始记录发生在最近一次 `compaction` 或窗口新增裁剪轮次**之前**，额外标记 `post_trim_duplicate_read=True`，专门度量“因上下文裁剪导致的信息遗忘”。

### 2.3 悬空请求与多段评测目录合并

- **失败/取消路径**：`RecordingModelProvider` 在真正请求网络前落盘。若进程在流式生成中途被取消或超时，`requests/` 中会留下没有对应 committed assistant 消息的快照。对齐器不会丢弃它，而是按 `(run_id, request_number)` 将其归位在该 Run 末尾、下一条 `follow_up` Run 之前，标记为 `status="uncommitted_request"`。
- **多段续跑 Case**：正式评测 `run_case` 超时续跑时会生成 `segments/segment-0001..N/`。`load_case_trajectory_inspection` 自动读取最新完整段的累加 `session.jsonl`，并跨所有段合并去重 `requests/`、`trace.jsonl` 与 `resilience-trace.jsonl`。

### 2.4 不可信任务数据的 HTML 安全边界

SWE-bench 等任务中的仓库代码与 issue 正文可能包含字面量 `</script><script>...` 或 `<img onerror=...>`。`render_inspection_html` 生成单文件离线 HTML 时强制执行三道防线：

1. 内嵌 `Content-Security-Policy: default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:;`，浏览器禁止发起任何外联请求。
2. JSON 载荷放入 `<script type="application/json">`，并将 `&`、`<`、`>`、`U+2028`、`U+2029` 统一转义为 `\u00xx`。
3. 前端脚本完全使用 `createElement` + `textContent` 渲染节点，绝不使用 `innerHTML` 拼接轨迹内容。

## 3 运行离线示例与 CLI

在仓库根目录执行离线示例 63，生成一段包含“头部动态注入、旧版本号 `edit` 冲突、成功编辑、手动 Compaction、编辑后合法重读与压缩后遗忘重读”的完整轨迹：

```powershell
$env:PYTHONPATH = (Resolve-Path .\python-pi-agent\src).Path
.\.venv\Scripts\python.exe .\python-pi-agent\examples\63_trajectory_inspector.py --output .\.tmp\inspector-demo
```

预期终端诊断摘要：

```text
Session: demo__parser-strip-001 (source=demo__parser-strip-001, topology=single_segment_case, segments=1)
Case: status=completed, resolved=True, verification_status=red_green, current_patch_verified=True
Turns: 7 total (7 committed, 0 uncommitted) | Compactions: 1 durable, 1 model calls | Final version: 18
Tokens: input=8,230, output=330, cached_input=1,400 (17.0%), peak_turn_input=1,840, growth=2.10x
Prefix breaks: 6 turns=[2, 3, 4, 5, 6, 7] reasons={'compaction': 1, 'dynamic_injection': 5}
Exploration redundancy: duplicate_reads=1 (post_trim=1), duplicate_searches=0
Tool friction: calls=6 (errors=1), edits=2 failures={'stale_version': 1}, timeouts=0 (recovered=0)
Convergence: turns_after_last_edit=3, turns_after_first_accepted_verify=None
```

用浏览器直接打开生成的 `.tmp\inspector-demo\inspect.html`，可用左右方向键逐轮时间旅行，对比左侧 **Canonical Session History** 与右侧 **Recorded Model Request** 的投影差异。

也可以直接通过 CLI 检视任意产物（支持 `--redact` 导出脱敏报告）：

```powershell
# 检视 SWE-bench 单题目录（自动兼容单段 demo 或多段 formal case）
pi-agent-py inspect --case-dir .\.tmp\inspector-demo\case --html .\.tmp\report.html --json .\.tmp\report.json

# 检视 CLI 聊天会话（只读，不受 .lock 文件阻塞）
pi-agent-py inspect --data-dir .\.cache\pi-agent --session <SESSION_ID>

# 显式组合底层文件并开启全量内容与密钥脱敏
pi-agent-py inspect --session-file session.jsonl --requests-dir requests --trace-file trace.jsonl --redact --html public-demo.html
```

## 4 如何验证已经掌握

1. 运行目标测试：
   ```powershell
   .\.venv\Scripts\python.exe -m unittest discover -s .\python-pi-agent\tests -p "test_*inspect*.py" -v
   ```
2. 修改 `examples/63_trajectory_inspector.py` 中的 `_DynamicHeadReminderHook`，把 `reminder` 从 `plan.messages[1]` 移到 `plan.messages` 末尾，重新运行并观察 `prefix_divergence_index` 与 `prefix_preserved_ratio` 的变化。
3. 解释为什么开启 `--redact` 后，导出的 JSON/HTML 中看不到任何源码正文或密钥，但 `duplicate_read_count` 与 `prefix_breaks_by_reason` 依然与未脱敏时完全一致。

## 5 与 Pi / DeepSeek Harness 的关系及取舍

- **DeepSeek Harness**：对应其“模型可见状态均可从日志离线重建与审计（Model-visible means logged）”的工程原则。本项目通过单包内的 `JsonlSessionStore` + `FileModelRequestStore` + 纯函数 `build_trajectory_inspection` 达成同等离线还原能力，主动省略了跨服务分布式 Trace 存储、独立前端打包工程与在线重放集群。
- **上游 Pi**：固定参考版本关注终端内实时会话交互与分支操作，不包含独立的请求级投影快照对比与离线 SWE-bench 归因报告器；本切片作为 `pi_agent_py.api` 的只读诊断扩展独立演进。
