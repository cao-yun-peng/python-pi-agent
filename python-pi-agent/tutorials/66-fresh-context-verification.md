# 第 66 章：Fresh-Context 独立验证器与 Default-FAIL 契约

> 对应 ADR：[0067](../docs/adr/0067-fresh-context-verifier-and-default-fail-contract.md)。离线示例：[69_fresh_context_verifier_loop.py](../examples/69_fresh_context_verifier_loop.py)。

## 1 要解决的问题

干了 20 轮活的主 Agent 很容易犯两个毛病：**提前交卷**（明明漏了边界条件或留了 `breakpoint()`，却自信宣布完成）和**自我说服**（让同一个脑子复查自己的作业，它会顺着刚才的思路替自己辩护）。

借鉴 Anthropic *Effective Harnesses for Long-Running Agents* 的核心模式，本章在应用层落地两道防线：
1. **Default-FAIL 契约**：默认一切未通过独立验证的产出都是失败（`accepted=False`），主 Agent 自己说“完了”不算数；
2. **Fresh-Context 独立验证器**：拉起一个**全新干净上下文、只读权限**的子 Agent，只给它看“原始任务 + 当前 diff + 确定性测试/卫生检查结果”，**绝不给它看主 Agent 的聊天记录和辩解**。

## 2 核心机制（`application/verification.py`）

- **`check_patch_review_ready(patch)`**：零模型成本的确定性补丁卫生检查，先拦下空补丁、`breakpoint()` / `pdb.set_trace()` / `print('DEBUG...')` 和 `tmp_*` 临时脚本；
- **`FreshContextVerifier`**：复用 `RestrictedSubagentFactory.derive()`（天然不复制父历史 + 自动裁剪掉所有 `write` 工具），要求返回严格 JSON 判决，任何格式异常或运行时错误均 fail-closed；
- **`run_with_fresh_verifier(...)`**：被打回后只把结构化缺陷清单喂回主 `AgentSession` 做有界返工（受 `max_rework_rounds` 封顶）。

## 3 离线示例 69

```bash
python examples/69_fresh_context_verifier_loop.py
```

示例演示主 Agent 第一轮提交含 `breakpoint()` 的补丁被独立验证器打回，经过 1 轮返工清理后验收通过的全过程（零付费 API 调用）。

## 4 延伸：产物落盘式 Subagent 隔离（示例 70）

子 Agent 探索十几个文件后，如果把几千上万字的原始报告直接塞回父 Agent 的 tool result，会瞬间撑大主上下文并拉高后续每轮的 KV 缓存读取成本。

`application/subagents.py` 新增了可选的 **`ArtifactHandoffPolicy` + `SubagentArtifactStore`**（提供 `FileSubagentArtifactStore` 与离线 `InMemorySubagentArtifactStore`）以及只读按需读取工具 **`ReadSubagentArtifactTool`**：
- 当子 Agent 输出超过 `max_inline_chars` 时，完整原文自动落盘，父上下文只收到有界摘要预览 + 含 `artifact_id`/`path`/`sha256` 的引用标记；
- 仅当父 Agent 需要核对原文细节时，才通过 `read_subagent_artifact` 按字符切片按需拉取。

离线验证见 [70_subagent_artifact_handoff.py](../examples/70_subagent_artifact_handoff.py)。
