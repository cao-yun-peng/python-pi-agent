# 第 64 章：Programmatic Tool Calling（PTC）只读脚本编排

> 对应 ADR：[0065](../docs/adr/0065-programmatic-tool-calling-capability.md)。离线示例：[66_ptc_read_orchestration.py](../examples/66_ptc_read_orchestration.py)。前置阅读：[第 63 章（缓存感知上下文工程）](63-cache-aware-context-engineering.md)。

## 1 要解决的问题

第 63 章通过消除头部易变注入和引入缓存经济学掩码，大幅降低了历史重读成本。但只要 Agent 仍按经典 ReAct 循环逐个调用 `read` / `grep` 工具，就会面临两个固有开销：

1. **中间噪声污染主上下文**：为了在 6 个文件里找 1 行缺陷，6 份完整文件正文全部进入 durable history，并在后续每一轮被反复送给模型；
2. **步数膨胀**：每次独立读取都要消耗 1 轮模型推理与往返延迟。

**PTC（Programmatic Tool Calling）**把过滤与聚合前移到沙箱内：模型写一小段有界 Python 脚本，一次性调用受限只读 helper（`find_files`、`grep`、`read_file`、`list_dir`），在代码里筛选后只把精简结论 `print()` 回主上下文。

## 2 能力契约与架构落点

PTC 作为标准 `Tool` 实现放在 `tools/ptc.py`，**不修改核心 `runtime/loop.py`**：

```text
Agent loop ──> DeclaredSideEffectGate(read) ──> PtcScriptTool (ptc_run)
                                                     │
                                                     ├─ AST 只读安全校验 (validate_ptc_script)
                                                     └─ PtcExecutor 端口
                                                          ├── ProcessSandboxPtcExecutor (Docker read-only)
                                                          ├── ShellPtcExecutor (评测容器)
                                                          └── InMemoryPtcExecutor (离线单测/示例)
```

安全与资源边界由 `PtcLimits` 硬约束：
- `side_effects="read"`：只暴露只读 helper，写文件必须回到显式 `edit`/`bash` + 审批/Gate；
- `max_script_bytes`（默认 16 KB）、`max_tool_calls`（默认 32 次内部调用）、`max_output_chars`（默认 8,000 字符截断）、`timeout_seconds`（默认 15s）；
- `ProcessSandboxPtcExecutor` 强制以 `mode="read-only"` 运行，部分隔离时 fail-closed 抛 `SandboxUnavailableError`，外部取消沿 `asyncio.CancelledError` 传播。

## 3 可观察执行轨迹（离线示例 66）

运行零网络、零费用的离线示例：

```bash
python examples/66_ptc_read_orchestration.py
```

在 6 文件代码库中定位 `DEFECT_FLAG`（按 50× 缓存折扣价 `ModelPrice(2.00, 8.00, 0.04)` 计费），经典 ReAct 与 PTC 的实测对比如下：

| 实验臂 | 模型轮次 | 工具调用数 | 累计输入 token | 保守成本 | 缓存真实成本 |
|---|---:|---:|---:|---:|---:|
| `react_loop`（逐文件 read） | 7 | 6 | 19,600 | 0.0416 | 0.0122 |
| `ptc_read_batch`（单轮 `ptc_run`） | **2** | **1** | **2,280（−88.4%）** | 0.00544 | **0.00328（−73.1%）** |

即使在 50× 高缓存折扣下，PTC 依然把真实成本压低 **73.1%**——因为它同时减少了**轮次数量**与**单轮上下文体量**，而不必冒“事后掩码破坏 KV 前缀”的风险。

## 4 评测消融臂接入

在 `application/evaluation/ablation.py` 中，`g_ptc_read_batch` 预设以 `g1_cache_friendly` 为基线仅打开 `enable_ptc=True`；`runner.py` 仅在该开关开启时注册 `ptc_run` 工具并将其加入 `DeclaredSideEffectGate` 白名单。这样 `g0 / g1 / g4 / g5 / g6 / g_ptc_read_batch` 可以在同一套缓存感知双口径指标下做严格归因对比。

## 5 确定性测试与失败路径

- `tests/test_ptc.py` 覆盖：批量聚合 happy path、非法导入/内置函数/dunder/超长脚本/语法错误拒绝、路径穿越拒绝、`max_tool_calls` 超限、`max_output_chars` 截断、`ProcessSandboxPtcExecutor` 只读模式与 fail-closed、超时与取消传播、`AgentSession` 端到端。
- `tests/test_evaluation_ablation.py` 验证 `g_ptc_read_batch` 经 `run_task`/`run_case`/`run_batch` 贯通。

## 6 上游映射与主动省略边界

- **MiniMax Code**：对应其 Token Efficiency 层的默认 PTC（QuickJS Wasm `run_code`）与 Segment Compaction；本项目不引入额外 JS/Wasm 原生二进制依赖，改为复用纯 Python 受限 runner + 已有 `ProcessSandbox(mode="read-only")` 端口，并在 `context/segment_compaction.py` 提供纯确定性的工作集提取与缓存门控压缩。
- **Anthropic Code Mode**：对应“在代码内过滤工具输出再回传上下文”的核心思想；本项目首版主动限定为只读工具集，写操作继续由显式审批与 Gate 守护。

## 7 延伸：状态感知分段压缩与缓存门控（示例 67）

当会话必须触发持久化压缩时，旧版 `serialize_conversation()` 会把已被覆盖的失败尝试与有效工作集同等塞进摘要模型，且 `TokenThresholdCompactionPolicy` 在 50× 折扣的任务尾声仍会盲目破坏前缀缓存。

`context/segment_compaction.py` 补齐了两块可替换能力（离线示例见 [67_segment_compaction_offline.py](../examples/67_segment_compaction_offline.py)）：
- **`SegmentCompactionStrategy`**：在调用摘要模型前用 `extract_working_state()` 确定性提取已修改文件、最新验证状态与未解决错误，将已被后续成功调用覆盖的死胡同报错裁剪为单行标记，并把 `## Deterministic Working State` 固定附着在摘要头部，防止模型遗忘关键路径或误报验证状态；
- **`CacheAwareCompactionPolicy`**：复用第 63 章的 `CacheEconomicsPolicy`，在高缓存折扣且剩余轮次较少时延迟压缩（`cache_protected`），仅在净收益为正或触及 `force_fold_above_tokens` 硬上限时才触发压缩。
