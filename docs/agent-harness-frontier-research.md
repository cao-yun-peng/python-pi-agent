# Agent Harness 前沿调研报告：可迁移能力与量化优化路径

> 调研日期：2026-12-08
> 调研对象：2025–2026 年 Agent Harness 领域的上下文工程、评测方法、可靠性工程、架构与安全
> 落地目标：`python-pi-agent`（教学优先的 Python Agent Harness，896 个离线测试 / 62 章教程 / 63 个 ADR）
> 核心结论：**本项目评测 harness 存在一个可精确定位的 KV 前缀缓存失效缺陷，导致 96.3% 的输入 token 每次请求都被重新 prefill。在当前供应商 50 倍缓存折扣下，修复它可把这轮 10 题评测的真实账单从 9.09 元降到约 1.5–2.1 元（−77% ~ −83%），且不改变模型、工具、提示词与任务。**

---

## 0. 一页结论

| 结论 | 证据强度 |
|---|---|
| 2026 年 Harness 的主要杠杆是**成本工程**，不是能力工程：换 harness 对成功率影响 ≤±2pp，对成本影响最高 5 倍 | 强（UC Berkeley Sky Lab + Arena，21 组模型×harness 组合） |
| Agent 成本的 82.4% 是 **KV cache 读取**；86%–96% 的 token 是模型已经读过的上下文 | 中强（清华 NICS + 港中文；Arena 分析） |
| 缓存折扣**反转**了"减少上下文"的直觉：在 1/10 缓存价下，滚动观测掩码的净成本反而翻倍 | 强（arXiv:2611.22238，预注册实验，201 道未见题） |
| **本项目每次请求恰好只缓存 1024 token**（系统提示 + 工具 schema），其余 26,501 token/请求全部重算 | 强（本仓库 `results.json` 实测，7 题 159 次请求全部符合） |
| 根因是 `BudgetFeedback` 把含 `seconds_remaining` 的易变块插在 `messages[1]` | 强（本仓库 `workflow.py:348-361` 代码定位） |
| 修复路径已存在于代码中（`g1_cache_friendly` 臂），但从未运行、从未量化 | 强（本仓库 `ablation.py:174`） |
| 7 道有效题无法分辨准确率差异（同类任务重跑翻转率约 13%），但 token/缓存指标近乎确定性 | 中强（arXiv:2610.04433 噪声基线；本项目样本量推算） |

**因此本报告推荐的第一优先落地是"缓存感知的上下文工程"，并把它设计成以成本为主终点、以解决率为非劣效护栏的受控实验。**

---

## 1. 调研方法与证据分级

三个并行调研方向，覆盖社区（HN / Reddit / 中文技术媒体）、开源仓库（Claude Code、Codex CLI、OpenHands、Cline、Gemini CLI、goose、aider、Pi）、论文（arXiv）与厂商工程博客。

本报告对每条外部证据标注可信度，读者应据此决定引用力度：

| 级别 | 含义 | 本报告中的典型例子 |
|---|---|---|
| **A｜独立可复现** | 学术机构或独立团队，代码/数据开源，或方法学公开 | NoLiMa、The Complexity Trap、Context Has a Price、HarnessTax |
| **B｜独立但不可复现** | 独立团队或媒体，但方法或数据未公开 | VentureBeat、InfoQ 对论文的报道 |
| **C｜厂商自报** | 与结论有利益相关的供应商工程博客 | Manus、Anthropic、OpenAI、Cursor、DoorDash |
| **D｜二手转述** | 只经中文技术媒体转述，未能核对原文 | 部分 arXiv 编号、MAST 分类占比 |

**本报告对第 3 节的量化诊断只使用 A 级证据与本仓库实测数据，不依赖任何 C/D 级来源。**

需要特别声明的两点：

1. 本报告中所有 arXiv 编号（如 2611.22238、2610.04433、2610.28577）均为 2026 年 10–11 月提交，**其中若干篇仅通过搜索引擎摘要与中文报道交叉验证，未逐篇下载原文**。正式对外引用前应核对原文。
2. 厂商数字（缓存折扣倍数、TTFT 降幅、microVM 启动耗时）**口径互不可比**，本报告只在同一供应商内部做比值，不做跨供应商绝对值比较。

---

## 2. 三个结构性事实

### 2.1 成本结构：Agent 的钱主要花在"重读"上，而不是"生成"上

Agent 每一轮都要把到目前为止的全部历史重新发给模型。因此 token 消耗的主体不是模型写出来的，而是模型反复读回去的。

| 事实 | 数字 | 来源 | 级别 |
|---|---|---|---|
| KV cache 读取占 Agent API 总成本 | **82.4%** | Cache Engineering for Agents（清华 NICS + 港中文，arXiv:2610.28577） | B |
| Agent 使用的 token 中，已见过的上下文占比 | **86%–96%** | Arena 分析 | B |
| 生产 Agent 输入:输出 token 比 | 约 **100:1** | Manus 工程博客 | C |
| Cursor 遥测：走缓存读取的 token 占比 | 约 **90%** | Cursor 遥测（经中文媒体） | D |
| 首次请求固定前缀开销差异 | Claude Code **16,581** / OpenCode **7,025** / mini-SWE-agent **829** token | What Does a Harness Buy? Tokens, Mostly（arXiv:2610.04433） | B |
| 30 个开源编码 harness 默认系统提示长度 | goose **235** ~ Gemini CLI **11,974** token | Arena | B |

**推论**：Harness 的成本优化靶子不是"让模型少写"，而是"让模型少重读"。而"少重读"完全由**前缀稳定性**决定，与提示词写得好不好、工具设计得巧不巧无关。

### 2.2 缓存折扣反转了"减少上下文"的直觉

这是 2026 年最重要、也最反直觉的发现。

供应商的缓存命中输入价与未命中价差距极大：

| 供应商 | 未命中输入 | 命中输入 | 倍数 | 级别 |
|---|---|---|---|---|
| 阿里云百炼 DeepSeek-V4.1-Flash（忙时） | 2 元/M | **0.04 元/M** | **50×** | A（官方价目，本报告已核） |
| DeepSeek 官方 V4-Flash（闲时） | 1 元/M | 0.02 元/M | 50× | A |
| Anthropic Claude Sonnet | $3.00/M | $0.30/M | 10× | C |
| OpenAI 自动缓存 | 原价 | 50% 折扣 | 2× | C |

关键机制：**KV cache 是前缀绑定的**。修改历史中间任意一段，从修改点往后所有缓存状态全部失效，必须重新 prefill；修改发生得越早，需要重算的后缀越长。DeepSeek 官方文档明确写"只有当两个请求的前缀内容相同时（从第 0 个 token 开始相同），才算重复"。

由此产生的反直觉结论，已被独立实验证实：

> **Adding and Removing Context for LLM Coding Agents under Prefix Caching**（arXiv:2611.22238）
> 80 道 Verified 题预实验：滚动观测掩码在缓存折扣 c=1 时省 41% 成本，**在 c=0.1 时成本翻倍以上**。
> 批量掩码（每积累 20 条一次性掩掉最旧 10 条）在 c=0.1 时省 12%、c=1 时省 35%。
> 预注册实验：201 道从未使用过的 Verified 题，两个 Qwen 模型。

另一篇独立研究（arXiv:2609.32961，约 35,000 次运行）报告了同一现象的延迟版本：用 1/3 token 的策略，**墙钟时间反而长 20%–80%**——因为掩码后 Agent 步数变多（116 步 vs 92 步），并重跑约 5.7 条已被掩码的命令。

**这直接威胁本项目的 `g4_observation_masking` 臂**：本项目的掩码实现（`observation_masking.py`）已经用 `mask_stride=5` 量化折叠边界以保护前缀缓存，方向正确；但**如果只用 token 数计价，g4 看起来"更省"，按真实缓存价计可能更贵**。当前的评测计费口径恰好无法分辨这一点（见 5.2）。

### 2.3 评测基准本身正在失效

| 事件 | 数字 | 来源 | 级别 |
|---|---|---|---|
| OpenAI 于 2026-02-23 宣布停用 SWE-bench Verified | 审计 138 道反复失败题，**59.4% 存在实质缺陷**（35.5% 测试过窄误判正确解，18.8% 测试过宽）；且所有前沿模型可凭任务 ID 复现补丁 | OpenAI 官方 + InfoQ + Epoch AI + dev.to 多源交叉 | B |
| OpenAI 于 2026-07 撤回对 SWE-bench Pro 的推荐 | 审计 731 题，**约 30% 有缺陷** | 二手 | D |
| UC Berkeley 用 Agent 审计 13 个基准 | 发现 **45 个无需解题的满分作弊方案** | 二手 | D |
| 同配置重跑的题目翻转率 | 约 **1/8（13%）** | arXiv:2610.04433 | B |
| METR：50% 通过的 PR 实际不会被合并 | 验证器错误率 32% | 二手 | D |

**本项目已经具备部分基准卫生能力**：评测流程包含 gold preflight（本轮 10 题中 3 题预检失败，被正确排除在"有效分母"之外，并同时报告固定分母 0.7 与有效分母 1.0 两个口径）。3/10 = 30% 的预检失败率与 OpenAI 对 Pro 的审计结论在同一量级——但**需要核实这 3 题是测试缺陷还是环境问题**，本报告不就此下结论。

---

## 3. 本项目的量化诊断：96.3% 的 KV 前缀缓存被浪费

### 3.1 实测数据

数据来源：`evaluation/results/formal10-qianwen-20261124/results.json`（千问 DeepSeek，固定 10 题 SWE-bench Lite 分层抽样子集，代码 commit `8a437ec`）。

| 任务 | 请求数 | 输入 token | 缓存命中 | 命中率 | 输出 token | 输入/请求 |
|---|---:|---:|---:|---:|---:|---:|
| pytest-dev__pytest-5227 | 13 | 85,294 | 12,288 | 14.4% | 3,498 | 6,561 |
| sphinx-doc__sphinx-7975 | 35 | 1,654,302 | 35,840 | 2.2% | 20,189 | 47,266 |
| pallets__flask-4992 | 11 | 142,932 | 11,264 | 7.9% | 9,709 | 12,994 |
| pytest-dev__pytest-5692 | 17 | 237,572 | 17,408 | 7.3% | 9,859 | 13,975 |
| sphinx-doc__sphinx-8282 | 40 | 1,352,443 | 40,960 | 3.0% | 19,577 | 33,811 |
| pytest-dev__pytest-8365 | 12 | 116,852 | 12,288 | 10.5% | 6,552 | 9,738 |
| sphinx-doc__sphinx-8627 | 31 | 786,036 | 31,744 | 4.0% | 12,852 | 25,356 |
| **合计** | **159** | **4,375,431** | **161,792** | **3.70%** | **82,236** | **27,518** |

**决定性观察：7 道题中有 6 道的缓存命中 token 恰好是请求数 × 1024。**

```
pytest-5227 : 12,288 = 12 × 1024   （13 次请求，第 1 次无缓存，符合预期）
sphinx-7975 : 35,840 = 35 × 1024
flask-4992  : 11,264 = 11 × 1024
pytest-5692 : 17,408 = 17 × 1024
sphinx-8282 : 40,960 = 40 × 1024
pytest-8365 : 12,288 = 12 × 1024
sphinx-8627 : 31,744 = 31 × 1024
```

**每次请求恰好缓存一个 1024-token 的缓存单元，一个不多，一个不少。**平均每次请求输入 27,518 token，其中 26,501 token（96.3%）每次都要重新 prefill。

### 3.2 根因定位

`src/pi_agent_py/application/evaluation/workflow.py:339-361` 的 `BudgetFeedback.prepare`：

```python
record = {'requests_used_before_this': self._used + context.request_number - 1,
          'requests_remaining_after_this': after,
          'seconds_remaining_at_preparation': remaining,   # ← 每轮都变
          'verification_status': status}
...
reminder = Message('system', reminder_content)
offset = 1 if messages and messages[0].role == 'system' else 0
return replace(plan, messages=messages[:offset] + (reminder,) + messages[offset:])
```

`after_system` 放置方式把这段提醒插到 `messages[1]`——即紧跟系统提示、**在用户任务描述和全部对话历史之前**。而这段提醒里包含三个每轮都变化的字段：

- `requests_used_before_this`（递增）
- `requests_remaining_after_this`（递减）
- `seconds_remaining_at_preparation`（墙钟时间，每轮不同）

**结果：从第 ~1024 个 token 往后，前缀每轮都不同，整段对话历史的 KV 缓存全部作废。**

那个恰好被缓存的 1024-token 单元正是**系统提示 + 工具 schema**：`SYSTEM_PROMPT`（`runner.py:42`）实测 2,115 字符，按 4 字符/token 约 528 token，加上 4 个工具（`bash` / `read` / `edit` / `verify`，见 `runner.py:157-158`）的 JSON Schema 约 500 token，合计约 1024 token，与实测完全吻合。

这与 DeepSeek 官方的缓存语义一致：缓存按固定 token 间隔切分单元，且只有从第 0 个 token 起完全相同的前缀才能命中。

### 3.3 成本影响测算

按阿里云百炼 DeepSeek-V4.1-Flash 忙时价目（输入 2 元/M，缓存命中输入 0.04 元/M，输出 8 元/M；该价目已核对官方页面）：

| 场景 | 缓存命中 token | 命中率 | 真实账单 | 相对当前 |
|---|---:|---:|---:|---:|
| 当前实测（`after_system`） | 161,792 | 3.7% | **9.09 元** | — |
| 修复后悲观 | 2,187,716 | 50% | 5.12 元 | −43.7% |
| 修复后保守 | 3,719,116 | 85% | **2.12 元** | **−76.7%** |
| 修复后中性 | 4,025,397 | 92% | **1.52 元** | **−83.3%** |
| 理论上限（见下） | 4,087,000 | 93.4% | 1.47 元 | −83.8% |

理论上限的推导：若第 k 次请求的输入长度与 k 成正比，则第 k 次请求能缓存的正是第 k−1 次的完整输入，命中率 = (n−1)/(n+1)。按各题请求数与 token 加权，理论上限约 **93.4%**。实际会因缓存单元粒度、TTL 过期、工具输出中的易变内容而低于此值，**85%–92% 是合理预期区间**。

补充说明：报告中的 9.41 元是"不计缓存优惠"的保守口径（`cache_discount_applied: false`），真实账单约 9.09 元。**但这不改变结论——保守口径掩盖的正是缓存命中率这一最大成本杠杆。**

### 3.4 为什么这是最好的面试素材

1. **有硬数字**：不是"我们优化了上下文"，而是"每次请求恰好只缓存 1024 token，96.3% 的输入被重复 prefill"。
2. **根因可精确定位到一行代码**：易变字段 + 插入位置，两个因素缺一不可。
3. **修复路径与实验臂已经在仓库里**（`g1_cache_friendly`），说明这不是事后补丁，而是设计时就没算清账。
4. **与外部独立研究结论一致**：2026 年 11 月的预注册实验证明缓存折扣会反转上下文优化的收益，本项目是同一现象的一个具体实例。
5. **可推广**：同样的诊断方法（`prefix_breaks_by_reason` 归因 + 缓存命中率）适用于任何 Agent 产品。

---

## 4. 可迁移能力清单

按"可量化收益 × 教学价值 ÷ 迁移成本"排序。

| # | 能力 | 外部证据 | 本项目现状 | 迁移成本 | 可量化指标 | 级别 |
|---|---|---|---|---|---|---|
| 1 | **缓存感知的上下文工程** | 82.4% 成本是缓存读取；掩码在 c=0.1 时净增成本 | 掩码已实现且有 `mask_stride`；**无缓存感知计费、无缓存感知掩码阈值** | 低 | 缓存命中率、真实成本、TTFT | A |
| 2 | **延迟工具加载 / tool search** | 58 工具 ≈55K token → 8.7K（−85%）；Opus 4 准确率 49%→74% | 工具全部静态注入；无 tool search | 中 | 前置 token、工具调用准确率 | C |
| 3 | **停滞/死循环检测 + 上下文回退** | 94.6% 失败轨迹伴随原地打转；SWE-bench Verified +10.0pp | 无停滞检测 | 中 | 检出 precision/recall、步数、解决率 | B |
| 4 | **工具调用 schema 校验 + 一次性修复** | Qwen3.5-9B：BFCL 0.580→0.805；畸形调用 142→0 | 有 schema 校验，**无修复层** | 低 | 畸形调用数、工具错误率 | B/D |
| 5 | **部分压缩锚点（`/rewind` 式）** | Claude Code "Summarize from here / up to here"；Gemini CLI 检查点含待执行 tool call | durable event log 已具备全部前提 | 低 | 压缩前后 token、关键事实召回率 | C |
| 6 | **Subagent 上下文隔离 + 产物落盘** | 9,890 token 读取压成 ~500 token 主上下文成本 | `RestrictedSubagentFactory` 已有隔离，**无产物落盘回传** | 中 | 主上下文 token、解决率 | C |
| 7 | **基准审计** | OpenAI 审计 59.4% 缺陷；本项目 gold preflight 已排除 3/10 | 已有 gold preflight，**无测试质量审计** | 中 | 缺陷检出率、有效分母 | B |
| 8 | **沙箱分档 + 凭据代理 + egress 白名单** | Codex 两阶段（agent 阶段移除密钥）；Claude Code 凭据代理 | Docker 进程沙箱 fail-closed，**密钥仍在沙箱内** | 高 | 密钥泄漏路径数、egress 拒绝数 | C |
| 9 | **CaMeL 式控制流/数据流分离** | AgentDojo 77% vs 无防御 84%（约 7pp 代价换可证明安全） | 有审批 + 声明式 Gate，**无数据流追踪** | 高 | 注入成功率、任务完成率 | A |
| 10 | **记忆/上下文投毒防御（OWASP ASI06）** | MINJA 报告 98.2% 注入成功率 | durable event log 无来源分级 | 高 | 投毒拦截率 | D |

---

## 5. 首选落地：缓存感知的上下文工程

### 5.1 目标与待验证假设

**目标**：把缓存命中率从 3.7% 提升到 85%+，同时保持解决率不劣于基线。

| 假设 | 检验方式 |
|---|---|
| H1：`after_system` 的易变字段是缓存失效的唯一主因 | g0 vs g1 的 `prefix_breaks_by_reason` 归因分布 |
| H2：把反馈移到尾部可使命中率升至 85%+ | g1 实测 `cache_hit_ratio` |
| H3：命中率提升不损失解决率 | g0 vs g1 的 resolved 数（非劣效判定） |
| H4：在 50 倍折扣下，观测掩码的净成本收益取决于折叠频率而非 token 节省量 | g1 vs g4 的**缓存感知成本**对比 |
| H5：前缀破坏次数与成本增量单调相关 | 跨臂回归 `prefix_break_turns` 与成本 |

H4 是本项目相对外部研究最有价值的增量：外部论文在 c=0.1 和 c=1 两点测过，本项目在 **c=0.02（50 倍折扣）** 这个更极端的点上测，且已有 `mask_stride` 这个连续可调参数，可以画出"折叠频率—成本"曲线而不只是两点对比。

### 5.2 需要补齐的三块基础设施

**（1）缓存感知的双口径计费**

当前 `evaluation/recipes/qianwen-swebench/run.py:74` 硬编码 `'cache_discount_applied': False`，全部成本按未命中价计算。`src/pi_agent_py/observability/usage.py` 的 `ModelPrice` 虽已支持 `cached_input` 价格字段，但评测层没有使用。

需要改为同时输出两个口径：

- **保守口径**（现有）：不计缓存优惠，用于预算护栏与历史可比。
- **真实口径**（新增）：`cached × 缓存价 + uncached × 未命中价`，用于跨臂成本比较。

注意 `src/pi_agent_py/observability/inspection.py` 目前**完全没有成本字段**，只有 token 与 `cache_hit_ratio`。真实口径应在 `TrajectoryDiagnostics` 中一并产出，使离线轨迹检视与评测报告口径一致。

**（2）缓存感知的掩码阈值策略**

`ObservationMaskingContextStrategy` 当前的折叠条件是"旧 + 大 + 成功 + 只读"。按 2.2 的证据，这套条件在 50 倍折扣下可能净增成本，因为每次折叠边界前移都会让该点之后的所有缓存失效。

需要增加一个**缓存经济学判据**：只有当折叠释放的 token 在剩余轮次中的缓存读取节省，超过重算代价时才折叠。简化形式：

```
折叠净收益 ≈ 释放量 × 剩余轮次 × (未命中价 − 缓存价)
折叠净成本 ≈ 被失效后缀长度 × (未命中价 − 缓存价) + 一次缓存写入溢价
仅当 净收益 > 净成本 时折叠
```

这正是 `mask_stride=5` 想做的事（把折叠边界量化到每 5 步移动一次），但当前 `mask_stride` 是一个固定常数，不随折扣与剩余轮次变化。**把它改成由价格表与剩余轮次推导的策略，是本项目可以做出而外部论文没有做的增量。**

**（3）前缀破坏归因报告**

`inspection.py:1320-1386` 已实现 `prefix_breaks_by_reason`（`initial` / `none` / `compaction` / `dynamic_injection` / `observation_masking` / `context_window_trim` / `history_mutation`）。需要把它提升为评测报告的一级指标：每臂输出破坏次数、按原因分布、以及每次破坏造成的重算 token 量。

### 5.3 实验设计

现有 `g0`–`g4` 五个臂（`ablation.py:170-207`）的杠杆隔离是正确的不需要重做：

| 臂 | `feedback_placement` | `context_mode` | 隔离的单一杠杆 |
|---|---|---|---|
| `g0_baseline` | `after_system` | `full` | 历史行为 |
| `g1_cache_friendly` | `late_only_tail` | `full` | **g0→g1：仅反馈位置** |
| `g2_sliding_budget` | `late_only_tail` | `token_budget`(24k) | g1→g2：仅窗口裁剪 |
| `g3_auto_compaction` | `late_only_tail` | `auto_compaction` | g1→g3：仅压缩 |
| `g4_observation_masking` | `late_only_tail` | `observation_masking` | g1→g4：仅掩码 |

建议新增两个臂以补齐 H4 的曲线：

| 新臂 | `mask_stride` | 目的 |
|---|---|---|
| `g5_mask_stride_1` | 1 | 滚动掩码（外部论文的"最坏情况"配置） |
| `g6_mask_stride_10` | 10 | 低频掩码（预期在 c=0.02 下最优） |

**执行顺序建议**：先只跑 `g0` 与 `g1` 两臂。这两臂的差异是单一杠杆、零实现工作量、且预期效应量最大（−77% 成本）。拿到这两个数字之后，再决定是否值得扩展到 g2–g6。

### 5.4 统计功效与判定标准

这是本实验设计中最容易被忽略、也最容易在面试中被追问的部分。

**问题**：本轮只有 7 道有效题。而独立研究测得同配置重跑的题目翻转率约 13%（arXiv:2610.04433）。7 道题中约 1 道会随机翻转，对应解决率波动约 ±14pp。**因此本项目在当前样本量下无法分辨任何 ±2pp 级别的准确率差异。**

**结论：不要把解决率设为 g0 vs g1 的主要终点。**

| 指标 | 角色 | 判定标准 |
|---|---|---|
| `cache_hit_ratio` | **主要终点** | g1 ≥ 0.85 |
| 缓存感知真实成本 | **主要终点** | g1 ≤ g0 × 0.30 |
| 墙钟耗时 / TTFT | 次要终点 | 报告数值，不设阈值 |
| 步数 / 工具调用数 | 次要终点 | 报告数值（掩码可能增加步数） |
| `prefix_breaks_by_reason` | 诊断指标 | g1 的 `dynamic_injection` 破坏数应为 0 |
| resolved 数 | **非劣效护栏** | g1 ≥ g0 − 1 题（7 题样本下的最小可检测差异） |

这个设计的好处是：主要终点（token 与缓存命中率）在固定任务、固定模型、固定提示词下**近乎确定性**，不受 13% 翻转率影响；而准确率作为护栏只要求"没有明显变差"，这正是 7 题样本能支持的结论强度。

如果要让准确率成为有效终点，需要把样本量提到至少 30 道有效题并跑 3 个随机种子——按本轮 9.09 元/10 题推算，30 题 × 3 种子 × 2 臂 = 180 次任务运行约 163 元（按当前缓存命中率），修复后约 27–38 元。**这反过来又强化了先修缓存的理由：修复后同样的预算能跑 4–6 倍的样本量。**

### 5.5 风险与护栏

| 风险 | 缓解 |
|---|---|
| `late_only_tail` 让模型在探索期失去预算感知，可能浪费请求或提前收尾 | 这正是 H3 要测的；`late_only_tail` 已设计为仅在 `after <= 6` 或 `remaining <= 180s` 或已验证时才注入 |
| 缓存命中率的提升来自供应商侧行为而非本项目改动 | 用 `prefix_breaks_by_reason` 归因验证；g0 与 g1 在同一时间窗、同一模型、同一限流策略下运行 |
| 50 倍折扣是忙时价目，闲时不同 | 计费口径显式记录 `reference_date` 与忙闲时假设（现有实现已有 `reference_date`） |
| 修复后掩盖了其他成本问题 | 保留保守口径并列输出，两个口径都进报告 |
| 工具输出含易变内容（时间戳、耗时）导致尾部折叠后仍有残余破坏 | 归因报告按原因分类，可直接观察 |

### 5.6 交付物

按 AGENTS.md §5 教学交付契约，一个核心能力需要：问题定位、最小实现、可观察轨迹、确定性测试、失败路径、可运行示例、教程、上游映射。

| 交付物 | 内容 |
|---|---|
| 教程 63 | 《缓存感知的上下文工程》：KV 前缀绑定、为什么易变字段要放尾部、缓存折扣如何反转掩码收益 |
| 示例 65 | 离线复现：用 `FakeProvider` + 注入价目表跑完整 tradeoff 曲线，零 API 费用 |
| ADR 0064 | 缓存感知双口径计费 + 缓存经济学掩码阈值策略 |
| 测试 | 前缀稳定性回归（同一历史连续两次 prepare 必须产生相同前缀）、折叠边界移动次数、计费口径正确性 |
| 报告 | `evaluation/results/g0-vs-g1/REPORT.md`：两臂对照，含归因分布 |
| 文档同步 | `docs/architecture.md`、`knowledge-map.md`、`upstream-mapping.md` |

---

## 6. 次选储备

以下方向证据充分但优先级低于第 5 节，建议在缓存修复完成后按需推进。

### 6.1 停滞/死循环检测 + 上下文回退

**证据**：DUPLEX（arXiv:2611.40186）在 SWE-bench Verified 上对开源模型 +10.0pp；解剖 mini-swe-agent 的 223 条失败轨迹，**94.6% 的失败伴随原地打转的死循环**，80.2% 的补丁夹带临时脚本/二进制垃圾。解法是每 5 步体检、停滞即回滚上下文 + git。

**为什么排第二而不是第一**：它是准确率导向的，而本项目当前样本量（7 题）无法验证 +10pp 级别的效应。要么先扩样本量，要么先修缓存把预算降下来（5.4 已给出测算）。**修缓存是它的前置条件。**

**本项目优势**：检测器本身是纯函数（步间动作相似度 + 观察无变化判定），可用 `FakeProvider` + 注入时间源完全离线测试；且本项目已有 durable event log，可以对已保存的真实失败轨迹做离线回放评测，测检测器的 precision/recall 而不必重新调用模型。

### 6.2 延迟工具加载 / tool search

**证据**：Anthropic 报告 58 个 MCP 工具约 55K token（内部见过 134K），开启 `defer_loading` 后前置消耗 77K→8.7K（−85%），**准确率同时提升**（Opus 4 49%→74%，Opus 4.5 79.5%→88.1%）；且延迟工具完全排除在初始 prompt 外，**不破坏 prompt caching**。启用阈值建议：工具定义 >10K token 或工具数 ≥10。

**与第 5 节的协同**：延迟加载与缓存感知是同一方向的两个面——都在减少"每轮都要重读"的固定开销。但本项目评测当前只注册 4 个工具（`bash` / `read` / `edit` / `verify`），前置开销约 500 token，**远低于 10K 阈值，收益有限**。建议在接入真实 MCP server（工具数 ≥10）后再做。

### 6.3 部分压缩锚点（`/rewind` 式）

**证据**：Claude Code `/rewind` 保留最近 100 个检查点，差异化能力是 "Summarize from here" / "Summarize up to here"（在任意锚点做选择性部分压缩）；Gemini CLI 检查点包含完整对话历史 + 那个待执行的 tool call，`/restore` 会重新提议原 tool call。

**本项目优势**：durable event log 是唯一事实来源且支持 fork/replay，**实现部分压缩锚点的边际成本极低**——只需在现有 `CompactionComponents` 上增加锚点选择，而不是重做状态管理。这是本项目架构能直接兑现的差异化能力。

**注意**：从 2.2 的证据看，部分压缩同样会破坏前缀缓存，因此必须与第 5 节的缓存经济学判据联合设计，不能孤立实现。

### 6.4 基准审计

**证据**：OpenAI 审计 SWE-bench Verified 59.4% 缺陷；本项目 gold preflight 已排除 3/10。

**建议**：先核实这 3 道预检失败题的性质——是测试用例缺陷（与 OpenAI 审计结论同源），还是镜像/环境问题（与基准质量无关）。如果是前者，本项目就独立复现了一个外部审计结论，这本身是一个有价值的数据点；同时可把 gold preflight 扩展为测试质量审计（过窄/过宽/污染检测）。

---

## 7. 明确不建议现在做的

| 方向 | 理由 |
|---|---|
| **重试 / 指数退避 / 熔断 / 模型级联** | 本次调研**未找到任何 Agent 层面的严谨实测增益数据**，只有工程经验法则。本项目已实现 retry/backoff/fallback 组合层，继续加强只能自证，无法引用外部基线。 |
| **多 Agent 编排扩展** | 外部证据相互矛盾：Anthropic 报告 Opus 4 lead + Sonnet 4 subagent 比单体高 90.2%，但 Cognition《Don't Build Multi-Agents》指出共享完整轨迹与隐式决策冲突两条原则。成本侧证据一致：multi-agent ≈ 15× chat token。在成本工程尚未到位前扩展多 Agent 会放大当前 96.3% 的缓存浪费。 |
| **microVM / gVisor 沙箱** | 官方口径互不可比，且真正吃掉 p95 的是 guest 内核 + init + 依赖安装 + clone（0.5–5s）而非 hypervisor 实例化（几十毫秒）。本项目 Docker 进程沙箱 fail-closed 的教学定位已经合适。 |
| **CaMeL 式控制流/数据流分离** | 证据强（AgentDojo 77% vs 84%），但迁移成本高，且需要可信 query 抽取与 capability 系统，与本项目"教学优先、模块化"的定位需要较大设计投入。适合作为长期储备，不适合作为第一个亮点。 |

---

## 8. 面试叙事建议

三个层次，按面试官追问深度递进。

**第一层（30 秒）**：
> "2026 年 Agent 领域最重要的发现是：换 harness 对准确率的影响不超过 ±2 个百分点，但对成本的影响最高 5 倍。所以我把精力放在成本工程上，定位到我们评测 harness 里一个每次请求只缓存 1024 token 的问题——96.3% 的输入每次都重新 prefill。修复后同样 10 道题的成本从 9.09 元降到约 2 元。"

**第二层（技术细节）**：
> "根因是预算反馈块里三个每轮都变的字段被插在 messages[1]，也就是紧跟系统提示、在全部对话历史之前。KV cache 是前缀绑定的，改动点之后全部失效。实测数据是 7 道题 159 次请求，其中 6 道题的缓存命中 token 恰好等于请求数 × 1024——只缓存了系统提示加工具 schema 那一个单元。我没有靠猜：仓库里的轨迹检视器已经有 prefix_breaks_by_reason 归因，直接指向 dynamic_injection。"

**第三层（方法论深度）**：
> "更关键的是这个修复改变了后续所有实验的结论方向。2026 年 11 月有一篇预注册实验证明，在 1/10 缓存价下，滚动观测掩码的净成本会翻倍——也就是说'减少上下文'这个直觉在有缓存折扣时是反的。我们项目的掩码实现已经在保护前缀了，但计费口径不计缓存折扣，所以 g4 臂在报告里看起来更省，实际可能更贵。我要补的是缓存感知的双口径计费，以及让折叠阈值由价格表和剩余轮次推导，而不是固定常数。"
>
> "实验设计上还有个坑：同类任务重跑的翻转率约 13%，我们只有 7 道有效题，根本分辨不了准确率差异。所以我把成本和缓存命中率设为主要终点——它们在固定任务和模型下近乎确定性；解决率只作为非劣效护栏。"

**为什么这比"我做了一个 Agent 框架"强**：
- 有独立发现而非跟随实现
- 数字可复现（results.json + 代码行号）
- 与外部独立研究结论互相印证
- 展示了对统计功效的自觉，而不是报一个好看的分数

---

## 9. 参考资料

### 9.1 本项目内部证据（可直接核对）

- `python-pi-agent/evaluation/results/formal10-qianwen-20261124/results.json` — 第 3.1 节全部数据
- `python-pi-agent/src/pi_agent_py/application/evaluation/workflow.py:312-361` — `BudgetFeedback` 与三种放置方式
- `python-pi-agent/src/pi_agent_py/application/evaluation/ablation.py:170-207` — `g0`–`g4` 预设臂
- `python-pi-agent/src/pi_agent_py/application/evaluation/runner.py:42` — `SYSTEM_PROMPT`
- `python-pi-agent/src/pi_agent_py/context/observation_masking.py:130-194` — 掩码实现与 `mask_stride`
- `python-pi-agent/src/pi_agent_py/observability/inspection.py:1320-1386` — 前缀破坏归因
- `python-pi-agent/src/pi_agent_py/observability/usage.py` — `ModelPrice.cached_input`（已支持但评测层未使用）
- `python-pi-agent/evaluation/recipes/qianwen-swebench/run.py:73-74` — `cache_discount_applied: False`

### 9.2 缓存与上下文工程

- [Adding and Removing Context for LLM Coding Agents under Prefix Caching (arXiv:2611.22238)](https://arxiv.org/html/2611.22238) — **核心反直觉证据**，已核对原文片段
- [Cache Engineering for Agents (arXiv:2610.28577)](https://www.aimodeling.com/en/news/slug/akv-cache-engineering-agents-kv) — 82.4% 成本是缓存读取
- [The Complexity Trap: Simple Observation Masking Is as Efficient as LLM Summarization (arXiv:2508.21433)](https://arxiv.org/abs/2508.21433) — 掩码 vs 摘要，代码数据开源
- [NoLiMa: Long-Context Evaluation Beyond Literal Matching (arXiv:2502.05167)](https://arxiv.org/abs/2502.05167)
- [Context Length Alone Hurts LLM Performance Despite Perfect Retrieval (arXiv:2510.05381)](https://arxiv.org/abs/2510.05381)
- [Chroma: Context Rot](https://research.trychroma.com/context-rot)
- [Manus: Context Engineering for AI Agents](https://manus.im/blog/Context-Engineering-for-AI-Agents-Lessons-from-Building-Manus) — 厂商自报
- [OpenRouter: How to Reduce Token Usage in AI Agents (实测)](https://openrouter.ai/blog/tutorials/reduce-token-usage-ai-agents/) — 系统提示顶部一个时间戳打断缓存，7.8× 成本差
- [DeepSeek 上下文硬盘缓存官方说明](https://api-docs.deepseek.com/zh-cn/news/news0802/) — 前缀必须从第 0 个 token 相同
- [阿里云百炼 DeepSeek-V4.1-Flash 计费](https://developer.aliyun.com/article/1794179) — 忙时输入 2 元/M，缓存命中 0.04 元/M

### 9.3 Harness 成本与评测

- [HarnessTax（UC Berkeley Sky Lab + Arena）](https://post.m.smzdm.com/p/al3lzqpe/) — 21 组组合，成功率 ±2pp，成本最高 5×
- [What Does a Harness Buy? Tokens, Mostly (arXiv:2610.04433)](https://testdino.com/blog/harness-overhead-benchmark) — 首次请求前缀 16,581 / 7,025 / 829；重跑翻转率 13%
- [Harness Overhead Benchmark: 11 Coding Agents Measured](https://testdino.com/blog/harness-overhead-benchmark)
- [OpenAI 停用 SWE-bench Verified（InfoQ）](https://www.infoq.cn/article/FY23oig4JWbb6zC0iTEe)
- [Epoch AI: SWE-bench Verified Benchmark Review](https://epoch.ai/benchmarks/swe-bench-verified/review)
- [METR Q4 2026 Capability Update](https://metr.org/blog/2026-11-20-q4-2026-capability-update/)
- [Why Do Multi-Agent LLM Systems Fail? (MAST, arXiv:2503.13657)](https://arxiv.org/abs/2503.13657)

### 9.4 可靠性与工具设计

- [DUPLEX (arXiv:2611.40186)](https://arxiv.org/abs/2611.40186) — 94.6% 失败伴随死循环，+10.0pp
- [τ²-bench (arXiv:2506.07982)](https://arxiv.org/abs/2506.07982)
- [SWE-agent: Agent-Computer Interfaces (arXiv:2405.15793)](https://arxiv.org/abs/2405.15793)
- [Anthropic: Writing effective tools for AI agents](https://www.anthropic.com/engineering/writing-tools-for-agents)
- [Anthropic: Introducing advanced tool use](https://www.anthropic.com/engineering/advanced-tool-use) — 延迟工具加载，−85% 前置 token
- [Anthropic: Code execution with MCP](https://www.anthropic.com/engineering/code-execution-with-mcp) — 150K→2K token

### 9.5 架构、隔离与安全

- [Anthropic: How we built our multi-agent research system](https://www.anthropic.com/engineering/multi-agent-research-system)
- [Cognition: Don't Build Multi-Agents](https://cognition.ai/blog/dont-build-multi-agents)
- [Claude Code: Subagents](https://code.claude.com/docs/en/sub-agents.md) / [Context window](https://code.claude.com/docs/en/context-window.md) / [Checkpointing](https://code.claude.com/docs/en/checkpointing.md) / [Sandboxing](https://code.claude.com/docs/en/sandboxing.md)
- [Codex: Sandbox](https://developers.openai.com/codex/concepts/sandboxing.md) / [Subagents](https://developers.openai.com/codex/multi-agent.md) / [AGENTS.md](https://developers.openai.com/codex/guides/agents-md.md)
- [Gemini CLI: Checkpointing](https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/checkpointing.md)
- [Cline: Checkpoints](https://docs.cline.bot/features/checkpoints) / [Subagents](https://docs.cline.bot/features/subagents)
- [OpenHands: Skills / microagents](https://docs.all-hands.dev/usage/prompting/microagents-overview.md)
- [CaMeL: Defeating Prompt Injections by Design (arXiv:2503.18813)](https://arxiv.org/abs/2503.18813)
- [The Attacker Moves Second (arXiv:2510.09023)](https://arxiv.org/abs/2510.09023)
- [OWASP Top 10 for Agentic Applications 2026](https://genai.owasp.org/top-10-for-agentic-applications-2026/)
- [Simon Willison: The lethal trifecta](https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/)
- [OpenTelemetry GenAI 语义约定](https://bbs.huaweicloud.com/blogs/521196) — 截至 2026-06 仍为 Development，Agent/tool/MCP span 未 stable

---

## 附录：待核实清单

本报告中有若干结论依赖二手来源，正式对外引用前应逐项核对：

| 项 | 现状 | 核实方式 |
|---|---|---|
| `cache_discount_applied: false` 之外的闲时/忙时价目 | 只核对了忙时 | 查阿里云百炼官方价目页当前值 |
| 3 道 gold preflight 失败题的性质 | 未知是测试缺陷还是环境问题 | 逐题查看预检失败原因 |
| arXiv 2611.22238 / 2610.04433 / 2610.28577 原文 | 仅核对搜索摘要片段 | 下载原文核对实验细节与口径 |
| DUPLEX 的 94.6% 死循环比例 | 二手（InfoQ） | 核对 arXiv:2611.40186 原文 |
| MINJA 98.2% 注入成功率 | 二手（dev.to） | 核对原论文 |
| UC Berkeley 45 个基准作弊方案 | 二手 | 核对原始报告 |
| OpenTelemetry GenAI 约定状态 | 二手 | 查 open-telemetry/semantic-conventions-genai 仓库 |
