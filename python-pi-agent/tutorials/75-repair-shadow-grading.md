# 低预算配方中的 Repair 与影子判分

## 对照问题

在相同题集、模型、费用上限、请求预算与 G1 上下文下，额外的独立质检会怎样改变最终放行和官方结果？R1 和 R2 都要求 Builder 调用 verify，让同一 Python 断言在原始容器失败、在应用当前补丁的容器通过。R1 在这些门禁之后直接放行，R2 另开无工具的新上下文质检。默认最多返工两轮，每轮质检至多四次请求。两者共享本题预算，外层 Meter 保持原有两种费用口径。

## 冻结配方

从仓库根目录运行，使用已安装本项目的虚拟环境。下面沿用已有单题准备目录。替换题集时，三个输入必须来自同一份准备结果。冻结要求提交源码且新目录不存在。

```powershell
$recipe = "python-pi-agent/evaluation/recipes/qianwen-swebench"
$data = ".tmp/evaluation/prepared/debug-g0-g1"
foreach ($arm in "r1_gate_only","r2_fresh_verifier") {
    .venv/Scripts/python.exe "$recipe/freeze.py" --tasks "$data/tasks.json" --grader-data "$data/grader-data.json" --instances .tmp/evaluation/debug-g0-g1/instances.json --variant $arm --output ".tmp/evaluation/experiments/p07-$arm"
}
```

冻结和各新目录下的 run.py --self-check 不会产生付费调用。后续真实运行遵循[第 59 章](59-swebench-operations.md)的冻结源码路径、UTF-8、容器、凭据与费用检查。两臂单独记账，运行前要核对合计预算。运行 report.py 只读取已保存的实验数据。compare.py 继续使用两个实验根目录的 batch.json 与 state.json。

## 从日志确认一题的结果

1. 健康检查只确认容器可用且 HEAD 为目标提交。日志进入 reproduction_unavailable。官方隐藏测试始终由外层判分器持有。
2. 自验成功只对已验证的补丁哈希有效。每次改动后必须重新 verify。不要先提交未验证补丁，工作流仍会拒绝重复提交相同字节。attempts 下的 tests.json 记录一项门禁，不能用它推断公开测试数。
3. session.jsonl、requests 和 trace.jsonl 属于 Builder，可由 load_case_trajectory_inspection 读取。R2 质检请求单独保存在 verifier-requests。原始案例目录含对话和源码，仅供受信人员审计。
4. report.json 中 repair_accepted 表示工单放行，final/grade.json 仅记录本地门禁复核。根目录 patch.diff 与 predictions.jsonl 使用同一份合规补丁。即便工单被拒绝或预算耗尽，只要有合规候选也会送判。shadow_attempt 和 shadow_patch_sha256 标识实际送判版本。没有合规补丁就没有预测。官方结果只取外层 OfficialGrader。

## 统计口径

analysis.json 的 summary.repair 及 REPORT.txt 给出放行或拦截与官方通过或未通过的交叉计数。只统计实际完成判分的实例。没有预测、执行失败或缺失官方结果不计入矩阵，固定题集解决率仍使用全部选题作为分母。

- 误拒率为拦截且官方通过的题数除以全部官方通过题数。
- 漏过率为放行且官方未通过的题数除以全部官方未通过题数。
- true_rejects 为被拦截且最终送判版本未解决的数量。预算耗尽也可能造成拦截，不能一概归功于 Reviewer。
- resolved_after_rework 为曾因门禁或质检失败返工、随后放行且官方通过的数量。旧版本未经官方判分，无法确定其中多少题原先一定失败。
- role_request_share 使用所有有 Repair 记录的案例，按角色派发请求数计算。分母为零的比率记为 null。实际金额仍以原配方 Meter 为准。
