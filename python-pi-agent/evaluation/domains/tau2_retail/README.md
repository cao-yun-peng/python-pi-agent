# tau2_retail · 跨域零售售后评测套件

本目录验证核心底座 `pi-agent-py` 脱离“写代码”场景后的真实可用性。**目录内所有文件均受 AST 架构测试约束，只能从 `pi_agent_py.api` 导入**，证明核心循环零内部耦合即可接入全新业务域。

## 目录结构

| 文件 | 归属 | 职责 |
|---|---|---|
| `common.py` | 公共层 | 硬预算熔断 `BudgetGuardedProvider`、无偏 `pass^k` 计算、Default-FAIL 质检 JSON 解析、重试封装 |
| `domain_env.py` | 自建 20 题套件 | 离线内存订单库 `RetailDatabase`、读写工具、审批记录器、核心业务字段规范化哈希 |
| `harness.py` | 自建 20 题套件 | `t0`（单 Agent）vs `t1`（独立只读质检）执行与可审计证据链对账 |
| `tasks_20.py` | 自建 20 题套件 | 20 道冻结工单（单步写 / 先查再改 / 多步复合 / 政策陷阱各 5 题） |
| `run_eval.py` | 自建 20 题入口 | 支持零费用 `--self-check` 与真模型 `k=3` 稳定性评测 |
| `official_runner.py` | 官方 114 题入口 | 直接对接克隆的 `sierra-research/tau2-bench`（16 个官方工具 + 多轮用户模拟器 + 官方 DB 哈希），支持 `--resume` 断点续跑 |

## 结果指标口径

`ghost_resolution` 表示助手最后一条回复声称完成任务，但最终业务数据库状态与预期不符。此指标不依赖是否调用转人工工具。完成声明由末轮文本启发式识别，不等同于模型理解或用户满意度判断。

自建工单与官方任务适配器使用同一套定义。旧版官方 114 题结果曾将“数据库不匹配且未调用转人工”记为 `ghost_resolution`，结果文件未保存助手最终回复，因此无法按新口径追溯重算。旧版该字段只可解读为“未转接且数据库不匹配”代理指标，不能与修正后的值直接比较。比较新旧实验时应重跑相同任务并记录评测器版本。

## 可选轨迹导出

在下方第 3 条命令中加入 `--save-traces`，并将 `--output` 换为新目录。首次可用 `--limit 1 --concurrency 1`。真实模型会产生费用。默认不导出，`--resume` 跳过已完成配对，无法补录旧结果。

每组正常返回（包括判分失败）后写入 `traces/task-000/trial-001/t0/`、`t1/` 或 Code Mode 的 `ptc/`。先打开 `inspection.html` 查看客服工具调用，再按 `timeline.json` 的 events 顺序检查转接发生在 conversation 还是 rework，结合 verifier_verdict 和末尾的 outcome 判定。质检编号从 0 开始。

`agent.jsonl`、`user.jsonl` 和每轮的 `verifier-N.jsonl` 可由 `load_files_trajectory_inspection` 读取。开发模式下，轨迹默认保存完整原始消息、思考内容、工具参数与结果，以及供应商 continuation state，便于复现和定位问题。文件可能含个人信息、提示词、订单数据和凭证状态，请只保存在受控的本地目录，不要提交或分享。异常退出或取消时当前组可能没有轨迹。

## 快速命令

在 `python-pi-agent/` 目录下运行（PowerShell）：

```powershell
$env:PYTHONPATH = "src"

# 1. 零费用离线自检（验证脚本、预算护栏与中文报告生成）
python evaluation/domains/tau2_retail/run_eval.py --self-check --output ../.tmp/evaluation/tau2-self-check

# 2. 自建 20 题真模型受控对照（20 题 × k=3，带硬预算护栏）
python evaluation/domains/tau2_retail/run_eval.py `
  --config ../agent.yaml --env-file ../.env `
  --limit 20 --k 3 --concurrency 3 --max-cost-cny 10.0 `
  --output ../.tmp/evaluation/tau2-retail-20x3

# 3. 官方 Sierra tau2-bench 零售 114 题全量多轮对照（需先克隆 tau2-bench 到 ../.tmp/tau2-bench）
python evaluation/domains/tau2_retail/official_runner.py `
  --tau2-repo ../.tmp/tau2-bench `
  --config ../.tmp/evaluation/agent-fast.yaml --env-file ../.env `
  --limit 114 --k 1 --concurrency 5 --max-cost-cny 80.0 `
  --output ../.tmp/evaluation/official-tau2-retail-114
```
