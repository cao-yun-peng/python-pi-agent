# ADR 0062：离线轨迹对齐、确定性诊断指标与只读 `inspect` 检视器

## 状态

Accepted，2026-12-07。

## 背景

项目已分别持久化三类证据：

1. `JsonlSessionStore`（schema v6）：长期会话事实，包含消息提交、`context_compacted` 与 durable control 状态转换。
2. `FileModelRequestStore`：在 `ContextStrategy`、请求 `Middleware` 与 `SessionPlugin` 变换之后、发往 `ModelProvider.stream` 之前捕获的单次请求输入快照（含临时检索片段、预算反馈与工具定义）。
3. `serialize_agent_event` 生成的 JSONL 观察日志（如评测的 `trace.jsonl` 与 `resilience-trace.jsonl`）：记录 `model_usage`（含 `cached_input_tokens`）、`context_prepared`、重试 attempt 与工具耗时。

在长程编码与 SWE-bench 评测中，仅看最终 `resolved` 或总账单无法回答核心工程问题：哪一轮击穿了 KV Prefix Cache？滑动窗口或摘要压缩后是否诱发了模型遗忘并反复重读同一文件？`edit` 摩擦与尾轮空转集中在哪个阶段？

同时，`inspect` 工具处理的对象包含评测仓库源码与外部 issue 文本（不可信数据），且必须遵守既有分层约束：`runtime/` 不引入分析逻辑，`cli/` 只通过 `pi_agent_py.api` 调用能力、不触碰存储私有编解码。

## 决定

1. **纯函数对齐与 I/O 分离**。
   - `observability/inspection.py` 只消费内存中的 `DurableSessionEvent`、`RecordedModelRequest` 与 `AgentEvent` 序列，不执行任何文件、网络或模型 I/O，输出冻结的 `TrajectoryInspection` 与 `TrajectoryDiagnostics`。
   - `storage/jsonl.py` 与 `storage/memory.py` 增加只读 `list_session_ids()`；不向核心运行时消费的 `ports.SessionStore` 强加列举接口。
   - `observability/events.py` 增加与 `serialize_agent_event` 对称的 `deserialize_agent_event()`，严格拒绝未知 `schema_version`、重复 JSON 键、非有限浮点数与未知 `EventKind`/`EventChannel`。

2. **跨源时序对齐语义**。
   - `FileModelRequestStore` 的文件名由 `[request_id, attempt_id]` 哈希生成，不代表时序。对齐器先按 `request_id` 聚合多次物理 attempt（校验同一 `request_id` 的上下文一致性），分离 `purpose="compaction"` 与 `purpose="agent_turn"` 请求。
   - 沿 `DurableSessionEvent` 逐步回放，捕获每次提交 assistant 消息前的规范历史快照（`canonical_messages`），按 `(run_id, turn_id)`（回退 `request_number`）匹配请求快照与观察事件。
   - 已落盘但无对应 committed assistant 消息的请求（进程崩溃、超时或取消）按 `(run_id, request_number)` 归位到所属 Run 尾部、后续 `follow_up` Run 之前，显式标记 `status="uncommitted_request"`。

3. **确定性诊断契约（服务对照与消融实验）**。
   - **投影差异与 Prefix 破坏五分类**：通过有序子序列（LCS）对比 `canonical_messages` 与 `recorded_request.messages`，识别被裁剪的规范消息下标（`omitted_canonical_indices`）与仅存在于请求中的注入消息下标（`injected_request_indices`）。将相邻两轮请求的前缀变化分为 `initial`、`none`、`compaction`、`dynamic_injection`、`context_window_trim`、`history_mutation`，并计算 `prefix_divergence_index` 与 `prefix_preserved_ratio`，使头部动态注入（如在 `messages[1]` 插入每轮变化的倒计时）与尾部动态注入的缓存保留差异可直接量化。
   - **遗忘重读 vs 合法重读**：仅在未报错的 `read` 调用间计算同一规范化路径的行区间重叠率（阈值 `>= 0.80`）。若同一文件在两次 `read` 之间经历了成功的 `edit` 或 `write`，清空该文件的历史已读记录与历史 `grep`/`find` 集合，不把修改后的核验误判为冗余探索；若被重读的原始记录早于最近一次 `compaction` 或新增窗口裁剪轮次，额外计入 `post_trim_duplicate_read_count`。
   - **工具摩擦与收敛**：细分 `edit` 失败原因（`stale_version`、`ambiguous_or_missing_match`、`syntax_error`、`invalid_arguments_or_path`、`policy_or_timeout`、`other`），统计超时及后续轮次恢复数，并记录 `turns_after_last_edit` 与 `turns_after_first_accepted_verify`。
   - **先诊断、后脱敏**：传入 `EventRedactionPolicy` 时，先在原始结构上完成前缀比对与重读判定，再对导出的消息正文、思考、工具参数与敏感键执行脱敏，保证公开脱敏报告中的统计指标不失真。

4. **多拓扑加载与只读 CLI 子命令**。
   - `application/inspection.py` 统一支持三种磁盘布局：显式文件组合（`--session-file` / `--requests-dir` / `--trace-file`）、CLI 会话目录（`--data-dir` + `--session`，完全只读，不创建也不受 `.lock` sidecar 阻塞）、评测单段任务目录与多段续跑 Case 目录（`segments/segment-*`，取最新含会话日志的 segment 并跨段去重合并 `requests/`、`trace.jsonl` 与 `resilience-trace.jsonl`）。
   - `pi-agent-py inspect` 仅通过 `pi_agent_py.api` 调用上述加载、文本摘要与 HTML/JSON 导出能力；不解析 `agent.yaml`，不构建 `AgentRuntime`，不启动 Docker 或 MCP。参数冲突返回退出码 `2`，缺失或损坏存储返回 `1`。

5. **零外联、防 XSS 的自包含 HTML 报告**。
   - `render_inspection_html` 输出无外部 CDN、字体或脚本依赖的单文件 HTML，固定内嵌 `Content-Security-Policy: default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:;`。
   - 嵌入 `<script type="application/json">` 的数据统一转义 `&`、`<`、`>`、`U+2028`、`U+2029`，模板占位符采用单次替换防止标题与数据交叉展开；前端脚本仅通过 `createElement`/`createElementNS` 与 `textContent` 构建 DOM，不使用 `innerHTML` 渲染任何轨迹字段。

## 备选方案

- **引入独立前端构建链或本地常驻 Web 服务作为唯一入口**：增加 Node 打包与端口管理负担，且不利于把单题诊断产物归档或静态分享；拒绝。
- **仅解析 `session.jsonl` 而不对齐 `FileModelRequestStore`**：无法看见 `ContextStrategy` 裁剪与请求 `Middleware`（如 `BudgetFeedback` 或 RAG）对真实模型输入与 KV Prefix Cache 的影响；拒绝。
- **把所有相同文件的第二次 `read` 都算作重复读取**：会把编辑代码后重新读取确认行号与上下文的正常工程行为误判为退化；拒绝。
- **跳过损坏的 JSONL 行或未知版本的 trace 事件尽力渲染**：违背仓库既有“损坏日志显式失败、不静默拼接半成品事实”的存储原则；拒绝。

## 后果与边界

- 检视器是**事后离线投影**，不提供运行中实时 WebSocket 推送，也不在浏览器端直接发起“修改提示词重跑付费模型”的在线请求（分支重跑继续由正式 Runtime 与 `SessionStore.fork()` 承担）。
- 当仅提供 `session.jsonl`（未启用 `RecordingModelRequest` 与 `trace.jsonl`）时，检视器以 `status="session_only"` 降级工作：仍可分析会话回放、Compaction、重读、编辑失败与尾轮收敛，但无法获知未落盘的请求级临时注入或真实 token 账单。
- `duplicate_read` 基于 `read`/`edit`/`write` 工具的结构化路径与行号区间计算；通过自由形式 `bash` 命令（如 `cat`、`sed -i`）读写的文件不纳入静态区间归因。

## 验证方式

- `tests/test_trajectory_inspection.py`：`deserialize_agent_event` 对称与损坏拒绝；`list_session_ids` 保序；乱序请求、重试合并与 Compaction 分离；取消留下的悬空请求归位；头部 vs 尾部动态注入与窗口裁剪的前缀分类；编辑后合法重读 vs 压缩后遗忘重读；脱敏前后指标一致性。
- `tests/test_application_inspection.py`：显式文件、CLI 会话（含活跃 `.lock`）、单段与多段 `segments/segment-*` 评测目录合并；含 `</script><script>`、`onerror`、`U+2028` 与占位符碰撞字符串的 HTML 安全转义、CSP 与无损 JSON 还原。
- `tests/test_cli_inspect.py` 与 `examples/63_trajectory_inspector.py`：CLI 参数互斥、退出码 `0/1/2`、不构建 Runtime 断言及端到端离线演示。
- 静态门禁：`test_api.py`、`test_architecture.py`、Ruff 与覆盖新增模块的 strict mypy。
