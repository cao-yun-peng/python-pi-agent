# ADR 0066：基于 Durable Log 的离线停滞检测器与可选熔断 Hook

## 状态

Accepted，2026-12-09。

## 背景

长程 Agent 的主要失败模式之一是在局部死循环里空转（DUPLEX 报告 94.6% 的失败轨迹伴随原地打转）。如果只靠请求上限 `max_requests` 兜底，Agent 会在明确失去进展后继续燃烧数十次付费模型调用。

同时，停滞检测不能做成黑盒启发式直接硬编码进 `runtime/loop.py`：
1. 检测器本身必须是**纯函数**，可直接消费已保存的 durable event log 做离线回放评测（测 precision / recall，零 API 费用）；
2. 运行时接入必须通过既有 `ProviderRequestHook` / `Middleware` 显式组装，不破坏 KV 前缀（只装饰尾部消息），并在升级熔断时抛出稳定领域错误 `AgentLoopLimitError`。

## 决定

1. **纯函数离线停滞检测器（`observability/stall_detection.py`）。**
   - `StallDetectionConfig` 配置三类确定性信号的阈值：
     - `repeated_action`：连续 $k$ 轮发起归一化后完全相同的工具调用；
     - `no_progress_error`：连续 $k$ 轮产生完全相同的工具错误输出哈希；
     - `edit_oscillation`：在滑窗内对同一文件重复修改 $\ge k$ 次且期间没有任何通过的 `verify`。
   - `detect_stall_from_messages()` 与 `detect_stall_from_events()`（先经 `replay_session()` 重建规范历史）返回不可变 `StallReport`。

2. **可选运行时熔断 Hook（`StallCircuitBreakerHook`）。**
   - 实现 `ProviderRequestHook` 端口，经 `Middleware` 显式装配，不改动 `runtime/loop.py`。
   - 支持两种模式与渐进升级：
     - `inject_recovery_hint`：在尾部 `user`/`tool` 消息副本附加换路诊断提示（绝不触碰 `messages[1]`，保护前缀缓存）；
     - `abort` 或超过 `max_hints_before_abort`：在发起下一次模型请求前抛出 `AgentLoopLimitError`，将停滞转为可归因的架构级硬熔断。

## 备选方案

- **用 LLM 做每步停滞裁判**：引入额外延迟与成本，且不可离线确定性复现；拒绝作为默认检测层。
- **把停滞检测硬编码进 `runtime/loop.py`**：不同业务场景的停滞阈值与处置策略不同，应保持核心循环精简，由 `Middleware` 显式装配；拒绝。

## 后果与边界

- 纯函数检测器只能捕获可从工具调用与错误模式观察到的结构性停滞，不能识别“模型每轮换不同合理问题但语义偏题”的软漂移；
- 提示注入仍只作用于请求投影，不改写 durable session 历史。

## 验证方式

- `tests/test_stall_detection.py`：三类停滞检测、健康轨迹零误报、durable event 回放、`AgentSession` 下提示注入 → 升级硬熔断及前缀保护验证。
- `tests/test_architecture.py`：确认 `observability/stall_detection.py` 遵守依赖方向。
- `python examples/68_offline_stall_replay_detector.py`：4 条标注轨迹离线回放验证 P/R。
