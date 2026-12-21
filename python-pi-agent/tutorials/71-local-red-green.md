# 71 · 如何证明修复针对原始 Bug

[示例 75](../examples/75_local_red_green.py) 沿用上一章的 AgentSession、ReadTool 和 EditTool。脚本模型给出两次编辑，判断修复是否成立由 [LocalPythonTestRunner](../src/pi_agent_py/application/repair/testing.py) 负责。本章描述预期流程，本次未执行示例。

## 从同一个提交开始

使用 temporary_parser_repo(multi_file=True) 创建 src/parser.py、tests/test_parser.py 和 tests/test_regression.py。Builder 只能编辑源码，默认可读测试；expose_tests=False 可隐藏测试。测试执行器从 Git 读取提交中的版本，每次只把当前候选补丁应用到新的临时目录。

示例从 python-pi-agent 目录启动，输出路径必须不存在。需要 Git 和 Python 3.11+。默认使用标准库，选择 pytest 时需预装 pytest。

```powershell
$env:PYTHONPATH = "src"
python examples/75_local_red_green.py --output ../.tmp/parser-p03
```

只在受信的教学环境使用。执行器会在本机启动 Python 并导入修改后的代码。临时目录、隔离模式和环境变量白名单不能阻止恶意代码读取宿主机或联网。不要接入外部不可信补丁。

## 读懂三个判定

| 阶段 | 应检查的事实 | 证据文件 |
| --- | --- | --- |
| 复现 | test_none_input 在基础提交出现 AttributeError 或 AssertionError | baseline/tests.json |
| 第一次修改 | 返回字符串 'none'，仍不满足空字符串要求。摘要只给出用例名、错误类型和统计 | attempts/01/tests.json |
| 第二次修改 | 返回空字符串，目标用例和两个回归用例都应通过 | attempts/02/tests.json |
| 本地复核 | 独立临时目录重新应用同一候选，再执行同一套件 | final/tests.json |

每个 tests.json 旁边有 tests.log。原始日志可能含本地路径或源码，按私有调试材料保管。模型只应看到 summary。比较两轮 patch_sha256，预期不同；base_commit 与 suite_sha256 则应一致。基准的补丁摘要对应空字节串。即使退出码为零，未执行用例、跳过必需用例或证据不匹配都不能判定通过。

## 先检查补丁，再执行代码

[路径门禁](../src/pi_agent_py/application/repair/patch_checks.py) 按相对路径组件匹配允许目录和保护目录。重命名检查两端，删除检查原路径，符号链接模式和无法可靠解析的路径直接拒绝。遗留断点等卫生问题在执行测试前返工。因此旧示例 73、74 的断点现在会在前置检查被拒绝，相关轮次不会生成测试日志。

检查 workflow.jsonl 中的原因。tests_failed 允许返工。policy_denied、environment_error、timeout、invalid_evidence 和 budget_exhausted 都不会要求模型继续改代码。工具可在同一轮纠正操作；只有同工具、同路径后续成功才清除未解决的致命错误。

## 验收配置与框架一致性

示例 75 将同一份 `PARSER_V1` 同时用于工单和执行器。要更换规则，应用组装时传入不可变的 `AcceptanceProfile`，工单只引用配置名称。字段含义如下。

| 字段 | parser-v1 的配置 |
| --- | --- |
| name | parser-v1 |
| target | test_parser.ParserTests.test_none_input |
| regression_ids | test_regression.RegressionTests.test_empty 和 test_regression.RegressionTests.test_strip |
| expected_exceptions | AssertionError、AttributeError |

用例采用 `模块.类.方法` 标识，模块是 tests 目录下的单层 test_*.py 文件。基准阶段只选目标用例。验证与终验会发现配置文件中的其他用例，额外用例也要通过。即使总数仍为 3，漏掉 test_strip 再补一个无关用例也不能通过。增加必需用例只需更新配置与对应的可信套件，执行器没有固定数量上限。

unittest 从结果回调记录异常，pytest 从失败钩子的异常对象取类型。两个驱动把用例 ID、失败类别、跳过与收集状态写成相同的 JSON。比较两份 tests.json 时关注 acceptance_profile、case_ids、outcome 和 suite_sha256。运行顺序和耗时不参与判定。配置内容进入摘要，旧版只基于文件生成的摘要不能直接复用。

如果补丁无法应用，先看 git apply --check 的退出状态。完整返回 1 归入无效证据；输出被截断、预检异常退出或实际写入失败归入环境错误。详见 [ADR 0073](../docs/adr/0073-acceptance-profile.md)。

## 判断边界

本地复核仍使用同一套件，不能当作隐藏判分。无 profile 的旧布尔模拟器用于复习编排，不能作为 parser-v1 的验收证据。设计见 [ADR 0072](../docs/adr/0072-local-repair-evidence.md)。
