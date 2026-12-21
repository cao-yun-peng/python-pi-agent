# 独立质检与预算受控返工

在 python-pi-agent 目录中使用已安装本包的环境，每次指定新目录。演示只运行仓库预置的可信教学用例。Git、文件编辑和 unittest 都实际执行，两个模型使用 FakeProvider。

```powershell
$env:PYTHONPATH = "src"
../.venv/Scripts/python.exe examples/75_local_red_green.py --review-rework --output ../.tmp/review-demo --max-model-requests 8
```

## 为什么绿灯后还要改

先看 attempts/01/tests.json。三个用例都通过，因为非空字符串用例只覆盖普通空格。对照 attempt-01.diff，第一轮用 strip(' ') 代替 strip()，会让制表符和换行符留在结果中。卫生检查只筛查调试残留等确定性问题，无法发现这个行为变化。breakpoint() 会在执行候选代码前触发返工。

FreshVerifierReviewer 每轮新建独立的 FreshContextVerifier，只提供工单、带源码上下文的 diff 和计数、摘要等白名单字段。没有工具、父会话、日志路径或原始测试输出。演示模型根据补丁中的实际新增行给出缺陷。打开 attempts/01/review.json，核对补丁哈希、卫生结果和拒绝理由。

Builder 在同一会话收到理由，重新读取文件并按版本编辑。tools.jsonl 中第一次编辑和第二次读取的版本应一致。对照 attempts/02 下的测试与质检记录，确认新的补丁摘要和新的质检会话。只有 final/tests.json 对相同补丁复验成功后才发布 patch.diff。

## 预算边界

每轮 Builder 请求三次，Verifier 一次。两轮累计八次。换一个输出目录并把上限调到 7，第二轮质检请求会在派发前被拒绝，workflow.jsonl 以 budget_exhausted 结束。默认每轮质检另限四次。仅局部上限触发、服务故障或输出非法时进入 verifier_error，不向 Builder 发送修复指令。

每张工单创建一个 RepairBudgetTracker，传入 SessionRepairExecutor.budgeted、FreshVerifierReviewer 和 RepairWorkflow。传入未绑定的模型，避免重复扣费。开启自动压缩时，策略须支持 bind_dispatch，压缩派发也从同一额度扣减。演示没有开启压缩。这个进程内计数器不提供跨进程配额或崩溃恢复。
