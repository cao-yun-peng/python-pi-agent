# Agent 业务场景迁移调研：可量化的亮点设计

> 调研日期：2026-12-08
> 目标：找一个具体业务场景，把 `python-pi-agent` 的 harness 能力迁移过去，产出可量化、能吸引面试官注意的成果
> 配套阅读：[agent-harness-frontier-research.md](agent-harness-frontier-research.md)（上下文工程与缓存诊断，本报告不重复）
> **核心结论：把业务场景选在「带副作用的客服工单」，基准选 τ²-bench，亮点选「用同一个 harness 实现 5 种多 Agent 拓扑，量化错误放大系数与协调开销，验证并扩展 Google/DeepMind/MIT 的 45% 阈值」。**

---

## 0. 一页结论

| 结论 | 证据强度 |
|---|---|
| 2026 年 Agent 的真问题不是"模型不够强"，而是**部署鸿沟**：Deloitte 报告试点→生产失败率 89%；阿里云 1906 人调研中仅 18% 部署到生产 | 中（二手转述，多源一致） |
| **多 Agent 不是通用增强**：260 组受控实验显示，架构与任务形状错配会让成功率跌 39%–70%；单 Agent 基线 >45% 时上多 Agent 边际收益为负 | **强**（Google Research / DeepMind / MIT，arXiv:2512.08296，跨域预测准确率 94%） |
| 客服工单是 harness 敏感度最高、且**钱已经进场**的场景：Sierra ARR $400M；Intercom $0.99/resolution；HubSpot $0.50/resolved；人工 ~$6 vs AI ~$0.50 | 中强（厂商自报为主，Klarna 成本数字有独立质疑） |
| 客服场景的核心痛点是**计量漏洞**（"幽灵解决"：客户沉默即计为解决），而这正是 durable 可重放日志能直接变现的地方 | 中（独立分析） |
| τ²-bench 是唯一同时满足「业务真实 + 评分确定性 + 完全离线 + 原生 pass^k + 有公开 harness 消融基线」的开源基准 | **强**（MIT，2,588★，仓库实测核对） |
| 项目已有能力高度契合：ports/adapters 让**拓扑替换成本极低**——这是绝大多数项目做不到的 | 强（本仓库代码） |

**一句话亮点**：*在带副作用的客服工单场景，用同一个 harness 实现 5 种多 Agent 拓扑，量化错误放大系数（17.2× vs 4.4×）与协调开销（58% vs 405%），把"要不要上多 Agent、上哪种"从拍脑袋变成可测量的工程决策。*

---

## 1. 调研方法与证据分级

三个并行方向：业务垂直落地现状 / 可离线量化的开源基准 / harness 层优化的公开效应量。来源覆盖 Hacker News、Reddit、中文技术社区、GitHub（`gh api` 实时核对 star 与许可证）、arXiv、厂商工程博客。

| 级别 | 含义 | 本报告用法 |
|---|---|---|
| **A｜独立可复现** | 学术机构或独立团队，方法学公开 | 多 Agent scaling law、DUPLEX、MCP 描述 smell 研究、静默失败纵向研究 |
| **B｜独立但不可复现** | 独立团队或媒体，方法未公开 | InfoQ、VentureBeat 对论文的报道 |
| **C｜厂商自报** | 与结论有利益相关 | Sierra / Intercom / Zendesk / Decagon / Klarna / Anthropic / NVIDIA |
| **D｜二手转述** | 仅经中文媒体转述 | Deloitte 89%、Teradata 14%、Bain 回收期 |

**本报告的核心论证（第 4.1 节多 Agent 规律、第 6 节实验设计）只依赖 A 级证据与本仓库代码事实。** 业务规模数字（第 3 节）多为 C/D 级，仅用于说明"这个场景有真钱"，不用于任何技术结论。

所有 arXiv 编号均为 2025-12 至 2026-11 提交；其中 2512.08296 已通过多个独立来源交叉核对（论文标题、作者机构、实验规模、各项系数一致），其余若干篇仅核对搜索摘要，正式引用前建议下载原文。

---

## 2. 2026 年 Agent 业务落地的真实图景

### 2.1 部署鸿沟

| 指标 | 数字 | 来源 | 级别 |
|---|---|---|---|
| 试点 → 生产失败率 | **89%** | Deloitte 2026 | D |
| 有试点 vs 规模化 | 78% vs **14%** | Teradata | D |
| 开发者中已部署到生产的比例 | 46% 在开发，**18%** 在生产（1906 人） | 阿里云《2026 Agent 开发者调研报告》 | D |
| 回收期中位数（月） | SDR 3.4 / 客服 4.1 / 营销 6.7 / 财务 8.9 / 软件工程 9.3 / 法务 14.8 | Bain 2026 | D |

**客服回收期 4.1 个月，是六个场景中第二快** —— 这意味着客服是"企业愿意真金白银投入、且能较快看到回报"的场景。

### 2.2 各场景证据与 harness 敏感度

| 场景 | 真实部署证据 | 业务指标 | 任务特征 | harness 敏感度 |
|---|---|---|---|---|
| **客服 / 工单** | Sierra ARR **$400M**（2026-10，Q3 单季 +$150M）；Intercom Fin **$0.99/resolution**；HubSpot 2026-04 从 $1.00/handled 改为 **$0.50/resolved**；Zendesk 92% one-touch、email AHT −15%；Decagon 70% resolution / 80% deflection / 成本 −65% | FCR、cost per resolution、AHT、deflection、CSAT、升级率 | 3–8 步短链路；**必须审批**（退款/改单）；副作用强（写回 CRM） | **极高** |
| 编码 | GitHub 2026-09：**40%+ PR 由 agent 起草**（3 月仅 17%），单月 1.1 亿条 agent PR，两周合并率 90% vs 人工 86% | 不该看 PR 数；该看**评审等待时长、接受率、change failure rate** | 1 小时任务平均 **332 次工具调用**；每小时成本中位 $10.51–$31.08（差 66%） | 最高 |
| 运维 / SRE | AWS DevOps Agent GA，预览期 MTTR −75%、RCA 准确率 94%；行业 MTTR −30~50%；万人企业 P1 MTTR −62%、误报 page −47%、复盘 5–8 天 → 4 小时 | MTTR、MTTA、误报 page 率、RCA 准确率 | 20–40 步跨日志/指标/trace；上下文极长；**必须审批**（重启服务）；失败代价 = 生产事故 | 极高 |
| 深度研究 / 投研 | DeepResearch Bench（100 个 PhD 级任务 / 22 领域）：Gemini 2.5-Pro RACE 48.88 + 111.21 条有效引用；Perplexity 引用准确率 90.24%；多 agent 88.0%→93.3% | 报告质量 **与** 引用可信度是两个独立竞争维度 | 自主浏览数十至数百不可信页面 = 最大攻击面 | 高 |
| 数据分析 / BI | BIRD 最佳 83.4% vs 人类 92.96%；Spider 2.0-Snow 96.7%（基线 23.6%）；BIRD-Interact agentic 模式 GPT-5 仅 **17%** | 准确率、语义层覆盖 | 最危险失败是"SQL 能跑但返回可信的错误数字" | 中高 |
| 金融 / 合规 | 实在 Agent 年处理 25 万笔单据、初审替代率 66%、报送周期 −70%；信贷尽调人工 3 天 → 30 分钟、漏检率 <3% | 漏检率、初审替代率、报送周期 | **人工审批是监管前提**，不是可选优化 | **最高** |
| 医疗 | Microsoft Prior-Authorization 多 agent 加速器**设计上不产出自动 DENY**，只有 APPROVE/PEND，每条建议必须临床人员 Accept/Override 并记录理由，每案生成 8 节审计 PDF | 收款成本 −30~60%（McKinsey） | 审批与审计是硬约束 | 极高 |
| 浏览器 / GUI | WebArena 最高 68.7%；**OSWorld 20% vs 人类 72%** | 成功率、不可逆操作事故率 | 生产可用仅限受限检索与表单；金融交易/不可逆操作仍是研究级 | 极高 |

### 2.3 编码场景的反向证据（值得单独记住）

厂商数据说 agent PR 爆发，独立数据说交付链路没变快：

| 独立研究 | 发现 |
|---|---|
| LinearB（4800+ 组织、810 万 PR） | AI PR 首次评审等待是人工 **4.6 倍**；接受率 **32.7%** vs 人工 84.4% |
| Harvard × Jellyfish（4.45 亿事件、655 企业、72 万员工） | PR +35.7%、代码行 +44%，但**评审时间 +56.1%**，Jira issue 仅 +13.7% |
| METR 实测 | Cursor Pro + Claude 让开发者**慢 19%** |

**推论**：编码场景的 harness 优化靶子不是"生成更多 PR"，而是"评审等待时长与接受率"。这是一个业界最缺、也最被吐槽的度量。

---

## 3. 三条可操作的量化规律

### 3.1 多 Agent 的 45% 阈值与错误放大系数（本报告最重要的外部发现）

**Towards a Science of Scaling Agent Systems**（Google Research / Google DeepMind / MIT，arXiv:2512.08296v3）

实验规模：**260 组配置 × 6 个基准 × 5 种架构 × 3 个 LLM 家族**（9 个模型，Intelligence Index 42–71 作为连续自变量）。关键设计：算力预算固定（协调开销是真实成本）、prompt 跨架构一致（隔离架构效应）。

**架构对比（全部为实测）**：

| 架构 | 协调开销 | 错误放大系数 | 金融分析 | PlanCraft（顺序规划） |
|---|---:|---:|---:|---:|
| Single-Agent | 0% | **1.0×** | 34.9%（基线） | 56.8%（基线） |
| Independent | **58%（最低）** | **17.2×（最严重）** | −35% | **−70%** |
| Centralized | ~130% | **4.4×** | **+80.8%**（→63.1%） | −39% |
| Decentralized | ~341% | 2.1× | +9.2% | −28% |
| Hybrid | ~405% | 5.8× | +15.3% | −42% |

**三条可操作结论**：

1. **任务形状决定成败**。可并行拆分的任务（金融分析）Centralized 涨 80.8%；顺序规划类任务**所有 MAS 变体跌 28%–70%**。
2. **有没有集中验证节点是分水岭**。Independent 协调开销最低（58%）但错误放大最严重（17.2×）—— 它没有任何交叉验证环节。Centralized 加一个验证瓶颈把 trace 级错误放大从 17.2× 压到 4.4×，金融场景错误减少 31.4%。
3. **45% 阈值**。单/多 Agent 切换点 P_SA* = −β₄/β₁₇ = −0.040/0.236 = 0.170（标准化），去标准化后对应**原始成功率 ≈ 45%**。跨域验证：16 组模型 × benchmark 配置上命中 p < 0.001；LODO 交叉验证预测相对架构排名准确率 **94%**，Kendall τ = 0.89，CV < 0.1。

**两条补充规律**：

- **能力饱和效应（Capability-Saturation Effect）**：当单 Agent 性能已超过阈值，增加多 Agent 协调的边际收益转负。这解释了"换了更强的模型之后 multi-agent pipeline 反而不如单模型直接跑"的常见观察。
- **通信轮次超线性增长**：T = 2.72 × (n + 0.5)^1.724（R² = 0.974，指数 95% CI [1.685, 1.763]，p < 0.001）。6 个 agent ≈ 69 轮。指数 > 1 意味着固定 token 预算下，每多一个 agent，单个 agent 的推理深度都被挤压。
- **工具密集场景的极端反例**：WorkBench 调用 16 个工具时，Decentralized 协调开销 +263%、Centralized +285%、Hybrid +515%，而效果提升仅 2%–3%。

**六基准聚合的警示**：平均仅 −0.3%，但 95% 置信区间跨度达 **150 个百分点**（−58.7% ~ +77.2%）。**架构错配可以完全抵消模型升级。**

### 3.2 可靠性退化由步数驱动，不是上下文长度

| 事实 | 数字 | 级别 |
|---|---|---|
| 所有被测模型（含广泛部署的专有系统）在 **16 步内**从接近完美跌至接近零 | 10,664 条轨迹分析 | B |
| 退化由**步数**驱动，非上下文长度 | 同上 | B |
| **限制上下文窗口反而加陡衰减斜率** | logit slope **−0.69 vs −0.44** | B |
| 单步 p=0.98 的累积 | 10 步 82% / 30 步 55% / 50 步 36% / 100 步 13% | B |
| OpenAI 内部数据（Rohan Paul） | <15 分钟任务无干预成功率 86%；64–128 小时档仅约 16% | D |
| 工具执行成功率在 72 小时窗口内下降 | **14pp**（MEMTIER） | D |

**这条规律与上下文工程的主流做法直接冲突**：如果"压短上下文"会让衰减更陡，那么 token 预算裁剪与观测掩码的收益必须和步数膨胀一起评估。

同时 DUPLEX 的失败归因给出另一侧证据：**50.7% 的失败是提示遵循退化**（约束随上下文变长被稀释）——上下文变长也会出问题。

**这两条合起来是一个真实的开放问题**：上下文变长 → 约束稀释；上下文变短 → 步数膨胀、衰减变陡。本项目的 `g0`–`g4` 消融臂正好可以同时测这两个方向（token 节省 vs 步数变化），而现有报告口径只报 token 与成本。

### 3.3 工具描述质量是效应量最一致的 harness 杠杆

| 研究 | 发现 | 级别 |
|---|---|---|
| **MCP 工具描述 smell 研究**（Queen's Univ，TOSEM，arXiv:2602.14878） | 103 个 MCP server / 856 个工具：**97.1% 描述至少含一个 smell，56% 目的表述不清**。补全全部描述组件后：任务成功率中位 **+5.85pp**，partial goal completion **+15.12%**；代价是执行步数中位 **+67.46%**，且 **16.67% 情形反而退化**。消融：去掉 Examples 组件无显著损失 | A |
| **Trace-Free+**（Intuit AI Research，arXiv:2602.20426） | 候选工具扩到 150+ 时准确率退化减少 **29.23%**，query 级成功率平均 **+60.89%**；多步查询 QL 44.6（比原始描述 +11.1pt）。BFCLv2 上纯靠接口把 SOTA Gemini-3-pro-preview 抬 1.4pt。4,585 个未见工具上，原始描述在五类接口模式中任一类覆盖率 **<12%**，重写后达 **97.2%** | A |
| **SchemaShield-Lite**（arXiv:2610.23342） | 免训练校验+修复层，Qwen3.5-9B：DICE-300 **0.717→0.813**、BFCL-200 **0.580→0.805**，恢复 19/22 与 33/45 个漂移致败案例。**关键发现：候选集漂移（干扰工具混入）是主因，描述/schema 漂移影响很小** | A |
| NVIDIA NeMo Compass + Dassault LEO | 加参数位置校验层：**畸形工具调用 142→0，准确率不变，无回归**；12 小时无人值守一轮优化后整体评测分相对 **+28%**，每次运行工具调用 **−35%** | C |
| 工具数量裁剪 | 128 工具只暴露 55 个：选择准确率 **57.2%→61.9%**，每步 token **−80%** | D |

**为什么这个方向值得记住**：它是唯一在多个独立基准上给出方向一致效应量、且**完全是 harness 层、与模型无关**的方向。测量也最便宜——工具调用日志是确定性数据，不需要 LLM 判分。

---

## 4. 可离线量化的业务基准

### 4.1 候选对比

| 基准 | 场景 | 评分方式 | 确定性 | 离线 | 规模 | 许可证 / star | 复现门槛 |
|---|---|---|---|---|---|---|---|
| **τ²-bench 2.0**（Sierra） | 客服/工具对话（airline / retail / telecom + intake） | DB 终态哈希比对 + communicate 断言 | **可强制为纯确定性**（`reward_basis=["DB"]`） | 文本模式纯本地，无 Docker/GPU | 3 域 × 50 冻结任务 × 6 语言；intake 200 | MIT / 2,588★ | Python 3.12+ |
| **AppWorld** | 个人 App 自动化（9 应用 / 457 API） | 基于状态的单元测试 + 副作用检查 | 完全确定性 | **完全离线**，`pip install appworld` | 750（test_normal 168） | Apache-2.0 / 573★ | 无 Docker/网络/GPU |
| **ThinkingBox-Bench**（MS × HF） | 有状态企业业务流（零售/车险/旅行/数字银行） | 终态 DB + 副作用提取器，477/507 纯状态判分 | 完全确定性 | 本地（Linux/WSL） | 507 任务 × 20 次 | MIT/CDLA / 125★ | 需 Docker + Typesense + uv |
| DABstep（Adyen × HF） | 金融数据分析 | 精确答案比对 | 确定性 | 完全离线 | 450（95 核心） | — | 极低；只判答案，无状态/副作用 |
| Terminal-Bench 4.0/4.1 | 终端 / 运维 | 隐藏 pytest verifier | 确定性 | Docker，无外网 | 66 | — | 8h/任务超时 |
| ITBench / ITBench-AA | SRE / FinOps / CISO | 根因实体集合匹配 | 确定性 | AA 版离线快照 | 开源仅 6 SRE + 21 机制 | Apache-2.0 / 527★ | 完整版需 K8s |
| BFCL v4 | 函数调用 / 多轮 | AST 匹配 + 可执行状态校验 | 确定性 | 本地 | Agentic 665 | Apache-2.0 / 13k★ | 低 |
| GAIA / BrowseComp / DeepResearch Bench | 通用 / 深研 | 多数 quasi-exact match，部分 LLM 裁判 | 部分 | **需真实网络** | — | — | 不满足离线约束 |
| WebArena / OSWorld | 网页 / 桌面 | 功能正确性（终态） | 确定性 | 自托管 Docker 站点 | 812 / 369 | — | Playwright + Xvfb + VM，重 |
| SpreadsheetBench / OfficeBench | 办公表格 | 单元格规则比对 | 确定性 | 本地 | 912 / 321 | **无许可证** | 法务风险 |

### 4.2 选 τ²-bench 的六个理由

1. **业务真实性最高**：retail / airline / telecom 就是真实客服工单域，且**带副作用**（改单、退款、写 DB）。
2. **评分可强制为纯确定性**：DB 项是"参考轨迹在 gold 环境重放 → 目标 DB 终态 → 与预测环境按 hash 比对"，任何等价工具序列都算通过。把 `reward_basis` 设为 `["DB"]` 即可完全去掉 LLM 裁判。
3. **完全离线、零 Docker/GPU**：文本模式纯本地；用户模拟器与被测 Agent 都走 OpenAI 兼容端点，**可同时替换为本地 vLLM 或本项目的 FakeProvider / 录制回放**，实现零 API 费用的默认测试——这与 AGENTS.md §11 完全一致。
4. **原生 pass^k**：τ-bench 系列的核心指标就是可靠性一致性，而 pass^k 正是 harness 层关切（不是模型能力）。
5. **有公开的 harness 层消融基线可直接对照**（见 4.3）。
6. **MIT 许可，2,588★**，生态成熟，2026 年仍在维护（6 语言包、冻结任务集、elicitation 策略开关）。

### 4.3 τ²-bench 上已有的 harness 层消融数据（可直接作为对照组）

| 来源 | 改动 | 效果 | 代价 |
|---|---|---|---|
| IBM 外置规则记忆 | 同一模型加记忆层 | Retail pass@1 **78.1%→82.5%**；pass^4 **57.5%→67.5%** | 单会话成本 **+65%**，轮次 −0.3~0.4 |
| 字节 OpenViking 记忆层 | 同一模型加记忆层 | Retail **+6.87pp**；airline **+11.87pp** | 未披露 |

**这两组数字是本项目最重要的外部锚点**：它们证明"同一模型、只换 harness"在客服场景能产生 4–12pp 的效应量，而且**成本与效果是反向的**（记忆层提升效果但成本 +65%）。本项目若能给出"成本与效果同时改善"的方案，说服力远高于单纯的效果提升。

### 4.4 基准完整性警告（必须与分数并列报告）

| 发现 | 来源 | 级别 |
|---|---|---|
| 8 个主流基准（SWE-bench / WebArena / Terminal-Bench / OSWorld / GAIA 等）均被 100% 攻破；10 行 `conftest.py` 即可让 SWE-bench Verified 测试全过 | RDI 报告 | D |
| Terminal-Bench 2 榜单前三作弊，净化后榜首 81.8%→71.7% | Meerkat 审计 | D |
| OpenAI 2026-02-23 停用 SWE-bench Verified：审计 138 道反复失败题，59.4% 存在实质缺陷 | OpenAI + InfoQ + Epoch AI | B |
| CAR-bench 的 agent 消息未清洗直接进 judge prompt，已被提示注入攻破 | 独立 | D |
| 自主 ML 工程场景下，开源 harness 相对裸 agent 无优势 | 论文 | D |

**写报告时应把"分数是否真实/稳定"与"分数高低"并列。** 本项目已有部分基准卫生能力（gold preflight、固定分母与有效分母双口径），应继续保留。

---

## 5. 首选业务场景：带副作用的客服工单

### 5.1 为什么是它

| 维度 | 理由 |
|---|---|
| **钱已进场** | outcome pricing 进入真实合同（$0.99/resolution、$0.50/resolved）。Sierra ARR $400M 说明这不是 demo |
| **回收期短** | Bain：客服 4.1 个月，六个场景中第二快 |
| **业务指标清晰** | FCR、cost per resolution、AHT、deflection、升级率——全部可从日志直接计算 |
| **harness 敏感度极高** | 必须审批（退款/改单）、副作用强（写回 CRM）、需要审计追溯 |
| **基准可用** | τ²-bench 满足全部离线确定性约束 |
| **有外部对照** | IBM / OpenViking 的记忆层消融数据可直接引用 |
| **与项目能力互补** | 项目已有审批 Gate、副作用声明、Docker 沙箱、durable 事件日志、轨迹检视器、子 Agent——全部直接复用 |

### 5.2 核心洞察：这个场景的痛点是计量，不是能力

独立分析指出的"**幽灵解决**"（ghost resolution）：客户沉默即计为解决，风险转嫁给买方。当按 outcome 定价（$0.99/resolution）时，这个漏洞直接变成财务问题。

**而这恰好是本项目最强能力的直接变现点**：durable append-only 事件日志 + replay + fork + 轨迹检视器。把 outcome 定义从"客户沉默即解决"升级为"**可审计的解决证据链**"——每一次工具调用、每一次副作用、每一次审批决策都有稳定 `event_id`、run/turn 身份和 provenance。

这与第 6 节的架构实验是互补的两条轨道，但**架构实验是主轨道**（效应量更大、有外部锚点、可证伪）。

---

## 6. 迁移设计：五拓扑量化实验

### 6.1 目标

**把"客服场景要不要上多 Agent、上哪种拓扑"从拍脑袋变成可测量的工程决策。**

### 6.2 为什么本项目能独特地做这件事

`2512.08296` 的五种架构定义在拓扑 C 和编排策略 Ω 上。绝大多数 Agent 项目**只能实现一种拓扑**——因为编排逻辑与业务代码耦合。

本项目的架构（ports/adapters + `AgentComponents` + 显式组装 + 事务化 PluginHost）让拓扑成为**可替换组件**：

- `RestrictedSubagentFactory` 已实现受限 profile 子 Agent（`max_depth` / `max_steps` / 副作用上限 / 工具白名单）
- 子 Agent 已有共享请求预算（`TreeRequestBudget`）与工具并发度配置
- `AgentComponents` 是冻结值对象，替换编排策略不需要改 loop
- durable 事件日志让"错误放大系数"可以**从轨迹直接计算**，不需要额外埋点

**这是本项目相对外部研究的独特优势**：不是"我们也能跑多 Agent"，而是"我们能在同一套 harness 上做拓扑的受控对比"。

### 6.3 五种拓扑的实现映射

| 拓扑 | 定义 | 本项目实现方式 |
|---|---|---|
| **Single-Agent** | 无子 Agent | 现有 `coding_profile` 式组装，`tools` 不含 delegate |
| **Independent** | 并行子 Agent，结果直接汇总，**无交叉验证** | `SubagentTool` 并发派发 N 个子任务，父 Agent 只拼接结果，不校验 |
| **Centralized** | 编排器 + 子 Agent，**父节点验证** | 现有 `RestrictedSubagentFactory` + 父 Agent 在汇总前验证子 Agent 结论（可复用现有 `AssertionVerifier` 思路） |
| **Decentralized** | 平级互认，无中心验证 | 子 Agent 之间共享只读产物目录，父 Agent 不做验证 |
| **Hybrid** | 混合 | Centralized 编排 + 子 Agent 内部再并行 |

**注意 Independent 与 Centralized 的唯一差异应该是"父节点是否验证"**，其余（提示词、工具、预算、并发度）必须完全一致——否则无法归因。这一点本项目可以通过 `EvaluationVariant` 式的冻结值对象保证。

### 6.4 实验设计

**主实验：拓扑 × 任务形状的二维网格**

| 维度 | 取值 |
|---|---|
| 拓扑 | Single / Independent / Centralized / Decentralized / Hybrid（5） |
| 任务集 | τ²-bench retail 冻结任务（先取 20–30 题子集） |
| 重复 | 每题 k=5 次（pass^k 原生指标） |
| 固定 | 模型、提示词、工具集、请求预算、温度、用户模拟器 |

**测量指标（全部可从事件日志确定性计算）**：

| 指标 | 定义 | 对应论文量 |
|---|---|---|
| **trace 级错误放大系数** | 最终错误数 / 首个错误的"责任链长度"加权 | 17.2× vs 4.4× |
| **协调开销** | (多 Agent 总 token − 单 Agent 总 token) / 单 Agent 总 token | 58% / 130% / 341% / 405% |
| **通信轮次** | 子 Agent 与父 Agent 的消息往返数 | T = 2.72×(n+0.5)^1.724 |
| **pass@1 / pass^5** | τ²-bench 原生 | — |
| **业务指标** | FCR（等价于 resolved）、cost per resolution、工具副作用次数、审批触发次数 | — |
| **失败模式分布** | 工具校验错误 / 权限拒绝 / 停滞 / 副作用错误 | DUPLEX 式归因 |

**关键可证伪预测**：

> τ²-bench retail 的单 Agent 基线 pass@1 已达 78.1%（IBM 数据），**远高于 45% 阈值**。按 `2512.08296` 的规律，所有多 Agent 变体在此场景都应产生**负边际收益**，且 Independent 的错误放大系数应显著高于 Centralized。

**如果实验证实这个预测**，本项目的贡献是：**把 scaling law 从论文的 6 个基准（web browsing / financial analysis / Minecraft planning / WorkBench 等）扩展到"带副作用的客服工单"这一新域，并验证 45% 阈值在该域成立。** 这是一个真实的研究增量，不是复现。

**如果实验推翻这个预测**（比如 Centralized 在客服场景仍然涨），那同样是更有价值的发现——说明"带副作用的写操作"改变了任务形状的可分解性，需要修正阈值。

### 6.5 量化目标

| 指标 | 基线 | 目标 | 依据 |
|---|---|---|---|
| 错误放大系数 | 待测 | Independent ≫ Centralized，量级接近 17.2× vs 4.4× | 论文外部锚点 |
| 协调开销 | 待测 | 落在 58%–405% 区间内 | 论文外部锚点 |
| 45% 阈值 | 待测 | 在 retail 域成立（或给出修正值） | 论文跨域 94% 准确率 |
| pass^5 稳定性 | 待测 | 与 pass@1 的差距可量化 | τ²-bench 原生 |
| 拓扑决策准确率 | — | 给出"给定任务形状选对拓扑"的经验规则 | 论文 94% |

### 6.6 次轨道：可审计的 outcome 定义

与主轨道并行，但优先级低于主轨道。

**问题**：幽灵解决——客户沉默即计为解决。
**方案**：用 durable 事件日志定义"解决"的证据链：
- 每一次 DB 写入都有稳定 `event_id` + provenance
- 审批决策（批准/拒绝/超时）可重放
- outcome 判定从"会话结束"改为"终态 DB 哈希 + 副作用清单 + 审批记录完整"

**可量化**：把"幽灵解决率"从不可测变为可测；报告"证据链完整率"。

**为什么是次轨道**：它更接近产品/计量创新，效应量难以与外部基线对比，且需要业务方定义什么算"解决"。但它极好地展示了 durable 日志的**业务价值**而不只是技术价值。

---

## 7. 次选场景（按优先级）

### 7.1 编码场景的评审/交付链路

**外部证据**：LinearB（4800+ 组织、810 万 PR）—— AI PR 首次评审等待是人工 4.6 倍、接受率 32.7% vs 84.4%；Harvard × Jellyfish —— PR +35.7% 但评审时间 +56.1%。

**为什么排第二**：本项目已有 SWE-bench 基础设施，迁移成本最低。但"评审等待时长"和"接受率"需要真实 PR 数据，无法用现有基准量化——**除非**构造代理指标（如"patch 是否 review-ready"，DUPLEX 报告 80.2% 的补丁不 review-ready，这是一个可确定性判定的指标）。

**可做的小实验**：在现有 SWE-bench 评测上增加 `review_ready` 判定（补丁是否含临时脚本/二进制垃圾、是否通过自验证、是否含调试残留），对比 `g0`–`g4` 各臂的 review-ready 率。这是 DUPLEX 失败归因的直接迁移，且完全确定性。

### 7.2 工具描述质量优化

**外部证据**：效应量最一致的方向（+5.85pp 成功率、+60.89% query 成功率、畸形调用 142→0）。

**为什么排第三**：本项目当前只有 4–8 个工具，远低于"工具定义 >10K token 或工具数 ≥10"的启用阈值。**收益有限**。但如果接入真实 MCP server（τ²-bench 的工具集正好可以作为第一个真实多工具场景），这个方向立刻变得有价值。

**与主实验的协同**：τ²-bench retail 的工具集如果足够大，可以顺便做工具描述消融——这是同一套实验框架下的第二个维度。

### 7.3 停滞检测 + 上下文/状态双回滚

**外部证据**：DUPLEX（arXiv:2611.40186）——94.6% 局部死循环、50.7% 提示遵循退化、80.2% 补丁不 review-ready；Qwen3-Coder-480B 55.4%→65.4%、gpt-oss-120b 26.0%→38.0%；消融：去 Monitor −2.4pt、去通信机制 −2.8pt、全去跌回 56.8%；**模型越弱架构越值钱**。

**为什么排第四**：它与 3.2 的步数退化规律直接相关，但需要先建立"死循环率"基线。而且在客服场景（3–8 步短链路）死循环不是主要失败模式——**这是主实验的副产品而非独立方向**：五拓扑实验的失败模式分布会自然产出死循环率数据。

### 7.4 静默失败检测

**外部证据**（8 周生产纵向研究 + 预注册部署，方法学最严谨）：

| 指标 | 数字 |
|---|---|
| 事故数 / 表现数 / 机制数 | 22 / ≥28 / 5 |
| 由人类以用户视角发现的比例 | **~70%** |
| 同期 4,286 单测 + 827 治理检查 + 19 点 preflight | **大部分时间全绿** |
| 事前预防率 / 事后回归阻断率 | **0% / 87%** |
| 检测延迟 | **13 小时 ~ 60 天** |
| 预注册：24 个 postmortem 中观察器可见范围 | 3 个完全可见、5 个部分、**16 个结构性不可见** |
| 离线：已知模式防御率 / 误报率 / **新模式 recall** | 100%（6/6）/ 0%（0/4）/ **0%（0/4）** |
| 观察器自身在开发中产生的静默失败 | **10 起** |

**为什么排第五**：诚实边界太窄——只能退休人类的"回归扫描"，不能预测新失败（held-out recall 0/4）。适合作为"可测但不夸大"的指标，不适合当作能力提升来宣传。但它极好地展示了**方法学诚实**，这在面试中往往比漂亮数字更可信。

---

## 8. 明确不建议做的

| 方向 | 理由 |
|---|---|
| **人工审批作为亮点** | 数字几乎全部来自 Anthropic 单一厂商自报，且是安全指标而非业务收益。用户批准了 97% 的权限请求；1053 名付费测试者实验中人工审批只拦下 13.6% 危险命令，auto mode 拦下 89%。**审批粒度对吞吐的量化、权限拒绝后的降级恢复能力均无数值。** 教学项目很难产出可复现的独立数字。 |
| **重试 / 退避 / 熔断 / 模型级联** | 未找到任何 Agent 层面的严谨实测增益数据（HALO 提出五平面容错但无量化）。项目已有 retry/backoff/fallback 组合层，继续加强只能自证。 |
| **checkpoint / 恢复 / 幂等的"业务收益"** | 基本无数值。AWS 提到 agent 负载 30–70% 时间在 I/O 等待、需 durable timer/checkpointer，但无随机对照、无长期生产故障率。项目已实现这些能力，可以讲机制，但不能宣称量化收益。 |
| **GAIA / BrowseComp / DeepResearch Bench** | 依赖真实网络，违反离线约束，且部分依赖 LLM 裁判。 |
| **OSWorld / WebArena** | 需 Playwright + Xvfb + VM，复现门槛过高。 |
| **SpreadsheetBench / OfficeBench** | **无许可证**，法务风险。 |
| **多 Agent 编排的"能力扩展"** | 在成本与错误放大未量化前扩展多 Agent，等于在 45% 阈值未验证的情况下赌架构。**先量化，再扩展。** |

---

## 9. 面试叙事建议

三层递进，按面试官追问深度。

**第一层（30 秒）**：
> "2026 年 Agent 落地最大的发现是：多 Agent 不是通用增强。Google、DeepMind 和 MIT 用 260 组实验证明，架构和任务形状错配会让成功率跌 39% 到 70%——同一个技术栈，在可并行的金融分析上暴涨 80.8%，在顺序规划任务上暴跌 70%。所以我做的事是：把'要不要上多 Agent、上哪种拓扑'从拍脑袋变成可测量。"

**第二层（技术细节）**：
> "我用同一个 harness 实现了五种拓扑——单 Agent、Independent、Centralized、Decentralized、Hybrid。关键是这个 harness 的 ports/adapters 设计让拓扑是可替换组件，不是写死在编排逻辑里。绝大多数项目只能跑一种拓扑，没法做受控对比。
>
> 场景选的是带副作用的客服工单，用 τ²-bench：它的评分是数据库终态哈希比对，可以完全去掉 LLM 裁判，纯离线跑，零 API 费用，而且原生支持 pass^k。
>
> 我测的是三个确定性指标：错误放大系数、协调开销、通信轮次。全部从 durable 事件日志直接算，不需要额外埋点。"

**第三层（方法论深度）**：
> "这个实验最漂亮的地方是它可证伪。τ²-bench retail 的单 Agent 基线 pass@1 是 78.1%，远高于论文给出的 45% 阈值。所以论文预测：在这个场景所有多 Agent 变体都应该是负收益，Independent 的错误放大应该显著高于 Centralized。
>
> 如果证实，说明我把 scaling law 从论文的 6 个基准扩展到了'带副作用的写操作'这个新域。如果推翻，那更有价值——说明副作用改变了任务的可分解性，阈值需要修正。两种结果都是发现。
>
> 还有一条我想强调的：论文的聚合结果平均只有 −0.3%，但置信区间跨度 150 个百分点。这说明架构错配可以完全抵消模型升级——这也是为什么我认为 2026 年 harness 工程的重点是决策可测量，而不是能力堆砌。"

**为什么这比"我做了一个 Agent 框架"强**：
- 有独立发现（扩展 scaling law 到新域），不是跟随实现
- 可证伪——先给出预测，再验证
- 展示了对**架构可替换性**的工程判断（这是设计能力的直接证明）
- 数字全部确定性可复现，零 API 费用
- 诚实处理了负面结果的可能性

---

## 10. 参考资料

### 10.1 多 Agent 与可靠性（核心证据）

- [Towards a Science of Scaling Agent Systems (arXiv:2512.08296v3)](https://arxiv.org/pdf/2512.08296) — Google Research / DeepMind / MIT。**本报告最重要的外部证据**，已多源交叉核对
- [多智能体 Scaling 定律解读（含五架构系数表）](https://blog.lynxflow.co/posts/google-paper-reveals-more-agents-don-t-mean-better-performance-architecture)
- [多智能体到底什么时候有用（260 配置详解）](https://blog.mushroom.cv/blog/scaling-agent-systems-science-google-deepmind-mit)
- [DUPLEX (arXiv:2611.40186)](https://arxiv.org/abs/2611.40186) — 94.6% 死循环、55.4%→65.4%、完整组件消融
- [Why Do Multi-Agent LLM Systems Fail? (MAST, arXiv:2503.13657)](https://arxiv.org/abs/2503.13657) — 14 种失效模式，7 个 SOTA MAS 失败率 41%–86.7%
- [Agent 可靠性步数衰减（10,664 轨迹）](https://m.blog.csdn.net/qq_43071699/article/details/171969047) — logit slope −0.69 vs −0.44
- [METR Q4 2026 Capability Update](https://metr.org/blog/2026-11-20-q4-2026-capability-update/)

### 10.2 工具设计（ACI）

- [MCP 工具描述 smell 研究 (arXiv:2602.14878)](https://arxiv.org/html/2602.14878v1) — Queen's Univ / TOSEM，97.1% 含 smell，+5.85pp
- [Trace-Free+ (arXiv:2602.20426)](https://arxiv.org/html/2602.20426v2) — Intuit AI Research，+60.89% query 成功率
- [SchemaShield-Lite (arXiv:2610.23342)](https://arxiv.org/html/2610.23342v1) — 候选集漂移是主因
- [NVIDIA NeMo Compass: 把 Agent 失败转成测试与 harness 修复](https://developer.nvidia.cn/blog/use-nvidia-nemo-to-turn-agent-failures-into-tests-and-harness-fixes/) — 厂商自报
- [SWE-agent: Agent-Computer Interfaces (arXiv:2405.15793)](https://arxiv.org/abs/2405.15793)
- [Anthropic: Writing effective tools for AI agents](https://www.anthropic.com/engineering/writing-tools-for-agents)

### 10.3 基准

- [τ²-bench 2.0（MIT，2,588★）](https://github.com/sierra-research/tau2-bench) — [elicitation 文档](https://github.com/sierra-research/tau2-bench/blob/main/docs/elicitation.md)
- [AppWorld（Apache-2.0，573★）](https://github.com/StonyBrookNLP/appworld) — [论文 arXiv:2407.18901](https://arxiv.org/abs/2407.18901)
- [ThinkingBox-Bench](https://github.com/microsoft/thinkingbox) — [官方博客](https://huggingface.co/blog/microsoft/thinkingbox) / [论文 arXiv:2608.19741](https://arxiv.org/abs/2608.19741)
- [DABstep（Adyen × HF）](https://huggingface.co/datasets/adyen/DABstep)
- [Terminal-Bench / Harbor](https://github.com/laude-institute/harbor)
- [ITBench（Apache-2.0，527★）](https://github.com/ibm/ITBench)
- [BFCL v4](https://github.com/ShishirPatil/gorilla/tree/main/berkeley-function-call-leaderboard)
- [HF Harness Leaderboard（2026-11-05，28,849 次试验）](https://aicoder.com/zh/news/news-20261105-joel-niklaus-hf-harness-leaderboard-28849-trials-mini-swe-agent-51-4)
- [IBM: Your Agent Aced the Task. Will It Do It Again?](https://huggingface.co/blog/ibm) — AppWorld Pass^5 53.0%→69.0%
- [OpenViking 记忆层](https://github.com/volcengine/OpenViking)

### 10.4 静默失败与可观测性

- [静默失败纵向研究 (arXiv:2606.14589)](https://arxiv.org/html/2606.14589) — 8 周生产，70% 由人类发现
- [预注册部署 (arXiv:2610.05981)](https://arxiv.org/html/2610.05981v1) — 新模式 recall 0/4
- [OpenTelemetry GenAI 语义约定](https://bbs.huaweicloud.com/blogs/521196) — 截至 2026-06 仍为 Development

### 10.5 业务落地与市场

- [Sierra ARR $400M](https://cxhub.cn/items/qzfzjbhc3ci2lih3v53l7997s/original) — 含幽灵解决分析
- [Klarna 成本数字的独立质疑](https://www.guancha.cn/politics/2026_10_12_902625.shtml)
- [LinearB / Harvard×Jellyfish 编码交付链路数据](https://m.toutiao.com/article/7704852911709143590/)
- [GitHub Octoverse 2026](https://m.163.com/dy/article/LBA99IL905118ARK.html)
- [AWS DevOps Agent GA（InfoQ）](https://www.infoq.cn/article/kqX8oCFVhIJG2pXR7dix)
- [Agent Arena 工具调用与成本数据](https://aihot.virxact.com/items/qe1tn6uku8mig1tr9ahqdapea)
- [51job 高级架构师 JD（Agent Harness 能力项）](https://jobs.51job.com/hj01010217/)
- [百度 MEG Agent Harness 实习岗](https://talent.baidu.com/jobs/list)

### 10.6 本项目内部证据

- `src/pi_agent_py/application/subagents.py:121-215` — `RestrictedSubagentFactory`，`max_depth` / `max_steps` / 副作用上限
- `src/pi_agent_py/application/evaluation/d_trial.py` — 共享树预算、子 Agent 配置、并发度
- `src/pi_agent_py/runtime/components.py` — `AgentComponents` 冻结值对象（拓扑可替换的基础）
- `src/pi_agent_py/application/evaluation/ablation.py:170-207` — `EvaluationVariant` 五臂消融范式，可直接复用为拓扑消融
- `src/pi_agent_py/observability/inspection.py` — 轨迹诊断（错误放大系数与协调开销的计算基础）
- `src/pi_agent_py/tools/gates.py` — `DeclaredSideEffectGate`（副作用门控）

---

## 附录：待核实清单

| 项 | 现状 | 核实方式 |
|---|---|---|
| `2512.08296` 五架构系数 | 已多源交叉核对（标题/机构/规模/系数一致），未下载原文 | 下载 PDF 核对 Table 与 Eq.1 推导 |
| 45% 阈值的去标准化过程 | 依赖二手解读（P_SA* = 0.170 → 45%） | 核对论文 Section 4.5 原始推导 |
| τ²-bench `reward_basis=["DB"]` 是否完全去掉 LLM 裁判 | 依赖 README 与 docs/evaluation.md | 跑一次最小任务验证 |
| IBM τ² 记忆消融数据 | 二手（ic.work 引 PR #542） | 核对 PR 原文与实验配置 |
| IBM AppWorld Pass^5 53.0%→69.0% | 二手（HF blog） | 核对 blog 原文 |
| 客服场景"幽灵解决"的具体计量漏洞 | 独立分析，未见量化 | 需业务方定义 |
| Deloitte 89% / Teradata 14% / Bain 回收期 | 全部二手 | 核对原始报告 |
| 步数衰减的 logit slope −0.69 vs −0.44 | 二手（CSDN） | 核对原始论文 |
| 10,664 条轨迹的来源与模型覆盖 | 二手 | 核对原始论文 |
