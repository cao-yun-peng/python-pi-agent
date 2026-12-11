# pi-agent · 可验证、可跨域复用的 Python Agent 工程底座

一个**模块化、可观测、可复现、可审计**的 Python Agent Harness（主体实现位于 [`python-pi-agent/`](python-pi-agent/)，以只读 submodule [`pi/`](pi/) 为上游行为对照）。

与把业务逻辑、模型供应商、UI 揉在一起的“演示脚本”不同，本项目强调**稳定边界与真模型受控验证**：
- 核心循环保持极简，**不绑定任何供应商、CLI 或单一业务场景**，依赖方向由架构单测（AST 静态守卫）强制锁死；
- 围绕**真业务可靠性、成本工程与事后可审计**，构建了独立只读质检（Fresh-Context Verifier）、死循环/停滞检测、受限批量读脚本（PTC）、缓存感知双口径计费与动态上下文压缩；
- 已在不修改一行核心循环代码的前提下，仅通过公开 API（`pi_agent_py.api`）完成**编码助手**与**零售售后客服工单**两个跨域场景接入，并跑出真模型受控对照数据。

---

## 系统架构与依赖边界

严格遵循单向依赖 `domain <- ports <- runtime <- application/profiles`，所有外部业务接入只允许依赖公开出口 `pi_agent_py.api`：

```mermaid
flowchart TB
    subgraph Apps["业务接入层（严格只依赖 pi_agent_py.api）"]
        CLI["编码助手 CLI / SWE-bench 评测"]
        Retail["零售售后客服工单（20 题基准 + 证据链对账）"]
    end

    API["公开稳定边界：pi_agent_py.api（AST 架构测试锁死）"]

    subgraph AppLayer["应用编排与监督层 (application / observability)"]
        Verifier["独立只读质检 Agent<br/>(Fresh-Context Verifier · Default-FAIL)"]
        Subagent["产物落盘式 Subagent<br/>(明细落盘 + 有界摘要回传)"]
        Stall["停滞 / 死循环检测<br/>(离线 Durable Log 诊断 + 熔断 Hook)"]
        Inspect["离线轨迹检视 & 双口径计费<br/>(保守护栏 vs 缓存真实成本)"]
    end

    subgraph Runtime["核心运行时 (runtime / context)"]
        Loop["极简 Agent Loop<br/>(无业务逻辑 / 无供应商特例)"]
        Ctx["上下文效率层<br/>(缓存经济学动态掩码 / 状态感知分段压缩)"]
    end

    subgraph Ports["稳定抽象端口 (ports)"]
        P1["ModelProvider / Tool / SessionStore / EventSink"]
        P2["ApprovalPolicy / ExecutionGate / Sandbox / ContextStrategy"]
    end

    subgraph Plugins["可插拔适配器 (plugins / tools)"]
        Providers["DeepSeek / Qwen / Kimi / GLM / Responses"]
        Tools["文件工具 / Docker Bash / 只读 PTC 批量脚本 / MCP"]
        Storage["内存 / JSONL / PostgreSQL Durable Log"]
    end

    Domain["纯领域对象 (domain)：Message / ToolCall / DurableEvent / Errors"]

    CLI --> API
    Retail --> API
    API --> AppLayer
    API --> Runtime
    AppLayer --> Runtime
    Runtime --> Ports
    Plugins -.实现端口.-> Ports
    Ports --> Domain
    Runtime --> Domain
```

**关键工程约束**：
- **Durable Log 为唯一事实来源**：所有模型可见的关键状态变化均落盘为有序事件，支持重放（replay）、分支（fork）与离线审计。
- **观察与拦截分离**：观察型 `EventSink` 不得影响主循环结果；拦截型 `ApprovalPolicy` / `ExecutionGate` / `Middleware` 具备明确顺序与失败语义。
- **零全局可变单例**：显式组装、显式释放，不依赖 import 副作用注册插件。

---

## 真模型实测：零售客服工单可靠性与质检性价比（实验 A）

为了验证底座脱离“写代码”场景后的真实可用性，我们在 [`evaluation/domains/tau2_retail/`](python-pi-agent/evaluation/domains/tau2_retail/) 构建了 **20 道带业务坑的固定零售工单**（标准写操作 5 题 + 先查再改 5 题 + 多步复合操作 5 题 + 违规政策陷阱 5 题），通过**核心业务状态规范化哈希**与**写操作/审批记录对账**自动判定是否真正完成或出现“嘴上说办好了、实际没改库”的**假解决（Ghost Resolution）**。

在 `qianwen/deepseek-v4.1-flash` 上，对 **快速客服模式（关闭深度思考，贴近在线低延迟场景）** 与 **深度思考模式（`thinking: high`）** 各跑 20 题 × 重复 3 次 × 2 组（共 **240 次真模型运行**，0 报错，合计实付 ¥1.55）：

| 方案配置 | 单次成功率 (`pass@1`) | 连续 3 次全对 (`pass^3`) | 假解决率 | 证据链完整率 | 每单真实成本 | 质检额外开销 |
|---|---:|---:|---:|---:|---:|---:|
| **快速客服版（关思考）· 单 Agent** | 98.3% | **95.0%** | **1.7%** | 98.3% | ¥0.0037 | — |
| **快速客服版（关思考）· +独立质检** | **100.0%** (+1.7%) | **100.0%** (**+5.0%**) | **0.0%** (-1.7%) | **100.0%** | **¥0.0055** | +56.7% |
| **深度思考版（`high`）· 单 Agent** | 100.0% | 100.0% | 0.0% | 100.0% | ¥0.0044 | — |
| **深度思考版（`high`）· +独立质检** | 100.0% | 100.0% | 0.0% | 100.0% | ¥0.0119 | +95.7% |

### 实测得出的 3 条工程结论

1. **独立只读质检确实能拦住真实“假解决”**：在低延迟快速模式下，单 Agent 在 `r08`（先查用户订单再改待发货地址）上出现了“口头回复已修改、数据库未落盘”的假解决；只读质检 Agent 核对数据库状态后当场打回返工，将**连续 3 次全对率从 95.0% 拉升至 100.0%（+5.0%），假解决率清零**，单工单成本仅 ¥0.0055。
2. **用量化数据界定“过度编排”边界**：当主模型本身已开启高强度深度思考时，单 Agent 在这 20 题上已达 100%（¥0.0044/单）；此时再叠一层独立质检会使单价翻倍至 ¥0.0119（协调开销 +95.7%）而无收益。工程上应按**延迟与模型档位路由**，而非一刀切堆叠 Multi-Agent。
3. **评测判分器本身需要防误判**：初版实测暴露出两个真实工程问题——① 把自由文本 `reason` 算进数据库哈希导致 20% 合法改单被误判成假解决；② 质检提示词未明示“合规拒绝应判通过”导致陷阱题反复误拒。改为**业务核心字段规范化哈希 + 明确政策边界**后才还原真实指标（提交记录 `5ee5e16`）。

---

## 核心工程能力与源码直达

| 模块 | 解决什么问题 | 核心源码 | 离线示例 / 验证 |
|---|---|---|---|
| **最小循环与事件日志** | 流式消费、工具调度、Durable Log 回放与取消传播 | [`runtime/loop.py`](python-pi-agent/src/pi_agent_py/runtime/loop.py) | [`01_minimal_loop.py`](python-pi-agent/examples/01_minimal_loop.py) |
| **缓存经济学与动态掩码** | 解决高缓存折扣下滚动掩码破坏 KV 前缀导致的成本反转 | [`context/observation_masking.py`](python-pi-agent/src/pi_agent_py/context/observation_masking.py) | [`65_cache_aware_cost_and_masking_curve.py`](python-pi-agent/examples/65_cache_aware_cost_and_masking_curve.py) |
| **状态感知分段压缩** | 压缩旧历史时保留关键约束、已修改文件与未决任务 | [`context/segment_compaction.py`](python-pi-agent/src/pi_agent_py/context/segment_compaction.py) | [`67_segment_compaction_offline.py`](python-pi-agent/examples/67_segment_compaction_offline.py) |
| **只读批量脚本工具 (PTC)** | 一次调用完成多文件检索/汇总，减少模型来回轮次 | [`tools/ptc.py`](python-pi-agent/src/pi_agent_py/tools/ptc.py) | [`66_ptc_read_orchestration.py`](python-pi-agent/examples/66_ptc_read_orchestration.py) |
| **停滞/死循环检测与熔断** | 从 Durable Log 识别重复工具调用/读空转并按会话熔断 | [`observability/stall_detection.py`](python-pi-agent/src/pi_agent_py/observability/stall_detection.py) | [`68_offline_stall_replay_detector.py`](python-pi-agent/examples/68_offline_stall_replay_detector.py) |
| **独立只读质检 (Verifier)** | 新鲜上下文 + 只读工具 + Default-FAIL 返工闭环 | [`application/verification.py`](python-pi-agent/src/pi_agent_py/application/verification.py) | [`69_fresh_context_verifier_loop.py`](python-pi-agent/examples/69_fresh_context_verifier_loop.py) |
| **产物落盘式 Subagent** | 子 Agent 探索明细落盘，主上下文只回传有界摘要与路径 | [`application/subagents.py`](python-pi-agent/src/pi_agent_py/application/subagents.py) | [`70_subagent_artifact_handoff.py`](python-pi-agent/examples/70_subagent_artifact_handoff.py) |
| **跨域零售工单与评测脚本** | 仅靠公开 API 接入业务写操作、证据链对账与硬预算护栏 | [`evaluation/domains/tau2_retail/`](python-pi-agent/evaluation/domains/tau2_retail/) | [`run_eval.py`](python-pi-agent/evaluation/domains/tau2_retail/run_eval.py) · [`test_tau2_domain_adapter.py`](python-pi-agent/tests/test_tau2_domain_adapter.py) |

---

## 30 秒本地零费用复现

默认所有单测与自检均**离线运行，不联网、不消耗任何 API 费用**（需要 Python 3.11+）：

```powershell
# 1. 进入 Python 工程目录
cd python-pi-agent
$env:PYTHONPATH = "src"

# 2. 运行最小 Agent Loop 示例（查看完整事件轨迹）
python examples/01_minimal_loop.py

# 3. 零费用离线自检零售工单评测与中文报告生成
python evaluation/domains/tau2_retail/run_eval.py --self-check --output evaluation/results/tau2-self-check

# 4. 运行架构边界守卫（AST 校验）与零售工单回归测试
python -m unittest tests/test_architecture.py tests/test_tau2_domain_adapter.py
```

如需复现真模型受控对照（内置保守口径硬预算熔断 `--max-cost-cny`）：

```powershell
python evaluation/domains/tau2_retail/run_eval.py `
  --config ../agent.yaml `
  --env-file ../.env `
  --limit 20 --k 3 --concurrency 3 --max-cost-cny 10.0 `
  --output ../.tmp/evaluation/tau2-retail-20x3
```

---

## 仓库目录与延伸阅读

```text
pi-agent/
├── README.md                  # 本文件（项目总览、架构图与实测结果）
├── AGENTS.md                  # 架构原则、测试纪律与开发工作协议
├── docs/                      # 前沿调研与演进路线图（Plan A）
├── pi/                        # 上游 Pi 只读参考源码（Git submodule）
└── python-pi-agent/           # Python 核心底座、60+ 教程、70+ 示例与离线单测
```

- 完整工程文档与分路线学习指南：[`python-pi-agent/README.md`](python-pi-agent/README.md)
- 详细架构设计与五个代码入口：[`python-pi-agent/docs/architecture.md`](python-pi-agent/docs/architecture.md)
- 效率与可靠性演进路线图：[`docs/plan-a-efficiency-harness-roadmap.md`](docs/plan-a-efficiency-harness-roadmap.md)
