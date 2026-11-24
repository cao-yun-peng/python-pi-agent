# 存储模块导航

本目录分为共享规则和后端实现。应用优先从 `pi_agent_py.api` 导入稳定类型，具体目录供理解实现与开发适配器使用。

```text
storage/
├── _codec.py                 # Session 事件共享格式
├── transitions.py            # Session 纯转换与回放
├── _writer.py                # 通用写入协调
├── execution_codec.py        # Run/操作身份共享编码
├── execution_transitions.py  # Run/许可纯转换
├── execution_mutations.py    # 消息、控制与检查点的原子计划
├── memory.py                 # 内存 SessionStore
├── jsonl.py                  # JSONL SessionStore
├── lease.py                  # 内存 SessionLeaseManager
├── redis_lease.py            # Redis SessionLeaseManager
├── model_requests.py         # 独立请求记录的内存/文件实现
└── postgres/
    ├── __init__.py           # PG 类型和适配器入口
    ├── session.py            # 六方法 SessionStore
    ├── execution.py          # PG Run journal、epoch、绑定 writer
    ├── _driver.py            # pool 协议、事务与错误映射
    ├── migrations.py         # 显式迁移/checksum
    ├── cli.py                # migrate 命令
    └── sql/                  # 原有 001/002 SQL 资源
```

| 能力 | 实现 | 用途 |
| --- | --- | --- |
| SessionStore | Memory / JSONL / PG | 会话历史、回放和分叉 |
| SessionExecutionStore / ExecutionWriter | PG | 分布式 Run、检查点、幂等、fencing |
| SessionLeaseManager | 内存 / Redis | Worker 与心跳的协调租约 |
| ModelRequestStore | 内存 / 文件 | 模型请求记录 |

Redis 提供协调，PG 保存持久状态，两者配合。共享 execution_* 模块也被运行时和离线替身复用，保留一份纯规则；实际 PG SQL 与事务集中在 postgres/。

迁移命令统一为 `python -m pi_agent_py.storage.postgres.cli migrate`。旧 PG 模块和旧 CLI 已删除，不设置转发入口，也不维护两套实现。SQL 内容、版本和 checksum 不变；导入不连接服务，asyncpg 仍为可选依赖。

Memory、JSONL、Redis 暂时各用单文件，只有实现增长到多个相关模块时才归组。此次不新增 BaseStore、自动后端工厂或状态机。见 [ADR 0057](../../../docs/adr/0057-storage-backend-layout.md)。
