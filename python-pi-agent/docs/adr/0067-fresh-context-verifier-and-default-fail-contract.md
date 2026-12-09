# ADR 0067：Fresh-Context 独立验证器与 Default-FAIL 返工契约

## 状态

Accepted，2026-12-09。

## 背景

长程 Agent 在经历多轮复杂试错后容易出现两类高发失败：
1. **上下文焦虑导致的提前交卷（Premature Completion）**：主 Agent 自我说服“差不多改好了”，在未彻底核验或残留调试代码时直接结束；
2. **自我评分偏差（Self-Grading Bias）**：让同一个看过几十轮试错历史的上下文去评审自己的补丁，模型倾向于为自己的假设辩护。

本项目 `RestrictedSubagentFactory.derive()` 天然支持**不复制任何父对话历史**且按交集收窄工具权限，为构建干净上下文的独立验证器提供了现成底座。

## 决定

1. **确定性补丁卫生检查（`application/verification.py::check_patch_review_ready`）。**
   - 在调用任何验证模型前，先对 unified diff 做纯确定性检查：空补丁、二进制补丁、`breakpoint()` / `pdb.set_trace()` / `print('DEBUG...')` 调试残留、临时脚本文件（`tmp_*` / `debug_*` / `scratch_*`），产出 `PatchHygieneReport(review_ready, issues)`。
   - 空补丁直接以 Default-FAIL 拒绝，不浪费验证模型调用；非空补丁若未通过卫生检查，即便验证模型返回 `accepted=True`，也会被确定性规则强制覆盖为 `accepted=False`。

2. **Fresh-Context 独立验证器（`FreshContextVerifier`）。**
   - 基于 `RestrictedSubagentFactory.derive("fresh-verifier")` 构建只读子 Agent（`side_effects="read"`，剔除全部写工具，**零父对话历史**）；
   - 输入严格限定为：原始任务描述 + 候选 diff + 确定性卫生报告 + 确定性测试证据；绝不传入主 Agent 的推理过程或辩解；
   - 严格 JSON 判决解析（`parse_verifier_verdict`）：任何非 JSON、缺字段或验证器运行时异常均 **fail-closed（`accepted=False`）**，`asyncio.CancelledError` 原样向上传播。

3. **Default-FAIL 有界返工编排（`run_with_fresh_verifier`）。**
   - 任务默认为未通过；仅当 `verdict.accepted and verdict.review_ready` 为真时才接受；
   - 被打回时只把结构化缺陷清单喂回主 `AgentSession` 执行有限次返工（受 `max_rework_rounds` 硬上限约束），耗尽仍未通过则诚实返回 `accepted=False`。

## 备选方案

- **在主 Agent 对话末尾追加“请再检查一遍”提示词**：无法消除自我评分偏差与上下文焦虑，且仍暴露在长上下文污染下；拒绝。
- **修改 `runtime/loop.py` 内置验证阶段**：验证策略属于应用编排层，不应污染核心 Agent loop；拒绝。

## 后果与边界

- 每次验证会增加一次只读子会话模型调用（受 `max_steps` 约束），因此与 `check_patch_review_ready` 串联，先用零成本确定性检查拦截空补丁与明显调试垃圾；
- 独立验证器无法替代真实测试套件，它与确定性 `AssertionVerifier` / 官方测试输出互补，构成“确定性测试证据 + 干净上下文对抗核验”的双层防线。

## 验证方式

- `tests/test_fresh_verifier.py`：补丁卫生检查、畸形 JSON 与卫生失败 fail-closed、零父历史与只读工具裁剪证明、脏补丁打回→返工通过闭环、取消传播。
- `tests/test_architecture.py`：确认 `application/verification.py` 遵守分层依赖规则。
- `python examples/69_fresh_context_verifier_loop.py`：零网络离线运行通过。
