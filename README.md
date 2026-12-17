# Colab Agent -- 让agent用colab运行实验的一套规范，安全且省token

在 Mac 上用一条命令把 Python、Bash 或 Jupyter 实验交给 Google Colab。任务结束后，日志、产物和检查点回到项目目录。脚本出错时，可以在限时窗口内修复代码并重试，复用原实例上的依赖和数据。

支持直接使用命令行，也附带 [Codex 技能](skills/colab-agent/SKILL.md)。基于 [Google Colab CLI](https://github.com/googlecolab/google-colab-cli) 构建，由本项目独立维护。

[安装与第一条命令](#安装与第一条命令) · [交给 Agent](#交给-agent) · [失败与断线](#失败与断线) · [完整手册](docs/guide.md) · [版本记录](CHANGELOG.md)

## 安装与第一条命令

1. [下载 macOS 安装包](https://github.com/coreywoo27/colab-agent/releases/download/v0.1.0/colab-agent-v0.1.0-macos.zip)，双击 ZIP 解压。
2. 打开解压后的 `colab-agent` 文件夹，双击 **`install.command`**，按提示完成 Google 授权。

首次安装需要联网，不会申请 Colab 实例。安装器会安装命令行工具和 Codex 技能，并在 Codex 的 `AGENTS.md` 中追加使用说明。

<details>
<summary>可选 · 校验下载文件（SHA256）</summary>

如需在安装前核对文件完整性，可另行下载 [SHA256SUMS](https://github.com/coreywoo27/colab-agent/releases/download/v0.1.0/SHA256SUMS)，与 ZIP 放在同一目录。在该目录打开终端，运行以下命令。

```bash
shasum -a 256 -c SHA256SUMS
```

看到 `OK` 即为校验成功。如果校验失败，请重新下载后再安装。

</details>

### 可选 · 暂不登录，先在本机验证

在解压后的 `colab-agent` 目录或克隆的仓库根目录打开终端。若不希望追加全局指令，安装时加 `--no-global`。

```bash
bash install.command --no-login
bash verify.command --offline
CA="$HOME/.local/bin/colab-agent"
"$CA" --version
"$CA" --json plan --auto --max-minutes 10 --repair-minutes 0 --expect outputs/summary.json examples smoke.py
```

检查 `plan.files` 中只有 `smoke.py`，`plan.hardware` 为 `CPU`，`plan.blockers` 为空。此时还没有上传任何文件。计划检查本地输入，云端权限会在执行时再次检查。

### 第一次云端运行

在项目根目录打开终端。如果安装时跳过了登录，先运行 `~/.local/bin/colab-agent login`，授权码只填回本人终端。下面的 run 命令会使用 Colab CPU 配额，限时 10 分钟，关闭失败后的保留窗口。

```bash
CA="$HOME/.local/bin/colab-agent"
"$CA" doctor
"$CA" run --auto --max-minutes 10 --repair-minutes 0 \
  --expect outputs/summary.json examples smoke.py
```

记下命令输出的任务编号。成功时应看到 `exit_code` 为 `0` 且 `released` 为 `true`。打开 `examples/colab-runs/<任务编号>/result/outputs/summary.json`，示例的 `total` 应为 **332833500**，即 0 到 999 的平方和。

## 交给 Agent

安装后新开 Codex 对话，给出工作区和目标即可。下例把授权限制在一次小型 CPU 任务内。

```text
工作区目录为 ~/Projects/demo。请使用 colab-agent 检查 train.py 的依赖和输入，
先给出计划。只允许 CPU，最多运行 15 分钟，不新增 Drive 共享。
运行后取回 outputs/metrics.json，报告指标、任务编号及实例是否已释放。
```

其他支持本机命令执行的 Agent 也可以读取 [SKILL.md](skills/colab-agent/SKILL.md)。直接使用 CLI 时，请传入入口文件和参数，不要把自然语言说明传给 shell。

## 运行自己的项目

脚本将要取回的文件写到 `COLAB_OUTPUT_DIR`，把可恢复状态写到 `COLAB_CHECKPOINT_DIR`。项目需自行实现检查点的保存与加载。默认只选择入口文件，其他代码和依赖要显式列出。

```bash
CA="$HOME/.local/bin/colab-agent"
WORKSPACE="$HOME/Projects/demo"
"$CA" plan --auto --max-minutes 15 --include src --requirements requirements.txt \
  --expect outputs/metrics.json "$WORKSPACE" train.py --epochs 1
```

核对计划后，将上面的 `plan` 换成 `run`。控制器选项放在工作区之前，入口之后的参数传给脚本。脚本只需标准库时可省略 `--requirements`。Notebook 入口不接受额外参数，需能在无交互环境中执行。

| 要处理的输入 | 建议方式 |
| --- | --- |
| 经常修改的源码 | 用 `--include` 选择文件或目录，同一 VM 重试时只传变更 |
| 本地模型、NPZ、较大静态文件 | 自动模式按摘要匹配归档。新资产需要事先绑定可写且专用账号可读的 Drive 目录 |
| 已经在 Drive 上的训练集 | 用 `--data` 分片读取，或用 `--stage` 预载，再由脚本读取 |
| 需要先做完整性或小样本检查 | 用 `--pipeline` 声明阶段，任一阶段失败后停止后续执行 |

详见 [资产目录和权限](docs/guide.md#初始化和修复资产登记)、[只读账号设置](docs/guide.md#开通专用只读账号) 和 [阶段定义](docs/guide.md#可选阶段与结构化输出)。上传校验成功不代表专用账号能下载。遇到 404 时先检查原文件和读盘权限，不要反复上传。

## 失败与断线

先用 `"$CA" list` 找到任务编号，设置 `ID` 后运行 `"$CA" --json diagnose "$ID"`。根据当前状态选择下一步。

| 当前情况 | 操作 |
| --- | --- |
| 正在运行 | `"$CA" status "$ID"` 查看状态 |
| 本地监看中断或结果尚未收完 | `"$CA" resume "$ID"` 接回原任务 |
| 已收取失败结果且 `retryable=true` | 查阅 `run.log`，修复后执行 `"$CA" retry "$ID"` |
| 已核实原实例被回收 | 用 `confirm-reclaimed "$ID"` 再检查，确认检查点有效后，给原运行命令加 `--restore "$ID"` 新建任务 |
| 到期但显示 `cleanup_pending` | 恢复网络与登录，执行 `"$CA" cleanup "$ID"` 后复查 `released` |
| 确定要取消并放弃未收回的结果 | `"$CA" stop "$ID"` 只停止该任务 |

以 `diagnose` 的 `result` 字段为准。第一次收取的结果放在 `colab-runs/<ID>/result/`，后续尝试分别保存在 `attempts/N/result/`。请同时检查 `receipt.json`、日志和实际指标。

**费用提醒**　自动模式下，CPU 默认总时限 360 分钟，失败后保留 20 分钟。GPU 和 TPU 分别为 60 分钟和 5 分钟。最多修复 3 次，相同失败累计 2 次后结束。可用 `--max-minutes` 限制总时长，用 `--repair-minutes 0` 关闭修复窗口。Mac 通过 launchd 尝试收取结果并回收实例。睡眠、离线、注销或授权失效都可能延迟停机。总时限到达时可能丢失尚未取回的结果。

## 隐私与维护

- 仅运行可信代码，先看清单。不要把密码、令牌或私钥放进脚本、参数和输出。Drive 专用账号的可见范围决定 VM 能读取哪些数据。
- 本机状态位于 `~/.local/state/colab-agent/`。任务记录和结果可能含本机路径、账号、参数及业务数据，不要提交到仓库或直接分享。
- 升级前先收取正在运行的任务。解压新版后重新执行安装和离线验证。卸载及文件位置见 [维护说明](docs/guide.md#安装位置与维护)。
- 本版在 Apple Silicon 上使用模拟 CLI 和合成数据验证。详见 [验证与打包](docs/maintenance.md)。

## License

本项目采用 [MIT License](LICENSE) 开源。

Copyright © 2026 Yiqing Wu.
