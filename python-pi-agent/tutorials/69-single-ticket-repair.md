# 69 · 一张工单为什么需要两层循环？

假设模型提交的补丁处理了 None，却留下一行 breakpoint()。示例里的模拟测试只检查 None 分支，模拟评审模型也两次都说通过。谁负责阻止第一版进入交付？

## 先运行，再读代码

在安装了项目依赖的 Python 3.11+ 环境，从 python-pi-agent 目录执行。无需密钥、Docker 或网络。

```powershell
$env:PYTHONPATH = "src"
python examples/73_offline_bug_repair.py
python -m unittest tests/test_repair_workflow.py tests/test_fresh_verifier.py
```

默认在临时目录创建日志，演示结束后清理。要保留记录，在已有目录指定一个新文件。重复使用同名文件会报 FileExistsError，避免覆盖旧运行。

```powershell
python examples/73_offline_bug_repair.py --journal workflow.jsonl
python -c "from pathlib import Path; from pi_agent_py.application.repair import replay; print(replay(Path('workflow.jsonl')))"
```

### 边界在哪里

| 部分 | 本章实际运行的内容 |
| --- | --- |
| Builder | 真实 AgentSession，使用内存会话和 FakeProvider 依次返回两段预设 diff |
| 测试与终验 | SimulatedChecks 脚本化复现，用字符串匹配构造测试和终验证据 |
| 评审 | FreshContextVerifier 每轮新建只读会话，模型回答由 FakeProvider 提供，确定性补丁检查实际执行 |
| 编排 | 实际执行状态转移、摘要校验、返工预算、超时、JSONL 写入和回放 |

本章没有检出仓库、写目标代码、启动容器、执行目标仓库测试或调用外部判分器。ready_for_review 仅表示模拟工单满足本次配置的条件。日志只重建任务进度，无法从摘要还原源码、对话或独立证明测试真实执行过。

## 跟踪这 11 条事件

[示例 73](../examples/73_offline_bug_repair.py) 的工单要求 normalize(None) 返回空字符串，并保持字符串处理逻辑。

| 序号 | 进入状态 | 发生了什么 |
| --- | --- | --- |
| 1–3 | created → reproducing → repairing | 状态机收到复现成功信号，首次修复编号为 1 |
| 4–5 | testing → reviewing | 第一份补丁产生摘要，模拟测试通过 |
| 6 | reworking | 即使模型回答接受，补丁新增行中的断点也会使质检拒绝 |
| 7 | repairing | 同一 Builder 收到缺陷反馈，进入第 2 次尝试 |
| 8–9 | testing → reviewing | 摘要发生变化，重新测试并启动新的评审会话 |
| 10–11 | accepting → ready_for_review | 当前补丁获得独立终验接口的模拟通过信号 |

一次尝试是 Builder 提交一份候选结果。两次尝试只消耗一次返工额度。不要把它当作两次模型请求，评审本身也会请求模型。

## 沿调用链阅读

1. [contracts.py](../src/pi_agent_py/application/repair/contracts.py) 中的 RepairTicket 校验编号、基础版本、问题、验收条件和预算。P0.1 从 Python 值对象进入，尚未接入 YAML、镜像或文件权限配置。Checks 的 reproduce 返回 False 表示有效的未复现结果。工具或环境异常应抛出，避免混入这个统计。
2. [workflow.py](../src/pi_agent_py/application/repair/workflow.py) 中的 RepairWorkflow 选择下一个阶段。原有 AgentSession 负责一次模型与工具循环。工单层掌握何时重试、何时停止。直接调用 run_with_fresh_verifier 会让质检循环先接管返工，无法在每次尝试之间插入工单测试，因此这里只复用单次 verify。
3. [verification.py](../src/pi_agent_py/application/supervision/verification.py) 中的 check_patch_review_ready 对 diff 新增行做确定性检查。审查模型输出无法解析或执行异常时，verification_error 使工单进入 verifier_error，避免花返工预算修改无关代码。
4. [journal.py](../src/pi_agent_py/application/repair/journal.py) 中的 RunEvent.advance 同时服务运行与回放。每一行记录触发原因、状态、序号、尝试编号和可选补丁摘要。日志不写模型原文、工单描述、补丁正文或异常消息。调用者负责保管原始工单，关闭持有的会话与外部环境。

### 为什么先核对摘要再看通过标志

旧版候选 A 的测试通过后，Builder 提交了 B。如果复用 A 的通过记录，就会让未经验证的代码进入评审。因此测试与终验都必须声明当前补丁摘要，实际执行数量必须大于零。前一轮失败补丁原样再次出现时直接停止，避免在相同输入上消耗剩余轮次。这个约束仅适用于当前确定性检查场景。

### 失败和取消

- 未复现时不调用 Builder。空补丁、测试失败、代码缺陷允许有限返工。终验失败不会把隐藏验收信息反馈给 Builder。
- 工单超时返回 timeout。调用方取消会先写 cancelled，再向上抛出 CancelledError。其他未预期异常记录 internal_error 并保留原始异常。
- JSONL 每次写入后刷新。完整的日志前缀可读出最后状态，缺失中间阶段或非法跳转会被拒绝。它不提供防篡改签名、断电持久性或自动断点续跑。

## 动手练习

1. 将示例工单的 max_rework_rounds 设为 0，预测第 6 条事件之后的状态。应看到 exhausted，且没有第二次修复。
2. 在模拟终验中返回第一份补丁的摘要。观察 invalid_evidence，并对照 [test_old_grade_never_accepted](../tests/test_repair_workflow.py)。
3. 解释为什么即使两轮模拟测试都通过，也不能声称修复了真实仓库。下一阶段把 repair 回调替换为执行工具后导出实际 diff 的适配器，保留相同的状态机和测试。

设计依据见 [ADR 0070](../docs/adr/0070-single-ticket-workflow.md)。
