# 第 59 章 SWE-bench 低预算测评操作手册

这条流程测的是“模型、工具、Harness、任务环境”的组合：从固定题库取出问题，让本项目的正式 Runtime 调用千问平台上的 DeepSeek 修改代码，最后用 SWE-bench 官方测试判断补丁是否解决问题。先看下面的分工，再按快速上手执行；失败时跳到后面的排障表。

本章以 2026 年 11 月 24 日的 Windows PowerShell 实验为例。原始批次选定 10 题，每题一次模型尝试，预检失败也保留在原始分母内。它是小样本工程验证，不是完整 SWE-bench Lite 成绩，也不是与其他 Harness 的对照实验。

## 一张图理解整个过程

```mermaid
flowchart TD
    A[固定数据版本和题目 ID] --> B[拆分模型任务与评分专用数据]
    B --> C[准备并验证官方 Docker 镜像]
    C --> D[干净容器应用 gold 参考补丁并运行官方测试]
    D -->|预检失败| X[保存诊断和原始分母 零模型调用]
    D -->|预检通过| E[正式 Runtime 调用千问 DeepSeek]
    E --> F[模型调用 read edit bash verify]
    F --> G[候选工作区保留代码改动]
    F --> H[独立基线和候选副本验证同一断言]
    H -->|返回反馈| E
    G --> I[导出真实 diff 和 predictions.jsonl]
    I --> J[另一个干净容器应用补丁与官方 test_patch]
    J --> K[官方 resolved 与执行状态分别汇总]
    X --> K
```

这里有三种相互独立的验证：gold 预检验证题目在当前环境是否可判分；模型自写断言帮助模型调试；官方候选判分给出最终修复结果。

## 软件分别负责什么

| 软件或组件 | 运行位置 | 负责的事情 |
|---|---|---|
| PowerShell、Git、Python 虚拟环境 | Windows 宿主机 | 启动实验、冻结源码、持久化记录和汇总 |
| Hugging Face datasets | 宿主 Python | 下载 SWE-bench Lite 的问题、base commit、测试及参考补丁等数据 |
| Docker Desktop 的 Linux 引擎 | Windows 上的 Linux 虚拟环境 | 运行题目代码、工具和测试 |
| Docker Hub 的 `swebench/...` 镜像 | 下载后由 Docker 管理 | 提供每题固定的代码、Python、conda 和测试依赖 |
| `pi_agent_py` | 宿主 Python | 正式模型循环、工具执行、错误反馈、记录和生命周期 |
| 千问 API 上的 `deepseek-v4.1-flash` | 远端服务 | 接收上下文，返回思考、工具调用和最终回答 |
| `swebench==5.0.2` | 宿主 Python 调度干净容器 | 应用补丁、执行官方测试、生成官方报告 |
| FlClash | 本机可选网络辅助 | 提供本次已有的 `127.0.0.1:7890` 代理，改善镜像下载 |

本地不运行 DeepSeek 权重，也不需要为这条 API 流程安装 CUDA。下载的 Docker 镜像是题目执行环境。Hugging Face 的题目缓存、Docker 镜像和模型 API 是三条不同的链路。

## 快速上手一 先零费用跑通

以下命令都在仓库根目录执行。项目支持 Python 3.11 及以上；本次宿主使用 Python 3.12。题目容器内的 Python 版本由镜像提供，不要求与你的宿主相同。

```powershell
Set-Location E:/project/self-agent/pi-agent
$repoRoot = (Get-Location).Path
py -3.12 -m venv .tmp/swebench-env
$taskPython = Join-Path $repoRoot '.tmp/swebench-env/Scripts/python.exe'
& $taskPython -m pip install -e './python-pi-agent[eval]' 'datasets==5.2.0' 'docker==7.2.0' 'httpx==0.28.1'
$env:PYTHONUTF8 = '1'
```

如果 `.tmp/swebench-env` 已配置完成，直接设置 `$taskPython`，不必重建环境。这里固定的是本次验证过的工具版本；更新版本后应先重新做离线检查和 gold 预检。

pip 安装的 `docker==7.2.0` 是 Python SDK，不是 Docker Desktop 的版本号。Docker Desktop/Engine 版本用 `docker version` 查看。

先执行无 Docker、无密钥、无网络的演示，每次使用新输出目录：

```powershell
& $taskPython python-pi-agent/examples/47_swebench_evaluation.py demo --output .tmp/evaluation/demo-ops-001
& $taskPython python-pi-agent/examples/48_serial_evaluation.py --output .tmp/evaluation/demo-batch-ops-001
& $taskPython python-pi-agent/examples/61_evaluation_timeout_recovery.py --output .tmp/evaluation/demo-recovery-ops-001
```

第一个证明模型循环能生成工具结果和补丁；第二个证明批次能汇总；第三个证明超时反馈能进入下一轮模型上下文，工作区保留后可以再次验证。它们使用 FakeProvider，输出中的合成用量和成功状态不能算作真实 SWE 成绩。

## 快速上手二 准备固定题目

本次采用 `SWE-bench/SWE-bench_Lite` 的 `test` split，固定 HF revision：

```text
b0dde1093fe417d83b7184254edf8199c1f0dff5
```

原始选择仅使用 repo 和 instance_id，种子为 `20261124`，按 Requests 3 题、Pytest 3 题、Sphinx 3 题、Flask 1 题分层。复跑配方直接传入同一份有序 ID 列表，避免重新随机抽题。完整清单在 [instances.json](../evaluation/recipes/qianwen-swebench/instances.json)。

```powershell
$recipe = 'python-pi-agent/evaluation/recipes/qianwen-swebench'
$data = '.tmp/evaluation/data/my-formal-001'
$env:HF_HOME = Join-Path $repoRoot '.tmp/evaluation/cache/huggingface'
& $taskPython "$recipe/prepare.py" --revision b0dde1093fe417d83b7184254edf8199c1f0dff5 --split test --instances "$recipe/instances.json" --output $data
```

这个步骤会联网读取数据，但不会调用模型。已有相同版本缓存时可以复用；`HF_HUB_OFFLINE=1` 和 `HF_DATASETS_OFFLINE=1` 适用于确认缓存齐全的情况，新机器不要先开启离线模式。

配方的 prepare 在正式包通用入口之外增加了缓存来源检查：datasets 离线回退时即使显示“最近缓存”，实际 cache 文件路径也必须包含目标 revision 目录，否则拒绝继续。`dataset-evidence.json` 保存核对结果；不要只把期望版本写进 source 字段。

得到两个文件：

- `tasks.json`：白名单投影，只有问题、仓库、base commit、镜像等模型任务字段。
- `grader-data.json`：完整评分数据，含参考补丁和隐藏测试，仅评分器读取。

后者不能放入模型提示词、工具输出或挂载进模型工作容器。否则模型可能直接读到参考答案，成绩失去意义。

## 快速上手三 配置模型和预算

[provider.example.yaml](../evaluation/recipes/qianwen-swebench/provider.example.yaml) 只保存公开配置。平台是千问，所以 `provider.name` 为 `qianwen`；模型是千问托管的 DeepSeek，所以 `model` 为 `deepseek-v4.1-flash`。

在仓库根 `.env` 中配置自己的密钥，示意如下，不要提交该文件：

```dotenv
QIANWEN_DEFAULT_API_KEY_ENV=填写你自己的千问平台密钥
```

`api_key_env: QIANWEN_DEFAULT_API_KEY_ENV` 表示“读取这个名字的环境变量”，不是把密钥填到 YAML 中。密钥还必须与 `cn-beijing.maas.qianwenaiapi.com` 对应的服务和计费产品匹配，不能只改模型名字来混用其他平台凭据。

本次固定配置：thinking enabled、reasoning_effort high、max_tokens 16000、模型请求期限 120 秒。这里的 16000 是一次输出的上限，不是每次都会实际消耗 16000。早期 8192 是探针起点；正式实验留出思考和工具参数空间后固定为 16000，并记录是否出现 `finish_reason=length`，不在正式题中途调参。

[policy.example.json](../evaluation/recipes/qianwen-swebench/policy.example.json) 管理：每题 40 次逻辑请求、1200 秒 Agent 执行期限、物理请求至少间隔 5 秒、最多 2 次物理尝试、每个验证阶段 60 秒。重试只配置在这一层，provider YAML 的 resilience 关闭，避免重复包装造成额外请求。

### 金额护栏如何工作

标准 `EvaluationPolicy` 管请求数和期限；人民币预算是本次配方的 `Meter` 包装器提供的，两者不要混淆。

配方默认单题 4 元、正式批次 40 元、总预算 50 元，历史校准费用通过 `--prior-accounted` 计入。单价采用本次核对的忙时输入 2 元/百万 token、输出 8 元/百万 token，不减缓存优惠；价格日期为 2026-11-24。新实验应核对[平台价格](https://help.aliyun.com/zh/model-studio/deepseek-v4-1-flash)，有变化时通过 `--input-price`、`--output-price`、`--pricing-date` 显式冻结新值。

```text
已返回用量估算 = input_tokens × 输入单价 / 1e6
               + output_tokens × 输出单价 / 1e6

下一请求预留 = (序列化输入的 UTF-8 字节数 + 8192) × 输入单价 / 1e6
             + 16000 × 输出单价 / 1e6
```

第二个公式里的 `8192` 是计费估算的 framing 余量，与之前的输出上限 8192 是两回事。它是保守估算，不是精确分词器或服务端账单硬限额。请求结束后用实际 usage 替换预留；请求发出但没有返回 usage 时继续保留预留，不能把未知消耗当成零。

因此单题在 3.47 元时也可能停止：下一请求的最大预留会使它超过 4 元。重试属于新的物理调用，也要记账。其他程序使用同一账户的消耗不在这个 Meter 内。

## 快速上手四 冻结本次执行

配方源文件保存在 Git 中，生成的数据、源码快照、响应和会话都写到 `.tmp`。冻结本身不联网、不调用模型：

```powershell
$run = '.tmp/evaluation/experiments/my-formal-001'
& $taskPython "$recipe/freeze.py" --tasks "$data/tasks.json" --grader-data "$data/grader-data.json" --output $run
$env:PYTHONPATH = (Resolve-Path "$run/frozen-code/python-pi-agent/src").Path
& $taskPython "$run/run.py" --self-check
```

如果已有校准消耗，冻结时追加例如 `--prior-accounted 2.934374`，使用自己真实的累计值。新实验没有历史费用时保持默认 0。

`freeze.py` 固定数据与配置 hash，导出指定 Git commit 的正式包源码，并写出 `frozen-code.json`。默认使用 HEAD，可用 `--code-commit COMMIT` 指定历史版本。未提交的源码不会偷偷进入快照；需要测修改后的实现时先形成明确提交。`PYTHONPATH` 必须指向快照，子评分进程也继承它。

结束实验后用新终端继续日常开发，或恢复原先的 PYTHONPATH，避免后续测试一直导入旧快照。

自检使用 FakeProvider，最后应出现 `offline_budget_self_check_passed` 和 `paid_model_calls=0`。它会展示合成的 request/usage 事件，但保存在 `self-check` 中，不计入正式模型台账。

## 镜像怎样下载和运行

先启动 Docker Desktop，确认使用 Linux 引擎：

```powershell
docker version
docker info --format '{{.OSType}} {{.Architecture}} {{.DockerRootDir}}'
$selection = Get-Content "$run/selection.json" -Raw | ConvertFrom-Json
$probeId = 'pytest-dev__pytest-5227'
$probeImage = ($selection.selected | Where-Object { $_.instance_id -eq $probeId }).image
docker pull $probeImage
docker image inspect --format '{{.Id}}' $probeImage
```

`latest` 可能重新构建。复现本次历史环境时，可从结果行读取 `official_registry_manifest_digest`，先拉取 `镜像仓库@sha256:摘要`，再 `docker tag` 到 tasks 中的原名称；同时保留结果中的 config digest。不要把另一台 Docker 显示的不同类型 ID 直接当成内容变化。当前备用 HTTP 下载器只接收带 tag 的任务引用，按 digest 拉取使用 Docker CLI。

正常 `docker pull` 成功时直接使用。Docker daemon 负责 pull 的网络连接，给当前终端设置 `HTTPS_PROXY` 不代表已经修改了 Docker daemon 的代理。本次 Docker Desktop 报告内部代理 `http.docker.internal:3128`，宿主已有 FlClash 代理为 `127.0.0.1:7890`，两者不能混为一谈。

### 本次下载故障的备用路径

本次普通 pull 很慢，整层传输还会停在零字节，但小范围 HTTP Range 可以返回。于是使用宿主 Python 的 HTTPX 直接访问官方 registry，经已有代理分块下载，再本地导入 Docker：

```powershell
$env:SWE_IMAGE_PROXY = 'http://127.0.0.1:7890'
& $taskPython "$run/image_transport.py" $probeImage
```

`SWE_IMAGE_PROXY` 只控制这个下载器；不设置时它直接连接。它不修改 Docker daemon 或系统代理，不影响千问模型配置。下载器是运维配方，正式 `DockerTaskEnvironment` 仍只消费已存在的本地镜像。

具体顺序是：公开 registry token → manifest/index → 选择 Linux amd64 → 校验 manifest digest → 获取 config 与 layers → 大层以 4 MiB、4 worker 下载 → 校验完整压缩 SHA-256 → 解压并校验每层 diff ID → 写 OCI 归档 → `docker load` → 核对镜像身份、平台与 RootFS。

`registry-1.docker.io/v2/` 返回 401 通常只是正常的认证挑战；它与模型 API 密钥错误不同。公开 Docker token 也会过期，下载器有刷新和有限重试。日志不打印 token 或带签名的 CDN URL。正式批次最多重试三次镜像传输，已完成文件继续复用。

本次先把 FlClash 从日本节点切到香港节点，端口保持 7890。再次尝试桌面操作时用户按 Esc，中止后没有继续切换。节点延迟低不保证大文件吞吐高，应观察实际分块进度。用户手动切换节点时也保持该本地端口不变，未完成的连接可能失败，但完整缓存可复用。

### 为什么改用 OCI 归档

最初 Docker archive 导入成功后，程序错误地把显示的 image ID 当成 config digest 比较。当前 containerd image store 的 ID 可以指向 manifest；Docker archive 导入还会重新生成 manifest。后来改为 OCI 归档，保留官方 manifest 和压缩层原始字节，并核对配置与所有文件系统层。

例如首题官方 manifest 为 `c41164…`，config 为 `287f11…`，它们本就不是同一个摘要。不要通过删除校验来解决差异。对应实现依据见 [Moby image inspect](https://github.com/moby/moby/blob/master/daemon/containerd/image_inspect.go) 和 [containerd archive importer](https://github.com/containerd/containerd/blob/main/core/images/archive/importer.go)。

### 文件具体放在哪里

| 内容 | 位置 |
|---|---|
| HF 数据缓存 | 本章设置的 `$env:HF_HOME`，即仓库 `.tmp/evaluation/cache/huggingface` |
| 已下载压缩层、未完成分块 | 当前实验的 `image-cache` |
| 解压层与 OCI 归档 | 同一缓存下临时创建，成功导入后由下载器删除 |
| 导入后的镜像和容器 | Docker 的 Linux 存储，daemon 内路径 `/var/lib/docker` |
| Windows 的实际虚拟磁盘 | 通常为实际登录用户 `%LOCALAPPDATA%/Docker/wsl/disk/docker_data.vhdx`，以本机配置为准 |

本机曾核对该 VHDX 约 66 GB，里面包括全部原有 Docker 数据，并非本次下载量。三个旧开发题镜像在正式批次开始前已经存在，因此前三题也一直在使用 Docker，只是本次没有重新下载它们。

删除 Docker 镜像与 Windows VHDX 文件立即缩小不是同一件事。不要删除整个 VHDX，也不要为了本实验做全局 `docker system prune`。配方只尝试删除启动后由本次引入且 ID 匹配的任务镜像；启动前手动预载的镜像视为既有镜像，会保留。

## 先手工做一次 gold 预检

下面只运行本地官方测试，不调用模型。镜像应已准备好，run-id 每次唯一：

```powershell
& $taskPython python-pi-agent/examples/47_swebench_evaluation.py grade --dataset "$run/data/grader-data.json" --gold --instance-id $probeId --split test --run-id my-gold-001
```

gold 不是让模型再答一次题。评分器在干净容器应用数据集的参考补丁和 `test_patch`，运行官方测试，再读取官方报告。预检目的是先校准“量尺”。

即使参考补丁应用成功，网络故障、测试框架版本不兼容、fixture 初始化错误都可能使它无法 resolved。不能仅凭这一点断言参考答案错了，更不能把它算成模型修复失败。应保存原始报告，先定位是哪一层失效。不要删除失败测试来制造通过。

手工 gold 是学习和排障入口，正式配方会自动逐题再做预检，不需要先手工把十题全跑一遍。

## 开始真实模型测评

**下面的命令会调用付费模型。** 在镜像、密钥、模型参数、价格和预算都核对后执行：

```powershell
& $taskPython "$run/run.py"
```

每题依次执行：镜像准备 → gold 预检 → 新工作容器 → 正式 Runtime 修复 → 导出补丁 → 独立官方判分 → 保存状态和清理自有资源。gold 失败则零模型调用，继续处理清单下一题。参考补丁与隐藏测试从不进入解题容器。

不要在同一个目录重复开始实验。这个配方拒绝覆盖已经启动的实验；`--resume-preparation` 只允许零真实模型调用的环境准备恢复。它不提供已付费外层批次的自动灾后续跑。正式包的 `run/batch --resume` 有另一套 checkpoint、原 deadline 和预算校验，详见第 46 章；直接换用裸 CLI 不会自动继承此配方的人民币 Meter。

需要停止时，可以创建当前实验的 `STOP` 文件。Meter 在下一次物理派发前拒绝调用；一个正在返回的请求仍可能产生费用。清单保留原始题目，不通过反复重跑失败题提高通过率。

## 当前程序具体怎样修复代码

实际调用链可以从这些入口追踪：

| 入口 | 作用 |
|---|---|
| 配方 `run.py` | 环境准备、物理费用台账、逐题调用、清理和外层汇总 |
| `application/evaluation/batch.py::run_batch` | gold control、单题执行、独立评分与固定分母 |
| `cases.py::run_case`、`runner.py::run_task` | case 身份、段记录、工作流和正式 Runtime 组装 |
| `workflow.py` | read/edit/verify、剩余预算反馈和红绿证据 |
| `workspace.py` | 工作区健康检查、补丁保全和模型派发前检查 |
| `docker.py`、`_command.py` | Linux 工作容器、Git 基线、受监督的命令执行 |
| `grading.py` | 调用官方 SWE-bench 评分，处理 Windows 文本传输兼容 |

模型看到问题描述和当前 base tree，决定调用哪些工具。`read` 返回有版本的源码，`edit` 检查旧版本、匹配位置和 Python 语法后修改文件；`bash` 运行查询或测试；`verify` 执行模型写出的回归断言。工具结果作为消息进入下一次模型请求，正式 Runtime 持续循环。

任务文件位于容器 `/testbed`，跨工具调用保留；Shell 进程本身不跨调用保留。任务镜像提供依赖，任务容器默认禁网、不挂载宿主目录或密钥。Git 历史被收敛到题目 base commit 并移除 remote，避免模型沿后续提交直接找到修复。

这些步骤没有另写一套 Agent loop，也没有把 gold 塞给模型。本次是普通单 Agent 串行题目评测。下载器的 4 worker 是下载线程；`examples/60_swebench_d_trial.py` 是另一个 D 组实验入口，不是本批次的启动程序。

## 怎样判断修复是否正确

### 第一层 进程和 Agent 是否正常结束

退出码 0、`Finish` 或 `execution_status=completed` 只说明对应过程完成。它们不等于题目已解决。模型说“修复完成”也不是评分证据。

### 第二层 模型自写断言是否形成红绿对照

`verify` 先导出当前补丁，然后在两个相同镜像的临时容器中运行同一份脚本：一个保持原始代码，一个应用候选补丁。验证脚本不在候选工作容器执行。

接受验证需要原始版本失败、候选版本通过、断言确实执行、候选脚本完整结束、脚本没有改写待测源码、工作区补丁没有改变。结果绑定补丁 SHA-256；后续再改代码，旧验证不能继续代表新补丁。

查看 `verification.json` 的 `status=red_green`、`current_patch_verified=true` 和相同的补丁 hash。只打印 PASS、`assert True`、两边都报 AttributeError、脚本跑到一半退出，都不足以证明修复。

### 第三层 独立官方测试是否通过

Harness 从真实工作区导出 `patch.diff`，写出官方格式 `predictions.jsonl`。官方评分器使用另一干净容器，应用候选补丁和评分专用的 `test_patch`，运行测试并读取官方判分：

- FAIL_TO_PASS：原问题对应的失败测试必须转为通过。
- PASS_TO_PASS：应保持通过的测试不能退化。

最终以官方 `resolved` 为准。评分进程退出 0 但报告 `resolved=false` 完全可能。单题执行报告中的 `resolved=null` 也正常，合并后的 batch row 才拥有独立官方判分。

| 观察到的组合 | 正确解释 |
|---|---|
| completed，官方未通过 | Agent 正常结束，但补丁未解决问题 |
| 红绿验证通过，官方未通过 | 自写断言覆盖不足，不能代替官方测试 |
| request_limit，官方通过 | 达到预算后保留的补丁仍满足官方测试 |
| preflight_failed，模型 0 调用 | 当前参考对照未过，未测模型能力 |
| grader_error | 没有可靠的最终判分，需要保留评分错误 |
| environment_lost | 无法确认工作区，禁止继续消耗模型请求 |

## 超时为什么必须反馈给模型

早期校准中，模型用私有绑定方法把对象绑定给自己，验证脚本进入循环。问题的通用解法是让执行有界、把失败变成模型能读取的结果、保留候选代码，而不是针对某一种对象结构添加检测。

现在容器内的 Python 监督器启动独立进程组，到期先 TERM，必要时 KILL，排空有限的输出尾部并报告 `timed_out`。Docker 使用 `--init` 回收进程。验证脚本在临时副本执行，接近期限时尽力输出 Python faulthandler 堆栈。

```json
{"status":"timeout","phase":"candidate","timed_out":true,"accepted":false,"cleanup_status":"completed","workspace_status":"available"}
```

这个工具结果会进入下一次模型上下文。只显示“仍在运行”只能让人感知，不能结束调用，也不能让模型获得下一轮修正机会。

如果进程清理确认完成，命令超时后候选工作区仍可使用；如果监督器、传输或清理状态不明确，工作区失效。派发包装器会在实际模型 I/O 前再次检查，包括等待限流和物理重试之后，避免环境已经丢失仍继续请求。

`last-known.patch.diff` 仅是最后已知证据。无法导出当前状态时不能把它伪装成当前预测或合法恢复点。这个边界以及取消清理见[第 58 章](58-evaluation-timeout-recovery.md)。进程组监督仍是 partial enforcement，不覆盖故意逃逸进程组的程序。

## 怎样看进度和报告

```powershell
Get-Content "$run/progress.jsonl" -Tail 8
Get-Content "$run/summary.json" -Raw | ConvertFrom-Json
Get-Content "$run/meter.json" -Raw | ConvertFrom-Json | Select-Object -ExpandProperty totals
& $taskPython "$run/report.py"
& $taskPython "$run/diagnose_preflight.py"
```

第一次实际模型调用后才会有根目录 `meter.json`。只有预检失败时没有该文件不代表程序没有运行；自检的 `self-check/meter.json` 也不是正式台账。外层 summary 的费用在阶段完成时发布，运行中优先看 Meter 和请求事件。

| 文件 | 用来回答什么 |
|---|---|
| `selection.json` | 选了哪些题，什么数据版本和参数，有没有换题 |
| `frozen-code.json`、`experiment.json` | 实际使用的源码、脚本、版本和镜像初始清单 |
| `meter.json` | 发出了多少物理请求，返回多少用量，多少未知消耗仍预留 |
| `state.json`、`summary.json` | 每题当前阶段、执行终态和官方判分 |
| `REPORT.txt`、`analysis.json` | 固定分母、费用、工具次数、验证和超时恢复等汇总 |
| `preflight-diagnostics.json` | gold 失败的测试计数、观察到的错误和原始日志位置 |
| `patch.diff`、`predictions.jsonl` | 真正被评分的修改，不是模型口头描述 |
| `verification.json` | 基线/候选断言、补丁 hash 与是否接受 |
| `session.jsonl`、请求快照 | 模型收到了什么工具结果，下一请求实际看到了什么 |
| `trace.jsonl`、`resilience-trace.jsonl` | 请求、重试、工具、异常与 settled 事件 |
| 官方 `process.log`、`test_output.txt`、报告 JSON | 测试有没有真正执行，失败在哪里，官方是否 resolved |

本配方每个 `cases/01` 是一个单题 batch，其下还会有 `cases/<instance_id>/segments/...`。沿 row 的 `case_path`、`gold_report`、`official_report` 定位，避免误以为所有文件都在实验根目录。`trace.jsonl` 通常在段退出后写出，运行中应看已持久化的 session 和阶段状态。

官方逐题日志在仓库 `logs/run_evaluation/<run_id>/<model_label>/<instance_id>/`。gold 的 model label 为 `gold`。评分器自己的退出码、聚合报告和逐题测试输出分别读取，不要只保留一行“通过”。

配方的外层汇总使用 `run/report.py`。正式 CLI 的 `summarize --output ...` 读取的是标准 batch 目录，不能拿来读取没有 `batch.json` 的配方根目录。

## 本次遇到的问题与处理依据

| 现象 | 怎样定位 | 实际处理与原因 |
|---|---|---|
| 怀疑 Hugging Face 下载慢 | 题库缓存已齐，阻塞的是 Docker registry blob | 保留 HF 缓存，处理镜像链路，避免反复重下题库 |
| 离线提示使用最近缓存 | 实际缓存目录中的 revision 与请求值不一致 | 停止，关闭 HF 离线标记后下载指定版本；不能改 source 标签冒充固定版本 |
| pull 很慢，整层零字节 | 本机代理可访问 registry，Range 返回 206 和正确 Content-Range | 使用官方 registry、HTTPX 进程代理、4 MiB 分块及内容 hash，最后本地 load |
| 401 或连接中断 | 区分正常 registry challenge、过期公开 token、模型鉴权错误 | 刷新公开 token、有限重试并保留完整分块；不在日志打印凭据 |
| Docker load 成功却被拒绝 | 层哈希相同，但 image ID 与 config digest 不同 | 改为 OCI 保留官方 manifest，按实际 ID 类型和 RootFS 校验 |
| 工作区有无关示例修改 | 原始冻结检查发现 `03_tool_calling.py` 变化 | 保留工作区，导出已固定 commit 的源码快照，避免夹带后续开发 |
| 官方 grader 报 GBK 解码失败 | 还没执行测试，读取 UTF-8 数据就异常 | 启动前设置 PYTHONUTF8=1 并让子进程继承；只有 PYTHONIOENCODING 不足以改变 Path.read_text 默认编码 |
| Linux 报 pipefail invalid option 或补丁格式异常 | Windows 写入 eval.sh/patch.diff 的 CRLF | grading.py 在独立进程中只对这两个文件写 UTF-8/LF，保持官方判分逻辑 |
| 验证脚本对象循环或长命令挂起 | 工具迟迟不返回，模型无法继续 | 执行期限、进程清理、输出/堆栈反馈；验证副本隔离，候选补丁保全 |
| 环境丢失仍消耗请求 | 候选容器不可用，但模型后续仍被调度 | 实际派发前健康检查；environment_lost 立即结束该题，不把旧补丁当当前状态 |
| gold 参考补丁也无法过 | 查看逐题测试及参考补丁是否成功应用 | 归类为本项目预检失败，零模型调用，保存原始分母；不能据此认定参考答案错 |
| 已花不到 4 元却停止 | 下一请求的保守预留将越过单题阈值 | 按冻结的金额规则停止，保留补丁并独立评分 |
| 达到 40 次请求却官方通过 | 当前 diff 已修复，Agent 尚未正常收尾 | 执行状态和 resolved 并列报告，既不抹掉限制，也不丢弃有效补丁 |

### 三道 Requests 预检失败的证据

参考补丁均成功应用，但官方对照未达到 resolved：

| 题目 | 参考补丁测试输出 | 日志观察 |
|---|---|---|
| requests-1963 | 114 passed，7 failed | HTTP 502；旧式 pytest.raises 字符串调用不兼容 |
| requests-2148 | 129 passed，4 failed | HTTP 502；旧式 pytest.raises 字符串调用不兼容 |
| requests-3362 | 74 passed，2 failed，108 errors，1 xfailed | `httpbin` fixture 循环依赖，108 项初始化错误 |

第八题的 fixture 循环依赖属于官方测试环境初始化，与早期模型把对象绑定给自己的验证脚本错误不是一回事。这里的 `environment_failed/preflight_failed` 是本项目的预检分类，官方报告的 `infra_failure` 字段可能仍为 false，不能混写为官方已认定基础设施故障。

排查时还要区分错误内容与源码行号。第八题日志里的 `502` 出现在 `sessions.py:502` 和 `line 502`，并不是 HTTP 502；诊断脚本只匹配 Response/状态比较等明确上下文，并有回归测试防止这种误归因。

若以后修复这些依赖，应创建新的镜像/配置和批次，用 gold 与未修复对照验证，并让模型解题和官方评分共用同一镜像身份。不要在原批次中途仅给一侧降级 pytest，或删掉失败测试。

### 预取和分块迁移的边界

这次临时预取使用独立缓存，完成压缩 blob 的 SHA-256 后以只新增硬链接发布到主缓存，避免两个下载器覆盖同一个半成品。第六题还把完整验证过的 blob 拆为缺失分块，保留主下载已有文件，减少重复传输。

第十题采用了另一次人工交接：先按精确脚本路径核实并终止预取进程，再迁移日志已确认 HTTP 206、Content-Range 和字节数完整的关闭分块。它们当时尚未组成完整 blob，最终压缩 SHA-256 和解压 diff ID 仍必须由主下载器验证，通过后才能导入。

这些是本次 `.tmp` 中的特定任务恢复操作，包含具体 blob 和实例，未作为通用自动恢复接口发布。新用户先使用配方的顺序下载路径。不要照抄历史 PID、直接覆盖正在写入的分块，或跳过最终 hash 检查。

## 费用与结果怎样沉淀

2026-11-24 的原始实验目录为仓库 `.tmp/evaluation/experiments/formal10-qianwen-20261124-001`，正式 Runtime 冻结在 commit `8a437ec56fc8d0baab48f4b1ba1653cea05acda6`。本章新增的配方是可复用整理版本，历史实验继续使用其原始冻结脚本，不追溯改写。

校准费用的保守记账为 2.934374 元，其中已知消耗估算 2.480154 元、缺失用量预留 0.454220 元。校准中一题 marshmallow-1343 官方通过；另一题在挂起后被停止，没有正式判分。该失败用于离线修复验证，没有付费反复重跑来美化成绩。

工具超时与工作区保全修复记录在 `ed19ff6`，既存架构护栏与已接受契约的对齐记录在 `8a437ec`。`execution_domain` 与 `domain` 同属纯领域层；拆分文件不意味着新增架构层。护栏修复按明确消费者同步规则，没有删除依赖检查，详见 ADR 0043/0049。

本批最终处理全部 10 题：7 题 gold 有效并各进行一次模型尝试，7 题均获官方修复通过；3 题 gold 预检失败、零模型调用，原始分母仍为 10，没有替换题目。固定子集端到端结果为 7/10；有效环境条件下为 7/7，二者必须连同样本范围一起解释。脱敏逐题结果与版本见[results.json](../evaluation/results/formal10-qianwen-20261124/results.json)，易读汇总见[REPORT.txt](../evaluation/results/formal10-qianwen-20261124/REPORT.txt)。

正式批次 159 次物理调用均收到 usage，输入 4,375,431、输出 82,236 tokens；保守计费 9.408750 元，连同校准和预留为 12.343124 元，低于 50 元。累计 175 次工具执行、2 次 Shell 超时均有后续模型调用；7 个最终补丁均有红绿验证。最大单次输出为 3842 tokens，没有 length 截断。Agent 执行时间中位数约 204 秒，不包含镜像、gold 和独立判分。请求数、输出上限是否合适应依据这些实际记录，不能从小样本推导全量能力。

最大输出低于 8192，只能说明这些调用没触及该阈值，不能证明 16000 比 8192 更优。比较输出上限的收益应在新批次保持其他条件一致，不能回头改写本批配置。

其中 sphinx-7975 有一条真实超时恢复轨迹：Shell 在 60 秒后返回 `timed_out=true`，模型收到反馈后继续执行，候选工作区保留；最终红绿验证通过且官方 resolved=true。该题在金额护栏处停止，35 次物理请求、保守约 3.47 元。sphinx-8282 达到 40 次请求上限，保留的补丁也官方通过。它们分别说明超时反馈和部分结果保全确实进入真实模型路径。

公开提交只保存有序题目 ID、模型/参数/代码和数据版本、镜像身份、脱敏指标及证据 hash。原始数据、gold/test_patch、供应商响应、会话、`.env`、虚拟环境、缓存都留在忽略目录中。统计时同时报告原始选择数量、gold 有效数量、真实模型调用数量和官方解决数量，不用剩下的成功题替换原始分母。

## 上手后应该能独立完成什么

1. 跑通三个离线示例，解释为什么 FakeProvider 的成功不是 SWE 成绩。
2. 固定一题的数据 revision、base commit、镜像和 provider 配置，先完成 gold control。
3. 运行一次真实模型，沿工具结果、diff、红绿验证和官方报告还原修复过程。
4. 用同一标准区分下载故障、测试环境故障、模型补丁错误和 Harness 生命周期故障。
5. 从 Meter 解释物理调用、逻辑请求、未知用量预留和提前预算停止；不通过重试重置费用。
6. 从一次超时后的下一轮请求证明模型获得了失败反馈，从官方报告证明补丁正确。

先读[第 45 章](45-swebench-evaluation.md)的单题入口，再读[第 46 章](46-serial-evaluation.md)的批次/恢复、[第 57 章](57-qianwen-provider.md)的平台接入、[第 58 章](58-evaluation-timeout-recovery.md)的超时语义。本章配方只是运维 Consumer，复用正式端口与小循环，不宣称复制 Pi 或 DeepSeek Harness 的评测系统，也不提供排行榜上传、对抗性沙箱或服务端费用硬限额。
