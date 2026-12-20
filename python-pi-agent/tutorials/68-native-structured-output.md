# 68 让同一份结构契约贯穿请求与回放

在 python-pi-agent 下设置 PowerShell 的 `$env:PYTHONPATH='src'`，运行 `..\.venv\Scripts\python.exe -B examples/72_native_output.py`。示例使用 FakeProvider，观察 agent_turn、json_schema、契约名和解析后的响应。把 FakeProvider 换成未声明 output_modes 的提供方，组件组装会抛 ConfigurationError。测试 test_qianwen_provider 用模拟 HTTP 抓取实际请求体，不需要密钥。

## 机制

StructuredOutputSpec() 请求 JSON Object。提供 name 和对象 schema 则请求严格 JSON Schema，构造时将结构快照为 JSON，后续读取返回独立对象。AgentComponents.structured_output 或 AgentRuntimeBuilder.with_structured_output 负责显式装配。AgentProfile 可提供默认值。普通请求和摘要请求默认没有该约束。运行时将契约放在 ProviderRequestContext，千问将它翻译为 response_format。其他原生提供方需声明 output_modes 并实现相应传输。透明包装器转发能力，多候选重试路径采用能力交集。服务端若拒绝具体模型或关键字，错误会传回调用方，不回退到普通文本。

这是生成约束。FakeProvider 只记录请求，仍可输出错误响应。应用必须处理拒绝、截断、无效文本、业务证据不足等情况。FileModelRequestStore 在使用结构契约时保存 v3 请求记录，无契约继续写 v2。动态枚举可能含业务标识，完整记录仅用于受控环境。评测报告仅存格式摘要和统计。

## 实验

阅读 [V10 写前审批](../evaluation/domains/tau2_retail/PREWRITE.zh.md) 和 tests/test_tau2_verifier.py。构造一条引用错误角色的回复，检查 wire_status 与最终审批阶段，再验证取消时没有发出第二次请求。
