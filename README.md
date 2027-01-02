<!-- mcp-name: io.github.Popcornnnnnnnn/chatvault-mcp -->
# ChatVault MCP

**简体中文** | [English](README_EN.md)

[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Windows%20%2F%20Linux%20%E6%B5%8B%E8%AF%95%E4%B8%AD-lightgrey)](#平台与版本支持)
[![LINUX DO](https://img.shields.io/badge/Community-LINUX%20DO-1c1c1e)](https://linux.do/)

**让 Claude、Codex 或 Cursor 从你的聊天记录里找原话、整理群聊、列出待办。**

适用于桌面聊天客户端 4.x。搜索在本机完成，没有遥测，不改动原始聊天记录。使用云端模型时，AI 查到的内容可能离开本机。

![演示：向 AI 提问，ChatVault 从演示聊天记录中找出原话、承诺和群聊结论](https://raw.githubusercontent.com/Popcornnnnnnnn/chatvault-mcp/main/.github/readme/demo-zh.gif)

[安装](#安装) · [我的电脑能用吗](#我的电脑能用吗) · [先试演示数据](#先用演示数据试试) · [全部功能](#支持哪些功能) · [隐私与安全](#隐私与安全)

## 我的电脑能用吗

| 系统 | 状态 | 说明 |
| --- | --- | --- |
| macOS | 支持 | 主要平台，支持客户端 4.0 / 4.1 / 4.2 |
| Windows | 测试中 | 取钥和核心同步已实测（Windows 11 ARM64，4.2.2） |
| Linux | 测试中 | 取钥和核心同步已实测（Ubuntu 24.04 arm64，4.1.13） |

Windows 和 Linux 上的其余功能主要用模拟数据测试。ChatVault 只读取这台电脑上已有的聊天记录。首次接入通常需要取得本机数据库密钥，能否取得取决于系统和客户端版本，见[平台与版本支持](#平台与版本支持)。取不到时，也可以导入聊天 ZIP 或使用自备密钥。

## 安装

### 让 AI 帮你装（推荐）

在 **macOS** 上，把下面这句话发给 Claude Code、Codex、Cursor 或 Antigravity。Windows 和 Linux 用户请先看[上表](#我的电脑能用吗)。

```text
请按 https://raw.githubusercontent.com/Popcornnnnnnnn/chatvault-mcp/main/skills/chatvault-mcp-setup/SKILL.md
先只读检查我的 Mac 和已安装版本，修改前征得我同意。保留已有 MCP 配置，
用 chatvault 作为独立服务名，先只启用 --read-only --toolsets triage，不开启发送。
验证连接后，只报告会话数量和同步状态，不要展示私聊内容。
```

如果也装了演示服务，查询自己的记录时请指定 `chatvault`。ChatVault 不修改原始聊天记录，发送消息需要单独配置。

### 自己安装

```bash
brew install Popcornnnnnnnn/tap/chatvault-mcp
chatvault-mcp setup --onboard
```

在来源设备上选择一个本机账号、合并转发 ZIP 或合成示例。选择账号后，向导先验证已有凭据，必要时只需提供本机已授权的 `keys.json` 路径。请勿粘贴或传输密钥，也无需降低系统保护。用 `chatvault-mcp setup --onboard --json` 只读检查已授权的账号或 ZIP，用 `chatvault-mcp setup --revoke` 撤销该授权并保留本地文件。示例不会替换已选来源，用 `chatvault-mcp setup --demo --verify` 单独检查。详见[接入与撤权](docs/CONFIG.md#local-source-authorization)。

也可以用 `uv tool install popcornnn-chatvault-mcp`。权限设置、常用命令和客户端配置见下方折叠内容。

<details>
<summary><strong>Agent Skill 和插件</strong></summary>

Skill 给 Agent 提供操作说明。插件还会注册 MCP 服务，默认开放 40 个核心工具，其中包含写操作。只需要查询时，使用上面的只读配置即可。

- Skill：`npx skills add Popcornnnnnnnn/chatvault-mcp`
- Claude Code 插件：`claude plugin install chatvault-mcp --marketplace Popcornnnnnnnn/chatvault-mcp`
- Antigravity 插件（本地克隆目录）：`agy plugin install ./plugins/chatvault-mcp`

</details>

<details>
<summary><strong>手动安装、常用 CLI 命令与最简 MCP 配置</strong></summary>

### 前置权限与安装

- macOS 读取本地聊天记录可能需要在 **系统设置 → 隐私与安全性 → 完全磁盘访问权限** 中授权终端或 IDE。先运行 `chatvault-mcp doctor` 检查实际需求，详见[配置文档](docs/CONFIG.md)。
- 除 Homebrew 和 uv 之外，也可在 Python 3.10+ 的虚拟环境里运行 `pip install popcornnn-chatvault-mcp`。
- 升级运行 `chatvault-mcp upgrade`。设置 `CHATVAULT_MCP_NO_UPDATE_CHECK=1` 可关闭每日交互式更新提示。

### 常用 CLI 命令

```bash
chatvault-mcp doctor                                            # 检查权限、数据可用性与桥接状态
chatvault-mcp setup --interactive                               # 引导配置 MCP 客户端，可先选择来源，也可选配外发桥接
chatvault-mcp setup --verify                                    # 只读检查本地查询、账号匹配、文字、日期和媒体样本
chatvault-mcp setup --client claude-desktop --read-only --toolsets triage --print  # 预览 10 个只读工具的配置，核对后可把 --print 换成 --write 写入 JSON 客户端
chatvault-mcp sync --watch --core-only                          # kqueue 持续增量同步核心库
chatvault-mcp recall --interval 2.0                             # 双信号防撤回实时监听与本地归档
chatvault-mcp daemon install                                    # 安装 KeepAlive macOS LaunchAgent
chatvault-mcp index --chats --images --files --embed            # 构建 FTS5 + 本地回环向量索引
chatvault-mcp find "报销" --semantic                            # 纯离线 RRF 混合语义检索
chatvault-mcp dossier "Alice"                                   # 生成离线会前人物简报
chatvault-mcp open-loops --days 14                              # 查看未回复私聊、群内 @我 与未闭环承诺
chatvault-mcp timeline --limit 50 --redact                      # 跨会话时间线检索与敏感信息脱敏
chatvault-mcp import-zip ./chat-export.zip --json               # 导入合并转发 ZIP
chatvault-mcp report daily --days 7 --redact -o digest.html     # 生成零依赖交互式 HTML 日报
chatvault-mcp group-digest --group ID --yesterday               # 只读群文本日报（JSON，附同步覆盖范围）
chatvault-mcp e2e-sync demo                                     # 离线演示加密快照与两台模拟设备收敛
chatvault-mcp triage --rules triage.json --list-watch           # 只读查看 SuperAgent 已归档的元数据提醒
chatvault-mcp export obsidian --session wxid_alice -o vault     # 私有导出 Obsidian Markdown (0600/0700)
chatvault-mcp send filehelper "草稿预览" --stage                # 4.2+ 默认外发：只暂存草稿，不代按发送
chatvault-mcp companion session-counts --config source.json     # inode 强绑定单账号只读会话统计
chatvault-mcp maintenance diagnose                              # 免登录启动与包完整性自检
chatvault-mcp maintenance isolation a.json b.json --strict      # 校验多账号存储配置完全隔离
chatvault-mcp mcp --transport stdio --core-only                 # 启动 FastMCP stdio 服务（40 核心工具；去掉 --core-only 为 50 工具）
chatvault-mcp serve --mode all --port 8300 --mcp-port 8301      # 同时启动 REST API (:8300) 与 FastMCP SSE (:8301)
```

**换台电脑离线查阅**。导出和校验仅支持 POSIX 系统（如 macOS、Linux）。用 `chatvault-mcp archive export --session wxid_alice --since 2026-12-01 -o review` 从可读取的本地快照导出一个会话。复制整个目录并保留私有权限，运行 `chatvault-mcp archive verify review`，再用浏览器打开 `review/index.html`。用浏览器查找合同名，按时间倒序查看原件、仅预览、缺失或未知。校验通过仍可能缺附件，合并转发内部的附件归为未知。归档未加密，附件未脱敏，不恢复文件，也不写回聊天客户端。[使用说明与限制](docs/MEDIA_JOBS.md#portable-offline-archive)

### 最简 MCP 客户端配置

以下示例用于已安装 `chatvault-mcp`、已配置并完成同步的真实账号。客户端需要能找到可执行文件。

```json
{
  "mcpServers": {
    "chatvault": { "command": "chatvault-mcp", "args": ["mcp", "--transport", "stdio", "--read-only", "--toolsets", "triage"] }
  }
}
```

REST Bearer Token、完整环境变量（`CHATVAULT_*`，兼容旧环境变量）、MCP API 兼容说明与多客户端配置示例见 [docs/CONFIG.md](docs/CONFIG.md)。

</details>

## 先用演示数据试试

不需要登录、密钥或自己的聊天记录。把下面的提示词发给 AI，就能复现上面的演示。

<details>
<summary><strong>展开体验步骤</strong></summary>

把下面这段话发给能配置 MCP 的 Agent。无需登录聊天客户端、提供密钥或开放真实记录。

```text
请在当前 AI 客户端添加名为 chatvault-demo 的 stdio MCP 服务，保留其他配置。
启动命令为 uvx --from popcornnn-chatvault-mcp==0.13.0 chatvault-mcp mcp --demo --read-only --toolsets triage
安装 uv 或写入配置前，请先征得我同意。只连 chatvault-demo，确认 demo_mode=true 后再查询。
列出会话，查 Alice 约我明天几点、在哪里见面，要讨论什么。请附上聊天原话。
```

**连接成功后**，应该能列出 **3 个演示会话**，并找到 Alice 的消息：

> 明天下午三点在 Coffee Lab 过一遍 v1.0 发布清单，我发你最新设计稿。

**想先检查本机？** 0.10.0 起可直接运行 `chatvault-mcp demo --check`。它会启动临时的只读 MCP 服务，确认发送已禁用，再查找 Alice 的约会消息。通过后会显示 10 个只读工具和 3 个会话，临时数据随即清理。它不会修改客户端配置。[排查首次连接](docs/CONFIG.md#first-connection)

### 手动配置演示服务（适用于使用 mcpServers 的客户端）

需要安装 [uv](https://docs.astral.sh/uv/)。把 `chatvault-demo` 这一项合并到已有配置中，重新连接 MCP 服务。stdio 由客户端启动，单独在终端运行命令会等待客户端输入。

```json
{
  "mcpServers": {
    "chatvault-demo": {
      "command": "uvx",
      "args": ["--from", "popcornnn-chatvault-mcp==0.13.0", "chatvault-mcp", "mcp", "--demo", "--read-only", "--toolsets", "triage"]
    }
  }
}
```

示例使用 [PyPI 0.13.0](https://pypi.org/project/popcornnn-chatvault-mcp/0.13.0/)。`--demo` 使用模拟数据，`--read-only --toolsets triage` 提供 10 个日常查询工具，包括未读整理、搜索、时间线和见面前简报。

[连接排查](docs/CONFIG.md#first-connection) · [核对首次查询结果](docs/TOOLS.md#first-query)

</details>

## 支持哪些功能

接入自己的记录后，可以这样问：

> - 今天哪些消息还没回？按重要程度排一下。
> - 上个月谁提过报销？把原话和前后文找出来。
> - 这个群今天聊了 300 条，总结一下结论和要我做的事。

<details>
<summary><strong>查聊天记录</strong></summary>

| 功能 | 能做什么 |
| --- | --- |
| **全局搜索** | 跨所有私聊和群聊搜索，可按会话、时间、发送人和消息类型筛选 |
| **语义搜索**（需开启） | 不记得原话也能按意思找，向量由本机的 Ollama 或兼容服务生成 |
| **上下文与回复串** | 查看某条消息的前后文，把群里的引用回复串成完整讨论 |
| **未读整理** | 汇总未读会话，附最近几条消息预览 |
| **时间线** | 把所有会话按时间排在一起，回顾某一天发生了什么 |
| **防撤回**（需开启） | 提前运行监听后，撤回的消息会保存在本地，并按原位置显示在查询和导出结果里 |
| **卡片消息详情** | 读取转账、红包、链接、群公告、拍一拍和合并转发。可搜索和导出小程序卡片元数据（子类型 33、36、40、44），不会启动或打开小程序 |
| **服务号消息** | 默认读取和搜索付款通知、物流提醒等模板卡片，以及图文推送。在同步和读取进程中都设置 `CHATVAULT_INCLUDE_BIZ_MESSAGES=0` 可关闭 |
| [群日报](docs/TOOLS.md#daily-group-digest) | 按群和日期导出纯文本消息 JSON，附带最近同步状态和覆盖不确定的时间区间，不启动同步 |
| **导入聊天压缩包** | 导入客户端导出的合并转发 ZIP，不需要数据库密钥也能搜索 |

</details>

<details>
<summary><strong>图片、语音和文件</strong></summary>

| 功能 | 能做什么 |
| --- | --- |
| **看图** | 解开本地加密图片，让支持看图的 AI 直接查看 |
| **图片文字识别** | 提取截图和照片里的文字，可建立索引后搜索 |
| [读取当前窗口](docs/VISION_FALLBACK.md)（0.10.0，macOS 14+） | 授予录屏权限后，用本机 OCR 识别当前聊天窗口里可见的文字 |
| **语音转文字** | 直接使用客户端已经转好的文字，也可以用本机 Whisper 转写 |
| **文件正文** | 提取 PDF、Office 和文本文件的内容 |
| **媒体导出** | 导出已缓存在本机的图片、语音、视频和文件 |

</details>

<details>
<summary><strong>朋友圈、收藏和群</strong></summary>

| 功能 | 能做什么 |
| --- | --- |
| **朋友圈** | 浏览和搜索已缓存的动态，包括分享链接、视频号卡片和地点，并导出图片与视频 |
| **朋友圈互动**（需开启） | 查看互动通知里的点赞和评论 |
| **朋友圈操作**（macOS，可选助手，需开启） | 通过本地命令适配器审核后点赞、取消赞、评论、回复或发布；示例 UI 助手随源码提供，操作会改动真实朋友圈 |
| **收藏** | 搜索收藏的消息、链接、笔记和聊天记录 |
| **群成员** | 查看群主和成员名单 |
| **群接龙**（需开启） | 查询接龙内容和参与人 |
| **好友申请**（需开启） | 查询收到和发出的好友申请 |
| **通话记录** | 列出语音和视频通话，可只看未接 |

</details>

<details>
<summary><strong>人和待办</strong></summary>

| 功能 | 能做什么 |
| --- | --- |
| **联系人** | 按昵称、备注或标识查找，重名时列出候选让你确认 |
| **见面前简报** | 汇总与某人的私聊、共同群、朋友圈和收藏 |
| **关系分析** | 看联系频率、多久没联系、共同群，或比较两位联系人 |
| [本地关系图谱](docs/MEMORY_GRAPH.md)（0.10.0） | 从本地快照整理人物、群组和话题，供 MCP 查询时需另行开启 |
| **未完成事项** | 找出没回的私聊、群里 @你 的消息和答应过还没做的事 |

</details>

<details>
<summary><strong>自动化和导出</strong></summary>

| 功能 | 能做什么 |
| --- | --- |
| **持续同步** | 后台增量更新，可设为登录后自动运行 |
| **关键词提醒**（需开启） | 新消息符合规则时弹出通知、存档，或调用本机 Webhook |
| [离线筛选](docs/LOCAL_TRIAGE.md)（0.10.0） | 从 JSONL 消息中筛选并去重，提醒只包含元数据 |
| **SuperAgent 提醒**（需开启） | 监听时在本地按规则筛选新消息，只保存和重试元数据提醒；可按本地时间合并成定时摘要，并用 CLI 只读查看已归档提醒 |
| **加密快照同步**（需开启） | 用 `e2e-sync` 经本机目录或 HTTP 条件写端点同步加密导出，支持预览、校验、恢复和共享口令；同一口令持有者都能读写 |
| [订单审核](docs/WORKFLOW.md)（0.10.0） | 从消息提取订单变更，人工确认后导出 JSONL 或 CSV |
| **报告** | 生成可离线打开的 HTML 日报、收藏报告、人物画像和聊天风格报告 |
| **导出** | 导出为 Obsidian、HTML、CSV 或 JSONL |
| **发送消息**（需开启） | 先存草稿再由你确认，或通过官方 iLink Bot 发给白名单里的一对一会话 |
| **外呼预演与定时挂断**（macOS，可选助手，需开启） | `call-control` 先预览联系人、账号和时长，再由 CLI 批准；可离线模拟，配置受信任的本地助手后可拨打真实语音通话并按授权时长挂断 |
| **通话 Agent**（macOS，源码版，需开启） | 按[通话配置](docs/CONFIG.md#call-agent)确认帮助中有 `--agent`，接听前运行 `chatvault-mcp call-assistant --check-audio --engine openai-live`。使用 GPT-Live 时，可分别开启公开资料、通话中打字指导 AI 和本机待办。比如你打「问他几点到」，看 AI 怎么接话。公开资料和指示会发给 OpenAI，任何来电人都可能听到。即使逐字稿关闭，开启待办也会保存留言摘录。 |
| **自动回复**（需开启） | 按你写的规则回复，带白名单、频率限制和人工审核队列 |
| **通话助手**（macOS，0.10.0） | 手动接听，AI 应答。可实时查看双方对话（`--view`），按需保存本地逐字稿（`--save-transcript`，默认关闭）。默认静音需另装驱动，请先做[音频预检](docs/SILENT_AUDIO.md)。默认使用本地引擎。选用 GPT-Live 会将音频发给 OpenAI 并产生费用。使用前请告知来电人并取得必要同意。[设置与费用](docs/TOOLS.md#call-assistant-on-macos) |

</details>

<details>
<summary><strong>隐私和接入</strong></summary>

| 功能 | 能做什么 |
| --- | --- |
| **隐藏名单** | 按联系人、群、标签或指定群成员隐藏内容；群成员规则只在该群内生效。查询、统计、导出和本地筛选都会遵守，设置读不出来时拒绝读取 |
| **脱敏** | 在支持的命令和工具里遮盖手机号、邮箱、证件号和链接 |
| **只读模式** | 用 `--read-only` 只开放读取类工具 |
| **防提示词注入** | 把聊天内容标记为不可信数据，拦下可疑的跨会话外发 |
| **多账号** | 每个账号使用独立的配置、密钥、同步和 MCP 服务 |
| **MCP** | 默认 50 个工具，`--core-only` 为 40 个。可按需选择工具集，另有 5 个固定资源、3 个资源模板和 4 个提示词。支持 stdio、HTTP 和 SSE |
| **REST API** | 供脚本和其他程序调用，带令牌认证 |
| **桌面工作台**（可选） | 独立的中英文 macOS 应用，用来试算回复规则和查看提醒 |

每个工具的参数和开启方法见 [工具文档](docs/TOOLS.md) 和 [配置文档](docs/CONFIG.md)。

</details>

下面列出 MCP、命令行和可选组件的功能。「需开启」表示默认关闭。标有 **0.10.0** 的功能从 0.10.0 起提供，上面的演示使用 PyPI 0.13.0。如果安装了 CLI，可用 `chatvault-mcp --version` 查看版本。不同版本的功能可能有差异，请以对应命令的 `--help` 为准。版本差异见[更新记录](CHANGELOG.md)。

## 隐私与安全

- **本地搜索**：索引和搜索都在你的电脑上完成。接入的 AI 能看到它查到的内容，使用云端模型时这些内容可能离开本机。
- **日常查询不碰客户端**：只有你主动运行 `keys` 取钥时，才可能读取客户端进程。ChatVault 不注入、不抓包、不改写原始聊天记录。
- **风险自担**：无法保证账号不受限制。建议先用演示数据或次要账号验证。

<details>
<summary><strong>完整说明</strong></summary>

- **数据留在本机**：使用本机客户端已有的密钥或自备密钥读取本地 SQLCipher 4 副本，索引和搜索都在本地完成，没有遥测。你接入的 AI 会看到它查到的内容，是否联网取决于你用的模型。
- **默认只读且功能齐全**：默认安装保留全部功能；日常查询只读本地副本和已有密钥，不接触客户端进程，只有显式运行 `keys` 取钥命令才会读取进程内存或附加调试器。不注入、不拦截网络流量，不修改聊天客户端和原始数据。发送消息要你自己开启。最保守的用法是导入聊天 ZIP，或用自备密钥读取已有快照。
- **主要支持 macOS**（客户端 4.0 / 4.1 / 4.2）。Windows 和 Linux 仍处于测试阶段：活体取钥与核心库同步已在真实客户端实测，其余功能仍主要用模拟数据测试。

</details>

非官方开源项目，与腾讯公司无关联；相关商标归其权利人所有。使用前请阅读[免责声明](DISCLAIMER.md)：软件按现状提供，使用风险自担。安全边界、取钥方式和对外口径见 [docs/SAFETY.md](docs/SAFETY.md)。

## 平台与版本支持

<details>
<summary><strong>展开各版本实测结果、功能对照表和 Windows 后台同步</strong></summary>

**主要支持 macOS**，Windows 和 Linux 在测试阶段。下表是功能范围。从 0.10.0 起，Windows 和 Linux 已包含实测的活体取钥与核心库同步；也可自备获授权的匹配密钥、使用演示数据或导入聊天 ZIP。

**`main` 的实测范围**（[兼容性记录](docs/KEY_COMPATIBILITY.md)）：

- **macOS 27.3.1，客户端 4.2.2（270861）**：全新配置完成核心库同步。[更新后检查](CONTRIBUTING.md#client-update-checks)
- **Windows 11 ARM64 / 桌面客户端 4.2.2.13**：`keys --method vm`（ctypes 进程内存扫描）实测 19/19 库 HMAC 通过；隔离配置 `sync --core-only` 核心库 3/3 成功。
- **Ubuntu 24.04 arm64 / 桌面客户端 4.1.13.29**：`keys --method vm`（读取 `/proc/<pid>/mem`）实测 19/19 库 HMAC 通过；`check-linux.py --live` 通过导入、增量、重启与媒体读取。`kernel.yama.ptrace_scope=1` 下需要 `sudo` 或 `CAP_SYS_PTRACE` 助手。
- 其余功能（搜索、导出、后台同步、外发、OCR 等）在这两个平台仍主要使用模拟数据测试；也可自备授权且匹配的密钥文件或 32 字节原始口令（`keys --import` / `--passphrase-file` / `--discover-external`），或使用 `demo` / `import-zip`。取钥版本与方法矩阵见 [docs/KEY_COMPATIBILITY.md](docs/KEY_COMPATIBILITY.md)。

这些结果仅适用于列出的组合，其他系统、架构和客户端版本仍需验证。

| 能力 | macOS 4.0 | macOS 4.1 | macOS 4.2 | Windows（测试中，取钥/核心同步已实测） | Linux（测试中，取钥/核心同步已实测） |
| --- | --- | --- | --- | --- | --- |
| 读取、查询、MCP、REST、`demo` | 支持 | 支持 | 支持（4.2.2 仅验证已有配置读库） | 支持 | 支持 |
| 活体取钥（`vm` / `lldb` / `shadow`） | 支持 | 支持 | `lldb` 已实测（22/25） | `vm` 已实测；也可导入自备密钥 | `vm` 已实测；也可导入自备密钥 |
| V2 `.dat` 图片离线推导密钥（`kvcomm`） | V1 固定密钥 | 支持 | 支持 | 自备或手动指定 | 自备或手动指定 |
| 朋友圈（`sns.db` + 缓存导出） | 有库则支持 | 已实测（4.1.12） | 已实测（4.2.1） | 有 `sns.db` 可读 | 有 `sns.db` 可读 |
| 实时增量同步（`kqueue` / LaunchAgent） | 支持 | 支持 | 支持 | 轮询，可选计划任务登录自启 | 轮询，暂无自启 |
| Apple Vision OCR / `pilk` 语音扩展 | 支持 | 支持 | 支持 | 无 Vision OCR；默认无 `pilk` wheel | 可用 Tesseract；`pilk` 可选 |
| 外发消息 | `wxsend` / iLink | `wxsend` / iLink | iLink + `--stage` | iLink 桥接 | 未验证 |

### Windows 后台同步

核心库同步已在 Windows 11 / 桌面客户端 4.2.2.13 真机验证；后台 daemon 与计划任务自启仍仅通过合成数据测试，真实客户端长期运行尚未验证。配置中的 `db_dir`、`keys_file`、`decrypted_dir` 和 `runtime_dir` 需使用绝对路径。

使用包含 `pythonw.exe` 的固定 Python 环境。普通用户运行
`chatvault-mcp daemon task install --config "C:\ChatVault\config.json"` 即可立即启动，并在登录时自动启动。
任务计划程序每分钟检查一次，进程退出后自动重新启动，运行中不会重复启动。
用 `daemon task status --json` 查看进程状态，`daemon task stop` 停止并禁用自动启动，重新执行安装命令即可恢复。
更换配置路径或删除 Python 前先运行 `daemon task uninstall`。多账号分别指定不同的 `--label`，同一账号的各命令使用相同标签。

</details>

## 不支持什么

- **不修改聊天客户端**：默认不注入、不修改客户端、不拦截网络流量，也不改写原始数据。因此撤回的消息只会显示在 ChatVault 的结果里，不会出现在客户端窗口中。可选的实验性 `shadow` 取钥会临时启动一份客户端副本，详见[安全说明](docs/SAFETY.md)。
- **不能在后台给普通好友或群发消息**：官方 iLink Bot 只支持一对一的 Bot 对话。
- **不能发送引用回复，也不能从服务器补下载原图**：只处理已经缓存在本机的文件。
- **不绕过系统保护**：如果系统或客户端不允许读取密钥，请保留这些保护。你仍然可以导入 ZIP 或使用演示数据。

## 多账号隔离

<details>
<summary><strong>展开多账号说明</strong></summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/multi-account-zh-dark.svg">
  <img alt="ChatVault MCP 多实例与多账号隔离架构" src="docs/assets/multi-account-zh-light.svg">
</picture>

- **全链路账号隔离**：每个运行中的桌面聊天客户端 4.x 账号使用独立配置、`keys.json`、本地可读快照目录、LaunchAgent 同步守护、命名 MCP 服务实例（如 `chatvault` 与 `chatvault-b`）以及可选的独立 iLink 桥接。
- **故障关闭防串号**：`chatvault-mcp maintenance isolation` 校验两套存储路径无重叠；`chatvault-mcp companion session-counts` 强绑定源文件设备号与 inode，跨号读取直接返回 `snapshot_mismatch`。
- macOS 使用 `kqueue` 在后台同步。多账号可各自配置 iLink Bot 桥接。

</details>

## 系统架构

<details>
<summary><strong>展开架构图</strong></summary>

ChatVault 先使用本机密钥读取客户端的本地 SQLCipher 4 数据库，同步成本机的可读副本，再在副本上搜索和建立索引，最后通过 MCP、REST 或命令行提供给你。读取使用内置的纯 Python SQLCipher 4 实现。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-zh-dark.svg">
  <img alt="ChatVault MCP 系统架构" src="docs/assets/architecture-zh-light.svg">
</picture>

</details>

## 文档

[按任务查找文档](docs/README.md)

| 需要什么 | 对应文档 |
| --- | --- |
| 全部 50/40 个 FastMCP 工具参数、Resources、Prompts、Streamable HTTP、SSE 与 REST 接口 | [docs/TOOLS.md](docs/TOOLS.md) |
| 配置文件、环境变量、隐私范围、REST 认证、客户端接入与 FAQ | [docs/CONFIG.md](docs/CONFIG.md) |
| 安全边界、取钥方式、账号安全建议与对外口径 | [docs/SAFETY.md](docs/SAFETY.md) |
| 使用风险与责任限制 | [DISCLAIMER.md](DISCLAIMER.md) |
| 外发消息、iLink 桥接、安全护栏、`send-queue`、P1 操作回执与旧队列迁移 | [docs/REPLY.md](docs/REPLY.md) |
| 多账号连接配置、Swift Companion、`session-counts` 与 Streamable HTTP | [docs/COMPANION.md](docs/COMPANION.md) |
| 可选双语 macOS 独立桌面工作台 | [docs/DESKTOP.md](docs/DESKTOP.md) |
| 通讯录、群聊、朋友圈 ZIP 导出与合成社交预演 | [docs/SOCIAL.md](docs/SOCIAL.md) |
| 私有媒体检索、断点续传导出任务与获取限制 | [docs/MEDIA_JOBS.md](docs/MEDIA_JOBS.md) |
| 多设备加密快照（`e2e-sync`、本地/HTTP relay、口令与限制） | [docs/E2E_SYNC.md](docs/E2E_SYNC.md) |
| 离线筛选、SuperAgent 监听提醒与定时摘要 | [docs/LOCAL_TRIAGE.md](docs/LOCAL_TRIAGE.md) · [docs/CONFIG.md](docs/CONFIG.md#superagent-watch-triage) |
| 示例 macOS UI 助手（外呼与朋友圈） | [docs/CONFIG.md](docs/CONFIG.md#example-macos-ui-helper) |
| 精确消息查询与离线动作预演 | [docs/MESSAGE_ACTIONS.md](docs/MESSAGE_ACTIONS.md) |
| 维护命令、多账号存储隔离校验、缓存清理与离线构建验证 | [docs/MAINTENANCE.md](docs/MAINTENANCE.md) |
| 独立能力路线图（P0–P7）、双号边界与实测验收记录 | [docs/ROADMAP.md](docs/ROADMAP.md) · [docs/PROGRESS.md](docs/PROGRESS.md) |
| Agent Skill 工作流（`npx skills add Popcornnnnnnnn/chatvault-mcp`） | [skills/chatvault-mcp/SKILL.md](skills/chatvault-mcp/SKILL.md) |

基于 [GPL-3.0-or-later](LICENSE) 开源协议发布，并附有[免责声明](DISCLAIMER.md)。非官方开源项目，与腾讯公司及其关联公司无关联；相关商标归其权利人所有。社区讨论：[LINUX DO](https://linux.do/)（[讨论帖](https://linux.do/t/topic/3439466)）。
