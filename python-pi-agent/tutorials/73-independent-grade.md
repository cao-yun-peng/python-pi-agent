# 从干净提交独立验收

在 python-pi-agent 目录运行已有的离线示例。Builder 和 Verifier 使用脚本模型，Git 和 unittest 实际运行。

```powershell
$env:PYTHONPATH = "src"
../.venv/Scripts/python.exe examples/75_local_red_green.py --review-rework --runs-layout --output ../.tmp/p05/runs
```

## 沿着产物核对一次验收

每次运行会打印独立目录。目录位于 runs/<ticket_id>/<run_id>/。manifest.json、ticket.json 和 workflow.jsonl 共享工单身份，日志的 run_id 应与目录一致。

1. baseline/reproduction.json 说明原提交出现了预期失败。builder/session.jsonl 只记录消息角色、工具名和错误标志，builder/trace.jsonl 记录工具结果与文件版本。两者都不保存原始对话。
2. 比较 attempts/01 和 attempts/02 下的 patch.diff、patch.json、tests.json、review.json。公开用例通过后，第二轮才通过独立质检。
3. 对照 final/patch.diff 和第二轮候选的 SHA-256。LocalCleanGrader 在空目录中初始化 Git，仅获取固定提交，检出后核对 HEAD 和公开测试摘要。随后运行 git apply --index。索引与工作树必须一致，不能依赖 Builder 的临时文件。
4. final/grade.json 记录实际执行结果，final/acceptance.json 记录状态机结论。补丁在判分前就会落盘，仅看到文件无法证明通过。usage.json 记录模型请求数。

## 判分边界

LocalCleanGrader 同时承担 Checks 的公开阶段和独立 grade 阶段。组装时传入 hidden_ids 和 hidden_files 即可增加隐藏用例。前者提供 module.Class.test_method，后者将 tests/test_*.py 相对路径映射到可信字节。隐藏模块必须与公开文件分离。复现时预先计算联合摘要，仅在最终检出后写入隐藏模块。最终报告可含用例 ID，应限制读取权限。验收失败直接结束，Builder 收不到隐藏反馈。

T20 对应无法干净应用补丁。此时 grade.json 中 executed 为 0，outcome 为 apply_failed，工作流进入 rejected。证据身份错配进入 invalid_evidence。若报告写入失败，检查 RepairArtifacts.report_errors 和可写时生成的 report-errors.json。磁盘完全不可写时只能由调用者读取内存结果。

## 接入官方判分

通用 Docker 工单用 DockerRepairEnvironment.for_ticket 指定仓库与镜像。将同一环境作为执行器的补丁来源和 RepairWorkflow 的 environment 参数，工具使用其 environment 属性指向的 DockerTaskEnvironment。工作流负责启动、关闭，在最终判分前释放容器。显式镜像允许普通工单 ID，推导默认 SWE-bench 镜像时才要求官方格式。

官方任务使用 CodingTask.from_row 的公开投影。工单 ID 和基线必须与实例匹配。将 SWEbenchGraderAdapter(task, grader, artifacts.root) 传入 RepairWorkflow 的 grader 参数，另行提供该仓库的公开复现与验证 Checks。grader 是配置好数据集和切分的 OfficialGrader。适配器只提交预测补丁，官方报告位于 final/official。官方已完成但未解决的实例记为拒绝，基础设施异常或缺少有效执行记录记为 environment_error。

本地示例不启动 Docker。实际官方判分需要项目 eval 依赖、可用的 Docker 服务、对应镜像和受信数据集。当前没有为任意仓库自动推断公开回归命令。
