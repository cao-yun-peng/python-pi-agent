# 第 65 章：基于 Durable Log 的停滞检测与架构级熔断

> 对应 ADR：[0066](../docs/adr/0066-stall-detection-and-loop-circuit-breaker.md)。离线示例：[68_offline_stall_replay_detector.py](../examples/68_offline_stall_replay_detector.py)。

## 1 要解决的问题

当 Agent 陷入死循环（反复读同一文件、反复触发同一报错、或在同一文件上来回修改却从不通过验证）时，靠改 Prompt 要求“不要死循环”并不可靠。工业级 Harness 的做法是在**架构层**提供可观测、可离线验证、可熔断的停滞保护。

## 2 两层分离：纯函数离线检测 + 可选运行时 Hook

`observability/stall_detection.py` 将“检测”与“拦截”彻底解耦：

1. **纯函数检测层**（`detect_stall_from_messages` / `detect_stall_from_events`）：
   - 只读规范历史或 durable event log，检测三类确定性信号：`repeated_action`、`no_progress_error`、`edit_oscillation`；
   - 可以零 API 费用直接回放历史失败轨迹测 precision / recall。
2. **可选熔断 Hook**（`StallCircuitBreakerHook`）：
   - 实现 `ProviderRequestHook`，通过 `Middleware` 显式装配，不修改 `runtime/loop.py`；
   - 支持**先尾部注入换路提示（不破坏 `messages[1]` 前缀）→ 若继续停滞则抛 `AgentLoopLimitError` 硬熔断**。

## 3 离线示例 68

```bash
python examples/68_offline_stall_replay_detector.py
```

回放 4 条标注轨迹（3 条停滞 + 1 条正常修复验证），零模型调用输出 precision / recall 与每条轨迹的首次停滞轮次。
