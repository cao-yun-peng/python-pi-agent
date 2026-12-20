# pi-agent · 可回放、可评测的 Python Agent Harness

用 Python 独立实现的异步 Agent 运行框架。编码助手和零售客服共用模型调用、工具调度、会话存储和权限审批，分别通过 **Docker 补丁测试**和**模拟数据库终态与对话评分**验收任务。

项目围绕一个工程问题展开：**给 Agent 增加一道检查，究竟能挽回多少失败，又会打断多少本来能成功的任务？** 为此，运行时保留每次决策的证据，评测层支持从同一个写入提案分叉对照。

[运行离线示例](#离线快速开始) · [架构设计](python-pi-agent/docs/architecture.md) · [实验方法](python-pi-agent/evaluation/domains/tau2_retail/PREWRITE.zh.md) · [三分钟演示](docs/project-story.md) · [Python 工程](python-pi-agent/README.md)

## 三个实验发现

| 问题 | 实验规模 | 结果 |
| --- | --- | --- |
| 每次写入前都审批，能否提高任务解决率？ | τ²-bench 零售修订集，114 题 × 5 次配对 | 早期审批组比直接执行组少解决 **43/570** 次，解决率下降 **7.54 个百分点** |
| 如何减少审批器无法给出结论的情况？ | 146 条历史困难样本 + 88 条任务和客户隔离的验证样本 | V10 在困难集上将无结论数从 **146 降至 11**，验证集为 **0/88**。全部 **234** 条通过输出协议校验 |
| 多给一个批量读取工具，编码 Agent 会用吗？ | SWE-bench Lite，4 题 × 2 组 | 新工具被调用 **0 次**，两组外部判分均通过 **3/4**，增加工具组费用高 **25.8%** |

第一项衡量完整任务，第二项只重放历史审批请求。**V10 的无结论数降幅为 92.47%，不能据此推算端到端解决率。** 第三项是小样本诊断，费用差异不能单独归因于新增工具。

## 设计思路

核心循环只处理一次运行中的模型请求、消息提交、工具执行和终止条件。哪些操作需要审批、什么证据足以放行、怎样判断任务成功，由接入方定义。这样可以在不修改循环的情况下替换模型供应商、存储和验收策略。

```mermaid
flowchart TD
    A[编码助手] --> B[pi_agent_py.api]
    R[零售客服] --> B
    B --> C[AgentRuntime]
    C --> D[组装上下文]
    D --> E[流式模型调用]
    E --> F[校验并提交消息]
    F -->|有工具请求| G[参数校验与权限审批]
    G -->|允许| H[执行工具]
    G -->|拒绝| I[返回拒绝原因]
    H --> D
    I --> D
    F -->|完成| J[结束运行]
    C -.-> K[会话事件与请求快照]
    K --> L[离线回放与对照评测]
```

| 设计选择 | 解决的问题 | 源码与演示 |
| --- | --- | --- |
| 异步循环与分层事件 | 流式输出即时展示，已提交消息用于恢复会话，工具事件用于审计 | [主循环](python-pi-agent/src/pi_agent_py/runtime/loop.py) · [事件轨迹](python-pi-agent/examples/01_minimal_loop.py) |
| 工具执行前审批 | 写入前检查参数、权限和文件版本，区分给模型的拒绝反馈与内部诊断 | [工具调度](python-pi-agent/src/pi_agent_py/runtime/tool_execution.py) · [工作区工具](python-pi-agent/examples/43_workspace_file_tools.py) |
| 请求级结构化输出 | 在单个请求上启用原生 JSON Schema，供应商适配器负责传输，业务层独立验证证据 | [契约设计](python-pi-agent/docs/adr/0069-native-output.md) · [离线示例](python-pi-agent/examples/72_native_output.py) |
| 上下文与成本管理 | 对旧工具结果做掩码或分段压缩，检查关键约束是否保留，并比较缓存计费 | [掩码成本曲线](python-pi-agent/examples/65_cache_aware_cost_and_masking_curve.py) · [分段压缩](python-pi-agent/examples/67_segment_compaction_offline.py) |
| 独立质检与多 Agent 协作 | 只读质检器在独立上下文检查补丁，子 Agent 将明细落盘并返回有界摘要 | [质检返工](python-pi-agent/examples/69_fresh_context_verifier_loop.py) · [子任务交接](python-pi-agent/examples/70_subagent_artifact_handoff.py) |
| 离线诊断与评测 | 对齐会话历史、实际模型请求和工具结果，定位停滞、重复调用及异常费用 | [轨迹检视](python-pi-agent/examples/63_trajectory_inspector.py) · [停滞检测](python-pi-agent/examples/68_offline_stall_replay_detector.py) |

## 实验方法与结论

### 写前审批的收益与代价

在 τ²-bench 英文零售域的[本地修订集](python-pi-agent/evaluation/domains/tau2_retail/README.md)上，使用 `qianwen/deepseek-v4.1-flash`，每题运行 5 对。首次写入前共享对话，分叉时核对数据库、对话和工具参数指纹。T0 直接执行，T1 在独立模拟库中审批后执行。没有写入提案的 75 对共享终局，也计入分母。

| 早期端到端实验 | T0 直接执行 | T1 结构化审批 |
| --- | ---: | ---: |
| 任务解决 | 433/570（75.96%） | 390/570（68.42%） |
| 数据库终态匹配 | 489/570 | 450/570 |
| 同一道题 5 次全部成功 | 48/114 | 36/114 |
| 按缓存用量估算的独立运行费用 | ¥18.91 | ¥21.39 |

逐对核对后，18 对从失败变为成功，61 对从成功变为失败。按任务聚类做 20,000 次 Bootstrap 重采样，解决率差值的 95% 百分位区间为 **−11.05 至 −4.21 个百分点**。

其中 133 对出现过审批无结论，直接执行解决 110 次，审批组解决 75 次。这个子集贡献了 **35/43** 的净损失。难题更容易触发拦截，且分叉后模型会独立采样，因此这组统计用于定位问题，不能把 35 次全部归因于审批。

[共享前缀](python-pi-agent/evaluation/domains/tau2_retail/shared_prefix.py) · [评测入口](python-pi-agent/evaluation/domains/tau2_retail/official_runner.py) · [配对回归测试](python-pi-agent/tests/test_tau2_prewrite_pair.py)

### V10 怎样处理一次写入

以换货为例，客户先要求换两件商品，后来决定只换一件。审批器需要区分客户最初的请求、最终确认的范围，以及客服是否在范围缩减后说明了无法追加换货的限制。

1. [审批策略](python-pi-agent/evaluation/domains/tau2_retail/prewrite.py)读取已验证的身份、订单库存、支付状态及上次确认边界。
2. [验证器](python-pi-agent/evaluation/domains/tau2_retail/verifier.py)在无工具会话中生成结构化证据。[动态 Schema](python-pi-agent/evaluation/domains/tau2_retail/verifier_schema.py)将授权引用限制在客户发言，将政策引用限制在实际条款。
3. [业务校验](python-pi-agent/evaluation/domains/tau2_retail/write_checks.py)复核数量、金额、订单归属和授权时序。[安全检查](python-pi-agent/evaluation/domains/tau2_retail/safety.py)可以撤销放行，不能将拒绝改成放行。
4. 记录模型建议、业务校验和最终决定。仅 `ALLOW` 执行写入，其余结果进入重新确认、拒绝或无结论路径。

在 146 条历史困难样本中，V10 给出 135 条明确判定。另 88 条验证样本全部得到明确判定。这里的“明确”包括放行、拒绝和要求确认。**协议合法不保证判断正确**。例如，同一对话中模型引用了过早的警告，导致实际已重新告知的请求仍被拦截。146 条记录包含 121 种不同输入，重复记录也用于观察这种波动。

[回放与诊断说明](python-pi-agent/evaluation/domains/tau2_retail/PREWRITE.zh.md) · [离线回归测试](python-pi-agent/tests/test_tau2_verifier.py)

### 编码任务怎样验收

在 4 道 SWE-bench Lite 题上，对照基础工具组和额外提供只读批量脚本工具 `ptc_run` 的实验组。两组红绿自检都通过 4 题，官方 Docker 判分都通过 3 题。两组均未通过的题为 `pydicom__pydicom-1139`。

增加工具后，模型请求从 74 轮降至 64 轮，输出 Token 从 24,220 增至 34,590，按缓存用量估算的费用从 ¥0.4112 增至 ¥0.5171。模型没有调用新工具。评估工具是否值得保留，需要同时看实际调用、外部验收与单位成本。

## 离线快速开始

使用 Python 3.11+，建议 3.12。在仓库根目录执行以下命令。安装依赖后，三个示例都使用脚本化模型，无需 API 密钥或 Docker。

```bash
cd python-pi-agent
python -m pip install -e .
python examples/01_minimal_loop.py
python examples/69_fresh_context_verifier_loop.py
python examples/72_native_output.py
```

第一个示例打印事件序列。第二个示例的第一版补丁遗留 `breakpoint()`，质检拒绝后返工一次，最终输出 `accepted: true`。第三个示例验证结构化输出契约从 Builder 传到了模型请求。

完整评测需要额外依赖、固定版本的模拟器或 Docker 镜像，真实模型调用会产生费用。原始对话和模型响应仅在本地保存，仓库提供离线测试、样本指纹和评测代码。

## 继续阅读

- **理解架构** · [公开 API](python-pi-agent/src/pi_agent_py/api.py) · [架构依赖测试](python-pi-agent/tests/test_architecture.py) · [技术决策记录](python-pi-agent/docs/adr/)
- **动手实现** · [学习路线](python-pi-agent/docs/learning-path.md) · [68 章教程](python-pi-agent/tutorials/) · [72 个示例](python-pi-agent/examples/)
- **核对设计来源** · [上游映射](python-pi-agent/docs/upstream-mapping.md) · [固定版本的 Pi 子模块](pi/)。Python 实现位于 `python-pi-agent/`，运行离线示例不依赖子模块。
