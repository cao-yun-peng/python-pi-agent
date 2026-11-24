# ADR 0057 共享存储规则与 PostgreSQL 后端归组

## 背景

storage 同层包含共享规则、Memory、JSONL、Redis 和 PG。PG 已增长到 Session、执行日志、驱动、迁移与命令多个模块，通用名称 execution.py 掩盖了其数据库依赖，需要整理阅读路径。

## 决定

- 将 PG 实现归入 storage/postgres/：session.py、execution.py、_driver.py、migrations.py、cli.py、sql/。包入口显式导出类型，不执行连接、迁移或注册。
- 共享 _codec/transitions/_writer 和 execution_codec/transitions/mutations 保留在外层，运行时、适配器和离线替身复用同一份规则。
- Memory、JSONL、租约和模型请求记录保持现有小模块，不为了对称建立空包，不添加通用 BaseStore 或后端工厂。
- 按用户要求，迁移完成后删除旧 PG 模块、SQL 目录和旧 CLI，不保留兼容入口。仓库消费者与教程统一使用新路径；公开 pi_agent_py.api 导出不变。
- SQL 移到 postgres/sql，内容、版本和 checksum 不变；importlib.resources 与 package-data 同步更新，不新增数据库迁移或修改日志格式。

## 备选方案

全部平铺会继续混淆共享规则和 PG 细节；全部拆成后端子包会为单文件实现增加层级。保留旧路径转发虽可减少导入迁移，但与本次明确要求不符，因此统一更新消费者并删除旧入口。

## 后果

直接使用旧内部 PG 模块或旧 postgres_cli 命令的调用方需要更新。迁移命令统一为 `python -m pi_agent_py.storage.postgres.cli migrate`。稳定 API、SessionStore/执行/租约契约、运行语义及资源所有权不变。Redis 是协调端口实现，与 PG 会话存储配合。

## 验证方式

对比迁移前后实现 AST（排除导入与资源定位）和 SQL 内容/checksum；运行稳定 API、共享 Store、codec、PG 边界与真实 PG/Redis/接管/benchmark 验收。全新 wheel 检查只有新实现、两份 SQL 资源且可读取，屏蔽可选驱动仍可导入。旧源文件和入口必须不存在。

阅读入口见 [storage/README](../../src/pi_agent_py/storage/README.md)，实操继续复用教程 49–54 与原示例，不新增另一套教学实现。

本地验证（2026-11-24）：五个 PG 模块排除导入和资源定位后 AST 一致；001/002 SQL 内容/checksum 一致。184 项聚焦离线测试中 144 通过、40 条件跳过；统一真实服务验收 63 通过、1 项 Redis 重启未启用，示例两种模式及四场景小样本 benchmark 通过。Ruff、77 模块 strict mypy、git diff --check 与新 wheel 检查通过；安装包无旧模块或旧 SQL 目录，屏蔽可选驱动仍可导入并读取迁移资源。无付费模型调用。
