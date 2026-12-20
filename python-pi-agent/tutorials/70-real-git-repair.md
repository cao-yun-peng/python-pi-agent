# 70 · 从工具调用到能应用的 Git 补丁

上章用预设 diff 解释了为什么工单可以拒绝模型的完成声明。这一章研究一个更具体的问题。模型最后只说了 Candidate ready.，那交付给评审者的代码从哪里来？

## 五分钟实验

准备 Python 3.11+、项目依赖和可从 PATH 调用的 Git（支持 init --object-format）。在 python-pi-agent 目录执行。无需 Docker、网络、模型密钥或用户 Git 身份配置。

```powershell
$env:PYTHONPATH = "src"
$out = Join-Path ([System.IO.Path]::GetTempPath()) ("repair-" + [guid]::NewGuid())
python examples/74_git_bug_repair.py --output $out
Get-Content (Join-Path $out "attempt-01.diff")
Get-Content (Join-Path $out "patch.diff")
Get-Content (Join-Path $out "tools.jsonl")
Get-Content (Join-Path $out "workflow.jsonl")
```

输出目录必须是新路径。省略 --output 可只看终端演示，退出时清理所有产物。两种模式都会清理临时工作仓库。不要把演示补丁应用到 pi-agent 本身，它的基线是专门生成的两行 parser.py。

## 先看文件，再看决策

1. 打开 attempt-01.diff。它给 None 添加了处理分支，同时留下 breakpoint()。模拟检查没有发现断点，现有独立质检中的确定性检查拒绝了它。
2. 对照 tools.jsonl 中的四次成功调用。第一次 read 取得旧版本，第一次 edit 得到新版本。第二次 read 的版本必须等于第一次 edit 返回的版本，说明返工继续使用了同一份磁盘文件。
3. 第二次 edit 只删除断点。为什么 attempt-02.diff 里仍然有两行新增代码？每次导出都从同一个基础提交比较当前文件。评审者可以独立应用第二版，无需先应用第一版。
4. 对照 workflow.jsonl 中两条 submitted 记录。它们的 patch_sha256 不同，终态的摘要应匹配 patch.diff。文件版本覆盖 parser.py 的全部字节，补丁摘要覆盖 Git 输出，两者用途不同。

## 沿代码追踪一次编辑

| 位置 | 关键动作 |
| --- | --- |
| [示例 74](../examples/74_git_bug_repair.py) 的 builder_script | 预先安排 read，再让 FakeProvider 的响应函数读取最新工具消息。编辑请求从 structured_content 取 expected_version，并检查旧文本是否存在。 |
| [FakeProvider.stream](../src/pi_agent_py/testing.py) | 每次模型请求消费一项脚本。固定响应仍可用，函数响应只在请求发生时执行。它接收消息元组，没有文件系统句柄。 |
| [EditTool](../src/pi_agent_py/tools/workspace/edit.py) | 正常经过工具参数校验、审批和执行 Gate，构造 WorkspaceEditRequest。 |
| [ParserWorkspace](../src/pi_agent_py/application/repair/git_workspace.py) | 只读写 parser.py。复用 project_workspace_text 与 prepare_mutation，校验旧版本、唯一匹配和文件大小，在同目录写临时文件后替换。 |
| [SessionRepairExecutor](../src/pi_agent_py/application/repair/executor.py) | 调用真实会话，记录本轮工具名、错误标志和文件版本。工具出错则停止导出。成功后从 Git 取完整 diff，按尝试编号写入。 |
| [RepairWorkflow](../src/pi_agent_py/application/repair/workflow.py) | 沿用第 69 章的返工预算、测试、独立质检、终验和状态回放。最终交付前再次核对候选文件摘要。 |

工具返回的 diff 只是可能截断的预览。正式产物来自 git diff --binary 相对基础提交的实际输出，按 UTF-8 字节保存，避免 Windows 文本模式改写换行。

## 验证到了哪一步

本章真实执行了 Git 初始化、提交、文件读写、两轮工具调用和 git apply --cached --check。最后一项在未更新的基线索引上检查可应用性，既不修改索引，也不运行目标代码。测试还会创建第二个相同基线的仓库，再检查一次最终补丁。

模型意图、复现信号和行为判分仍由脚本提供。即使补丁可以应用，也不能据此推断 normalize 的行为正确。下一阶段需要在原始版本和修复版本运行相同的目标测试。

这里只支持受信、单进程独占的临时教学仓库。没有开放任意本地路径、Shell、创建文件或远程仓库。调用前固定了允许的文件名，拒绝符号链接、硬链接和缺失版本的写入。该适配器无法保证恶意并发进程下的宿主机隔离。外部不可信项目仍需隔离执行环境。

## 练习与验证

```powershell
python -m unittest tests/test_repair_git.py tests/test_repair_workflow.py
```

阅读[测试](../tests/test_repair_git.py)，分别找出版本过期、审批拒绝、取消和重复输出目录的断言。试着解释哪一种失败会在进入文件后端之前就被阻止。再把示例第二次 edit 改成继续提交第一次读取的版本，观察为什么不会产生可交付的 patch.diff。

设计取舍见 [ADR 0071](../docs/adr/0071-disposable-git-repair.md)。
