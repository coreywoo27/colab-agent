# 验证与打包

[返回快速入门](../README.md) · [使用手册](guide.md)

以下命令都在项目根目录运行。离线测试通过本地模拟 CLI 执行远端驱动，使用临时目录、合成输入和模拟网络响应。无需提供真实账号或云端数据。

## 本地验收

安装后运行以下命令，检查版本、安装副本、测试及 CPU 输入计划。

```bash
"$HOME/.local/bin/colab-agent" --version
bash verify.command --offline
```

有 uv、Python 3.12 和依赖缓存的维护者还可以验证首次安装及重复安装。这条命令临时设置 HOME 和 CODEX_HOME，不会覆盖日常使用的安装副本。

```bash
bash tests/install.sh --offline
```

如需验证 macOS 的定时回收，请在已登录的图形桌面执行以下命令。测试短暂注册一个独立的 launchd 任务，使用模拟命令行和临时状态，最后卸载该任务。

```bash
"$HOME/.local/share/colab-agent/venv/bin/python" -Es tests/launchd.py
```

v0.1.0 的 56 项离线测试覆盖分块传输、Drive 权限与完整性、静态资产复用、失败重试、阶段缓存、断线接回、检查点校验、并发隔离和回收。测试包含故意构造的虚拟身份和错误响应。云端验证需另行安排，详见[验证安装](guide.md#验证安装)。

## 生成发行包

同步更新 `agent.py` 的 `VERSION`、快速入门和版本记录。使用 Python 3.12 运行打包工具。

```bash
python3 tools/package.py
(cd dist && shasum -a 256 -c SHA256SUMS)
```

工具只打包 `FILES` 中的普通文件，拒绝符号链接。ZIP 使用统一时间戳与权限，不包含 Git 历史、用户目录、运行产物或 macOS 扩展属性。新增运行时模块时，同步检查安装器、验证脚本和打包文件清单。

上传前逐个审查发行文件和 Git 提交身份，尤其是路径、邮箱、账号、凭据、项目编号及数据地址。文件清单不能识别写在源码里的秘密。将 ZIP 解压到空目录，重新执行安装与离线检查。只将 ZIP 和 SHA256SUMS 作为发行附件，不附带原始测试日志、本机配置或工作目录快照。
