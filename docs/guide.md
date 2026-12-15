# Colab Agent 使用手册

[返回快速入门](../README.md) · [自动模式](#自动模式) · [Drive 只读账号](#开通专用只读账号) · [故障恢复](#断线检查点与费用)

下文命令均从解压后的项目根目录运行。示例里的项目 ID、别名、目录和实验参数要替换为自己的值。

## 安装选项

把整个 `colab-agent` 文件夹复制到另一台 Mac，或解压独立安装包。在该目录打开终端，执行一条命令。

```bash
bash install.command
```

也可在访达里双击 **install.command**。首次运行按 Google 提示用本人账号确认授权，授权码只填回自己的终端。成功时会看到「Colab oauth2 已验证」，不会申请虚拟机。后续同一 macOS 用户下的 Agent 复用钥匙串授权。换机器、授权失效或钥匙串锁定时需要本人操作。

**磁盘不足时不要把训练目录设成离线可用。** 代码和小配置可以放在 Mac 或桌面版 Google Drive。大训练集留在个人或共享 Drive，由 Colab 直接读。第一次启用无人值守云端直读还需[开通专用只读账号](#开通专用只读账号)，安装器不会修改云端权限。

已有配额项目和无密钥读盘账号时，在新 Mac 上可以一次安装并验证这两项配置。替换下方项目 ID 和账号邮箱。使用同一已授权的 Google 账号。只上传时可省略 `--reader`。这条命令不创建服务账号，不修改共享。

```bash
bash install.command --project=PROJECT_ID --reader=colab-data-reader@PROJECT_ID.iam.gserviceaccount.com
```

## 日常只输入两项

新开一个 Codex 会话，把下面两行替换为自己的内容。项目内约定好训练集别名后，日常无需填写命令、会话名和凭据。

```text
工作区目录  drive://研究项目/分类器
实验内容    在 Colab 上用 T4 跑 3 个 epoch，对比两种学习率，把验证集指标和最佳检查点带回来。
```

Agent 读项目说明，选择或编写入口，先核对文件清单，再分配实例、跟踪日志、回收结果并释放实例。默认 CPU。GPU 和 TPU 受账号额度及可用性限制，不自动换用更贵的型号。自然语言由 Agent 转换成可执行实验，命令行接受文件入口和参数。若入口、数据权限或开销不明确，仍需要澄清。

### 给其他 Agent 的简短提示词

```text
先读取 ~/.codex/skills/colab-agent/SKILL.md，按其中规则用 ~/.local/bin/colab-agent 执行。先 plan --auto，按同一组参数 run --auto。小代码走 CLI，大文件优先复用 Drive 归档或云端直读。不要操作网页、扩大共享或自动保活。按任务编号取回并校验结果，确认只释放本任务的实例。
工作区目录  <路径>
实验内容    <任务与验收要求>
```

## 自动模式

先运行本地 `plan`，核对清单和费用上限，再用相同选项运行。以下示例只用安装包内的合成脚本。第二条命令会创建 CPU 实例，需要用户授权。

```bash
CA="$HOME/.local/bin/colab-agent"
"$CA" --json plan --auto --expect outputs/summary.json examples smoke.py
"$CA" run --auto --expect outputs/summary.json examples smoke.py
```

`--auto` 启用按摘要分流、同一实例重试和超时回收。去掉它仍按旧版方式传输、收取并释放。控制器只选择入口、依赖和明确列出的 `--include`。Agent 先读项目说明，确认数据版本、预期产物、硬件和授权范围。无权上传到已共享目录时不要运行包含新资产的计划。

| 计划字段 | 判断方法 |
| --- | --- |
| `files`、`bytes`、`hashes` | 本次 CLI 输入。入口、依赖和普通小代码直接传输。检查点按原方式恢复。 |
| `assets` | 包含 NPZ、权重、压缩包、CSV、Parquet 等静态格式，或单文件至少 4 MiB 的输入。优先匹配工作区已有的完整归档，旧记录必要时本地重打包比对。新文件分别打包，`upload` 表示将查重并按需续传，`reuse` 表示复用登记。 |
| `cloud`、`data`、`stage` | 已绑定的云端数据可直接分片读或先预载。若已明确本机路径对应同一已授权目录，可用 `drive-add train FOLDER_ID --local /绝对目录 --mode stage` 登记。当 `--include` 正好选中该目录，自动改走预载。默认模式为 `data`。显式别名优先。两种方式要求脚本使用下文的数据接口。 |
| `blockers` | 缺少默认上传目录的待上传摘要。空列表仍需在线预检。`plan` 不联网、不改共享、不申请实例。 |
| `policy`、`pipeline`、`expect` | 时间、次数、阶段和必需产物。按实际授权调整。 |

`--static PATH` 或 `--cli-file PATH` 可覆盖已选单文件的分流。后者仅用于已获授权的一次性输入。未绑定的云端占位文件会阻断自动运行。请换成明确的云端别名。避免同时传入同一资产的多个来源。

### 初始化和修复资产登记

1. 使用下文的 `drive-project` 和 `drive-init` 配置既有授权。已有专用目录时，先核对应用写入权限、查看者范围和父目录继承。仅在获得单独许可后，才可用 `drive-create` 查找或创建应用可见的个人根目录子文件夹 `colab-agent-assets`。此命令不共享文件。
2. 由所有者决定是否允许专用账号查看该目录及未来新增内容。单个测试文件的许可不覆盖其他文件或目录。只授权单文件时直接用 `--drive-asset SHA`，无需绑定默认目录。
3. 已获目录授权后执行下列两条命令。第二条会检查应用写入和专用账号列目录能力，并保存默认目录。没有默认目录时，自动模式禁止上传新资产。

```bash
"$CA" drive-add assets "$FOLDER_ID"
"$CA" drive-default assets
```

`sync=verified` 只说明上传端核对过文件。若已有 ZIP 且本地登记缺失，可执行 `"$CA" drive-register "$WORKSPACE" "$SHA" "$FILE_ID"`，用个人应用访问范围校验原文件名、大小和 SHA-256，然后用读盘账号试读。已有不同文件 ID 的记录会保留。登记不迁移文件，也不上传内容。无本地成员清单的多文件包请显式指定 `--drive-asset "$SHA"`。

`drive-check --asset WORKSPACE SHA` 与运行前检查都用专用身份核对 ID、文件名、大小、SHA-256、下载能力及前四字节的 HTTP 206 响应。结果另存为 `colab-runs/drive-assets/<SHA>.reader.json`。只有当次 `READY` 才放行。遇到 `BLOCKED` 或 404 先核对文件 ID、原归档是否存在和专用账号权限。缺少共享时向所有者申请该文件的查看和下载权限，修好后重做检查。不要重传、更改 IAM、自行重建输入或跳过项目内部校验。VM 解压前还会验证整个 ZIP 的 SHA-256。

公开来源只能通过 `--public-inputs sources.json` 明确选择项目已批准的版本。例如清单结构为 `{"data/base.npz":{"url":"https://example.org/base.npz","bytes":123,"sha256":"替换成真实的64位小写摘要"}}`。VM 无凭据直连 HTTPS，不跟随重定向，不接受查询串和用户信息。大小和 SHA-256 均符合才继续。禁止把权限失败自动转换为下载或重建。

### 诊断、重试和回收

```bash
"$CA" --json diagnose "$ID"
"$CA" status "$ID"
# 以下命令按状态选择，不要顺序执行
"$CA" resume "$ID"
"$CA" retry "$ID"
"$CA" confirm-reclaimed "$ID"
"$CA" cleanup "$ID"
```

- **断线或回传中断**时，`resume` 只接回和收取。不要重提。自动模式对同一工作区、入口和参数的未释放任务拒绝再次 `run`。任务锁阻止同时重试和收取。
- **已收取失败结果**时，查看 `stage`、`error_code`、`retryable`、`next_action`、`deadline` 和 `result/run.log`。仅当 `retryable=true` 时，修好已选文件后使用 `retry`。它重新验证 CLI 会话名、端点指纹、失败回执和缓存，与上一次比较文件摘要，跳过未变文件，删除的代码不会带到新尝试。数据源、硬件或静态版本变化需重新规划。没有自动重提或升级算力。
- **已确认回收**时，`confirm-reclaimed` 会再查官方会话列表，原名称和端点均消失才记录回收。核对身份、最近一次下载的检查点和脚本恢复逻辑后，按原授权用 `run --auto --restore ID ...` 建立新任务。网络异常、分配结果未知、单次 404 都不能证明回收。代码、依赖与 VM 缓存不会跨实例继承。
- **结果验收**包含退出码、分块、任务与尝试编号、日志和归档验证记录。可重复使用 `--expect outputs/文件名` 检查非隐藏文件及其回传摘要。指标是否符合实验目标仍由项目和 Agent 验收。第 1 次结果位于 `colab-runs/<ID>/result/`，第 N 次位于 `colab-runs/<ID>/attempts/N/result/`，每次另存 manifest、upload 和 attempt 记录。用 `diagnose` 的 `result` 定位最近结果。
- **时间和次数**由 `--repair-minutes`（CPU 20，GPU/TPU 5，0 表示不保留）、`--max-repairs`（3）、`--same-failure`（2，含首次）和 `--max-minutes`（从分配前开始，CPU 360，GPU/TPU 60）控制。总时限不会随重试延长。相同失败按阶段、类别、退出码和日志末行摘要计数。原始输入校验失败、无有效缓存或耗尽次数时，收回失败结果后直接释放。总时限届满会停止实例，即使计算或回传尚未完成。长实验应先核对时间预算并定期保存检查点。
- **独立清理**依靠当前用户的 macOS GUI 登录会话，每个自动任务单独注册 `~/Library/LaunchAgents/local.colab-agent.<ID>.plist`。注册失败不申请实例。每 60 秒检查本任务，前台退出后尝试收取状态和结果。到期只停止身份匹配的 VM，释放后移除定时任务。没有模拟活动。Mac 睡眠、退出登录、离线、钥匙串锁定、文件访问受限或网络超时都可能延迟处理。无法确认停止时查看 `cleanup_pending`，恢复登录与网络后定时补偿，也可单独 `cleanup ID`。这是本机回收机制，无法保证云端按秒停费。只有明确放弃未收回结果时才手工 `stop ID`。

### 可选阶段与结构化输出

普通脚本直接运行。项目若有预检、完整性验证和小样本检查，可在工作区放置如下 `steps.json`，使用 `--pipeline steps.json --include scripts`，入口仍为训练脚本。

```json
[
  {"name":"check","kind":"preflight","script":"scripts/check.py"},
  {"name":"validate","kind":"integrity","script":"scripts/verify.py"},
  {"name":"features","kind":"prepare","script":"scripts/prepare.py","inputs":["scripts/utils.py"],"outputs":["checkpoints/features.dat"]},
  {"name":"small","kind":"smoke","script":"scripts/smoke.sh","args":["10"]}
]
```

阶段串行执行，任一非零退出即阻止后续阶段。预检、完整性和 smoke 每次重跑。只有声明输出的 prepare 可以复用，流式数据禁用阶段复用。缓存键包含脚本、声明的 CLI 依赖、参数、Python 和依赖清单、静态资产、预载内容及上游阶段摘要。请把间接导入也列入 `inputs`。输出限于 `checkpoints` 下独立的非隐藏文件，`ca-stage-` 前缀为控制器保留。输出损坏或摘要变化会重新执行。依赖安装按 requirements 和本地 `-r/-c` 引用摘要复用，引用文件也需 `--include`。建议锁定版本，外部可变依赖和脚本自行改动的环境不会被自动识别。

在非交互命令前放 `--json`，标准输出返回单个 JSON 对象。计划在 `plan` 字段中，状态含 `stage`、`error_code`、`retryable` 和 `next_action`。例如完整性阶段失败为 `DATA_INTEGRITY`，训练入口非零为 `TRAIN_FAILED`，缺失约定产物为 `OUTPUT_INVALID`。控制器不根据普通脚本的自由文本猜测内部阶段。长任务需要立即记录编号时使用普通 `run` 或另查 `list`。

离线回归可用 `bash tests/install.sh --offline`，需本机已有 uv、Python 3.12 和缓存的依赖。另可用 `~/.local/share/colab-agent/venv/bin/python -Es tests/launchd.py` 在临时目录验证真实 launchd 和模拟 CLI，只操作临时任务。

## 验证安装

以下命令均从解压目录运行。前两项不创建实例，后两项会使用 Colab 配额。

| 命令 | 检查内容 |
| --- | --- |
| `bash verify.command --offline` | 安装副本、离线模拟测试和上传清单，不连接 Google |
| `bash verify.command` | 再检查真实 Colab 授权，已配置时验证 Drive 上传项目、专用账号签发和已绑定的目录 |
| `bash verify.command --cpu` | 新建一个 CPU 实例，计算 0 到 999 的平方和并核对 332833500，取回结果后释放 |
| `bash verify.command --drive-probe probe` | 在 CPU 实例读取测试目录中的第一个小文件，回传字节数与 SHA-256。样本不得超过 1 MiB |

仅安装程序和技能可运行 `bash install.command --no-login`，本人稍后执行 `~/.local/bin/colab-agent login`。若不想追加全局指令，加 `--no-global`。脚本支持 Apple Silicon 和 Intel，优先用已有 uv，找不到时下载校验过的 macOS 原生 uv，自动准备 Python 3.12、独立虚拟环境、官方 google-colab-cli 0.8.1 和哈希锁定的依赖。需要可访问 PyPI、Python 下载源和 Google 的网络。无需 sudo，不改 shell 配置。重复运行可更新本工具。

## 工作区和数据怎么选

| 内容 | 推荐路径 | Mac 磁盘占用 |
| --- | --- | --- |
| 本地代码 | 给出绝对目录，如 `~/Research/project` | 仅打包选中的输入 |
| Drive 中的代码 | 单账号可用 `drive://项目/子目录`，多账号、镜像、其他语言或共享盘用访达中的完整目录 | 在线文件按需下载，可能留在系统缓存 |
| 本地可复用数据、NPZ、模型权重 | `drive-upload` 一次建档，再用 `--drive-asset` 按摘要读取 | 首次需要临时 ZIP 空间，复用时仅需记录文件 |
| 大训练集，单个分片放得下 | `--data train`，由训练脚本逐个读取 | 数据文件不经过 Mac |
| 多轮复用且整套能装进 VM | `--stage valid`，在训练前预载到 VM | 数据文件不经过 Mac，每台新 VM 都要重新预载 |
| 权重、日志和检查点 | 小结果回到 `工作区/colab-runs/任务编号/` | 需要足够的下载、解包和最终保存空间，Drive 工作区也会占用缓存 |

桌面版云端硬盘只用于访问工作区，使用本地代码时可以不安装。现有 CLI 已能传输代码与结果，训练数据走 Drive API，因此无需再装 Drive CLI、rclone 或第三方 SSH 工具。macOS 的在线文件有时必须先完整下载，暂停同步时无法拉取。参见 [Google 的 macOS 说明](https://support.google.com/drive/answer/12178485?hl=zh-Hans)。

**不要给 `--include` 传大型数据目录。** 它会在 Mac 打包。训练集按单个可容纳的分片组织，例如若干 tar 或 Parquet 文件。很多小图片文件会产生大量 Drive 请求，反复读很慢，适合先在获授权的云端环境分片。单个文件比 VM 剩余空间还大时，应先切分。本工具不会自动改写、公开或迁移原始数据。

## 可复用输入与上传超时

**代码和数据分开传。** 一个很短的 smoke 脚本也可能依赖几十 MiB 的权重。Agent 应检查 `plan` 的文件清单、大小和 `cli_upload.archive_candidates`。单个文件达到 4 MiB 或扩展名属于常见模型、数组格式时会列为候选。这个提示不会自行上传、共享或改写文件。具体路径由 Agent 按项目、数据复用频率和已有授权选择。

### 小脚本和一次性输入

```bash
CA="$HOME/.local/bin/colab-agent"
"$CA" plan examples smoke.py
"$CA" run examples smoke.py
```

官方 CLI 上传的初始块大小为 1 MiB，弱网可在工作区前加 `--chunk-kib 256 --upload-timeout 120`。可选范围分别为 128–8192 KiB 和 10–3600 秒，默认每次上传进程超时 90 秒，CLI 内部还有自身的网络超时。遇到连接中断、超时或可重试的 HTTP 错误，先读回该块并核对 SHA-256。远端已收到就直接继续，否则退避重试当前偏移，必要时减半至 128 KiB，每个偏移最多尝试 4 次。限流时保持块大小。授权和权限错误直接报告。

`colab-runs/<ID>/upload.json` 记录压缩包总字节、已确认字节、块数、重试次数和回执丢失后核实成功的块数。已确认的前缀不会因一次重试而重传。耗尽重试后会尝试释放未开始实验的实例。此时先确认 released，再调整路径重新 run。CLI 直传阶段不提供跨进程续传，`resume` 仅用于已提交的实验。

### 本地可复用数据优先用 Drive 原生断点续传

上传独立于 Colab 实例。Mac 复用 Colab CLI 登录，指定已启用 Drive API 的配额项目。当前用户在该项目需有 `serviceusage.services.use`。出现 403 时先核对项目、API 和目标权限。项目参数只影响本工具的请求。[`drive.file` 授权](https://developers.google.com/workspace/drive/api/guides/api-specific-auth)只覆盖应用创建或获准访问的文件，粘贴目录链接不会扩大访问范围。

```bash
CA="$HOME/.local/bin/colab-agent"
WORKSPACE="$HOME/Research/project"
"$CA" drive-project PROJECT_ID       # 每台 Mac 配一次，安装时已设置可略过
"$CA" drive-project                  # 随时验证，不申请 VM
"$CA" drive-upload --dry-run "$WORKSPACE" data/subset.npz weights/base.pt
"$CA" drive-upload "$WORKSPACE" data/subset.npz weights/base.pt
```

手动 drive-upload 优先使用已绑定的默认资产目录，未绑定时沿用当前账号「我的云端硬盘」根目录。经授权可用 `--folder FOLDER_ID` 指定应用有写权限的文件夹，先确认其继承的共享范围。命令不改共享权限。上传前核对 dry-run 的文件清单、大小及排除项。仅在云端的输入应改用 `--data` 或 `--stage`。Mac 本地要能容纳临时 ZIP，单包最多 5 万个文件，建议按更新频率分包。

- **断网或进程退出**后在同一台 Mac 保持输入、账号、项目和目录不变，重跑原命令。会重新打包，核对内容摘要后向 Drive 查询已接收的字节。默认每块 4 MiB，可用 `--chunk-mib 1` 降低初始块大小。请求超时或丢回执时先查进度，再重试剩余部分。会话过期后复查已有文件，必要时从头上传。参见 [Google 的续传协议](https://developers.google.com/workspace/drive/api/guides/manage-uploads)。
- **已完成的归档**使用 `ca-input-<SHA256>.zip` 命名。确认大小和 SHA-256 后，将文件 ID、来源清单、大小、恢复位置和校验结果写到 `工作区/colab-runs/drive-assets/<SHA256>.json`。同一目标的相同内容会直接复用。重复实验直接引用摘要，无需 Mac 再次打包。换工作区或换 Mac 时保留对应记录文件。摘要相同但上传目标改变时，主记录指向最近目标，旧记录保存在同目录的 `history/`。
- **私有文件读取**需要[专用只读账号](#开通专用只读账号)。若未继承授权，所有者只将相应 ZIP 以查看者身份共享给该账号。单文件无需 `drive-add`，也无需共享上级文件夹。个人 OAuth、刷新令牌和续传地址均留在 Mac。不要复制、输出或提交 `~/.local/state/colab-agent/drive-uploads/`。
- **已在 Drive 的数据**优先直接用已有授权和记录。没有权访问的目录不能通过重新上传、自动修改共享或回退到个人全盘挂载来解决。

```bash
SHA='替换为上传返回的64位sha256'
"$CA" drive-check --asset "$WORKSPACE" "$SHA"
"$CA" plan --drive-asset "$SHA" --include src "$WORKSPACE" train.py
"$CA" run  --drive-asset "$SHA" --include src "$WORKSPACE" train.py
```

`drive-check --asset` 用读盘身份核对单文件元数据和下载权限，试读 ZIP 的前四个字节，不创建实例。run 在分配 VM 前重复该检查。可多次指定 `--drive-asset`，各归档及 CLI 代码不能有重叠路径。Colab 从 Drive 下载、核对实际 SHA-256 并恢复原相对路径。训练代码可直接打开 `data/subset.npz` 和 `weights/base.pt`，无需修改 Notebook 或再次挂载。VM 需要能放下压缩和解压数据。查看 `result/receipt.json` 中的 `archive_integrity` 和 `verified_archives` 验收。

### 备用路径为 Drive 桌面同步归档

先在有写入权限的 Drive 桌面同步目录准备一个独立归档目录，例如 `drive://项目/实验归档`。共享目录中的文件可能被其他成员读取。命令只写入明确指定的现有目录，不创建共享权限。镜像目录和共享盘可直接用完整本机路径。若给出普通目录，工具仅生成本地归档，不会替你启用 Drive 同步。

```bash
CA="$HOME/.local/bin/colab-agent"
WORKSPACE="$HOME/Research/project"
DEST='drive://项目/实验归档'
"$CA" archive --dry-run "$WORKSPACE" "$DEST" data/subset.npz weights/base.pt
"$CA" archive "$WORKSPACE" "$DEST" data/subset.npz weights/base.pt
```

归档命令不申请计算资源。它保留工作区相对路径，生成 `ca-input-<SHA256>.zip`，并将文件清单、目标目录、大小、时间和 SHA-256 写到 `工作区/colab-runs/archives/<SHA256>.json`。同一内容的归档可复用。数据版本不变时直接使用上次的摘要，无需再次打包。权重和数据有不同更新周期时可分开打包，重复传入 `--archive`。单包最多 5 万个文件，独立 Drive 归档不受 CLI 的 2 GiB 限制。Mac 需有打包空间，VM 需能存放归档及解压数据。仅在云端的文件应直接用下文的 `--data` 或 `--stage`。

**无人值守读取**。将同一个云端归档目录绑定为 `assets`，参见下方只读账号配置。输出的 `sync=unconfirmed` 说明本机已落盘，云端同步由 Drive 桌面客户端负责。run 会在申请实例前检查同名文件唯一、可下载且 [Drive 的 SHA-256 元数据](https://developers.google.com/workspace/drive/api/reference/rest/v3/files) 一致。未同步时等待并复查即可。

```bash
SHA='替换成归档返回的64位sha256'
"$CA" plan --archive "assets:$SHA" --include src "$WORKSPACE" train.py
"$CA" run  --archive "assets:$SHA" --include src "$WORKSPACE" train.py
```

**本人交互挂载**。没有专用读盘账号时，本人可以在终端选择官方 `colab drivemount`，按 Google 的提示授权。它执行的是 `from google.colab import drive` 和 `drive.mount('/content/drive')`。此模式会让 VM 中的代码访问个人 Drive 的其他内容，请仅对可信代码和依赖使用。非交互运行会在申请实例前拒绝此模式。参见 [Colab 挂载权限](https://research.google.com/colaboratory/faq.html)。

```bash
"$CA" run --mount-archive "MyDrive/项目/实验归档/ca-input-$SHA.zip" --include src "$WORKSPACE" train.py
```

两种读取方式都会在 VM 上再次核对 SHA-256，恢复为 `data/subset.npz` 和 `weights/base.pt`，再执行入口。不要把同一个文件又放进 `--include`，重名或校验失败会阻止实验启动。根目录 Notebook 和普通脚本可以直接使用这些相对路径，子目录 Notebook 需按其工作目录调整。实际通过校验的摘要记录在结果 `receipt.json` 的 `verified_archives` 中。

## 开通专用只读账号

无人值守读取已有 Drive 数据或归档时需要。先做一次云端配置，再在每台 Mac 绑定别名。准备一个有权管理的 Google Cloud 项目和登录 Colab 的 Google 账号。若已有合适的专用服务账号，跳过第 1 步。

1. **管理员一次性操作**。检查 [setup-reader.sh](../setup-reader.sh)，在已登录 gcloud 的终端或 Google Cloud Shell 中运行。使用 Cloud Shell 时只需上传这一个脚本。替换项目 ID 和登录 Colab 的账号邮箱。

   ```bash
   bash setup-reader.sh PROJECT_ID YOU@example.com
   ```

   脚本启用 IAM、IAM Credentials 和 Drive API，创建 `colab-data-reader`，只在该新服务账号上给指定用户授予 Token Creator。它不创建项目、不生成私钥、不更改 Drive 共享。如果同名账号已存在，脚本会中止，防止误授权。使用已有账号时请管理员核实这些 API 和权限，登录用户还需在该项目有 `serviceusage.services.use`。若新建账号后绑定失败，检查权限并单独重试脚本中的绑定命令。参见 [Google 短期凭据说明](https://docs.cloud.google.com/iam/docs/create-short-lived-credentials-direct)。

2. **只共享所需文件或目录**。使用单个归档时只共享该文件。需要按别名读取整个目录时，再按下述范围授权。在「我的云端硬盘」和「共享云端硬盘」中，分别把实际数据文件夹以查看者权限共享给脚本输出的服务账号邮箱。别人共享给你的目录可能需要所有者操作。若组织禁止对外共享、限制下载或要求共享盘成员资格，请管理员配置允许的身份。不要把文件改为公开或给读盘账号项目编辑权限。快捷方式请用目标目录链接。

3. **本机登记和检查**。用真实账号和文件夹链接替换示例。别名可按项目命名。probe 目录只放一个无敏感信息的小样本。

   ```bash
   CA="$HOME/.local/bin/colab-agent"
   "$CA" drive-init colab-data-reader@PROJECT_ID.iam.gserviceaccount.com
   "$CA" drive-add train 'https://drive.google.com/drive/folders/TRAIN_FOLDER_ID'
   "$CA" drive-add valid 'https://drive.google.com/drive/folders/VALID_FOLDER_ID'
   "$CA" drive-add probe 'PROBE_FOLDER_ID'
   "$CA" drive-check
   bash verify.command --drive-probe probe
   ```

   `drive-check` 验证签发和目录可列出，无法证明每个文件都允许下载。probe 使用 [Drive 文件下载接口](https://developers.google.com/workspace/drive/api/guides/manage-downloads) 做端到端验证。目录来自共享盘时会使用 [共享盘参数](https://developers.google.com/workspace/drive/api/guides/enable-shareddrives)。每台 Mac 可重复第 3 步，或在受信任的 Mac 之间单独迁移 `~/.local/state/colab-agent/drive.json`，再运行 `drive-check`。这个文件可能含账号、目录 ID 和本机路径，换机后建议重新绑定，请勿提交到仓库。

Mac 用已授权的 Colab 身份和 cloud-platform 权限申请 1 小时的 `drive.readonly` 短期令牌。需要持续读盘时，监看中的 run/resume 约每 45 分钟刷新。仅预载或读取归档时，控制器在下载结束后、安装依赖和执行入口前移除令牌文件。令牌通过独立文件传给指定 VM，个人刷新令牌和服务账号私钥不进入 VM。**短期令牌能读该服务账号有权读的所有文件**，别名仅用于选择数据。仅对可信训练代码、Notebook 和依赖启用数据访问，按权限边界拆分专用账号。参见 [Drive 授权范围](https://developers.google.com/workspace/drive/api/guides/api-specific-auth)。断网过久时，新分片请求可能在令牌到期后失败。能预载的数据优先用 `--stage`，预载完成的文件可以继续在该 VM 上读。

## 命令行和训练脚本

```bash
CA="$HOME/.local/bin/colab-agent"
WORKSPACE='drive://研究项目/分类器'
"$CA" doctor
"$CA" plan --gpu T4 --include src --requirements requirements.txt --data train --stage valid "$WORKSPACE" train.py --epochs 3
"$CA" run  --gpu T4 --include src --requirements requirements.txt --data train --stage valid "$WORKSPACE" train.py --epochs 3
```

所有控制选项放在工作区前。入口使用工作区内的相对路径，支持 Python、Bash 和普通 Jupyter Notebook。入口后的参数原样传给脚本。Notebook 通过 VM 的 nbconvert 执行，不接收额外参数，结果保存为 `outputs/executed.ipynb`。如果环境缺少 nbconvert 或 ipykernel，请在 requirements 中声明。依赖交互式单元格、Drive 挂载或浏览器组件的 Notebook 需要先改成批处理方式。

默认只打包入口。用多个 `--include` 选取依赖文件或目录。隐藏文件、常见凭据名、符号链接、虚拟环境和旧结果会被排除或拒绝。plan 显示传输范围，cloud_only_bytes 估计待从桌面 Drive 拉取的字节数。文件名过滤无法识别硬编码密码，命令参数、日志和脚本中都请勿放秘密。run 在分配 VM 前完成本地读取与打包。CLI 输入包、检查点包和最终结果包各限 2 GiB、5 万个文件。上传默认从 1 MiB 开始，检查点和结果下载仍使用 8 MiB 分块。Drive 直读的训练数据不受这个打包上限约束。

```python
import os
from pathlib import Path
import colab_data

validation_dir = Path(os.environ["COLAB_DATA_DIR"]) / "valid"  # --stage valid
output_dir = Path(os.environ["COLAB_OUTPUT_DIR"])
checkpoint_dir = Path(os.environ["COLAB_CHECKPOINT_DIR"])

for shard in colab_data.shards("train", ".tar"):  # --data train
    print(shard.name, shard.stat().st_size)
    # 在本次迭代内处理完该分片，进入下一个分片会清理上一个临时目录。
```

一次性预载时，脚本直接读 `COLAB_DATA_DIR/别名`。分片读取可用 `colab_data.files(alias)` 列出元数据，`colab_data.download(item, directory)` 取单个文件。连接中断会尝试范围续传，核对长度及可用的 MD5。原生 Google 文档、重名文件、快捷方式和禁止下载的文件会报错。

## 断线、检查点与费用

控制器为每个任务分配独立会话和编号，同一任务可有多次尝试。实验在远端 Jupyter 内核中执行。连接中断后，旧 VM 可能仍在计算。不要直接重复 run。

```bash
CA="$HOME/.local/bin/colab-agent"
"$CA" list
ID='替换成上一步的任务编号'
"$CA" status "$ID"
"$CA" resume "$ID"
```

- **重连原实例**。status 读取状态和最近 4 KiB 日志到本地 progress.json。resume 只接回本机这次任务，继续下载、校验和释放，无需重新申请实例。同一任务只允许一个监看进程。连续读取失败或状态长时间停止更新时会明确报错，无法据此认定 VM 已回收。
- **实例已被回收**。确认旧实例消失后，用原 run 命令加 `--restore "$ID"` 开新任务。它从同一工作区的 result 或最近快照导入 checkpoints，实验脚本必须实现恢复逻辑。参见 [smoke.py](../examples/smoke.py)。训练时还要保存模型、优化器、步数和必要的随机状态。
- **保存结果**。工作区中的 `colab-runs/<ID>/` 包含 manifest.json、滚动的 snapshot-* 和最终 result。远端只有 outputs、checkpoints 下的非隐藏普通文件及合并的 run.log 会回传。默认每 300 秒检查变更，可通过 `--snapshot-seconds` 调整。检查点宜采用临时文件加原子替换，避免传输半写文件。旧模式需要保持监看进程运行。大模型应另配经授权的云端输出存储，本工具的训练数据账号仅可读。
- **释放实例**。旧模式在收回成功或失败结果后释放，自动模式会按上文规则保留可修复的失败实例。检查 receipt.json、关键指标、日志及 `released: true`。Ctrl-C 仅中断本地监看。取回失败仍可能计费，先 resume。明确取消并接受丢失未取回结果时运行 `"$CA" stop "$ID"`。新建超时且编号未绑定时，用官方 CLI 的 sessions 核对，不自动重试创建或停止归属不明的实例。
- **连接与配额**。代理 503 或 TLS 失败先恢复网络并执行 doctor。授权失效由本人执行 login。不要使用 colab auth 修复 CLI 登录，它用于 VM 内部 Google Cloud 授权。Colab 可能回收实例，tmux 不能保住 VM，本工具不启动 SSH、第三方隧道或人工保活。参考 [官方 CLI](https://github.com/googlecolab/google-colab-cli) 和 [Colab 限制](https://research.google.com/colaboratory/faq.html)。

## 安装位置与维护

| 路径 | 用途 |
| --- | --- |
| `~/.local/bin/colab-agent` | 与当前工作目录无关的命令入口 |
| `~/.local/share/colab-agent/` | 控制器和独立 Python 环境，官方命令位于 venv/bin/colab |
| `~/.local/state/colab-agent/` | 每次任务的私有会话状态和进度。不要复制整个目录或输出 sessions.json、transport.log |
| `~/.codex/skills/colab-agent/` | Codex 技能，遵循 CODEX_HOME 设置 |
| `~/.codex/AGENTS.md` | 只追加 global.md 的标记段，保留旧规则。其他 Agent 可引入同一份技能和命令入口 |

机器或系统用户之间不要同步钥匙串凭据、OAuth 缓存、虚拟环境或进行中任务的会话文件。其他 Agent 需要本机命令执行权限、相同 macOS 用户和可用的钥匙串。只读沙箱不会因为安装技能而获得权限。卸载前先收取结果、停止自己的会话，再移除命令入口、安装副本、技能与标记段。私有状态需单独核对后再清理。

维护者可用 `bash tests/install.sh` 在临时 HOME 中验证无预装 uv 的安装和重装。依赖锁由 requirements.in 生成，更新后要重新测试 arm64 和 x86_64 的 wheel 可用性。Intel 机器使用单独锁定的 cryptography 版本。安装包不含任何用户目录、密钥、实验数据或实际会话状态。
