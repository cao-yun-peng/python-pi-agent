# 零售 Agent 评测

当前主实验使用 **`retail_en_114_fixed_v4` + `--arm-mode prewrite`**，覆盖英文全量 114 题。首次写入前共享客服和模拟用户的历史。T0 直接执行，T1 在独立模拟库重建同一提案，经结构化审批后才允许写入。无写入提案的任务共用结果并计入分母。

写前审批和冻结轨迹共用 [V10 验证器](PREWRITE.zh.md)。运行 114 题时请显式指定数据集和 `--arm-mode prewrite`。默认的 `pair` 是写后复核。v4 是数据集的修订号，结果仅供项目内对照。

## 快速命令

从仓库根目录进入 Python 项目。使用 Python 3.12、项目虚拟环境和 [Sierra τ²-bench 固定版本](https://github.com/sierra-research/tau2-bench/tree/d92229001ad574251e4696545abcae1e74c3edaf)。依赖组为 `.[tau2-eval]`，上游检出放在仓库根目录的 `.tmp/tau2-bench`。下列操作仅运行本地测试和参考动作。

```powershell
Set-Location .\python-pi-agent
$env:PYTHONPATH = 'src;evaluation/domains'
$env:PYTHONUTF8 = '1'
$env:TAU2_REPO = '../.tmp/tau2-bench'
$py = '..\.venv\Scripts\python.exe'
$variant = 'retail_en_114_fixed_v4'
& $py -B -m tau2_retail.official_runner --dataset $variant --arm-mode prewrite --preflight-only
& $py -B -m unittest tests.test_tau2_prewrite_pair tests.test_tau2_amounts tests.test_tau2_recovery tests.test_tau2_verifier
```

将 `--preflight-only` 替换为 `--preview-prompts --start 24 --limit 1` 可在本地核对首轮提示词。冻结回归需要本地样本，未设置样本路径时跳过对应测试。详见下表。

## 从哪里读代码

| 问题 | 入口 | 验证 |
|---|---|---|
| 如何装配模拟用户、客服和两个实验组 | [official_runner.py](official_runner.py)、[prompts.py](prompts.py)、[shared_prefix.py](shared_prefix.py) | [共享前缀与审批](PREWRITE.zh.md) |
| 谁能阻止写入 | [prewrite.py](prewrite.py)、[write_checks.py](write_checks.py)、[amounts.py](amounts.py) | [审批流程](PREWRITE.zh.md) |
| 如何复核单次审批 | [verifier.py](verifier.py)、[verifier_schema.py](verifier_schema.py)、[safety.py](safety.py) | [冻结回放](v10_probe.py) |
| 如何核验参考答案与最终得分 | [dataset.py](dataset.py)、[references.py](references.py)、[resolution.py](resolution.py)、[grading.py](grading.py) | [任务审计](AUDIT.zh.md) |
| 如何追踪版本、费用和运行轨迹 | [manifest.py](manifest.py)、[common.py](common.py)、[traces.py](traces.py) | 输出目录里的 `manifest.json`、`launches.jsonl` 和 `traces/` |

自建 20 题的 `run_eval.py`、`harness.py`、`domain_env.py` 和 `tasks_20.py` 用于独立教学。旧写后复核及 Code Mode 也各自独立，均不混入本轮统计。

## 任务质量审计与第 105 题修订版

原版 `retail_en_114` 保留上游行为。第 105 题原礼品卡余额 $17，无法支付两只水壶的 $21.10 差价。`retail_en_114_fix105_v1` 仅将该余额改为 $30。后续版本依次继承。沿用上面的环境执行离线审计，替换 `$variant` 可对照历史版本。

```powershell
$audit = "../.tmp/retail_audit_$(Get-Date -Format yyyyMMdd_HHmmss)"
& $py -B -m tau2_retail.audit --dataset $variant --output $audit
& $py -B -m unittest tests.test_tau2_audit tests.test_tau2_batch tests.test_tau2_references tests.test_tau2_resolution
```

检查 `ledger.md` 和 `audit.json`。替代动作 `accepted=true` 代表工具可执行，仍须结合用户意图判断是否应该得分。

## 批量商品修改修订版

`retail_en_114_fixed_v2` 通过 [batch.py](batch.py) 修复批量改款时多个新旧 SKU 的配对与计价。检查第 36 题的 `catalog_errors` 和 `reorder`，等价调序不应改变终态。

## 多解判分修订版

`retail_en_114_fixed_v3` 修订 52、61、64 题的参考口径。第 61、64 题分别接受 3、2 个终态。第 52 题还需解释没有合适升级选项。

## 客户答复与转人工修订版

`retail_en_114_fixed_v4` 补齐 12 题的答复要求，检查转人工和物流信息。第 10、12、25、50 题需要转接。

## 结果指标口径

- `resolved` 要求模拟用户正常结束且本题计分项通过，达到轮次上限计失败。114 题均核对数据库，112 题声明自然语言断言，v4 有 51 题包含非空断言。裁判异常记录在 `grading_error`。转接和交付证据计入 v4 主分。
- 写前审批仅对 T1 的写工具生效。只有 `ALLOW` 执行，`BLOCK`、`NEED_CONFIRMATION`、`INCONCLUSIVE` 均不执行。模型建议、程序最终审批、工具执行和任务通过分别核对。拦截后完成也可能包含误拦后的重复确认。
- `ghost_resolution` 通过末轮文本启发式判断客服是否在数据库不匹配时声称完成。旧版使用未转接代理指标，不能跨版本比较。

## 可选轨迹导出

使用 `--save-traces` 在 `traces/task-000/trial-001/` 下保存对应分支。打开 `inspection.html` 检查工具调用，按 `timeline.json` 中的 `prewrite_verdict` 对照 `agent.jsonl`、`user.jsonl` 和 `verifier-N.jsonl`。无分叉时只需一次对话。中断或导出失败时可能缺失轨迹，续跑不会补录已完成配对。原始轨迹含客户资料、提示词、工具返回和供应商状态，只在受控本地目录保存，不提交或对外分享。
