---
title: 快速开始
description: 自己通过向导安装 PowerContext，或让 Coding Agent 帮你安装、配置和验收。
---

# 快速开始

选择一种方式安装 PowerContext：

| 方式 | 你需要做什么 | 从这里开始 |
| --- | --- | --- |
| 手动安装 | 自己运行安装器和配置向导，再接入 Codex 并验收记忆。 | [按本页步骤操作](#手动安装) |
| 让 Agent 安装 | 把指令发给 Coding Agent，回答它的问题，并自行填写密钥。 | [复制安装指令](#让-agent-安装) |

## 让 Agent 安装

把下面这段话发给你正在使用的 Coding Agent，例如 Codex、OpenCode、Claude Code 等：

```text
按照 https://powercontext.oceanbase.io/zh/llms.mdx/docs/get-started/agent-install/content.md 在这台机器上安装 PowerContext。需要我决定的事先问我，不要猜；不要读取或显示我的任何密钥。
```

Agent 会先检测环境，再问你几个问题，然后安装、配置并带你完成验收。
需要密钥时，Agent 会告诉你填写哪个文件的哪项设置，由你自己填写，不要把密钥发到对话中。
[Agent 安装指南](agent-install.md)包含 Agent 执行安装时遵循的步骤。

## 手动安装

这条路径使用配置向导。如果你希望自己编写配置、不使用向导，并在前台运行 Server，请看[手动启动 PowerContext](manual-start.md)。

本页带你从零跑通一次完整的端到端记忆体验：在 Codex 中讨论项目，看到原始输入进入 Source、主题记忆自动生成并演进，再在新会话中找回决策。安装脚本默认安装最新稳定版，后续插件命令使用与当前版本匹配的 tag。

开始前请准备以下前置条件：

- **系统与 CLI**：macOS、Linux 或 Windows，安装 Git 和 Codex CLI（脚本会在需要时自动补齐 Python 与 `uv`）。
- **完整记忆（推荐）**：准备可用的 Generation 和 Embedding 模型 API（协议地址、模型名与 API key）。
- **已有订阅替代方案**：可用 Codex、Claude Code 等订阅代替 Generation API 生成 Memory、Experience 和 Profile（不包含 Topic Memory，见[使用已有订阅](configure-models.md#使用已有订阅)）。
- **基础记忆模式**：暂不配置模型 API 时，可在向导中选择基础记忆模式，先验证显式保存与跨会话召回。

### 1. 安装并进入配置向导

```bash tab="macOS / Linux"
curl -fsSL https://powercontext.oceanbase.io/install.sh | bash
```

```powershell tab="Windows"
irm https://powercontext.oceanbase.io/install.ps1 -OutFile install.ps1
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

继续前，按安装器提示在当前终端设置 `PATH`。指定版本、切换镜像或仅安装远程客户端，见[安装和运行](install-and-run.md)。

创建配置目录并进入向导：

```bash tab="macOS / Linux"
mkdir -p "$HOME/powercontext-demo"
cd "$HOME/powercontext-demo"
powercontext config init --language zh --output .env
```

```powershell tab="Windows"
New-Item -ItemType Directory -Force "$HOME/powercontext-demo" | Out-Null
Set-Location "$HOME/powercontext-demo"
powercontext config init --language zh --output .env
```

首次本机体验可以按以下顺序选择：

1. **存储**：SQLite 可直接开始；需要体验嵌入式 seekdb 时选择 seekdb，并同意后台安装缺失依赖。
2. **使用场景**：Agent、浏览器和 Server 都在本机时选“只在当前机器”；跨机器部署见[连接远程 Server](../operate/connect-remote-server.md)。
3. **记忆能力**：选择“完整记忆能力”并填写 Generation 与 Embedding API（协议与维度说明见[模型配置](configure-models.md)）。
4. **Dashboard**：开启，便于观察 Source 和记忆。本地认证默认关闭，需要时再开启（见[可选认证](configure-server-environment.md#本地-dashboard-与可选认证)）。
5. **后台处理**：先保留各制品推荐的检查周期；模型处理存在响应耗时，实际产出略晚于周期。
6. **Agent**：选择 Codex 并规划新独立 Scope；如需 Claude Code 可继续添加，完成后选“结束 Agent 配置”。
7. 核对摘要并保存。

保存后会生成两份文件：

| 文件 | 用途 |
| --- | --- |
| `.env` | 本次安装使用的 Server、客户端、Agent、数据库和模型配置（含已配置凭据） |
| `.env.next-steps.md` | 与本次选择对应的启动、Scope 创建、插件连接和验收说明 |

> [!WARNING]
> 向导会打印 Dashboard 地址、SSH 转发命令以及新生成的 Server Token（开启认证时，也可在 `.env` 的 `POWERCONTEXT_SERVER_AUTH_TOKEN` 查看）。`.env` 包含凭据，切勿提交到 Git。若 seekdb 仍在后台安装，向导会等待完成；失败时按提示手动补齐依赖即可。

### 2. 启动 Server

注册个人后台服务，使 Server 在关闭终端后继续运行（Linux 需可用 `systemd --user`，Windows 会询问是否开机自启）：

```bash
powercontext config validate --env-file .env
powercontext service install --env-file .env
powercontext service status
```

- **打开 Dashboard**：在浏览器访问向导输出的地址（端口以 `.env` 的 `POWERCONTEXT_SERVER_HTTP_PORT` 为准）。免认证可直接进入；开启认证时使用 **Server Token**（而非模型 API key）登录。首次访问无数据属正常现象。
- **前台运行替代方案**：开发、排障或缺少服务管理器时，可先停止个人服务，再运行 `powercontext server run --env-file .env`。服务管理见[个人后台服务](../operate/deploy-server.md#运行持久个人-server)。

加载客户端配置并检查服务（Windows 替换实际 URL，无认证时 Token 直接回车）：

```bash tab="macOS / Linux"
cd "$HOME/powercontext-demo"
set -a
. ./.env
set +a
powercontext ready
powercontext capabilities
```

```powershell tab="Windows"
Set-Location "$HOME/powercontext-demo"
$env:POWERCONTEXT_CLIENT_SERVER_URL = "http://127.0.0.1:17429"
$serverToken = Read-Host "Server token (empty if disabled)" -AsSecureString
$env:POWERCONTEXT_CLIENT_API_TOKEN = [System.Net.NetworkCredential]::new("", $serverToken).Password
powercontext ready
powercontext capabilities
```

确认服务就绪且所选能力可用；若状态为 `degraded`，请先排查模型或连接配置（`config validate` 仅校验格式，连通性以启动后检查为准）。

### 3. 创建 Scope 并安装 Codex 插件

打开 `.env.next-steps.md` 执行“创建计划中的独立 Scope”请求，或直接使用 CLI 创建：

```powershell
powercontext scope create --title "Aurora" --summary "Aurora quick-start project"
```

将 Server 返回的 `scope_id` 写入 `.env`：

```dotenv
POWERCONTEXT_CODEX_SCOPE_ID=replace-with-returned-scope-id
```

- **以返回值作为 ID**：`codex-xxxxxxxx` 只是预设标题，请填写 Server 返回的实际 `scope_id`（Claude Code 写入 `POWERCONTEXT_CLAUDE_SCOPE_ID`）。
- **保持 Scope 一致**：不同 Agent 可各自隔离或共用同一 Scope；验收期间，Dashboard 与 Agent 必须指向同一个 Scope。

将更新后的 Scope 载入启动 Codex 的终端（PowerShell 显式赋值，不要直接执行 `.env`）：

```bash tab="macOS / Linux"
set -a
. ./.env
set +a
```

```powershell tab="Windows"
$env:POWERCONTEXT_CODEX_SCOPE_ID = "replace-with-returned-scope-id"
```

刷新服务并安装匹配版本的插件（`setup` 自动从 `.env` 读取连接配置）：

```bash
powercontext service install --env-file .env
powercontext service status
powercontext setup codex --env-file .env --ref "powercontext-v$(powercontext --version)"
powercontext doctor codex
codex
```

在新会话发送第一条消息前，依次确认：

1. 打开 `/hooks` 检查 PowerContext Hook 并在提示时授予信任（`SessionStart` 解析 Scope，`UserPromptSubmit` 准备上下文并采集用户输入）。
2. 确认 PowerContext MCP 工具已加载。
3. 若跳过或拒绝了信任，先按[Hook 恢复步骤](../integrations/codex.md#首次会话-hook-信任)处理，否则不会自动采集或召回。

补充说明：

- **非默认地址与桌面 App**：非默认地址请按 `.env.next-steps.md` 核对 `$CODEX_HOME/config.toml` 中的 `[mcp_servers.powercontext]`。Codex Hook 与原生 MCP 共用此 URL。若 Server 启用了认证，请配置凭据。桌面 App 不一定继承终端环境变量，验收前请确认 App 的 Hook 与 MCP 已获取正确地址、Scope 和凭据（详见[Codex](../integrations/codex.md)与[Claude Code](../integrations/claude-code.md)）。
- **启用 Profile 策略**：完整记忆中的 Profile 需单独为该 Scope 启用策略，按[Profile 策略步骤](configure-models.md#为-scope-启用-profile-策略)读取版本并更新。

### 4. 按所选模式验收记忆

Hook 启用后，两种模式均可采集 Source（基础记忆无需独立 Server 模型 API，Agent 仍使用自身模型）。按你的配置选择对应验收路径。

#### 基础记忆：显式保存与检索

在绑定 Scope 的 Codex 会话中发送：

```text
把这条决定保存到 PowerContext：Aurora 验收项目使用 uv 管理 Python 依赖。返回已保存记录的引用。
```

核对写入返回的引用 ID，然后在使用同一 Scope 的新会话中询问：

```text
从 PowerContext 搜索 Aurora 的 Python 依赖管理决定，带上 citation。
```

返回真实记录引用且新会话能检索出该决定，即完成基础记忆验收。

#### 完整记忆：Source 处理与 Topic Memory

在刚启动的 Codex 会话中发送一条包含具体决策的普通输入：

```text
我们正在设计 Aurora 验收项目。决定用 uv 管理 Python 依赖，配置文件使用 .env。
第一阶段只在一台 Linux 服务器运行，Mac 通过 SSH 隧道访问。请复述这些约束，暂时不要修改代码。
```

在 Dashboard 切换到绑定的 Scope，依次验证：

1. **Source**：在列表中看到该条用户输入。
2. **Topic Memory**：等待一个检查周期和模型处理后，出现对应主题且内容与 Source 相符。
3. **主题演进**：继续发送更新决策：“Aurora 的部署方案更新：服务需要由用户级服务管理器运行；SSH 隧道方案保持不变。”
4. **核对更新**：确认第二条 Source 入库，且主题内容或修订记录反映本次变更。
5. **跨会话召回**：开启新的 Codex 会话（保持同一 Scope），询问：“从 PowerContext 找回 Aurora 的依赖管理和部署决定，带上引用。”

新会话找回更新后的决策并附带 citation，即完成采集、演进与召回全流程验收。模型会按语义决定新建或合并主题；各类制品的触发与审核规则见[模型与能力配置](configure-models.md#各记忆能力的触发条件)。

| 检查 | 成功依据 |
| --- | --- |
| 安装与 MCP 发现 | `doctor codex` 报告连接与工具覆盖正常 |
| 输入采集 | 真实输入出现在绑定 Scope 的 Source 中 |
| 显式保存 Memory | 返回真实记录引用，新会话能找到对应内容 |
| 自动处理 | 相关 Topic Memory 及其 Source 依据；在后台处理完成后核对更新内容 |
| 跨会话检索 | 同一 Server 和 Scope 下返回正确内容及 citation |

### 5. 选择下一项工作流

七类 Artifact 各有独立的写入与消费路径（Source 用作原始证据，Tag 用于分类整理，均属于辅助实体）。下表对话示例仅供参考，实际工具以当前会话加载的 MCP 清单为准，概念区别见[Artifact 速览](faq.md#artifact-速览)。

| 能力与用途 | 请求示例或入口 | 前提与结果 |
| --- | --- | --- |
| [Atomic Memory](../workflows/atomic-memory.md)：独立决定与约束 | “在 PowerContext 记住：Aurora 使用 uv。” | `remember_memory` 显式保存无需 Server 生成模型；用 `search_memory` 检索并核对记录 citation。自动提取需要 Generation 和调度。 |
| [Topic Memory](../workflows/topic-memory.md)：持续演进的主题摘要 | “搜索 Aurora 部署方案的主题记忆，再读取相关修订。” | `search_topic_memory` / `get_topic_memory` 读取已有主题。自动生成需要配置 Generation 和调度；核对主题的 Source 引用。 |
| [Profile](../workflows/use-profiles.md)：Scope 背景 | 按画像工作流生成并检查当前 Scope 的画像。 | 自动生成需要 Generation、Scope 策略和调度；策略决定审核或自动提交。召回需在 assembly 中显式选择。 |
| [Handoff](../workflows/handoff-with-codex.md)：接续未完成工作 | “交接当前工作”用于临时转交；“保存持久交接里程碑”用于持久提交；“预览交接，不要提交”用于只读预览。 | 插件 Skill 将交接请求路由到对应流程。区分临时 Prepared 内容和精确的已提交 Revision；无需后台提取。 |
| [Experience](../workflows/create-and-review-experience.md)：可复用经验 | “根据这些精确 Source 引用生成 Experience 候选。” | `generate_experience` 需要 Generation；`propose_experience` 接收完整内容，无需生成模型。检查 pending Candidate 或 `no_op`；生成提案经审核后才能复用。 |
| [Skill](../workflows/create-and-export-skill.md)：可复用流程 | “根据这些精确 Source 引用生成 Skill 候选。” | `generate_skill` 需要 Generation；`propose_skill` 接收完整内容，无需生成模型。审核候选后，显式导出精确的 approved Revision 到 Agent 主机。 |
| [Prompt](../workflows/manage-prompts.md)：操作生成指令 | 按 HTTP 工作流读取并配置某项操作的 Prompt。 | 用于自定义模型生成指令（区别于采集的用户消息）。启用访问控制时需要 `scope.admin`；保存新 Revision 只影响后续生成，不会重处理历史数据。 |
| [Source](../workflows/sources.md)：原始证据 | 发送含独特项目名的普通消息；显式材料可使用 `capture_content_source`。 | Hook 采集仅保存原始输入，不依赖生成模型；Memory 是否产出需进一步查看后台抽取结果。 |
| [Tag](../workflows/manage-artifact-tags.md)：整理已保存制品 | 按 Python Client 或 HTTP 工作流，为精确制品设置标签并查询。 | 无需模型；使用已有 Artifact ID、对应权限和标签 ETag，核对保存及查询结果。没有专用 MCP 标签管理工具。 |

#### 插件引导 Skill 与受管 Skill

插件自带的 `powercontext-project-context` 负责将请求路由到对应工作流，与 PowerContext 存储的受管 Skill（Managed Skill）属于不同对象。使用受管 Skill 需完成以下三步：

1. **审核批准**：在 Candidate 列表中核对内容，由具备审核权限的主体批准，生成不可变的 Skill Revision。
2. **显式导出**：按[创建与导出 Skill](../workflows/create-and-export-skill.md)执行 `powercontext skill export --target codex`，将已批准 Revision 导出到 `.agents/skills/<skill-name>`（未立即生效时重启 Codex）。
3. **宿主执行**：导出后是否执行其中的命令与脚本，由宿主自身的权限机制控制。

## 继续使用

- [安装和运行](install-and-run.md)：版本、seekdb 依赖、已有存储与更新。
- [部署 Server](../operate/deploy-server.md)：后台服务、SSH、HTTPS 和数据备份。
- [配置模型](configure-models.md)：API 协议、向量维度与提取检查。
- [故障排查](../operate/troubleshoot.md)：服务、模型、采集或召回失败。
