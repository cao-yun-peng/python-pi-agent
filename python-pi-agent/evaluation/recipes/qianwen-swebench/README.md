# 千问 DeepSeek 固定题集测评配方

完整上手、软件分工、命令、判分依据和故障案例见[第 59 章操作手册](../../../tutorials/59-swebench-operations.md)。从仓库根目录运行，不在这个源文件目录直接执行 `run.py`。

| 文件 | 作用 | 是否调用模型 |
|---|---|---|
| instances.json | 2026-11-24 固定子集的有序题目 ID | 否 |
| prepare.py | 读取固定 HF 版本，拒绝离线缓存回退到其他 revision | 否 |
| provider.example.yaml | 公开平台参数，密钥只通过环境变量引用 | 否 |
| policy.example.json | 请求、期限和验证策略 | 否 |
| freeze.py | 将所选题集和源码快照放入新实验目录 | 否 |
| run.py --self-check | FakeProvider 验证费用和停止护栏 | 否 |
| run.py | gold 预检、费用计量、正式 Runtime、官方评分 | **是，预检通过后调用** |
| image_transport.py | 官方 registry、分块、hash、OCI 与 Docker load | 否 |
| report.py | 读取保存的数据，生成 REPORT.txt/analysis.json | 否 |
| diagnose_preflight.py | 汇总已有 gold 失败日志 | 否 |

`freeze.py` 只接受仓库 `.tmp/evaluation/experiments/新名称` 作为输出，拒绝覆盖。按手册固定 UTF-8 和源码快照 PYTHONPATH 后运行复制到输出目录的脚本。配方复用 `application.evaluation.run_batch`，没有另写模型循环。受控消融通过 `freeze.py --variant g0_baseline|g1_cache_friendly|g2_sliding_budget|g3_auto_compaction|g4_observation_masking`（或互斥的 `--variant-file`）冻结到 selection；`run.py` 从冻结 selection 恢复同一变体并传给 `run_batch`，同目录不能换臂续跑。见[第 62 章](../../../tutorials/62-controlled-ablation.md)。

默认估算价为 2026-11-24 核对的输入 2、输出 8 元/百万 token。新实验先核对平台价格，再通过冻结参数调整。默认正式上限 40 元、总上限 50 元；历史校准费用用 `--prior-accounted` 传入。估算保留未知请求的预留，不是平台账单硬限额。

镜像默认经当前 Python 直接访问官方 registry。需要本地代理时显式设置 `SWE_IMAGE_PROXY=http://127.0.0.1:7890`。不修改系统/daemon 代理，下载路径始终校验完整 blob 与文件系统层。密钥、数据原文、原始响应和运行产物不能提交到这个源文件目录。

默认实例文件仍是十题；`freeze.py --instances` 接受任意非空、无重复题集（例如 7 题先导或 24 题正式组），分母随题数记录。每题最多一次模型尝试。默认单题费用护栏为 ¥6，可通过 `--case-limit` 调整；所有比较臂应冻结相同的费用参数。已付费实验不支持自动重新启动；零模型调用的环境准备可用 `--resume-preparation`，正式包的 checkpoint/resume 语义另见第 46 章。历史 PID/分块手工迁移不属于该配方的自动接口。

每个实验目录根部写入 compare 契约所需的 `batch.json` 与 `state.json`。配对 identity 使用共同题集、代码、模型、policy 和费用设置，不包含实验目录名或带变体/时间戳的 selection 文件哈希。不同实验臂共用 Docker 主机时，可在首个臂使用 `run.py --retain-images` 保留其导入的题目镜像；后续臂启动时会把这些镜像识别为预存镜像并复用。所有臂完成后可统一清理这些镜像。也可在启动任一臂前用 `image_transport.py` 预拉完整题集的镜像。

整理版本已验证固定版本数据准备、源码冻结、FakeProvider 自检及 6 个离线回归用例。实际十题结果来自原始冻结实验，见 evaluation/results/formal10-qianwen-20261124；没有为了验证文档再次产生付费测评。

Repair 配方可选择 `--variant r1_gate_only` 或 `--variant r2_fresh_verifier`。两臂使用 G1 上下文策略，只有后者调用无工具质检模型。根目录的 patch.diff 供影子判分，不能据此推断 Repair 已放行。冻结方式及混淆矩阵口径见[第 75 章](../../../tutorials/75-repair-shadow-grading.md)。
