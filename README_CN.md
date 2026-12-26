# ChatVault MCP

[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Python: >=3.10](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![Platform: macOS | Windows Phase 1](https://img.shields.io/badge/platform-macOS%20%7C%20Windows%20Phase%201-lightgrey)](#平台与版本支持矩阵)
[![FastMCP: 50/40 工具](https://img.shields.io/badge/FastMCP-50%20%2F%2040%20Tools-success)](docs/TOOLS.md)
[![LINUX DO](https://img.shields.io/badge/Community-LINUX%20DO-1c1c1e)](https://linux.do/)

[English](README.md) | **简体中文**

本地运行的聊天记录解密、归档与检索 MCP，支持桌面聊天客户端 4.x（macOS / Windows）——内置纯 Python SQLCipher 4 解密器、本地混合检索引擎、REST API（`:8300`）与受控外发桥接（`GPL-3.0-or-later`）。全功能主支持 **macOS（桌面聊天客户端 4.0 / 4.1 / 4.2）**，同时提供 **Windows Phase 1** 支持（覆盖 BYOK 解密、查询、MCP、REST、`demo` 与 iLink 外发）。

**技术指纹：** 面向桌面聊天客户端 4.x（4.0 / 4.1 / 4.2）本地容器，覆盖 SQLCipher 4 分片库、`.dat` 媒体（V1/V2）、`sns.db`（朋友圈）、`favorite.db`（收藏）、`wxid_` / `@chatroom` 会话标识、完全磁盘访问 / LLDB / APFS 影子副本取钥，以及可选 1:1 iLink Bot 受控外发。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-zh-dark.svg">
  <img alt="ChatVault MCP 系统架构" src="docs/assets/architecture-zh-light.svg">
</picture>

## 让 AI Agent 一步步帮你装好

直接把下面这句话发给 Claude Code、Codex、Cursor 或 Antigravity，它会先只读探测本机环境，再给出清晰选项并确认后才修改配置：

```text
请按 https://raw.githubusercontent.com/Popcornnnnnnnn/chatvault-mcp/main/skills/chatvault-mcp-setup/SKILL.md 的流程，先只读检查我的 Mac 环境，再用通俗清晰的选项一步步引导我完成 ChatVault MCP 安装与配置，任何修改前先向我确认。
```

仓库内置的 Agent Skill（`chatvault-mcp-setup` 安装向导与 `chatvault-mcp` 日常工作流）可通过 `npx skills add Popcornnnnnnnn/chatvault-mcp` 安装，也可以直接安装完整插件（同时包含 MCP 服务与内置 Skills）：
- Claude Code：`claude plugin install chatvault-mcp --marketplace Popcornnnnnnnn/chatvault-mcp`
- Antigravity（本地克隆目录）：`agy plugin install ./plugins/chatvault-mcp`

## 明确支持什么

### 已实测的核心能力

| 模块 | 当前支持 | 前提与限制 |
| --- | --- | --- |
| **聊天、通讯录、朋友圈、收藏** | 多分片聊天记录、通讯录、群成员、回复串 `threads`、关系图谱 `crm`、收藏（`favorite.db`）、朋友圈（`sns.db` + ISAAC-64 缓存导出）、`timeline`、`dossier`、`open-loops`、只读通话记录 `calls` | macOS 需完全磁盘访问权限与 `keys.json` SQLCipher 4 密钥 |
| **服务号（默认关闭）** | 在同步和读取进程中设置 `CHATVAULT_INCLUDE_BIZ_MESSAGES=1`，让核心同步、历史记录、搜索、统计、未读预览和时间线包含服务号通知。使用 compact 模式读取模板卡片和图文列表。 | 服务号推送不计入关系分析，也不写入持久化聊天索引。启用隐藏名单时，无法核实联系人的服务号会话会隐藏。 |
| **防撤回** | 双信号本地归档（`chatvault-mcp recall`、防撤回 MCP 工具、`/api/recalls`），并在消息读取、上下文、时间线与导出中默认按原时间位置静默还原（`include_recalls=True`，可用 `--no-include-recalls` 关闭） | 需在撤回前运行 `chatvault-mcp recall` 监听归档；仅在 ChatVault MCP 查询、时间线与导出中还原，绝不触碰桌面客户端进程或原库 |
| **密钥提取（`keys`）** | 4.0/4.1 活体 Mach VM 扫描（`--method vm`）、4.2+ 免 sudo LLDB 活体内存扫描（`-m lldb`，无需重启桌面客户端）、免关 SIP APFS 影子副本（`--shadow-bootstrap`）、BYOK 导入/探测（`--import`、`--discover-external`、`--passphrase-file`）、V2 `.dat` 图片密钥离线推导（`--image-keys-only`）、Page 1 HMAC 体检与 Keychain 盐轮换自愈 | 文件可读、开发者设置已启用，都不代表应用允许调试。遇到限制时请保留系统保护。用 `import-zip` 导入合并转发压缩包，并通过导入归档搜索工具检索，仅覆盖已导出的会话。 |
| **实时同步、检索与导出** | `kqueue` 持续增量同步（`sync --watch`）、macOS LaunchAgent 守护（`daemon`）、MCP 查询前自动保鲜、FTS5 + 本地回环 Ollama/OpenAI 向量 RRF 混合检索、只读监听触发器、免关 SIP 合并转发 ZIP 导入（`import-zip`）、离线 HTML 报表（`report`）、Obsidian/HTML/CSV/JSONL 私有导出（`export`） | 向量检索仅限本地回环；Windows 上 `kqueue` 自动回退为轮询 |
| **多模态媒体、OCR 与语音转写** | 明文/XOR/V1/V2 `.dat` 图片解码、Apple Vision OCR、MCP 原生看图（`return_image=True`）、SILK v3（`pilk`）与 `OPUS_RAW_V1`（`libopus`）转 WAV、本地 Whisper/自定义 STT、PDFKit/Office 文档正文提取、本地 `.mp4` 视频导出 | 仅处理本地已缓存文件，不从远端服务器补拉；视频暂不自动抽帧建索引 |
| **MCP 与 REST 接口** | 50 个 FastMCP 工具（`--core-only` 为 40 个核心工具，`--read-only` 为 34 个，或按 `--toolsets` 组合）、8 个 MCP Resources、4 个 Prompts、Streamable HTTP（`:8302/mcp`）、旧版 SSE（`:8301`）、Bearer 认证 REST API（`:8300`） | 全链路统一执行故障关闭 `privacy_scope`（屏蔽联系人/群/标签、`--redact` 脱敏）；隐私元数据不可读时 REST 直接返回 HTTP `503` |
| **多实例 / 多账号隔离** | 多账号独立同步、独立 LaunchAgent、独立 40 工具 MCP 服务（如主号与副号实例）、inode 强绑定 `companion session-counts`、存储隔离检查（`maintenance isolation`）与双号零抢焦点 iLink 后台收发 | 已在 macOS 桌面聊天客户端 4.2.1 实测通过。详见 [多实例与多账号隔离](#多实例与多账号隔离) |
| **受控外发（默认关闭）** | 4.2+ 默认：官方 1:1 iLink Bot（`setup --outbound --outbound-mode ilink`）+ 草稿暂存（`send --stage`），配套独立外发桥接服务（`v0.3.0+`，详见 [docs/REPLY.md](docs/REPLY.md)）。4.0/4.1 支持桌面 `wxsend`。强制白名单、频率配额、熔断、`send-queue` 审批与 P1 幂等操作回执（`operation_get`、`reconcile`） | 未配置前严格只读；禁群聊、禁 XML；4.2+（含 4.2.2）主窗口禁止截图（`NSWindowSharingNone`）仅影响 GUI `wxsend`，不影响本地库读取；状态不确定的外发（`submitted`/`unknown`）绝不自动重放 |

### 平台与版本支持矩阵

**Linux 与 Windows 均尚未在真实桌面聊天客户端上验证，且均无内置活体取钥能力。** Ubuntu 与 Windows CI 测试仅使用合成数据库。在 Linux 或 Windows 登录桌面客户端不会自动生成密钥文件，ChatVault 也无法自行读取数据库密钥；用户必须自备授权且与本机库匹配的密钥文件或 32 字节原始口令（`keys --import` / `keys --passphrase-file` / `keys --discover-external`），否则仅可使用 `demo` 或 `import-zip`。macOS 4.2.2 主窗口禁止截图（`NSWindowSharingNone` / `kCGWindowSharingState=0`），仅影响截图/GUI 工具，不影响本地库读取、同步、MCP 与 REST。

| 能力 | macOS 4.0 | macOS 4.1 | macOS 4.2 | Windows Phase 1（仅合成/CI） |
| --- | --- | --- | --- | --- |
| 解密、查询、MCP、REST、`demo` | 支持 | 支持 | 支持（4.2.2 禁截图不影响读取） | 支持（仅合成/CI） |
| 活体取钥（`vm` / `lldb` / `shadow`） | 支持 | 支持 | LLDB / Shadow | 仅 BYOK 导入（Phase 2 规划） |
| V2 `.dat` 图片离线推导密钥（`kvcomm`） | V1 固定密钥 | 支持 | 支持 | BYOK / 手动指定 |
| 朋友圈（`sns.db` + 缓存导出） | 有库则支持 | 已实测（4.1.12） | 已实测（4.2.1） | 有 `sns.db` 可读 |
| 实时增量同步（`kqueue` / LaunchAgent） | 支持 | 支持 | 支持 | 轮询，可选计划任务登录自启 |
| Apple Vision OCR / `pilk` 语音扩展 | 支持 | 支持 | 支持 | 无 Vision OCR；默认无 `pilk` wheel |
| 外发消息 | `wxsend` / iLink | `wxsend` / iLink | iLink + `--stage` | iLink 桥接 |

### 可选扩展模块（已通过离线 / 合成数据验收）

- **Swift Companion 与 Streamable HTTP（`:8302/mcp`）**：按账号隔离的只读连接配置（默认 9 工具，可按需开启消息、媒体、社交、桌面只读工具集）、显式本地登记、事件游标与 Bearer Token 轮换。详见 [docs/COMPANION.md](docs/COMPANION.md)。
- **独立双语桌面工作台**：支持中英文、最多切换 8 个账号视图，用于回复规则试算、撤回/收款/群成员变动核对、本地提醒与维护自检；演练操作仅写合成数据。详见 [docs/DESKTOP.md](docs/DESKTOP.md)。
- **通话助手（`chatvault-mcp calls`、`chatvault-mcp call-assistant`）**：只读本地通话记录查询与人工接听后的虚拟音频回环筛选。**仅支持 macOS，尚无真实通话验证。**
- **维护命令与离线构建工具（`chatvault-mcp maintenance`）**：无需账号即可运行启动自检、双号存储隔离校验、版本检查与受控缓存清理。详见 [docs/MAINTENANCE.md](docs/MAINTENANCE.md)。

### 明确不支持什么

- **不修改、不破解、不替你强行多开客户端（`SYS07`）**：ChatVault MCP 不克隆或篡改桌面聊天客户端，只接入你自己独立运行的账号实例。
- **不支持原生客户端窗口内防撤回拦截（`REC07`）**：ChatVault MCP 绝不注入动态库或 Hook 桌面客户端界面；已撤回消息会在 ChatVault MCP 的 MCP/REST 查询、时间线与导出中按原位置还原。
- **不支持普通好友/群聊的后台静默发送**：官方 iLink Bot 仅覆盖 1:1 Bot 对话与机主指令。
- **不支持原生引用回复发送与远端原图拉取**：引用回复发送与远端原图拉取明确返回 `NotImplementedError`。
- **不上传云端、无遥测**：所有密钥、解密快照、索引与导出文件均以 `0600`/`0700` 保存在本机。

### Windows 后台同步

仅通过合成数据测试，尚未验证 Windows 真实桌面聊天客户端。配置中的 `db_dir`、`keys_file`、`decrypted_dir` 和 `runtime_dir` 需使用绝对路径。

使用包含 `pythonw.exe` 的固定 Python 环境。普通用户运行
`chatvault-mcp daemon task install --config "C:\ChatVault\config.json"` 即可立即启动，并在登录时自动启动。
任务计划程序每分钟检查一次，进程退出后自动重新启动，运行中不会重复启动。
用 `daemon task status --json` 查看进程状态，`daemon task stop` 停止并禁用自动启动，重新执行安装命令即可恢复。
更换配置路径或删除 Python 前先运行 `daemon task uninstall`。多账号分别指定不同的 `--label`，同一账号的各命令使用相同标签。

## 多实例与多账号隔离

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/multi-account-zh-dark.svg">
  <img alt="ChatVault MCP 多实例与多账号隔离架构" src="docs/assets/multi-account-zh-light.svg">
</picture>

- **全链路账号隔离**：每个运行中的桌面聊天客户端 4.x 账号使用独立配置、`keys.json`、解密快照目录、LaunchAgent 同步守护、命名 MCP 服务实例（如 `chatvault` 与 `chatvault-b`）以及可选的独立 iLink 桥接。
- **故障关闭防串号**：`chatvault-mcp maintenance isolation` 校验两套存储路径无重叠；`chatvault-mcp companion session-counts` 强绑定源文件设备号与 inode，跨号读取直接返回 `snapshot_mismatch`。
- **全程不抢桌面焦点**：实时同步走 `kqueue`，4.2+ 取钥走免 sudo LLDB 活体内存扫描，双号收发走官方 iLink 后台通道，零模拟点击。

<details>
<summary><strong>手动安装、常用 CLI 命令与最简 MCP 配置</strong></summary>

### 前置权限与安装

1. 在 **系统设置 → 隐私与安全性 → 完全磁盘访问权限** 中授权你的终端或 IDE 读取本地桌面聊天客户端 4.x 容器目录（完整路径见 [docs/CONFIG.md](docs/CONFIG.md)）。
2. 如需活体取钥，启用 LLDB 调试授权：
   ```bash
   sudo DevToolsSecurity -enable
   sudo dscl . append /Groups/_developer GroupMembership "$(whoami)"
   ```
3. 通过 Homebrew（macOS 推荐）、`uv` 或 `pip` 安装：
   ```bash
   brew install Popcornnnnnnnn/tap/chatvault-mcp
   # 或使用轻量 wheel 快速安装：
   uv tool install popcornnn-chatvault-mcp
   pip install popcornnn-chatvault-mcp
   # 或免数据 30 秒体验内置沙盒：
   uvx --from popcornnn-chatvault-mcp chatvault-mcp mcp --demo
   ```
   如果 Homebrew 6.0+ 提示该 formula 未受信任，运行 `brew trust --formula popcornnnnnnnn/tap/chatvault-mcp` 后重试。
   升级运行 `chatvault-mcp upgrade`；设置 `CHATVAULT_MCP_NO_UPDATE_CHECK=1` 可关闭每日交互式更新提示。

### 常用 CLI 命令

```bash
chatvault-mcp doctor                                            # 一键检查权限、SIP/LLDB、Page 1 HMAC 与桥接健康
chatvault-mcp setup --interactive                               # 交互式向导 + --verify + 可选 iLink 桥接
chatvault-mcp setup --client claude-desktop --write             # 写入 JSON 客户端配置（Claude Desktop / Cursor / Antigravity / Windsurf / OpenClaw；Codex / Claude Code 仅支持 --print）
chatvault-mcp keys -m lldb -o ~/.config/chatvault-mcp/keys.json # 4.2+ 免 sudo LLDB 活体取钥（4.1 可用 -m vm，或 --shadow-bootstrap / --import）
chatvault-mcp keys --image-keys-only                            # 离线推导 V2 .dat 图片密钥
chatvault-mcp sync --watch --core-only                          # kqueue 持续增量同步核心库
chatvault-mcp recall --interval 2.0                             # 双信号防撤回实时监听与本地归档
chatvault-mcp daemon install                                    # 安装 KeepAlive macOS LaunchAgent
chatvault-mcp index --chats --images --files --embed            # 构建 FTS5 + 本地回环向量索引
chatvault-mcp find "报销" --semantic                            # 纯离线 RRF 混合语义检索
chatvault-mcp dossier "Alice"                                   # 生成离线会前人物简报
chatvault-mcp open-loops --days 14                              # 查看未回复私聊、群内 @我 与未闭环承诺
chatvault-mcp timeline --limit 50 --redact                      # 跨会话时间线检索与敏感信息脱敏
chatvault-mcp import-zip ./chat-export.zip --json               # 免关 SIP 导入合并转发 ZIP
chatvault-mcp report daily --days 7 --redact -o digest.html     # 生成零依赖交互式 HTML 日报
chatvault-mcp export obsidian --session wxid_alice -o vault     # 私有导出 Obsidian Markdown (0600/0700)
chatvault-mcp send filehelper "草稿预览" --stage                # 4.2+ 默认外发：只暂存草稿，不代按发送
chatvault-mcp companion session-counts --config source.json     # inode 强绑定单账号只读会话统计
chatvault-mcp maintenance diagnose                              # 免登录启动与包完整性自检
chatvault-mcp maintenance isolation a.json b.json --strict      # 校验多账号存储配置完全隔离
chatvault-mcp mcp --transport stdio --core-only                 # 启动 FastMCP stdio 服务（40 核心工具；去掉 --core-only 为 50 工具）
chatvault-mcp serve --mode all --port 8300 --mcp-port 8301      # 同时启动 REST API (:8300) 与 FastMCP SSE (:8301)
```

### 最简 MCP 客户端配置

```json
{
  "mcpServers": {
    "chatvault": { "command": "chatvault-mcp", "args": ["mcp", "--transport", "stdio", "--core-only"] }
  }
}
```

REST Bearer Token、完整环境变量（`CHATVAULT_*`，兼容旧环境变量）、MCP API 兼容说明与多客户端配置示例见 [docs/CONFIG.md](docs/CONFIG.md)。

</details>

## 文档路由

| 需要什么 | 对应文档 |
| --- | --- |
| 全部 50/40 个 FastMCP 工具参数、Resources、Prompts、Streamable HTTP、SSE 与 REST 接口 | [docs/TOOLS.md](docs/TOOLS.md) |
| 配置文件、环境变量、隐私范围、REST 认证、客户端接入与 FAQ | [docs/CONFIG.md](docs/CONFIG.md) |
| 外发消息、iLink 桥接、安全护栏、`send-queue`、P1 操作回执与旧队列迁移 | [docs/REPLY.md](docs/REPLY.md) |
| 多账号连接配置、Swift Companion、`session-counts` 与 Streamable HTTP | [docs/COMPANION.md](docs/COMPANION.md) |
| 可选双语 macOS 独立桌面工作台 | [docs/DESKTOP.md](docs/DESKTOP.md) |
| 通讯录、群聊、朋友圈 ZIP 导出与合成社交预演 | [docs/SOCIAL.md](docs/SOCIAL.md) |
| 私有媒体检索、断点续传导出任务与获取限制 | [docs/MEDIA_JOBS.md](docs/MEDIA_JOBS.md) |
| 精确消息查询与离线动作预演 | [docs/MESSAGE_ACTIONS.md](docs/MESSAGE_ACTIONS.md) |
| 维护命令、多账号存储隔离校验、缓存清理与离线构建验证 | [docs/MAINTENANCE.md](docs/MAINTENANCE.md) |
| 独立能力路线图（P0–P7）、双号边界与实测验收记录 | [docs/ROADMAP.md](docs/ROADMAP.md) · [docs/PROGRESS.md](docs/PROGRESS.md) |
| Agent Skill 工作流（`npx skills add Popcornnnnnnnn/chatvault-mcp`） | [skills/chatvault-mcp/SKILL.md](skills/chatvault-mcp/SKILL.md) |

基于 [GPL-3.0-or-later](LICENSE) 开源协议发布。社区讨论：[LINUX DO](https://linux.do/)。
