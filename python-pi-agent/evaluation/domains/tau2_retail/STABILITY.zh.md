# 114 题 × 5 轮写前审批对照

目标是检验加上 Verifier 后，最终解决率的变化能否跨轮复现，以及哪些纠错值得额外成本。沿用[交接协议](HANDOFF.zh.md)。冻结 Agent、v4 题目、v3 提示词、审批与评分逻辑，顺序跑五个独立进程，每轮 114 题、k=1、并发 4、最多 15 轮交互。每轮跑完再开始下一轮，避免连续五次调度同一题。共 570 对，题目数量仍为 114。每轮都用同一 persona，模型没有固定随机种子。

## 运行

仓库根目录 PowerShell，使用已有虚拟环境、`.tmp/tau2-bench`、`.tmp/evaluation/agent-fast.yaml` 和根目录 `.env`。请保留当前工作区未提交的 Phase 7.4 文件。

```powershell
Set-Location E:\project\self-agent\pi-agent
$env:PYTHONUTF8 = '1'
$py = '.\.venv\Scripts\python.exe'
$study = '.\python-pi-agent\evaluation\retail_stability.py'
& $py -B $study
```

无参数仅离线预检。实验基准保存在 [retail_stability_manifest.json](../../retail_stability_manifest.json)，来自 2026-12-18 的全量预检。每次启动对照全部清单字段，项目提交仅允许本次评测脚本、基准、测试和说明文件的差异。每一轮由原 runner 在构建模型客户端前再次检查清单。模型为 qianwen/deepseek-v4.1-flash，关闭 thinking，max_tokens 16000。不要在运行中改变文件、模型设置或工作区版本。

**下一段会付费**。输入自己决定的五轮总预算，单位为人民币。按交接文件 16 对试验外推，五轮保守估算约 ¥124.40，计缓存约 ¥20.50。单轮建议护栏 ¥35，五轮合计 ¥175，仅供规划。实际缓存命中、审批和重试都会改变用量。

```powershell
$budget = Read-Host '五轮合计预算（元）'
& $py -B $study --run --budget-cny $budget
```

默认目录为 `.tmp/retail_full_v4_prewrite_x5`。如需自定义，所有命令追加相同的 `--out 路径`，用全新本地目录。同一目录一次只运行一个脚本。正常完成自动生成中文报告。逐对进度中的分母为当前轮的 114，进程内显示的用量从零开始。下一轮的护栏自动扣除前一进程的保守用量，已经在途的请求仍可能导致小幅超额。

## 中断和离线汇总

预算触发、运行异常或轮末验收失败时停止。先检查 `budget.jsonl`，每次 start 记录启动额度，end 记录该进程的保守费用、缓存估算及剩余额度。若只有 start 没有 end，先核对供应商用量，不能拿启动前的余额直接续跑。余额为零时停止。

```powershell
Get-Content .\.tmp\retail_full_v4_prewrite_x5\budget.jsonl -Encoding utf8
$left = Read-Host '扣除全部已消耗费用后的剩余预算（元）'
& $py -B $study --resume --remaining-cny $left
```

续跑跳过完整轮并复用当前轮 `trials.jsonl` 的完整配对，半对重跑。已落盘的失败和评分异常均保留，不挑题重试。各轮的 `results.json` 仅保留最近一次启动的进程用量。运行结束后可以随时离线重新汇总。

```powershell
& $py -B $study --report
Get-Content .\.tmp\retail_full_v4_prewrite_x5\STABILITY.zh.md -Encoding utf8
```

## 读报告和复核

- 验收看每轮 114 个唯一题号、同一 trial_index 和 fork_digest，以及错误、停止原因、评分异常和缺失轨迹。未写入时只有 T0 轨迹，结果纳入总体。按 `resolved` 统计，数据库匹配单独不足以判定解决。未完成时报告只使用已完成配对。
- 总体解决率为通过数除以配对数。比较每轮净变化、标准差、题目通过次数分布、五次全过率（pass^5）和至少一次通过率（pass@5）。区间按题重采样，保留同题五对。若区间覆盖零或各轮方向不同，如实报告波动。另列排除 16 道试验题和 105 题的敏感性结果。全部数据属于内部回测。
- 成本区分单组含共享前缀的估算、完整配对去重估算、各次启动含未完成尝试的估算。单组增量包含继续对话、重试与判分变化，不能全部算作 Verifier 模型调用费。
- 打开本地 `review.csv`，只改 `label` 列，保存为 UTF-8，关闭表格再执行 `--report`。每个胜负对或出现拦截的配对有一行 PAIR，每次非放行另有一行。按 trace 列进入目录，查看两组 `agent.jsonl` 和 `timeline.json`。V0 表示第一个审批，依次类推，序号包括放行。若模型实际参与，核对相应的 `t1/verifier-0.jsonl` 等记录。规则直接拦截可能没有模型记录。
- PAIR 可填「纠错挽回」「误拦致败」「评分冲突」「分叉波动」「其他」「证据不足」。仅在 T0 错、T1 对，且能确认错误提案、反馈和正确执行的连续证据时标记纠错挽回。反向归因时核实原提案有效且误拦确实导致失败。
- 审批行可填「有效拦截」「误拦」「无结论」「拦截证据不足」。按当时客户意图、授权、政策和数据库事实判断。多次拦截逐次标注，误拦后恢复仍计误拦。误拦占全部拦截的比例与所有合规提案中的误拒率口径不同。
- 报告提供两条基于实测值的简历草稿及已标注案例索引。面试时选一条有效纠错与一条反例，解释分叉、证据、最终判分、成本和方法局限。轨迹含客户对话、工具数据和模型状态，仅留本地。
