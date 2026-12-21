# Repair CLI 与离线验收报告

在 python-pi-agent 目录使用安装了本包的环境。先用离线模式演示。默认输出根目录为 runs，每次创建新的工单子目录和运行 ID。

```powershell
$ticket = "evaluation/domains/coding_repair/tickets/BUG-001.yaml"
pi-agent-py repair check $ticket
pi-agent-py repair demo --output ../.tmp/repair/runs
$run = (Get-ChildItem ../.tmp/repair/runs/BUG-001 -Directory | Sort-Object LastWriteTime -Descending | Select-Object -First 1).FullName
pi-agent-py repair inspect $run
pi-agent-py repair report $run
```

## 现场演示

打开 report.html，先看公开测试通过但被拒绝的 v1。strip(' ') 只去掉普通空格，保留了制表符和换行符。展开 v2 查看恢复 strip() 的补丁。两次候选各通过三个公开用例，干净基线上的终验再执行三个用例。基线复现、编辑、Git 和测试都真实执行，两个模型的响应采用脚本。点击轨迹链接查看六个 Builder 回合和四次工具调用。

演示使用内置 BUG-001，不读取外部工单运行代码。check 单独校验 YAML。版本必须为整数 1，字段和预算见[示例](../evaluation/domains/coding_repair/tickets/BUG-001.yaml)。路径使用相对 POSIX 路径，禁止父目录、绝对路径和 Git 内部目录。当前注册的 parser-v1 只对应固定提交的 src/parser.py，tests 受保护。profiles 下的 YAML 用于对照，执行时由系统注册表选择目标和回归用例。外部输入没有命令字段。

## 真实模型

check 不传模型配置时使用离线默认设置。传入 --config 时会解析模型配置并验证凭据。不会构建模型客户端、启动容器或创建运行目录。下列 run 命令会产生供应商费用。使用仅含供应商和可选重试设置的 agent.yaml。凭据可来自进程环境，也可显式传入 --env-file。

```powershell
pi-agent-py repair check $ticket --config ../agent.yaml --env-file ../.env
pi-agent-py repair run $ticket --config ../agent.yaml --env-file ../.env --output ../.tmp/repair/runs
```

需要本机可用的 Linux Docker 引擎和已缓存的 python:3.12-slim。运行时禁止拉取镜像。Builder 只可读取和编辑临时工作区中的 src/parser.py，模型请求由宿主发出。复现、验证和终验分别在无网络、无宿主挂载、只读根目录的临时容器里运行。Docker 故障不会回退到宿主执行。真实模型是否需要返工取决于实际行为。本次开发环境无法连接 Docker Linux 引擎，未运行付费链路。

## 如何解释证据

- inspect 只读回放日志，打印状态、失败原因、补丁哈希、各轮测试、质检与终验结果。
- report 仅读取 manifest.json、workflow.jsonl、attempts、final 和 usage.json，重建 report.json、report.html、trajectory.html。final/trajectory.json 是会话结束时从真实持久事件生成的脱敏投影。旧运行缺少投影时只能显示空轨迹。离线报告仍含工单和源码差异，请在分享前核对权限。
- 报告模板使用包内静态资源。内嵌 JSON 转义脚本终止符等字符，显示内容写入 textContent。浏览器不需要联网。
- UsageLedger 按 Builder、Verifier 和压缩分别汇总。演示费用固定为零。真实调用可由组装层传入 PricingTable，未配置价格或缺少用量时显示未知。CLI 默认不附带价格表。
- 报告文件生成失败与验收结论分开记录。重建会检查证据间的关联，但摘要比对不能验证整个目录的来源。
