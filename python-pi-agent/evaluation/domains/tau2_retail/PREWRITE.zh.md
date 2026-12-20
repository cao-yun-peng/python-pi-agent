# V10 零售写前审批

## 从哪里开始

在 [正式零售评测](README.md#快速命令) 中显式选择 `--arm-mode prewrite`。T0 执行首个写入提案，T1 在独立数据库和会话中重建相同提案。出现首个写入前，两组共享客服和用户的模型流。检查 `fork_digest` 可以核对分叉点。无写入时共用同一终局。

1. [prewrite.py](prewrite.py) 在工具执行前核对身份、库存、金额和前次确认状态。读操作直接通过。用户没有补充确认时，重复提案不会再次请求模型。
2. [verifier.py](verifier.py) 通过无工具的独立会话发起一次请求。[verifier_schema.py](verifier_schema.py) 根据角色及政策行号生成严格 JSON Schema。供应商需要声明并支持 `json_schema`。
3. [write_checks.py](write_checks.py) 定义提示词、证据输入和业务校验。先核对可确定的报价错误，再检查证据、时序、商品范围和冲突。[amounts.py](amounts.py) 用负数表示退款，正数表示补款。报价更正需要新确认。
4. [safety.py](safety.py) 检查协议、用户暂停及缩减范围后的警告，只能撤销放行。最终只有 ALLOW 会执行工具。客服收到固定的纠错反馈，诊断不包含模型的自由文本解释。

例如用户确认后又说“等等”，模型即便返回 ALLOW，审批仍可要求重新确认。参见 `tests/test_tau2_prewrite_pair.py` 的 `test_approval_suspends_a_write_when_customer_pauses`。

## 冻结回放

从仓库根目录执行。需要本地的 `.tmp/tau2-bench` 和 `.tmp/retail_prewrite_v4_k5` 原始轨迹。默认仅验证输入、样本清单和 Schema，不加载密钥。无需任何中间版本的模型结果。

```powershell
$run = '.\python-pi-agent\scripts\run_retail_v10.ps1'
& $run regression
& $run holdout
```

需要真实模型时在相应命令末尾加 `-Live`，同一版本的中断恢复使用 `-Live -Resume`。每组预算阈值 3 元，4 路并发可能超出阈值。新输出分别位于 `.tmp/retail_v10/regression` 和 `.tmp/retail_v10/holdout`。不要混用旧断点，也不要同时写同一目录。

- `manifest.json` 记录模型、源码、样本、提示词和协议指纹。
- `trials.jsonl` 中的 `model_decision`、`pre_guard_decision`、`decision` 分别是模型建议、业务校验结果和最终判定。`guard_flags` 是风险标记，只有 `guard_applied` 表示安全检查改变了结果。
- `summary.json` 汇总完成数、费用、拦截、同输入波动和相对原始冻结判定的变化。`new_allows` 和 `lost_allows` 仅用于定位复核样本。原始判定没有参与推理。

## 实验结论及限制

历史的 114 题 × 5 次端到端配对中，直接执行通过 433/570，早期审批通过 390/570。V10 只进行了冻结回放，146 条历史困难样本中 135 条得到明确判定，另 88 条验证样本均得到明确判定。234 条原生协议校验均通过。冻结回放没有模拟后续交互，不能用它推算 V10 的实测任务解决率。

146 条中有 121 种不同输入。相同输入可能因证据选择不同而产生不同结果。V10 对缩减请求的独立检查限于可识别的英文单订单对话，且只核对模型引用的警告。即使后续有新警告，引用旧警告也可能误拦。两组样本均已用于问题分析。
