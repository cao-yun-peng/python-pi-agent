# 0070 单工单验收与 Agent 会话分层

已接受 · P0.1

## 背景

一次会话结束只能说明模型已交回控制权。测试、质检、返工和最终判分需要跨多个会话建立顺序及停止条件。

## 决定

在 application/repair 显式组装修复回调、Checks 和 Reviewer。Builder 可复用原会话，FreshContextVerifier 单次独立评审。工作流拥有超时、返工预算和单次运行日志。应用层按候选摘要检查测试与终验证据。工单事件独立于模型会话，通过相同转移函数重建状态。

## 备选方案

修改 Agent Loop 会让非编码应用承担工单语义。直接外包给现有质检返工循环会失去每一轮测试及终验的独立控制。扩展 SWE-bench run_task 则会绑定特定任务编号、容器与评测产物。

## 后果

新增应用层状态机和版本 1 的 JSONL。每次运行创建新日志，调用方管理会话及检查适配器资源。只支持状态重建，不从日志恢复执行。P0.1 的可信边界止于注入的模拟适配器，后续真实测试还需要绑定基础版本、测试套件及环境信息。

## 验证

运行 tests/test_repair_workflow.py、tests/test_fresh_verifier.py、tests/test_architecture.py 和 [示例 73](../../examples/73_offline_bug_repair.py)。重点检查重复补丁、过期证据、取消传播与错误质检不会产生通过状态。
