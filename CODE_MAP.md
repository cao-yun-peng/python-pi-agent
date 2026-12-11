# CODE_MAP · 10 分钟读懂整个代码仓库

仓库包含核心底座、67 章教学材料和可选扩展。**不要按字母顺序翻目录**——按下面的主线顺序读，10 分钟就能掌握全部核心设计。

---

## 一、如果你只有 10 分钟，只看这 8 个文件

| 顺序 | 模块 | 文件路径 | 一句话看懂它在干嘛 |
|---:|---|---|---|
| 1 | 公开出口 | [`python-pi-agent/src/pi_agent_py/api.py`](python-pi-agent/src/pi_agent_py/api.py) | 外部业务唯一允许导入的稳定 API 边界 |
| 2 | 核心契约 | [`python-pi-agent/src/pi_agent_py/ports.py`](python-pi-agent/src/pi_agent_py/ports.py) | 模型、工具、存储、审批、沙箱、上下文的抽象协议 |
| 3 | 极简主循环 | [`python-pi-agent/src/pi_agent_py/runtime/loop.py`](python-pi-agent/src/pi_agent_py/runtime/loop.py) | 流式消费 → 工具调度 → 事件落盘 → settled |
| 4 | 权限与门禁 | [`python-pi-agent/src/pi_agent_py/tools/policy/gates.py`](python-pi-agent/src/pi_agent_py/tools/policy/gates.py) | 运行时 `DeclaredSideEffectGate` 强制锁死只读/白名单 |
| 5 | 效率：PTC 批量读 | [`python-pi-agent/src/pi_agent_py/tools/ptc.py`](python-pi-agent/src/pi_agent_py/tools/ptc.py) | 受限只读 Python 批量脚本工具，压缩多轮文件读取 |
| 6 | 效率：缓存经济学 | [`python-pi-agent/src/pi_agent_py/context/observation_masking.py`](python-pi-agent/src/pi_agent_py/context/observation_masking.py) | 基于缓存折扣比与剩余步数的动态掩码策略 |
| 7 | 监督：独立质检与子 Agent | [`python-pi-agent/src/pi_agent_py/application/supervision/`](python-pi-agent/src/pi_agent_py/application/supervision/) | 新鲜上下文 Default-FAIL 质检 + 产物落盘式 Subagent |
| 8 | 监督：死循环熔断 | [`python-pi-agent/src/pi_agent_py/observability/stall_detection.py`](python-pi-agent/src/pi_agent_py/observability/stall_detection.py) | 基于 Durable Log 的离线停滞检测 + 会话级熔断 Hook |

---

## 二、核心源码目录结构（`python-pi-agent/src/pi_agent_py/`）

```text
pi_agent_py/
├── api.py                        # [必看] 稳定公开 SDK 出口
├── domain.py / errors.py         # [核心] 纯领域对象与错误分类（零 I/O 依赖）
├── ports.py                      # [核心] 所有可替换能力的抽象 Protocol
│
├── runtime/                      # [核心] Agent Loop、会话管理、工具调度、Middleware
├── context/                      # [效率] 缓存经济学动态掩码、状态感知分段压缩
├── observability/                # [观测] 事件脱敏隔离、用量双口径计费、死循环检测
│
├── tools/                        # [工具] 工具定义、执行与治理
│   ├── policy/                   #   审批策略、DeclaredSideEffectGate、Schema 校验
│   ├── ptc.py                    #   受限只读批量脚本工具 (PTC)
│   ├── workspace/                #   6 个工作区文件读写/检索工具
│   └── mcp/                      #   [可选扩展] MCP stdio / HTTP 协议适配
│
├── application/                  # [组装] 显式装配与高级编排
│   ├── supervision/              #   独立只读质检 (verification.py) + 产物落盘 Subagent
│   ├── evaluation/               #   离线评测、SWE-bench 编排与消融对比
│   ├── capabilities/             #   Docker Bash / MCP 能力装配
│   └── builder.py / profiles.py  #   AgentRuntimeBuilder 与场景 Profile
│
├── providers/                    # [适配] DeepSeek / Qwen / Kimi / GLM / Responses
├── storage/                      # [存储] 内存 / JSONL / [可选] PostgreSQL & Redis
└── cli/                          # [入口] `pi-agent-py` 文本交互与离线轨迹检视 CLI
```

---

## 三、跨域评测与架构守卫

| 目录 / 文件 | 用途 |
|---|---|
| [`python-pi-agent/evaluation/domains/tau2_retail/`](python-pi-agent/evaluation/domains/tau2_retail/README.md) | 零售售后跨域接入（自建 20 题 + 官方 Sierra 114 题），严格只依赖 `pi_agent_py.api` |
| [`python-pi-agent/evaluation/recipes/qianwen-swebench/`](python-pi-agent/evaluation/recipes/qianwen-swebench/README.md) | 编码 SWE-bench 消融实验配方 |
| [`python-pi-agent/tests/test_architecture.py`](python-pi-agent/tests/test_architecture.py) | AST 静态架构守卫，防止跨层反向依赖 |
| [`python-pi-agent/tests/test_tau2_domain_adapter.py`](python-pi-agent/tests/test_tau2_domain_adapter.py) | 零售跨域适配器回归测试 + API-only 静态守卫 |
