---
title: Agent 安装指南
description: 供 Coding Agent 执行的环境检测、安装路径选择、PowerContext 配置与记忆验收流程。
---

# Agent 安装指南

> **先确认目标版本。** 下文的计划、执行和备份参数只适用于提供这些命令的版本。支持启动时升级的版本请使用[升级指南](../operate/upgrade.md)，需要回退时请先阅读[备份与恢复](../operate/database-backup-recovery.md)。

收到用户安装 PowerContext 的请求后，按本页执行。先检测目标环境，询问无法推断的选择，再按所选路径安装、配置和验收。需要密钥或交互操作时，请用户在自己的终端或编辑器中完成。命令使用目标环境对应的平台版本。

## 执行规则

1. **先检测，再提问**：能从系统中检测到的事实不要问用户；只询问无法安全确定的信息和需要用户决定的事项，[第 2 步](#2-询问用户)列出的问题可以一次问完。
2. **不接触密钥**：不读取、不打印、不复制密钥文件的内容，例如 `~/.codex/auth.json` 和 `.env` 中的 API key；只检查文件是否存在。需要密钥时，告诉用户写入哪个文件的哪一行，由用户自己填写。
3. **改动前先确认**：修改用户已有的配置文件前先备份，并说明要改什么；注册后台服务前征得同意。
4. **逐步检查，失败就停**：每一步都按“检查”核对结果。失败时停下，向用户报告执行的命令和输出，不要换一种方式绕过。
5. **以验收为准**：服务启动与 `doctor` 检查仅验证安装和连通性；完成[第 4 步](#4-验收)的端到端记忆测试前，不要告知用户安装完成。

## 1. 检测环境

先区分 Agent 当前所在环境与 Server、Gateway 将要运行的环境。Linux、macOS 或 WSL2 内使用下面的 Bash 命令，原生 Windows 使用 PowerShell。不要在 PowerShell 中执行 Bash 模板。记录结果，不要询问能够检测到的事实。未发现命令或凭据文件是环境检测结果，不算安装步骤失败：

```bash
uname -s; uname -m
getconf GNU_LIBC_VERSION 2>/dev/null || sw_vers -productVersion 2>/dev/null
for agent in codex agy opencode claude zcode kimi mcode pi openclaw hermes dsh; do command -v "$agent" >/dev/null && echo "agent: $agent"; done
pc_codex_home="${CODEX_HOME:-$HOME/.codex}"
test -f "$pc_codex_home/auth.json" && echo "codex credentials file: present"
command -v powercontext >/dev/null && powercontext --version
```

```powershell
[System.Environment]::OSVersion.VersionString
$env:PROCESSOR_ARCHITECTURE
foreach ($agentCommand in @("codex", "agy", "opencode", "claude", "zcode", "kimi", "mcode", "pi", "openclaw", "hermes", "dsh")) {
    if (Get-Command $agentCommand -ErrorAction SilentlyContinue) { "agent: $agentCommand" }
}
$pcCodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME ".codex" }
if (Test-Path -LiteralPath (Join-Path $pcCodexHome "auth.json") -PathType Leaf) { "codex credentials file: present" }
if (Get-Command powercontext -ErrorAction SilentlyContinue) { powercontext --version }
```

据此判断：

- **网关运行位置**：原生包覆盖 Linux x86_64 或 arm64 且 glibc 2.28 以上，以及 macOS 15 以上的 Intel 或 Apple Silicon。原生 Windows 和 Alpine 等 musl 系统不能运行这些包。Windows 本机部署网关时，按 [WSL2 说明](../operate/install-gateway.md#windows)操作，Core 和提供方 CLI 也在该 Linux 环境中运行；分发 CI 尚未覆盖 WSL2 宿主集成。兼容的 Windows 客户端也可以连接远程网关，按宿主指南配置地址、Key 和协议。不使用网关时走[插件路径](#3b-插件路径)。
- **已安装的 Agent**：把检测到的命令作为第 2 步的建议。用户已指定宿主时，即使它的 CLI 不在 `PATH` 中，也应按该宿主继续核对：它可能是桌面应用、使用自定义启动器，或运行在另一台机器上。缺少命令不表示宿主不受支持。只询问无法从环境确定的目标或启动器信息。
- **Codex 凭据**：优先使用 `CODEX_HOME`，未设置时使用当前环境的用户主目录加 `.codex`。`auth.json` 存在只说明发现了凭据文件，不能证明订阅可用；Codex 也可以使用系统凭据库，因此缺少文件不代表未登录。下方的订阅路径要求 Core 和 Gateway 能访问文件凭据。请用户在该环境自己的终端用 `codex login status` 确认 ChatGPT 登录，只回报认证方式与是否成功，不粘贴原始输出。不要读取或复制凭据文件，也不要自动改变凭据存储方式。Windows 客户端的文件不能代表 WSL2 或远程网关的凭据。详见 [Codex 凭据存储](https://learn.chatgpt.com/docs/auth#credential-storage)。
- **默认存储**：新建本机部署默认使用嵌入式 seekdb。当前 `pylibseekdb` wheel 支持 Linux x86_64 或 arm64 且 glibc 2.28 以上，以及 macOS 15 以上的 Intel 或 Apple Silicon；还需与 Server 使用的 Python 兼容。原生 Windows、musl 系统、较旧的系统或其他没有兼容 wheel 的环境使用 SQLite，并向用户说明原因。WSL2 按其中的 Linux 环境判断，不按 Windows 宿主判断。网络、索引或下载失败不能视为平台不支持，也不能因此自动改用 SQLite。
- **已有安装**：已经装有 PowerContext 时，先告诉用户版本，询问是升级还是保留，再继续。保留已有的存储后端、数据位置和数据库名称；默认选择只适用于新建部署，切换后端不会自动迁移数据。用户的 Agent 已经装有 PowerContext 插件时，记下来，第 3a 步要处理。

按下表选择宿主指南和 setup 目标。启动命令与 setup 目标名称可能不同：

| 宿主与安装指南 | CLI 命令 | PowerContext setup 目标 |
| --- | --- | --- |
| [Codex](../integrations/codex.md) | `codex` | `codex` |
| [Antigravity](../integrations/antigravity.md) | `agy` 或受支持的桌面应用 | `antigravity` |
| [Claude Code](../integrations/claude-code.md) | `claude` | `claude-code` |
| [DeepSeek Harness](../integrations/dsh.md) | `dsh` | `dsh` |
| [Hermes](../integrations/hermes.md) | `hermes` | `hermes` |
| [Kimi Code](../integrations/kimi-code.md) | `kimi` | `kimi-code` |
| [MiniMax Code](../integrations/minimax.md) | `mcode` | `minimax` |
| [OpenClaw](../integrations/openclaw.md) | `openclaw` | `openclaw` |
| [OpenCode](../integrations/opencode.md) | `opencode` | `opencode` |
| [Pi Coding Agent](../integrations/pi.md) | `pi` | `pi` |
| [WorkBuddy](../integrations/workbuddy.md) | 桌面应用；不要求 CLI | `workbuddy` |
| [ZCode](../integrations/zcode.md) | `zcode` 或受支持的桌面应用 | `zcode` |

Kimi Code 和 MiniMax Code 为实验性接入，版本与连接限制见各自指南。MiniMax 已有原生插件，也可通过插件市场安装；它不会自动采集全部对话。

其他宿主先查阅[通用 Agent Plugin / VS Code 指南](../integrations/agent-plugin.md)及宿主的原生 MCP 能力。[Cindy](../integrations/cindy.md) 有单独的实验性接入指南。这些路径没有原生 `setup` 目标，不要编造命令，也不要因为表中未列出就判定不支持。[Magpie](https://powercontext.oceanbase.io/zh/blog/magpie-gateway-powercontext-memory/) 等外部社区接入有各自的版本要求和验证范围。

## 2. 询问用户

一次问完以下问题，每个问题说明默认选项：

1. **只在这台电脑上用，还是部署给团队用**？默认“只在这台电脑上用”。选择部署给团队时，转到[第 3c 步](#3c-团队部署)，不再询问后面的问题。
2. **接入哪个 Agent**？优先采用用户已指定的宿主；尚未指定时，提供检测到的 Agent，以及第 1 步中的桌面和其他宿主路径。按下表确定路径：

   | 条件 | 路径 |
   | --- | --- |
   | Agent 是 Codex 或 OpenCode 1（`opencode --version` 输出 1.x），目标环境能运行网关，且已在该环境确认 Codex 的 ChatGPT 登录与文件凭据 | 推荐[网关路径](#3a-网关路径) |
   | 其他 Agent 或配置 | 按宿主的[集成指南](../integrations/index.md)操作；安装原生插件时使用[插件路径](#3b-插件路径) |

   本页的网关快捷示例使用 Codex 订阅接入 Codex 和 OpenCode 1。OpenCode 2 走插件路径：它的网关配置尚未验证，而且插件运行在 OpenCode 2 的后台服务中，读不到 OpenCode 启动脚本导出的变量。网关接受 OpenAI Responses 和 Chat Completions 两种接口的请求，这两个宿主并非完整的客户端列表。其他配置请按[网关部署说明](../operate/deploy-server.md#网关上下文注入)和宿主专用指南操作，包括 [DeepSeek Harness](../integrations/dsh.md#把提示词时上下文交给-gateway) 和 [Pi](../integrations/pi.md#把提示词时上下文交给-gateway)。会话标识、上下文注入和采集取决于宿主、协议和 Core 配置。

   推荐网关路径时，向用户说明取舍，由用户决定：
   - **好处**：网关在模型请求中加入节省成本的指令，采集已完成的用户回合，并可复用 Agent 已缓存的前缀生成记忆。本快捷示例使用 Codex 订阅生成记忆，不需要另外的生成模型 API。
   - **代价**：网关是一个常驻进程。本示例把所有项目的对话写入同一个默认 Scope，其他部署可以按请求选择 Scope。已安装插件的工具仍然可用，其 Scope 绑定见下文。用订阅生成时不支持 Topic Memory 和 Dream，生成请求计入订阅额度。
3. **记忆用什么模型生成**？网关路径使用 Codex 订阅，不需要问。插件路径下，用户可以配置模型 API（需要协议、地址、模型名和 API key），或者选择“基础记忆”：不自动生成记忆，只能显式保存和检索。
4. **用哪个嵌入模型**？订阅不提供嵌入模型，需要单独的 API。
   - 有 OpenAI 兼容的嵌入 API 时，询问模型名和输出维度，例如 OpenAI 的 `text-embedding-3-small`，维度 1536。
   - 用户不想配置时，明确告诉后果：只剩全文检索，较长的提问常常召回不到记忆。用户确认后再继续。

## 3a. 网关路径

以下 Bash 步骤用于在 Linux 或 macOS 本机部署网关，包括 WSL2 内的 Linux。`<HOME>` 指该环境中用户主目录的绝对路径；`<CODEX_HOME>` 是第 1 步确定的 Codex 状态目录绝对路径。`<model>` 是 Codex 订阅可用的模型名。读取 `<CODEX_HOME>/config.toml` 顶层的 `model`；文件或该项不存在时询问用户。使用已有远程网关时，按宿主指南操作，不要在客户端安装本机网关或选用客户端机器上的凭据。

### 安装

```bash
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --gateway
```

执行安装器最后打印的 `export PATH=...` 命令。

### 安装 seekdb 依赖

新建 seekdb 部署时，在基础安装器完成后、运行配置向导或启动 Server 前完成本步骤。插件路径和团队单机路径也使用本步骤；使用 SQLite 或 OceanBase 时跳过。

查看 `powercontext --version`，保留该 PowerContext 版本。**PowerContext 1.6.1** 需要显式安装已验证的 binding：

```bash
uv tool install --force --with "pylibseekdb==1.4.0.post2" "powercontext[cli,server,seekdb]==1.6.1"
```

1.6.1 发布包的 extra 允许 `pylibseekdb>=1.4.0.post2,<2`，可能选中 [#2985](https://github.com/oceanbase/powercontext/issues/2985) 报告的 1.4.1.post2 失败组合。安装 1.6.1 时必须保留 `--with`；`master` 上的修复或版本固定不会改变已发布的包。先安装 binding，再打开 1.6.1 配置向导，让它复用已安装的依赖。

**其他 PowerContext 发行版**先核对该版本的兼容性说明。只有发布包的依赖约束会选中受支持的 binding 时，才能使用下面的命令；宽泛的 extra 范围本身不能证明兼容。必要时，使用该发行版已验证的准确版本追加 `--with "pylibseekdb==<binding-version>"`。无法确认兼容组合时，先停止并查明。将 `<version>` 替换为已安装的准确 PowerContext 版本，不要为了套用 1.6.1 示例而更改它：

```bash
uv tool install --force "powercontext[cli,server,seekdb]==<version>"
```

依赖安装失败时按执行规则停止并报告原因。已有部署应保持存储与 binding 兼容，不要降级 binding 后用 1.4.0 打开 1.4.1 创建的数据目录。需要切换引擎时，按[数据库迁移](../operate/database-migrations.md)操作。

**检查**：`powercontext --version` 保持不变。安装了 Gateway 时，`pc-gateway --version` 报告相同的发行版本。

### 已经装有插件时

网关路径由网关负责每一轮的上下文和采集。保留插件，但关闭它的提示词召回和采集，避免重复处理；下文的启动脚本会设置这两项。先向用户说明：

- 插件工具仍通过已配置的 Server 连接使用，操作插件绑定的 Scope。网关按 `X-PowerContext-Scope-ID` 选择 Scope，没有该请求头时使用 `PC_GATEWAY_DEFAULT_SCOPE`。如果插件和网关需要使用同一份记忆，请对齐这些设置，见 [Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。下文的 OpenCode 启动脚本会为 OpenCode 对齐这些设置。
- Codex：已有会话可以继续。网关在转发历史前，会从保留的 developer 消息中移除完整、可识别的插件 prepared-context 块。见 [Codex 指南](../integrations/codex.md#把提示词时上下文交给-gateway)。
- OpenCode：已有会话可以继续，包括包含完整、成功的 `pc_prepare_context` 结果的会话。网关会把该结果替换为省略标记，并保留工具调用 ID。见 [OpenCode 指南](../integrations/opencode.md#把提示词时上下文交给-gateway)。

格式不完整或无法识别的上下文仍由 Core 按正常规则检查是否准入。

### 配置并启动 Server

```bash
mkdir -p "$HOME/powercontext"
```

在 `<HOME>/powercontext/.env` 写入以下内容，替换尖括号中的值，然后执行 `chmod 600 "$HOME/powercontext/.env"`：

```dotenv
POWERCONTEXT_SERVER_HTTP_PORT=17429
POWERCONTEXT_SERVER_DATABASE_KIND=seekdb
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-codex:<model>
CODEX_HOME='<CODEX_HOME>'
POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{"mode":"disabled","targets":{"approved-codex":{"endpoint":"https://chatgpt.com/backend-api/codex/responses","model":"<model>","protocol":"openai-responses","allow_streaming":true}}}'
POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL=http://127.0.0.1:8787
POWERCONTEXT_SERVER_RUNTIME_MEMORY_SCHEDULE_SECONDS=60
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL=openai:<embedding-model>
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID=<embedding-model>-<dimension>
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION=<dimension>
OPENAI_API_KEY=
```

- 平台不支持 seekdb 时，将 `POWERCONTEXT_SERVER_DATABASE_KIND` 改为 `sqlite`。seekdb 使用用户数据目录下的 `seekdb` 子目录，SQLite 使用默认持久化数据库路径；已有部署保留原配置。seekdb 不接受 `POWERCONTEXT_SERVER_DATABASE_URL`，新建 seekdb 部署的环境文件和 Server 进程环境中均不能保留该变量。
- 用户不配置嵌入模型时，删除最后四行。嵌入 API 不是 OpenAI 时，按[模型配置](configure-models.md)改写嵌入的几行。
- `OPENAI_API_KEY=` 这一行留空，请用户自己在编辑器中填写。用户确认填好后再继续。
- JSON 值必须用单引号包住，否则解析配置时会去掉其中的双引号。
- 推理保护必须保持 `disabled`，并保留 `approved-codex` 这个目标：Codex 订阅的请求不带输出上限，开启保护会暂缓这些请求。

验证配置并注册个人服务。服务在登录后自动启动：Linux 使用 systemd 用户服务，macOS 使用 LaunchAgent。

```bash
cd "$HOME/powercontext"
powercontext config validate --env-file .env
powercontext service install --env-file .env
powercontext service status
export POWERCONTEXT_CLIENT_SERVER_URL=http://127.0.0.1:17429
powercontext ready
powercontext scope create --title personal --summary "Personal coding context"
```

最后一条命令输出形如 `scp_... personal (version 1)`，开头的 `scp_...` 就是 Scope ID，后文记作 `<scope_id>`。

**检查**：`service status` 显示 `server liveness: live`；`ready` 中 `database`、`inference.generation`、`runtime` 均为 `ready`，配置了嵌入模型时 `inference.embedding` 也为 `ready`。

### 配置网关

在 `<HOME>/powercontext/gateway.env` 写入：

```dotenv
PC_GATEWAY_CORE_BASE=http://127.0.0.1:17429
PC_GATEWAY_DEFAULT_SCOPE=<scope_id>
PC_GATEWAY_INJECTION=on
PC_GATEWAY_SEDIMENT=on
PC_GATEWAY_SUBSCRIPTION=codex
PC_GATEWAY_SUBSCRIPTION_CREDENTIALS='<CODEX_HOME>/auth.json'
PC_GATEWAY_UPSTREAM_PROFILE=approved-codex
```

网关通过 HTTP 连接 Server，必须设置 `PC_GATEWAY_INJECTION=on` 才会注入上下文。

创建启动脚本 `<HOME>/powercontext/run-gateway.sh`，并执行 `chmod 755`。它等待 Server 就绪后再启动网关：

```sh
#!/bin/sh
set -a
. "$HOME/powercontext/gateway.env"
set +a
until curl -sf http://127.0.0.1:17429/health/ready >/dev/null; do sleep 2; done
exec "<pc-gateway 的绝对路径>" >>"$HOME/powercontext/gateway.log" 2>&1
```

用 `command -v pc-gateway` 取得绝对路径。

### 让网关自动启动

`powercontext service` 只管理 Server，网关需要单独注册。征得用户同意后：

**Linux**：创建 `~/.config/systemd/user/powercontext-gateway.service`：

```ini
[Unit]
Description=PowerContext Gateway

[Service]
ExecStart=/bin/sh <HOME>/powercontext/run-gateway.sh
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now powercontext-gateway.service
```

**macOS**：创建 `~/Library/LaunchAgents/io.oceanbase.powercontext.gateway.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>io.oceanbase.powercontext.gateway</string>
  <key>ProgramArguments</key>
  <array><string>/bin/sh</string><string><HOME>/powercontext/run-gateway.sh</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>
```

```bash
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/io.oceanbase.powercontext.gateway.plist
```

**检查**：`curl -s http://127.0.0.1:8787/healthz` 有响应。失败时查看 `<HOME>/powercontext/gateway.log`。

### 接入 Codex

在 `<CODEX_HOME>/powercontext-gateway.config.toml` 写入以下内容。这是一个单独的配置文件，不影响用户原有的 Codex 配置：

```toml
model = "<model>"
model_provider = "powercontext-gateway"

[model_providers.powercontext-gateway]
name = "PowerContext gateway"
base_url = "http://127.0.0.1:8787/gateway/v1"
wire_api = "responses"
env_key = "PC_GATEWAY_KEY"
```

征得用户同意后，创建启动脚本 `~/.local/bin/codex-pc`，并执行 `chmod 755`：

```sh
#!/bin/sh
# Codex through the PowerContext gateway; the gateway owns prompt-time context.
export CODEX_HOME='<CODEX_HOME>'
export PC_GATEWAY_KEY=local
export POWERCONTEXT_CODEX_PROMPT_RECALL=false
export POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false
exec codex --profile powercontext-gateway "$@"
```

网关只监听本机，`PC_GATEWAY_KEY` 可以是任意值，但必须设置。后两项只在装有插件时起作用，没有插件时也无害。

### 接入 OpenCode

本节只适用于 OpenCode 1。OpenCode 2 配置服务商的方式不同，而且它在后台服务中运行插件，服务保留启动时的环境，因此下文启动脚本导出的设置到不了插件。OpenCode 2 请使用[插件路径](#3b-插件路径)。

本 Codex 订阅示例使用 `@ai-sdk/openai` 和 Responses 接口。对于 Chat Completions 服务商，使用 `@ai-sdk/openai-compatible` 时，如果非 enforcing 模式的 Core 放行了终态助手响应，设置 `PC_GATEWAY_SEDIMENT=on` 也能采集流式响应；enforcing 模式的 Core 会扣留 Chat 流式响应。协议要求见 [OpenCode 网关指南](../integrations/opencode.md#把提示词时上下文交给-gateway)。

在 `<HOME>/powercontext/opencode-gateway.json` 写入以下内容：

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "powercontext-gateway": {
      "npm": "@ai-sdk/openai",
      "name": "PowerContext gateway",
      "options": { "baseURL": "http://127.0.0.1:8787/gateway/v1", "apiKey": "local" },
      "models": { "<model>": {} }
    }
  },
  "model": "powercontext-gateway/<model>"
}
```

征得用户同意后，创建启动脚本 `~/.local/bin/opencode-pc`，并执行 `chmod 755`：

```sh
#!/bin/sh
# OpenCode through the PowerContext gateway; the gateway owns prompt-time context.
export OPENCODE_CONFIG="$HOME/powercontext/opencode-gateway.json"
export POWERCONTEXT_OPENCODE_PROMPT_RECALL=false
export POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false
export POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER=powercontext-gateway
export POWERCONTEXT_OPENCODE_SCOPE_ID=<scope_id>
export POWERCONTEXT_OPENCODE_BASE_URL=http://127.0.0.1:17429
exec opencode "$@"
```

请把 `<scope_id>` 替换为上文创建的 Scope ID。`POWERCONTEXT_OPENCODE_*` 设置只在装有插件时起作用。

设置 `POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER` 后，插件会在 `X-PowerContext-Scope-ID` 请求头中把每个 Session 的 Scope 发给网关，网关在这个 Scope 中准备和采集每一轮。`POWERCONTEXT_OPENCODE_SCOPE_ID` 让每个 Session 都使用 `<scope_id>`，也就是网关的 `PC_GATEWAY_DEFAULT_SCOPE`，因此 OpenCode 的对话留在下文验收时查询的 Scope 中，插件的 `pc_*` 工具也使用同一个 Scope。不设置它时，每个 Session 使用插件为它解析的 Scope：它的 Session binding 或 workspace binding，或者 Server 的默认 Scope。显式指定的 Scope 优先于 Session binding 和 workspace binding，因此接入网关前开始的会话经 `opencode-pc` 继续时也使用 `<scope_id>`。`POWERCONTEXT_OPENCODE_BASE_URL` 让插件连接上文配置的 Server，`<scope_id>` 就在这个 Server 上。见[把提示词时上下文交给 gateway](../integrations/opencode.md#把提示词时上下文交给-gateway)。

## 3b. 插件路径

适用于其他 Agent，或者不使用网关的情况。直接按[手动安装步骤](https://powercontext.oceanbase.io/zh/llms.mdx/docs/get-started/quickstart/content.md#手动安装)执行，不要回到“让 Agent 安装”的入口，并注意：

- 使用其中对应 macOS/Linux 或 Windows 的安装器，匹配目标操作系统和 Shell。
- 新建 seekdb 部署时，在基础安装器完成后、运行 `powercontext config init` **之前**[安装 seekdb 依赖](#安装-seekdb-依赖)。PowerContext 1.6.1 必须使用带 `--with "pylibseekdb==1.4.0.post2"` 的命令，不依赖该版本的向导来选择 binding。
- **配置向导是交互界面，Agent 无法代为操作**。请用户在自己的终端运行 `powercontext config init --language zh --output .env`。在 Claude Code 和 Codex 中，用户可以输入 `! powercontext config init --language zh --output .env` 直接运行。新建部署时，明确告诉用户将存储选为 **seekdb**，复用上一步安装的依赖；不要直接接受向导的 SQLite 默认选项。如果仍提示安装缺失依赖，先停止并核对向导是否运行在同一份 PowerContext 安装中。只有第 1 步或向导确认平台没有兼容的 seekdb wheel 时才选 SQLite；安装或下载失败时停止并排查。已有部署保留原存储配置。使用场景选“只在当前机器”，记忆能力按第 3 题选择“完整记忆能力”或“基础记忆”。
- 在 Agent 连接步骤中，只有向导提供了该宿主选项时才选择它。MiniMax、Kimi Code、ZCode 或其他没有连接文件选项的宿主，选择**结束 Agent 配置**，确认不生成 Agent 配置并继续，保存 Server 配置。向导缺少选项不等于没有集成。
- 快速开始用 `powercontext service install` 注册个人服务，Server 会在登录后自动启动。
- Server 就绪后，按第 1 步所选宿主的指南安装、配置并诊断连接。使用表中的 setup 目标，并与 Server 使用相同的发布 tag 或源码检出。保留宿主特有的 URL、认证、Scope 绑定和重启步骤，不要把快速开始中所有命令的 `codex` 机械替换成宿主名。
- MiniMax 使用 `setup minimax` 和 `doctor minimax`，或文档中的市场安装路径。遵循其数据目录和启动器要求；已测试的官方 CLI 路径要求私有 MCP 连接时，应保留该连接。Kimi Code 首次 setup 需要选择已有 Scope；连接受认证保护的 Server 时使用原始 `POWERCONTEXT_KIMI_TOKEN`，不要套用其他宿主的 Bearer 配置。ZCode 通过 setup 保存端点。
- 通用 Agent Plugin、原生 MCP 或 Cindy 先完成 Server 配置，再按宿主指南加载或配置连接。不存在 `setup agent-plugin` 或 `setup cindy` 命令。

**检查**：宿主能在目标 Server 和 Scope 上实际调用 PowerContext 工具。setup 或 `doctor` 成功不能代替这个宿主调用检查。然后按第 4 步中对应的能力完成验收。

## 3c. 团队部署

适用于管理员在当前 Linux 主机上为团队部署 PowerContext（包括先搭建测试环境）。

> [!NOTE]
> 在 Kubernetes 或 Docker 中部署需要自行构建镜像，请管理员阅读[部署 Server](../operate/deploy-server.md) 和[在 Kubernetes 上部署](../operate/kubernetes.md)后停止。

### 和管理员确认

一次问完以下问题，说明默认选项：

1. **成员怎么访问**？
   - **反向代理或 SSH 转发**（默认）：Server 只监听本机，由管理员已有的 Nginx、Caddy 等提供 HTTPS，或者成员用 SSH 端口转发。Server 可以注册为个人服务，自动启动。
   - **直接监听网络地址**：适合内网测试环境，成员通过 `http://<主机地址>:17429` 访问，没有 HTTPS。
2. **开启认证吗**？默认开启。
   - 开启后，Server 生成一个 Token，所有成员共用这一个身份，权限和可见范围相同。要区分用户，需要在部署中注入 Authentication Provider。
   - 不开启只适合可信网络中的测试环境。之后再开启时，未开启期间写入的数据没有归属，需要管理员按[迁移认证开启前写入的数据](../operate/deploy-server.md#迁移认证开启前写入的数据)补齐后才能修改。
3. **存储用什么**？新建单机试用默认嵌入式 seekdb，平台不支持时使用 SQLite，数据保存在本机，由一个 `all` 模式的 Server 进程访问。已有部署保留原存储配置。需要多副本或拆分 API 与后台进程时，使用 OceanBase。确认已有 MySQL 兼容用户租户和数据库，请管理员把连接 URL 直接填入私有配置文件，不要粘贴到对话中。
4. **生成模型和嵌入模型**？团队部署使用模型 API，不使用个人订阅。询问各自的服务商、Base URL（OpenAI 官方可省略）、模型名，以及嵌入模型的维度。
5. **使用哪些功能**？逐项说明下表，由管理员决定：

| 功能 | 默认 | 什么时候开启 | 前提与代价 |
| --- | --- | --- | --- |
| 网关 | 不部署 | 成员的 Agent 能发送兼容的 Responses 或 Chat Completions 请求，希望自动采集对话、注入上下文、节省 token | 成员把模型地址指向网关。本示例使用 Responses、一个共享网关 Key 和一个默认 Scope。客户端可用 `X-PowerContext-Scope-ID` 选择其他 Scope，受网关 Core 凭据和访问规则约束。使用本示例时，询问上游模型的 Responses 地址和模型名 |
| 上下文注入 | 部署网关时开启 | 希望网关在每一轮自动加入相关记忆 | 由网关管理上下文时，关闭插件的提示词召回。网关会移除受支持历史位置中完整、可识别的插件上下文；其他未经绑定的上下文仍可能被 Core 拒绝 |
| 对话采集 | 部署网关时开启 | 希望已完成的用户回合成为 Source | 采集已完成的回合，包括工具调用和输出，但不包含注入的上下文和服务商的推理密文。被阻止或降级的请求不会被采集 |
| 成本引导指令（Steering） | 开启 | 希望模型少做重复的读取和调用 | 作用于 Responses 和 Chat Completions 两种接口。可以换成团队自己的指令文件，不超过 4096 字节 |
| 前缀抽取 | 部署网关时开启 | 希望生成记忆时复用 Agent 已缓存的前缀，减少重复支付的输入 | 需要对话采集；网关和 Server 在同一台主机。抽取请求发往网关的上游账号并计费；不划算时自动回退到普通生成。见[复用缓存前缀抽取记忆](../operate/deploy-server.md#复用缓存前缀抽取记忆) |
| one-pass 记忆整理 | 开启前缀抽取时使用 | 希望提取、合并和复查在一次对话中完成 | 关闭时逐条整理。经过前缀时，参与比较的已有记忆也会发给网关的上游模型和账号 |
| 推理保护 | `disabled` | 需要在每次模型调用前后做隐私与合规检查 | `enforcing` 模式下，不带输出上限的请求会被暂缓。Codex 不发送输出上限，所以 Codex 经过网关的所有请求都会被暂缓。见[推理隐私保护](../operate/inference-protection.md) |

### 安装

部署网关时：

```bash
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash -s -- --gateway
```

不部署网关时去掉 `-s -- --gateway`。执行安装器最后打印的 `export PATH=...` 命令。

新建嵌入式 seekdb 部署时，在配置 Server 前[安装 seekdb 依赖](#安装-seekdb-依赖)。PowerContext 1.6.1 必须使用带 `--with "pylibseekdb==1.4.0.post2"` 的命令；使用 SQLite 或 OceanBase 时跳过。依赖安装失败时停止并报告原因，不要自动改用 SQLite。部署了网关时，再确认 `powercontext --version` 和 `pc-gateway --version` 一致。

### 写入 Server 配置

```bash
mkdir -p "$HOME/powercontext"
```

在 `<HOME>/powercontext/.env` 写入下面的基础配置，再按管理员的选择追加各组配置，然后执行 `chmod 600 "$HOME/powercontext/.env"`：

```dotenv
POWERCONTEXT_SERVER_HTTP_PORT=17429
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai:<generation-model>
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_MODEL=openai:<embedding-model>
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_PROFILE_ID=<embedding-model>-<dimension>
POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_DIMENSION=<dimension>
POWERCONTEXT_SERVER_RUNTIME_MEMORY_SCHEDULE_SECONDS=60
POWERCONTEXT_SERVER_RUNTIME_TOPIC_MEMORY_SCHEDULE_SECONDS=300
POWERCONTEXT_SERVER_RUNTIME_EXPERIENCE_SCHEDULE_SECONDS=900
OPENAI_API_KEY=
```

- 使用 OpenAI 兼容的其他服务时，增加 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL` 和 `POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BASE_URL`；协议不同的服务按[模型配置](configure-models.md)改写。
- `OPENAI_API_KEY=` 留空，请管理员自己填写，确认填好后再继续。

**新建嵌入式 seekdb 部署时**追加下面的配置，把 `<HOME>` 换成主目录的绝对路径：

```dotenv
POWERCONTEXT_SERVER_DATABASE_KIND=seekdb
POWERCONTEXT_SERVER_DATABASE_PATH=<HOME>/powercontext/seekdb
```

实例保存在配置旁边的 `<HOME>/powercontext/seekdb`，默认数据库名称为 `powercontext`，由单个 `all` 模式的 Server 进程访问。seekdb 不接受 SQLAlchemy URL，环境文件和 Server 进程环境中均不能保留 `POWERCONTEXT_SERVER_DATABASE_URL`。已有部署保留原实例路径和数据库名称，不要用本例覆盖；详情见[使用嵌入式 seekDB](install-and-run.md#使用嵌入式-seekdb)。

**平台不支持 seekdb、新建 SQLite 部署时**改为追加下面的配置。把 `<HOME>` 换成主目录的绝对路径，保留绝对 Unix 路径前形成的四个斜杠：

```dotenv
POWERCONTEXT_SERVER_DATABASE_KIND=sqlite
POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///<HOME>/powercontext/powercontext.db
```

这会把数据库明确放在配置旁边的 `<HOME>/powercontext/powercontext.db`。未显式设置 URL 时，Linux 通常使用 `~/.local/share/powercontext/powercontext.db`，并受 `XDG_DATA_HOME` 影响；仅创建配置目录不会改变默认数据位置。已有部署应保留当前实际使用的数据库路径，包括默认路径，不要用这个新部署示例覆盖。需要更换路径时，应明确执行迁移，先备份并验证迁移后的读回结果。此部署使用单宿主、单个 `all` 模式的 Server 进程。复制或替换已有数据库前，按[保护和备份数据](../operate/deploy-server.md)操作；文件备份前先停止写入。

**选择 OceanBase 时**改为追加下面的配置：

```dotenv
POWERCONTEXT_SERVER_DATABASE_KIND=oceanbase
POWERCONTEXT_SERVER_DATABASE_URL=
```

请管理员私下填写 URL，例如 `mysql+aoceanbase://user%40tenant:encoded-password@host:2881/powercontext?charset=utf8mb4`。用户名和密码中的保留字符需要百分号编码，地址和端口使用实际租户入口，数据库名写在 URL 路径中。不要使用 `sys` 租户，也不要在连接失败时回退到 SQLite。所选数据库必须已经存在；PowerContext 不负责创建实例、租户或账号。数据库准备与账号权限见[使用 OceanBase](install-and-run.md#使用-oceanbase)，维护身份还需具备[数据库迁移](../operate/database-migrations.md)中要求的身份查询权限。

只写入所选存储的一组配置。更新已有文件时，替换原来的存储设置，不要追加重复键。填写后的 `.env` 应保持私有。

**直接监听网络地址时**追加：

```dotenv
POWERCONTEXT_SERVER_HTTP_HOST=0.0.0.0
```

不开启认证时还要追加 `POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK=true`。

**开启认证时**追加 `POWERCONTEXT_SERVER_ACCESS_MODE=enforced`，并用下面的命令生成 Token 直接写入文件。不要显示 Token，告诉管理员它保存在 `.env` 的 `POWERCONTEXT_SERVER_AUTH_TOKEN` 中：

```bash
printf 'POWERCONTEXT_SERVER_AUTH_TOKEN=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> "$HOME/powercontext/.env"
```

**部署网关时**追加以下配置。`<upstream-endpoint>` 是上游的 Responses 地址，例如 `https://api.openai.com/v1/responses`；`<upstream-model>` 是成员使用的模型。推理保护模式按管理员的选择填写，JSON 值必须用单引号包住：

```dotenv
POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{"mode":"disabled","targets":{"team-upstream":{"endpoint":"<upstream-endpoint>","model":"<upstream-model>","protocol":"openai-responses","allow_streaming":true}}}'
```

开启前缀抽取时再追加：

```dotenv
POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL=http://127.0.0.1:8787
```

关闭 one-pass 时追加 `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PROCESSING_MODE=per_candidate`。

**检查**：`powercontext config validate --env-file "$HOME/powercontext/.env"` 通过。

### 启动 Server 前初始化 OceanBase

支持[启动时升级](../operate/upgrade.md)的版本请先创建所选 OceanBase 数据库并核对[账号权限](install-and-run.md#使用-oceanbase)。空库跳过下列手工迁移命令，直接[启动 Server](#启动-server)。已有库请先按升级说明操作。

**下列步骤仅适用于旧版。** 新建嵌入式 seekdb 或 SQLite 数据库可跳过本节，由正常 Server 启动流程初始化。OceanBase 应在上面的模型配置完成后再生成维护计划。下面的流程用于刚创建的空应用数据库。所选数据库已有数据时，先按[数据库迁移](../operate/database-migrations.md)检查兼容性、停止全部写入并选择已验证的备份方式，再执行维护。不要把已有库当成空库，也不要自动改用 `--backup skip`。

全部维护命令使用同一台固定主机和同一个持久证据目录。初始化后保留该目录，后续对这个数据库的检查和维护继续使用它：

```bash
powercontext server db-migrate plan --bundle server \
  --env-file "$HOME/powercontext/.env" --backup auto \
  --evidence-dir "$HOME/powercontext/migration-state" \
  --lock-coordination single-host
```

检查计划，把下面的 `PLAN_ID` 换成返回的 `plan_id`。确认目标就是预期的空数据库，且没有 Server、Worker、SDK 客户端或自动重启服务会向它写入。请管理员在自己的终端执行 apply，只有满足这些条件后才接受维护确认：

```bash
powercontext server db-migrate apply --bundle server \
  --env-file "$HOME/powercontext/.env" --backup auto \
  --evidence-dir "$HOME/powercontext/migration-state" \
  --lock-coordination single-host --plan-id PLAN_ID

powercontext server db-migrate verify --bundle server \
  --env-file "$HOME/powercontext/.env" \
  --evidence-dir "$HOME/powercontext/migration-state" \
  --lock-coordination single-host
```

真正空库的初始化会报告备份状态 `not_required`；备份失败则停止维护。**检查**：最终 verify 返回 `state=ready`、`readiness_scope=server` 和 `server_ready=true` 后，才继续启动 Server。创建数据库或配置校验通过，都不能代替完整 Server schema 初始化。

### 启动 Server

**反向代理或 SSH 转发**：注册个人服务，登录后自动启动：

```bash
cd "$HOME/powercontext"
powercontext service install --env-file .env
powercontext service status
```

**直接监听网络地址**：个人服务只接受本机地址，所以要单独注册。征得管理员同意后，创建 `~/.config/systemd/user/powercontext-server.service`：

```ini
[Unit]
Description=PowerContext Server

[Service]
WorkingDirectory=<HOME>/powercontext
ExecStart=<powercontext 的绝对路径> server run --env-file <HOME>/powercontext/.env
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now powercontext-server.service
loginctl enable-linger "$USER"
```

`enable-linger` 让服务在管理员退出登录后继续运行；命令失败时，请管理员用有权限的账号执行。

然后检查并创建团队使用的 Scope。开启认证时，先从 `.env` 读取 Token，不要显示：

```bash
export POWERCONTEXT_CLIENT_SERVER_URL=http://127.0.0.1:17429
export POWERCONTEXT_CLIENT_API_TOKEN="$(sed -n 's/^POWERCONTEXT_SERVER_AUTH_TOKEN=//p' "$HOME/powercontext/.env")"
powercontext ready
powercontext scope create --title team --summary "Team context"
```

最后一条命令输出形如 `scp_... team (version 1)`，开头的 `scp_...` 就是 Scope ID，后文记作 `<scope_id>`。

**检查**：`ready` 中 `database`、`inference.generation`、`inference.embedding`、`runtime` 均为 `ready`。

### 配置网关

不部署网关时跳过本小节。在 `<HOME>/powercontext/gateway.env` 写入：

```dotenv
PC_GATEWAY_CORE_BASE=http://127.0.0.1:17429
PC_GATEWAY_DEFAULT_SCOPE=<scope_id>
PC_GATEWAY_INJECTION=on
PC_GATEWAY_SEDIMENT=on
PC_GATEWAY_UPSTREAM_PROFILE=team-upstream
PC_GATEWAY_UPSTREAM_URL_RESPONSES=<upstream-endpoint>
PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES=
```

- `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES=` 留空，请管理员填写上游的 API key，确认填好后再启动网关。
- 关闭注入时改为 `PC_GATEWAY_INJECTION=off`，关闭采集时删除 `PC_GATEWAY_SEDIMENT=on`。关闭 Steering 时追加 `PC_GATEWAY_STEERING=off`，使用团队指令时追加 `PC_GATEWAY_STEERING_FILE=<文件路径>`。关闭前缀抽取时追加 `PC_GATEWAY_PREFIX_EXTRACTION=off`。
- 开启认证时，网关调用 Server 需要同一个 Token。用下面的命令复制，不要显示：

  ```bash
  printf 'PC_GATEWAY_CORE_TOKEN=%s\n' "$(sed -n 's/^POWERCONTEXT_SERVER_AUTH_TOKEN=//p' "$HOME/powercontext/.env")" >> "$HOME/powercontext/gateway.env"
  ```

- 成员通过反向代理或网络访问网关，所以要生成成员使用的网关 Key，不要显示它：

  ```bash
  printf 'PC_GATEWAY_API_KEY=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> "$HOME/powercontext/gateway.env"
  ```

- 直接监听网络地址时，再追加 `PC_GATEWAY_LISTEN=0.0.0.0:8787`。

开启前缀抽取时，将网关 Key 写入 Server 回调请求头，不要显示 Key，然后验证配置：

```bash
printf 'POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_HEADERS='"'"'{"Authorization":"Bearer %s"}'"'"'\n' "$(sed -n 's/^PC_GATEWAY_API_KEY=//p' "$HOME/powercontext/gateway.env")" >> "$HOME/powercontext/.env"
powercontext config validate --env-file "$HOME/powercontext/.env"
```

通过反向代理或 SSH 转发使用个人服务时，重新安装服务，以记录并加载更新后的环境文件：

```bash
powercontext service install --env-file "$HOME/powercontext/.env"
powercontext service status
```

直接监听网络地址、单独注册 systemd 服务时，改为重启该服务：

```bash
systemctl --user restart powercontext-server.service
```

执行 `chmod 600 "$HOME/powercontext/gateway.env"`，然后按[第 3a 步](#让网关自动启动)创建 `run-gateway.sh` 并让网关自动启动。

**检查**：`curl -s http://127.0.0.1:8787/healthz` 有响应。

### 验收

部署网关时，用一个请求模拟成员的 Agent，带上会话标识和网关 Key：

```bash
. "$HOME/powercontext/gateway.env"
curl -s http://127.0.0.1:8787/gateway/v1/responses \
  -H 'Content-Type: application/json' -H "Authorization: Bearer $PC_GATEWAY_API_KEY" \
  -H 'X-PowerContext-Conversation-ID: admin-check-1' \
  -d '{"model":"<upstream-model>","input":"我们团队决定：所有接口返回的时间一律使用 UTC。请复述这条约定。"}'
```

等待一到两分钟，在团队 Scope 中检索这条决定：

```bash
curl -s http://127.0.0.1:17429/v1/memory/search -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $POWERCONTEXT_CLIENT_API_TOKEN" \
  -d '{"scope_id":"<scope_id>","query":"接口 时间 UTC","limit":5}'
```

结果的 `hits` 中应有这条约定。记忆由模型改写，按意思核对，不要按原句匹配。不部署网关时，用 `powercontext` CLI 或 MCP 显式保存一条记忆再检索。

完成后告诉管理员：

- 成员需要的连接信息：Server 地址，开启认证时还有 `.env` 中的 Token；部署了网关时还有网关地址和 `gateway.env` 中的 `PC_GATEWAY_API_KEY`。地址取决于访问方式：使用反向代理时是代理对外的 HTTPS 地址，使用 SSH 转发时是成员本机转发后的地址，直接监听网络地址时是 `http://<主机地址>:17429` 和 `http://<主机地址>:8787/gateway/v1`。成员如何接入由管理员安排，本页不涉及。
- 对外提供 HTTPS 时，在反向代理中转发到 `127.0.0.1:17429` 和 `127.0.0.1:8787`。
- `.env` 和 `gateway.env` 包含密钥，不要提交到 Git。

## 4. 验收

团队部署按第 3c 步的验收执行，不使用本节。

请用户启动 Agent：网关路径使用 `codex-pc` 或 `opencode-pc`，并开启新的会话；插件路径直接启动所选 Agent，Codex 和 Claude Code 首次会话要先在 `/hooks` 中信任 PowerContext 的 Hook。

按已启用的能力选择验收方式：

- **显式保存**：基础记忆、MiniMax、通用 Agent Plugin / MCP，以及未启用自动采集与生成的连接，使用这条路径。宿主要求选择插件或 Skill 时，请用户先选择 PowerContext，再发送："请把这条项目决定保存到 PowerContext：金额一律用整数分存储，不用浮点数。返回保存后的引用。"检查实际成功的工具结果和引用；Agent 口头答应记住不等于保存成功。不需要等待后台生成。
- **自动采集与生成**：只有宿主或网关会采集输入，且 Server 已配置生成模型和调度时，才使用这条路径。请用户发送："我们的项目决定：金额一律用整数分存储，不用浮点数。请复述这条约定。"先确认输入已成为 Source，再等待处理生成记忆。按配置的调度周期和处理状态检查，不要认为等待固定时长就一定成功。

两条路径都需要继续检查：

1. 在同一个 Scope 中搜索已保存的决定：

   ```bash
   curl -s http://127.0.0.1:17429/v1/memory/search -H 'Content-Type: application/json' \
     -d '{"scope_id":"<scope_id>","query":"金额 整数分","limit":5}'
   ```

   结果的 `hits` 中应有这条约定。生成的记忆可能改写措辞，按意思核对，不要按原句匹配。插件路径下，使用配置的 Server 地址和按宿主指南绑定的 Scope；启用认证时，为这次 Server HTTP 请求加上 `Authorization: Bearer` 请求头。不要假定所有宿主都从共享 `.env` 读取 Scope 或凭据。
2. 请用户使用相同的 Server 和 Scope 开启**新的会话**。显式保存路径下，按需选择 PowerContext，并提问：“请用 PowerContext 查找这个项目的金额存储约定，并给出保存的引用。”核对搜索工具结果及引用。自动召回路径下，提问：“这个项目里金额怎么存储？”核对已配置的召回路径是否提供了保存的约定。
3. 网关路径下，单独检查前缀抽取：在 `powercontext service status` 给出的日志中查找 `atomic_memory.prefixed_extraction`。找到只表示发起过尝试，不证明命中缓存。轮次较短时，Server 可能因复用成本不划算而回退到普通生成。

所选保存方式及新会话检索均通过后，告诉用户已验证哪种记忆行为，并说明：

- 网关路径：以后用 `codex-pc` 或 `opencode-pc` 启动才会经过 PowerContext；直接运行 `codex` 或 `opencode` 不受影响。
- 配置文件在 `<HOME>/powercontext`，其中 `.env` 包含密钥，不要提交到 Git。
- 以后要让其他电脑使用同一份记忆，见[连接远程 Server](../operate/connect-remote-server.md)。
