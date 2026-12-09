# 方案 A 完整实施规划：效率优先的实证型 Agent Harness 演进路线

> 制定日期：2026-12-09
> 适用仓库：`pi-agent` / `python-pi-agent`（当前基线：896 离线测试 / 62 章教程 / 63 个 ADR）
> 参考依据：
> - 内部调研：[agent-harness-frontier-research.md](agent-harness-frontier-research.md)、[agent-business-scenario-research.md](agent-business-scenario-research.md)
> - 外部一手实现与报告：`MiniMax-AI/minimax-code`（*Harness Engineering for Agent Efficiency*）、Anthropic（*Effective Harnesses for Long-Running Agents*）、OpenHands Software Agent SDK（arXiv:2511.03690）、OpenAI Codex（*Harness Engineering*）
> - 仓库约束：[AGENTS.md](../AGENTS.md)、[architecture.md](../python-pi-agent/docs/architecture.md)

---

## 1. 核心定位与目标

将 `python-pi-agent` 从“教学完备的通用 Agent Harness”推进为**“以效率与可验证可靠性为核心的实证型 Agent Harness”**。

本方案不追求堆砌更多运行时功能，而是围绕 2026 年生产级 Harness 的三个核心杠杆，产出**机制清晰、完全可离线复现、且有真实量化对照数据**的工程成果：

| 效率维度 | 解决的真问题 | 本方案的核心机制 | 核心量化终点 |
|---|---|---|---|
| **1. Token 效率** | 多轮对话二次方重读、KV 前缀失效、工具原始输出污染上下文 | 前缀缓存修复（`g1`）+ 缓存感知双口径计费 + **PTC 程序化工具调用（`g_ptc`）** + 缓存经济学掩码/分段压缩 | 缓存命中率、缓存感知真实成本、每任务步数 |
| **2. 监督与可靠性效率** | 长程死循环、上下文焦虑导致的提前交卷（Premature Completion）、子 Agent 回灌噪声 | 离线停滞检测器 + **Fresh-Context Verifier & Default-FAIL 契约** + 产物落盘式 Subagent 隔离 | 死循环检出 P/R、主上下文 token 降幅、通过率与返工率 |
| **3. 跨域基座可验证性** | 证明 Harness 不是写死在编码场景，同时解决带副作用业务中的“幽灵解决” | 仅经 `pi_agent_py.api` 接入轻量 **τ²-bench** 客服工单 + 可审计解决证据链 + 单 Agent vs 独立验证器受控对照 | `pass@1` / `pass^5`、证据链完整率、单工单真实成本、副作用错误率 |

### 明确的非目标（本阶段冻结项）

为防止工程蔓延，在方案 A 三个阶段完成前，**冻结**以下工作：
- 不做 Web/SSE 参考应用、分布式多写者 SQLite Store、热重载插件；
- 不做 microVM / gVisor 沙箱替换（现有 Docker fail-closed 进程沙箱已足够）；
- 不做 CaMeL 式完整控制流/数据流分离；
- 不在 τ²-bench 短链路客服对话上硬拆 5 种多 Agent 学术拓扑（只保留“有无集中/独立验证节点”这一最高信噪比对照）。

---

## 2. 阶段一：Token 效率闭环（P0，预计 1–2 周）

> **阶段目标**：先修复已定位的 96.3% KV 缓存浪费建立可信成本标尺，再引入上游拦截机制（PTC）与缓存经济学掩码，形成 `g0 / g1 / g4 / g_ptc` 统一消融曲线。

### 切片 1.1：缓存感知双口径计费与前缀破坏归因

**问题**：
- `evaluation/recipes/qianwen-swebench/run.py:73-74` 硬编码 `cache_discount_applied: False`，`Meter` 按全额输入价计费，掩盖了 50× 缓存折扣这一最大成本杠杆；
- `observability/usage.py:15-34` 的 `ModelPrice` 已支持 `cached_input`，但 `observability/inspection.py` 的 `TrajectoryDiagnostics` 尚无成本字段，评测报告也未把 `prefix_breaks_by_reason` 提升为一级指标。

**具体改动**：
1. **`observability/usage.py`**：补充双口径估算辅助（`estimate_conservative(usage)` 忽略缓存折扣 vs `estimate(usage)` 真实缓存折扣），保持原有 `ModelPrice` 不可变值对象契约不变。
2. **`observability/inspection.py`**：
   - 在 `TrajectoryDiagnostics` 中接入可选 `ModelPrice`，输出 `conservative_cost` 与 `cache_aware_cost` 双口径；
   - 汇总 `prefix_breaks_by_reason` 对应的**重算输入 token 总量**（按每次破坏发生时的输入长度估算/实测未命中增量）。
3. **`evaluation/recipes/qianwen-swebench/run.py`**：
   - `Meter` 新增 `cached_input_price`（默认 `0.04` 元/M，显式记录 `reference_date` 与忙闲时口径）；
   - 保留 `budget_accounted_cny`（保守口径，用于硬预算护栏）的同时，新增 `estimated_cache_aware_cny`（真实口径，用于跨臂对比）；
   - 报告输出每臂的缓存命中率、双口径成本及 `prefix_breaks_by_reason` 分布。
4. **首轮实测（`g0_baseline` vs `g1_cache_friendly`）**：
   - `ablation.py:170-175` 已有这两个预设臂，先只跑这两臂验证单一杠杆（`after_system` → `late_only_tail`）；
   - **判定标准**（考虑 7 题样本量与约 13% 重跑翻转率）：
     - 主要终点（近确定性）：`g1` 缓存命中率 ≥ 85%、真实成本 ≤ `g0 × 0.30`、`dynamic_injection` 前缀破坏 = 0；
     - 非劣效护栏：resolved 题数 `g1 ≥ g0 - 1`。
5. **顺手完成基准卫生核查**：检查 `formal10` 中 3 道 gold preflight 失败题的具体原因（环境/镜像问题 vs 题目测试缺陷），记录在实验报告附录中。

---

### 切片 1.2：缓存经济学掩码阈值策略（升级 `g4` 并补齐 `g5`/`g6`）

**问题**：
- 外部预注册实验（arXiv:2611.22238）表明，在 10× 缓存折扣下滚动观测掩码会使净成本翻倍；本项目的 50× 折扣更为极端；
- `context/observation_masking.py` 当前的 `mask_stride=5` 是写死常数，不随价格表折扣率与剩余轮次变化。

**具体改动**：
1. 在 `context/observation_masking.py` 中引入可插拔的**折叠判据策略**（纯函数 / 轻量 Protocol）：
   - 依据 `ModelPrice`（未命中价 $P_{\text{miss}}$、命中价 $P_{\text{hit}}$）、待释放 token 量 $\Delta T$、被失效后缀长度 $T_{\text{suffix}}$ 与预估剩余轮次 $R$，仅当预期节省超过重算代价时触发折叠边界前移：
     $$\Delta T \cdot R \cdot P_{\text{hit}} > T_{\text{suffix}} \cdot (P_{\text{miss}} - P_{\text{hit}})$$
     （同时结合上下文上限保护，防止触碰硬窗口限制）。
2. 在 `application/evaluation/ablation.py` 中新增消融臂：
   - `g5_mask_stride_1`（滚动掩码对照组，复现外部论文最坏情况）；
   - `g6_cache_aware_masking`（缓存经济学动态折叠臂）。
3. 先用 `FakeProvider` + 注入多档价目表（1× / 10× / 50× 折扣）跑出完整离线 tradeoff 曲线，再视预算决定是否对 `g4`/`g6` 跑小规模真模型验证。

---

### 切片 1.3：Programmatic Tool Calling（PTC）受限脚本编排臂（`g_ptc`）

**设计灵感**：MiniMax Code 的 QuickJS Wasm `run_code` 与 Anthropic Code Mode——**与其让 5 次检索的原始输出进入对话历史再事后掩码，不如在沙箱内用脚本完成循环、过滤与聚合，只把提炼后的结构化结果回传上下文**。

**架构边界（严格遵守 `AGENTS.md` §6 与 §9）**：
- **不改核心 Agent loop**；PTC 作为一个标准 `Tool`（`PtcScriptTool`）通过显式 `PluginAPI` / `CapabilityCatalog` 组装。
- **隔离与安全契约**：
  - 复用现有 `ProcessSandbox`（Docker fail-closed，容器根只读、默认无网络、CPU/内存/进程/超时硬上限）执行受限 Python 编排脚本（离线单测使用确定性内存/Fake 执行器）；
  - 明确声明工具元数据：`side_effects="read"`（首版只开放只读检索/读取/分析，不允许在 PTC 脚本内直接改写文件或发起外网请求，写入仍走显式 `edit`/`bash` + 审批/Gate）；
  - 输出受 `tools/result_truncation.py` 预算截断，超限保留结构化诊断而非静默丢弃；
  - 取消与超时沿 `ExecutionScope` 传播，超时强制终止并清理沙箱进程。
- **消融臂接入**：
  - 在 `ablation.py` 新增 `g_ptc_read_batch`（在 `g1_cache_friendly` 基础上启用 `PtcScriptTool`，并在 prompt 中引导批量只读探索走脚本聚合）；
  - 与 `g0` / `g1` / `g4` 在同一套指标下对比：**缓存感知真实成本、总输入 token、每任务模型请求步数、工具错误率、解决率**。

---

### 切片 1.4：Segment / 状态感知压缩（阶段一收尾增强）

**问题**：现有 `context/compaction.py` 按固定旧 turn 前缀触发摘要，容易把仍有用的工作命令或已验证结论一起模糊掉，同时留下无意义的死胡同试错。

**具体改动**：
- 利用 durable event log 的结构化 turn 与 tool_result（`is_error`、验证状态），为 `CompactionStrategy` 增加**分段保留与锚点能力**：
  - 显式保留工作集清单（已修改文件、最近一次通过的验证摘要、关键约束）；
  - 优先折叠已失败且被后续操作覆盖的死胡同 tool 序列；
  - 与切片 1.2 的缓存经济学判据联动，避免在剩余步数极少时因压缩破坏整段 KV 前缀。

### 阶段一交付物清单

| 交付类型 | 具体产物 |
|---|---|
| ADR | `0064-cache-aware-accounting-and-masking-economics.md`、`0065-programmatic-tool-calling-capability.md` |
| 教程 | `63-cache-aware-context-engineering.md`、`64-programmatic-tool-calling-and-segment-compaction.md` |
| 离线示例 | `65_cache_aware_cost_and_masking_curve.py`、`66_ptc_read_orchestration.py` |
| 测试 | 前缀稳定性回归测试、双口径计费单测、缓存经济学折叠阈值测试、PTC 沙箱隔离/超时/取消/拒绝写入测试 |
| 实证报告 | `evaluation/results/g0-vs-g1/REPORT.md`（以及 `g1` vs `g4` vs `g_ptc` 消融对比） |
| 文档同步 | `architecture.md`、`knowledge-map.md`、`upstream-mapping.md` |

---

## 3. 阶段二：可靠性与监督效率——非对称协作三件套（P1，预计 2 周）

> **阶段目标**：解决长程 Agent 最致命的三个生产失败模式——死循环、上下文焦虑提前交卷、子 Agent 探索污染主上下文——全部建立在现有 durable event log 与 `RestrictedSubagentFactory` 之上。

### 切片 2.1：基于 Durable Log 的离线停滞 / 死循环检测器

**为什么先做离线检测器**：
- DUPLEX 研究指出 94.6% 的失败轨迹伴随局部死循环；
- 本项目已有完整的 durable event log 与历史轨迹，检测器可以做成**零 API 费用的纯函数分析器**，先在历史失败轨迹上验证 precision / recall，避免拍脑袋写启发式规则。

**具体设计**：
1. **纯函数检测器（`observability/stall_detection.py`）**：
   - 输入为回放后的事件/消息序列；
   - 检测三类确定性信号：
     - **重复动作循环**：连续 $k$ 轮调用相同工具且归一化参数高度相似；
     - **零进展观测**：连续 $k$ 轮工具输出哈希不变或错误类型不变；
     - **编辑震荡**：同一文件在短窗口内来回修改/回退且未伴随验证状态前进。
   - 输出结构化 `StallReport`（触发 turn、原因分类、置信证据、建议动作）。
2. **运行时可选拦截 Hook（`NextTurnHook` / `Middleware`）**：
   - 不写死在 `runtime/loop.py`，通过显式插件装配；
   - 触发后支持两种确定性策略：`inject_recovery_hint`（注入换路诊断提示）或 `abort_with_stall_error`（架构级硬熔断，落盘明确 `error_category`）。

---

### 切片 2.2：Fresh-Context Verifier + Default-FAIL 契约

**设计灵感**：Anthropic *Effective Harnesses for Long-Running Agents*（用干净上下文对抗自我说服与提前交卷）+ OpenHands Critic 思路。

**本项目天然优势**：
- `application/subagents.py:168-170` 的 `RestrictedSubagentFactory.derive()` **已经明确不复制任何父对话历史**（`"Resolve a restricted spec without copying any parent transcript."`）；
- `application/evaluation/workflow.py` 的 `AssertionVerifier` 已有确定性红绿回归校验能力。

**具体设计**：
1. **Default-FAIL 契约**：
   - 在评测/编码任务流中，任务状态默认为 `unverified`；
   - 当主 Agent 尝试结束（无工具调用）且存在未验证补丁时，由 `NextTurnHook` 拦截，触发独立验证阶段而非直接放行。
2. **Fresh-Context Verifier Profile**：
   - 基于 `RestrictedSubagentFactory` 注册只读 `verifier` profile（`side_effects="read"`，工具白名单仅限 `read` / `grep` / `verify` / 只读检查，受 `TreeRequestBudget` 约束）；
   - 输入**只包含**：原始任务描述 + 当前 `git diff` + 确定性测试/检查输出（**绝不传入主 Agent 的推理过程与辩解文本**）；
   - 输出结构化评审结果（`accepted: bool`、`defects: list[...]`、`review_ready: bool`，顺带检查补丁是否夹带临时脚本/调试残留）。
   - 若打回，将精简的结构化缺陷清单回传主 Agent 进入有限次修复循环（受最大返工次数硬约束）。

---

### 切片 2.3：产物落盘式 Subagent 隔离

**问题**：子 Agent 探索十几个文件后，如果把大段原始摘录拼回父 Agent 的 tool result，会直接污染主上下文并拉高后续每轮的 KV 缓存读取量。

**具体设计**：
- 为 `RestrictedSubagentFactory` 增加可选的**产物落盘协议（Artifact Handoff）**：
  - 子 Agent 将完整分析/检索明细写入受控只读产物目录（与 `run_id` / `span_id` 绑定）；
  - 返回给父 Agent 的 `ToolOutput` 强制限制为有界结构化摘要（例如 ≤ 500–800 tokens）+ 产物引用 ID/路径；
  - 父 Agent 仅在需要细节时显式按需读取特定片段。
- 在离线测试与编码任务中量化对比：**直传完整结果 vs 产物落盘回传**对主上下文 token 消耗与缓存读取成本的影响。

### 阶段二交付物清单

| 交付类型 | 具体产物 |
|---|---|
| ADR | `0066-stall-detection-and-loop-circuit-breaker.md`、`0067-fresh-context-verifier-and-artifact-handoff.md` |
| 教程 | `65-stall-detection-and-offline-replay.md`、`66-fresh-context-verification-and-subagent-artifacts.md` |
| 离线示例 | `67_offline_stall_replay_detector.py`、`68_fresh_context_verifier_loop.py` |
| 测试 | 死循环/零进展/震荡离线回放测试、Verifier 干净上下文隔离测试、Default-FAIL 拦截与返工上限测试、取消传播与预算耗尽测试 |
| 实证报告 | 历史轨迹离线停滞检测报告 + Verifier 前后 `review_ready` 率与返工成本对照 |

---

## 4. 阶段三：跨域基座验证——轻量 τ²-bench 客服工单切片（P1，预计 2 周）

> **阶段目标**：不碰 `src/pi_agent_py` 核心层，只通过 `pi_agent_py.api` 把同一套 Harness 迁移到**带副作用的客服工单场景**，兑现基座复用性、可审计 outcome 证据链、以及最小受控验证对照。

### 切片 3.1：仅依赖 `pi_agent_py.api` 的 τ²-bench 适配器

**边界约束**：
- 放在独立目录（例如 `evaluation/domains/tau2_retail/` 或独立参考应用包），**严格只导入 `pi_agent_py.api`**，并用类似 `test_architecture.py` 的导入测试锁死该约束；
- 评分强制使用确定性模式 `reward_basis=["DB"]`（终态数据库哈希比对），彻底去掉 LLM 裁判；
- 默认离线测试支持 `FakeProvider` + 录制/回放用户模拟器，满足 `AGENTS.md` §11（零 API 费用、确定性、可在 CI 运行）。

### 切片 3.2：可审计解决证据链（治理“幽灵解决”）

**问题**：客服行业按 resolution 计费时存在“幽灵解决”漏洞（客户沉默即计为解决）。

**实现**：
- 不改核心 runtime，直接消费 `SessionStore` 的 durable event log：
  - 提取该工单内全部写操作工具调用（退款/改单/取消）的 `event_id`、`run_id`、`turn_id`、`provenance`；
  - 关联审批决策记录（批准/拒绝/超时）与工具执行终态；
  - 与 τ²-bench 终态 DB 哈希对账，产出可审计的 **`ResolutionEvidenceBundle`**。
- 量化输出：**证据链完整率**、**幽灵解决检出率**（对话表面声称已解决但 DB 终态未变更或缺少合法写操作证据的案例）。

### 切片 3.3：最小高信噪比对照实验

不硬拆 5 种多 Agent 拓扑，只做一组**可证伪、与 arXiv:2512.08296 直接对话**的受控实验：

| 实验臂 | 配置 | 隔离变量 |
|---|---|---|
| `t0_single` | 单 Agent + `late_only_tail` + 副作用 Gate | 基线（测 retail 域 `pass@1`、`pass^5` 与缓存感知单工单成本） |
| `t1_single_plus_verifier` | `t0` + **Fresh-Context Verifier**（在不可逆写操作或结单前做独立核验） | 仅增加“干净上下文独立验证节点”，其余模型/工具/预算完全一致 |

**观测指标（全部确定性计算）**：
- `pass@1` 与 `pass^5`（可靠性一致性）；
- 缓存感知 `cost per resolution`（对比 IBM 记忆层 +65% 成本的外部锚点）；
- 副作用错误率（错误写库/重复操作次数）与审批拦截率；
- 验证引入的真实协调开销（token 增量百分比），直接检验 arXiv:2512.08296 在单 Agent 基线 >45% 时的边际收益预测。

### 阶段三交付物清单

| 交付类型 | 具体产物 |
|---|---|
| ADR | `0068-tau2-domain-adapter-and-auditable-outcome.md` |
| 教程 | `67-domain-portability-and-auditable-outcomes.md` |
| 离线示例 | `69_tau2_offline_auditable_ticket.py` |
| 测试 | `pi_agent_py.api` 纯公开接口导入约束测试、离线确定性 DB 哈希判分测试、幽灵解决证据链对账测试、Verifier 拦截写操作测试 |
| 实证报告 | `evaluation/results/tau2-retail-baseline/REPORT.md` |

---

## 5. 跨阶段质量门禁与执行纪律

1. **严格遵守 `AGENTS.md` §14 标准变更流程**：每个切片单独推进，先写契约/测试 → 最小纵向切片 → 失败/超时/取消路径 → 教程/示例/ADR → 聚焦验证 → 原子提交（默认在当前分支推进，不盲目堆分支）。
2. **架构依赖护栏**：每次涉及 `src/pi_agent_py/` 的改动后必须跑 `tests/test_architecture.py`，确保 `domain <- ports <- runtime <- application <- api` 方向不被破坏。
3. **测试分层与 Windows 沙箱规范**：
   - 所有新增能力必须有离线确定性单测（`FakeProvider` + 注入时钟，不依赖付费 API）；
   - 涉及 `tempfile` 或 `asyncio` Proactor/socketpair 的测试遵循 `AGENTS.md` §11 的 Windows 沙箱约束；
   - 真模型实验严格受 `Meter` 预算护栏控制，且优先在切片 1.1 修复缓存后再跑多臂或扩样本量（修复后同等预算可跑 4–6× 样本）。
4. **文档同步防漂移**：每完成一个阶段，同步更新 [architecture.md](../python-pi-agent/docs/architecture.md)、[knowledge-map.md](../python-pi-agent/docs/knowledge-map.md) 和 [upstream-mapping.md](../python-pi-agent/docs/upstream-mapping.md)。

---

## 6. 里程碑总览

| 阶段 | 核心切片 | 预计周期 | 关键验收里程碑 |
|---|---|---|---|
| **阶段一** | 1.1 双口径计费 & `g0` vs `g1`<br>1.2 缓存经济学掩码<br>1.3 PTC 脚本编排臂<br>1.4 分段状态感知压缩 | 第 1–2 周 | `g1` 缓存命中率 ≥ 85%、真实成本降幅 ≥ 70%；产出 `g0 / g1 / g4 / g_ptc` 统一缓存感知对照曲线 |
| **阶段二** | 2.1 离线停滞检测器<br>2.2 Fresh-Context Verifier & Default-FAIL<br>2.3 产物落盘 Subagent 隔离 | 第 3–4 周 | 历史轨迹离线停滞检测可复现；独立 Verifier 闭环可离线验证且量化主上下文降幅与 `review_ready` 率 |
| **阶段三** | 3.1 `pi_agent_py.api` τ² 适配器<br>3.2 可审计解决证据链<br>3.3 单 Agent vs Verifier 对照 | 第 5–6 周 | 零改动核心库接入第二业务域；确定性 `DB` 判分 + 幽灵解决可测；产出 `pass@1` / `pass^5` 与真实单工单成本对照报告 |
