# 第 57 章：通过同一份 YAML 选择平台与模型

问题：千问平台托管了 DeepSeek 等模型，如何让现有 Agent Runtime 使用它，而不用在应用里另外写 HTTP 调用？本章沿正式包的配置、注册、适配和循环走完一次请求。

## 配置平台与模型

仓库仅使用原有 `agent.yaml` 配置入口和 `agent.yaml.example` 模板。模板当前选择千问平台上的 DeepSeek；已有配置直接替换其中的 provider 块，不要追加重复的 YAML 键：

```yaml
version: 1
provider:
  name: qianwen
  api_key_env: DASHSCOPE_API_KEY
  model: deepseek-v4.1-flash
  base_url: https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1
  timeout_seconds: 120
  thinking: enabled
  reasoning_effort: high
  max_tokens: 16000
```

`name` 选择平台协议，`model` 选择平台托管的模型。通过千问调用 DeepSeek 时仍填 `name: qianwen`；切到 DeepSeek 官方才填 `name: deepseek`，同时修改端点、密钥变量和该平台支持的模型名。同平台的兼容文本模型只需要调整 model 和适用的选项。

密钥只从既有的显式 override、进程环境或选定的 `.env` 获取，不允许内嵌 `api_key`。从仓库根目录运行已有入口：

```powershell
# 仅首次创建配置时复制；已有 agent.yaml 请直接编辑 provider 块。
Copy-Item agent.yaml.example agent.yaml
.\.venv\Scripts\python.exe python-pi-agent/examples/22_provider_configuration.py set-key
.\.venv\Scripts\python.exe python-pi-agent/examples/22_provider_configuration.py check
.\.venv\Scripts\python.exe python-pi-agent/examples/22_provider_configuration.py chat
```

`set-key` 安全提示输入并写入被忽略的 `.env`；`check` 不调用模型，`chat` 使用真实模型并可能收费。按量 Key 与 Token Plan Key 必须匹配各自端点，不能仅凭模型名判断套餐可用性。

## 框架如何吸收协议差异

数据流是 `load_app_config → QianwenSettings.build → QianwenConfig → ProviderCatalog → AgentRuntimeBuilder → QianwenProvider.stream → 现有 Agent loop`。

Definition 是现有 `ModelProvider`、消息和模型事件；Provider 是 `QianwenProvider`；Consumer 是原有模型运行时和 Agent loop；Lifecycle 是 Catalog 显式构造、Builder 拥有并关闭 Provider，注入的 HTTP client 由调用方关闭；Evidence 是 `test_qianwen_provider.py` 的完整工具续轮和错误契约。

QianwenProvider 不继承 DeepSeekProvider。两者复用内部 `_openai_compat` codec，但分别拥有平台的请求选项和 HTTP 生命周期。否则平台参数差异会通过继承泄漏为供应商特例。

| YAML/领域输入 | 千问请求或响应 |
|---|---|
| `thinking: enabled/disabled` | `enable_thinking: true/false` |
| 不填 thinking / reasoning_effort / max_tokens | 省略对应字段，使用服务端默认 |
| reasoning_effort / max_tokens | 原字段透传；档位支持范围依具体模型 |
| assistant.thinking | 原样回传为 reasoning_content，包括普通多轮对话 |
| 工具定义 / tool result | tools / role=tool，既有循环负责校验和执行 |
| 文本、思考、工具参数分片 | TextDelta / ThinkingDelta / 聚合后的 ToolCall |
| stream_options.include_usage=true | 读取 choices 为空的尾部 usage，保留缓存命中数 |

请求固定流式。每条响应必须有且只有一个 finish reason 和 `[DONE]`；Finish 后只允许用量事件。缺失终态、错误 JSON 或继续输出内容均显式失败。401/429、超时和传输失败映射到现有领域错误，取消原样传播并退出 HTTP 响应上下文。

平台返回的思考、assistant 工具调用和 tool result 仍通过原有消息提交机制保存。Provider 不另存历史、不执行工具，也不创建后台任务。流式通知是 live 事件；最终消息通过原 durable 路径提交和重建。

## 离线观察与练习

```powershell
.\.venv\Scripts\python.exe python-pi-agent/examples/60_qianwen_runtime.py
```

示例读取同一份 `agent.yaml.example`，使用正式适配器、Catalog 和 Builder，只将 HTTP transport 换成 MockTransport。无网络、无需真实密钥。可用 `--config agent.yaml` 指定原有配置。通过 `--live` 才调用真实模型。

在输出中观察 `wire model=... enable_thinking=...`、`thinking_delta`、`text_delta`、`model_usage`、`message_committed`、`run_settled`，并核对最终用量。将同一 YAML 的 model 改成平台另一兼容文本模型，离线示例应显示新的模型名；这证明配置传递，不能代替供应商真实兼容性验证。

`tests/test_qianwen_provider.py` 还验证默认 Catalog 的完整链路：模型先返回带思考的工具参数分片，正式 Runtime 执行工具，下一请求回传 reasoning_content 和 tool_call_id，最后读取响应和缓存用量。错误、截断、超时、取消和 client 所有权均不依赖付费 API。

## 取舍和当前边界

配置边界校验字段类型、合法枚举、正数和冲突组合；未知键明确报错。模型目录更新频繁，本实现不维护静态模型白名单，也不声称任意模型都支持同样的参数。模型专属档位、工具能力、账户授权和限额由服务端校验，其返回错误经稳定分类向上传播；若服务端忽略参数，本适配器无法证明参数已生效。

本次覆盖 Chat Completions 的文本、明文 reasoning_content、函数调用和用量。不覆盖视觉消息、音视频、Responses/Anthropic、内置联网工具、思考摘要密文与专属 thinking 参数。需要这些能力的模型/模式不能仅改名称便视为支持。多轮思考回传可能增加输入 token；上下文裁剪仍由原 ContextStrategy 决定。

对应 Pi 的模型注册与 OpenAI 兼容 wire 适配，及 DeepSeek Harness 的显式能力接缝；没有照搬 TypeScript 配置格式、模型目录自动发现或上游包结构。固定 Pi 基线与具体既有符号见 [upstream-mapping](../docs/upstream-mapping.md)。

外部接口核对于 2026-11-24：[模型页](https://www.qianwenai.com/models/deepseek-v4.1-flash)、[Chat API](https://platform.qianwenai.com/docs/api-reference/chat/openai-chat)、[思考模式](https://platform.qianwenai.com/docs/developer-guides/text-generation/thinking)、[API Key 与端点](https://platform.qianwenai.com/docs/developer-guides/administration/api-keys)。此次仅做离线契约验证，未验证真实账号的可用性或收费。
