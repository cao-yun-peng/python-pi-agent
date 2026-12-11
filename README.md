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

## 真模型实测：官方 Sierra τ²-bench 114 题（三臂对照）+ 官方 SWE-bench Docker 消融

### 1. 实验 A：官方 Sierra `tau2-bench` 零售域全量 114 题（342 场多轮对话）

在不修改一行核心循环的前提下，我们通过 [`official_runner.py`](python-pi-agent/evaluation/domains/tau2_retail/official_runner.py)（严格只导入 `pi_agent_py.api`）直接接入官方 `sierra-research/tau2-bench` 的 **16 个零售工具、官方政策 `policy.md`、114 道多轮对话任务与官方数据库哈希判分器**。主 Agent、用户模拟器 LLM 与独立只读质检 Agent 均由本底座驱动。

在 `qianwen/deepseek-v4.1-flash`（快速客服模式 `thinking: disabled`）上跑完 **全部 114 题 × 3 组 = 342 场真实多轮客服对话**（平均 5.4 轮/场，0 报错，三臂合计实付 **¥11.15**）：

| 指标 | `t0_single`<br/>（16 个标准工具） | `t1_single_plus_verifier`<br/>（+独立只读质检） | `t_ptc_code_mode`<br/>（8 只读收口成 1 个 PTC 沙箱） |
|---|---:|---:|---:|
| **数据库哈希一致率 (`db_match`)** | 86.0% (98/114) | **87.7%** (100/114, **+1.8%**) | 85.1% (97/114) |
| **假解决率 (`ghost_resolution`)** | 11.4% (13/114) | **6.1%** (7/114, **-46.2%**) | 11.4% (13/114) |
| 综合通过率 (`pass@1`，含转人工与话术校验) | **77.2%** (88/114) | 76.3% (87/114) | **77.2%** (88/114) |
| 质检拦截 / PTC 调用总次数 | 0 / 0 | 质检打回 **34 次** | PTC 调用 **557 次**（4.9/题） |
| KV 缓存命中率 | 91.2% | 90.0% | **91.5%** |
| 每解决一单真实成本 | **¥0.0372** | ¥0.0501（协调开销 +33.3%） | ¥0.0400（+7.6%） |

> **关键根因拆解**：
> 1. **质检腰斩假解决与返工副作用**：`t1` 把假解决率从 **11.4% 腰斩至 6.1%**、`db_match` 升至 **87.7%**；综合 `pass@1` 微降 0.9% 是因为 `transfer_matched` 从 102 降至 95（7 题在返工轮顺手调了 `transfer_to_human_agents`），指明了“返工轮用 `ExecutionGate` 禁用转人工”的明确修复方向。
> 2. **Code Mode 替换式收口的真实成本边界**：将 8 个只读/计算工具收口为 `ptc_retail_query` 后，模型稳定调用 **557 次**、工具数从 16 精简到 9 且 **77.2% 零掉点打平基线**；但因多轮客服中客户信息逐轮给出（难以单轮大批量合并），且写 Python 代码多出 **+14.3% 输出 Token**（输出单价是缓存输入的 200 倍），真实成本微涨 +7.6%。这量化出 PTC 净省钱的拐点：**仅在单轮需批量循环 ≥ 5–10 次查询的大扇出场景才实现净降本**。

---

### 2. 实验 B：官方 SWE-bench Lite Docker 编码消融（`g1` 基线 vs `g_ptc` 叠加）

在 4 道官方 SWE-bench Lite Docker 镜像题（`sphinx-8627` / `marshmallow-1359` / `marshmallow-1343` / `pydicom-1139`）上，使用 `qianwen/deepseek-v4.1-flash`（`thinking: high`）跑完 **2 组 × 4 题 = 8 场真实 Docker 编码运行**并通过官方 `swebench` Docker 判分器验收（8 场合计真实花费仅 **¥0.93**）：

| 指标 | `g1_cache_friendly`（基线） | `g_ptc_read_batch`（叠加 PTC） | 变化 |
|---|---:|---:|---:|
| **官方 Docker 判分通过率** | **3/4 (75.0%)** | **3/4 (75.0%)** | 0.0%（有效环境 3/3 全过） |
| 红绿测试自检通过率 | 4/4 (100%) | 4/4 (100%) | 0.0% |
| 总模型请求轮次（平均） | 74（18.5 轮/题） | 64（16.0 轮/题） | -10 轮（-13.5%） |
| 总工具调用数（其中 `ptc_run`） | 98（0） | 93（**0**） | **工具遮蔽效应** |
| **KV 缓存命中率** | **91.5%** | **91.1%** | 实付比保守省 **80.7%** |
| 真实缓存口径费用 | **¥0.4112** | ¥0.5171 | +25.8% |
| 离线死循环/停滞信号数 | 0 | 0 | 0 |

> **关键发现（工具遮蔽效应 / Tool Shadowing）**：在已开放完整 Docker `bash` 的编码环境里，模型对 `bash` 存在极强惯性（实测 **85 次 `bash` vs 0 次 `ptc_run`**），平行叠加 `ptc_run` 不仅未被调用，还因额外工具 Schema 与输出导致成本上升 +25.8%。与实验 A 的 Code Mode（557 次稳定调用）形成正反对照，清晰界定了 **Shell-First（有 `bash`）vs Code Mode 替换收口（禁 `bash`）** 的工程选型边界。

---

### 3. 自建 20 道业务坑冻结工单（`k=3` 连续稳定性 × 双档位对照）

在 [`evaluation/domains/tau2_retail/`](python-pi-agent/evaluation/domains/tau2_retail/) 中，我们还构建了 **20 道带业务坑的确定性离线工单**（单步写操作 / 先查再改 / 多步复合 / 违规陷阱各 5 题），对快速模式与深度思考模式各跑 20 题 × `k=3` × 2 组（共 **240 次运行**，0 报错，实付 ¥1.55）：

| 方案配置 | 单次成功率 (`pass@1`) | 连续 3 次全对 (`pass^3`) | 假解决率 | 证据链完整率 | 每单真实成本 | 质检额外开销 |
|---|---:|---:|---:|---:|---:|---:|
| **快速客服版（关思考）· 单 Agent** | 98.3% | **95.0%** | **1.7%** | 98.3% | ¥0.0037 | — |
| **快速客服版（关思考）· +独立质检** | **100.0%** (+1.7%) | **100.0%** (**+5.0%**) | **0.0%** (-1.7%) | **100.0%** | **¥0.0055** | +56.7% |
| **深度思考版（`high`）· 单 Agent** | 100.0% | 100.0% | 0.0% | 100.0% | ¥0.0044 | — |
| **深度思考版（`high`）· +独立质检** | 100.0% | 100.0% | 0.0% | 100.0% | ¥0.0119 | +95.7% |

**综合工程结论**：
1. **低延迟快模型 + 独立只读质检收益明确**：在官方 114 题多轮场景下将假解决率从 11.4% 腰斩至 6.1%（协调开销仅 +33.3%）；在 20 题 `k=3` 稳定性测试中拦住 `r08` 真实假解决，把 `pass^3` 从 95.0% 拉到 100.0%。
2. **量化“过度编排”边界**：深度思考模式下单 Agent 已达 100%（¥0.0044/单），强行叠加质检会使单价翻倍（+95.7%）而无收益；线上应按模型档位与风险等级策略路由，而非全量一刀切。
3. **评测判分器防误判**：初版实测暴露自由文本 `reason` 参与哈希导致 20% 误判、陷阱题质检误拒拉高开销，通过**业务核心字段规范化哈希 + 明确政策边界**彻底修复（`5ee5e16`）。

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

- 10 分钟速通核心代码地图：[`CODE_MAP.md`](CODE_MAP.md)
- 完整工程文档与分路线学习指南：[`python-pi-agent/README.md`](python-pi-agent/README.md)
- 详细架构设计与五个代码入口：[`python-pi-agent/docs/architecture.md`](python-pi-agent/docs/architecture.md)
- 调研与演进路线图索引：[`docs/README.md`](docs/README.md) · [`docs/plan-a-efficiency-harness-roadmap.md`](docs/plan-a-efficiency-harness-roadmap.md)
