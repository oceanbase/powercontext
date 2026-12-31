---
title: 接入 Agent
description: 选择插件、MCP、Skills、Gateway、Agent Host 或 Python 框架接入。
---

# 接入 Agent

根据使用场景选择接入方式与对应的宿主或框架：

- **Plugins**：打包宿主所需的配置、工具、Hook 或 Skill。专用插件可自动接入宿主生命周期；通用 Agent Plugin 提供标准 MCP 配置和 Skill。
- **MCP**：通过 Server 的 `/mcp` 端点提供 Agent 工具。MCP 协议本身不提供自动 Prompt 采集、召回 Hook 或 Skill 安装能力。
- **Skills**：为 Agent 提供可发现的工作流指令。Skill 仅包含操作说明，不会启动 Server 或变更宿主工具权限；可在兼容宿主中使用[通用 Agent Plugin](agent-plugin.md)，或[导出受管理 Skill](../workflows/configure-agent-skill-targets.md)。
- **Gateway** 为兼容的模型流量提供上下文注入和可选的对话采集。宿主把模型请求发给独立运行的 Gateway；
  显式 Agent 工具仍通过 MCP 或插件提供。

## 通过 Gateway 接入模型流量

Gateway 在 `/gateway/v1/chat/completions` 和 `/gateway/v1/responses` 提供 OpenAI 兼容的 Chat Completions 和
Responses 接口，不提供 Anthropic Messages 接口。先阅读[安装 Gateway](../operate/install-gateway.md)，
再按 [Codex](codex.md#把提示词时上下文交给-gateway)、[DeepSeek Harness](dsh.md#把提示词时上下文交给-gateway)、
[Hermes](hermes.md#把提示词时上下文交给-gateway)、[Kimi Code](kimi-code.md#把提示词时上下文交给-gateway)、
[OpenClaw](openclaw.md#把提示词时上下文交给-gateway)、[OpenCode](opencode.md#把提示词时上下文交给-gateway)、
[Pi](pi.md#把提示词时上下文交给-gateway) 或 [ZCode](zcode.md#把提示词时上下文交给-gateway) 指南配置并确认限制。
下方的原生安装器清单不代表其中每个宿主都兼容 Gateway。

[Dify](dify.md#把提示词时上下文交给-gateway) 以及 Python 框架 [Deep Agents](deepagents.md#把提示词时上下文交给-gateway)、
[LangChain](langchain.md#把提示词时上下文交给-gateway)、[LangGraph](langgraph.md#把提示词时上下文交给-gateway)
和 [Pydantic AI](pydantic-ai.md#把提示词时上下文交给-gateway) 的指南分别说明了各自的 Gateway 配置和限制。

会话标识应在同一会话内保持稳定，并区分不同会话。Gateway 识别 `X-PowerContext-Conversation-ID` 和特定宿主的
原生会话请求头；有限的完整历史回退仅用于进程内上下文重放。详见[会话标识与注入设置](../operate/deploy-server.md#网关上下文注入)。
通过 `PC_GATEWAY_SEDIMENT=on` 开启完整轮次采集；独立部署的 Gateway 还需设置 `PC_GATEWAY_INJECTION=on` 才会注入召回上下文。

由 Gateway 负责提示词时召回和采集时，请按宿主指南关闭共存插件中的这两项功能；显式工具可以继续使用。
Gateway 的[请求 Scope](../operate/deploy-server.md#gateway-请求-scope) 与插件的 Scope 绑定分别配置，
两者需要使用同一份记忆时，应将它们对齐。

## Agent Hosts

原生 Agent 集成按 `official`（PowerContext 项目维护）和 `community`（社区贡献）标注。
`official` 不代表宿主厂商背书。

| Agent Host | 维护归属 | 接入方式 | 可用状态 |
| --- | --- | --- | --- |
| [Codex](codex.md) | `official` | Prompt Hook + MCP + Skill | `master_only` |
| [Antigravity](antigravity.md) | `community` | Lifecycle Hooks + MCP + Skill | `master_only` |
| [Claude Code](claude-code.md) | `community` | Prompt Hook + MCP + Skill | `master_only` |
| [DeepSeek Harness](dsh.md) | `community` | HTTP plugin + pc_* + /pc | `master_only` |
| [Hermes](hermes.md) | `community` | MemoryProvider + /pc | `master_only` |
| [Kimi Code](kimi-code.md) | `community` | Prompt Hook + MCP + Skill | `experimental` |
| [MiniMax Code](minimax.md) | `community` | 原生 MCP + Skill；显式保存 | `experimental` |
| [OpenClaw](openclaw.md) | `community` | Memory plugin + lifecycle hooks | `master_only` |
| [OpenCode](opencode.md) | `community` | HTTP plugin + pc_* | `master_only` |
| [Pi Coding Agent](pi.md) | `community` | Extension + pc_* + /pc | `master_only` |
| [WorkBuddy](workbuddy.md) | `community` | Prompt Hook + MCP + Skill | `master_only` |
| [ZCode](zcode.md) | `community` | Prompt Hook + MCP + Skill | `master_only` |

所有集成均连接到独立运行的 PowerContext Server。安装步骤、连接参数、鉴权配置和排查方法见上表对应的宿主文档。
实验性集成已有安装路径，具体限制见各自指南；实验性不等于不支持。
MiniMax Code 已有 PowerContext 原生插件，也可从其插件市场获取。插件不会自动采集全部对话；已测试的 CLI 版本和 MCP 连接要求见 MiniMax 指南。

远程连接方式见[连接远程 Server](../operate/connect-remote-server.md)。PowerContext 客户端默认允许环回 HTTP，访问非环回 HTTP 端点需要显式配置允许规则；宿主自身的 MCP 安全策略独立生效。

如需一次性选择并配置多个宿主，可运行交互式初始化命令：

```bash
powercontext setup
```

也可以直接指定宿主名称（例如 `powercontext setup codex dsh`），一次性完成多个 Agent 的安装、配置与诊断；安装版本与当前 Server 的 ref 保持一致。

更新已有连接参数时运行 `powercontext config agent codex dsh`，该命令只更新连接配置，不会重新安装或启用插件。

上表列出有 PowerContext 原生安装器的宿主。其他兼容宿主可使用[通用 Agent Plugin](agent-plugin.md)，包括文档中的 VS Code 加载方式，或连接 Server 的 `/mcp` 端点。这些路径没有 `powercontext setup <host>` 命令，也不代表会自动采集对话。本机没有检测到 CLI，不能据此判断宿主不受支持。

外部社区接入可参考 [Magpie 插件实践](https://powercontext.oceanbase.io/zh/blog/magpie-gateway-powercontext-memory/)。它的版本和验证范围与上面的原生集成分别说明。

## 实验性 MCP 接入

[Alma](alma.md) 通过通用 Agent Plugin 加载 MCP 和 Skill，通过原生钩子在固定、按线程或按项目绑定的 Scope 中自动召回，并可按需将用户消息和助手回复采集为 Source。

[Cindy](cindy.md) 插件提供统一 Scope 的 Ghost 召回工具、可选自动召回与原始 Prompt 采集，并通过独立原生 MCP 连接访问完整 Server 工具目录。该集成无需安装 DSH，当前处于实验评估阶段。

## 自动 prompt 隐私策略

以下 Prompt 适配器默认开启自动捕获。升级插件时会保留既有捕获开关配置；本策略在捕获前执行凭据检查，不改变默认开关状态：

| 宿主 | 自动输入边界 | 关闭捕获 |
| --- | --- | --- |
| Antigravity | `PreInvocation` 的 `lastUserInput` 文本（含 `<USER_REQUEST>` 时解包；匹配 `<ADDITIONAL_METADATA>` 中按序对应的 `@[Quote]` `[Text Block]` 条目并还原为有长度上限的 Markdown 引用块，排除其他元数据，失配或转录缺失/截断时沿用原文） | `POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS=false` 或 setup `--no-capture-prompts` |
| Claude Code | `UserPromptSubmit` 文本 | `POWERCONTEXT_CLAUDE_CAPTURE_PROMPTS=false` 或 setup `--no-capture-prompts` |
| Codex | `UserPromptSubmit` 文本 | `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false` |
| DSH | 每轮模型调用前消息中的用户文本 | `POWERCONTEXT_DSH_CAPTURE_PROMPTS=false` |
| WorkBuddy | 宿主提交的拼接 prompt 文本 | `POWERCONTEXT_WORKBUDDY_CAPTURE_PROMPTS=false` |
| OpenCode | 用户文本部分，排除 synthetic 部分 | `POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false` |
| Pi | `before_agent_start` prompt | `POWERCONTEXT_PI_CAPTURE_PROMPTS=false` |
| OpenClaw | `agent_end` 和 `before_compaction` 时的最新用户文本 | 插件配置 `autoCapture=false` |
| ZCode | `UserPromptSubmit` 文本 | `POWERCONTEXT_ZCODE_CAPTURE_PROMPTS=false` |
| Kimi Code（实验性） | `UserPromptSubmit` 中的文本部分 | setup `--no-capture-prompts` |

进程内 Python 适配器在自动路径上采用相同的凭据识别与处理规则，并各自保留默认捕获策略：

| 适配器 | 自动输入边界 | 受检查的自动捕获 | 捕获默认值 |
| --- | --- | --- | --- |
| Hermes | `prefetch` 的 query | 完成轮次的 Source | 开启；`POWERCONTEXT_HERMES_CAPTURE_TURNS=false` 关闭 |
| LangChain | 最新一条用户消息 | 完成轮次的 Source | 关闭；`PowerContextMiddleware(auto_capture=True)` 开启 |
| Deep Agents | 主 agent 和每个 subagent 每次模型调用的最新一条用户消息 | 主 agent 完成轮次的 Source | 关闭；`create_powercontext_deep_agent(auto_capture=True)` 开启 |
| LangGraph | 最新一条用户消息 | 无；LangGraph 只通过显式工具写入 | 不适用 |
| Pydantic AI | 最新的文本 User Prompt | `user_prompt` 事件 | 关闭；`POWERCONTEXT_PYDANTIC_AI_CAPTURE_EVENTS=true` 开启 |

命中凭据规则时，各框架适配器的自动捕获行为如下：

- **Hermes、LangChain、Deep Agents**：用户文本或助手回复任一侧命中凭据时，跳过整轮完成对话的 Source 采集。
- **Pydantic AI**：跳过 `user_prompt` 事件；模型响应和工具事件仍按键名与已知凭据值脱敏。
- **Hermes 压缩前捕获**：替换每条消息中的凭据并保留其余文本，确保必要 checkpoint 正常写入。
- **已知凭据与日志**：已知凭据包括适配器配置的 token 和 Hermes 的 Authorization 值。跳过捕获时，debug 日志仅记录 `sensitive_content`（完成轮次会标注用户侧或助手侧），不记录原文。

### 凭据识别规则

自动捕获和自动查询前，检测器会识别以下敏感模式：

- **常见凭据赋值**：API/access key、token、AWS 风格的 access key ID、client/private key、secret、password、passphrase、authorization、cookie。
- **标准凭据格式**：长度不少于 8 个字符的 Bearer token、常见云厂商及 Stripe/GitHub/Slack token 格式。
- **私钥与已知凭据**：私钥块（含未闭合情形），以及当前配置 Server 凭据的精确匹配。

检测器采用保守匹配策略以减少误报，会跳过明显占位示例（如 `password=example`）和普通词组（如 `token budgets`）。

> [!WARNING]
> 经过混淆或缺乏可识别标记的秘密仍可能漏检，请勿在 prompt 中直接传入敏感信息。

<details>
<summary>展开查看赋值匹配与请求头细节</summary>

- **键名格式**：键名须以凭据关键词结尾，前面可带任意前缀，如环境变量（`OPENAI_API_KEY=…`、`DATABASE_PASSWORD=…`）、请求头（`X-Api-Key: …`）、命令行参数（`--password=…`）或驼峰字段（`dbPassword: …`）。键名两侧的 Markdown 强调或行内代码标记（如 `**Password:** …`、`- **OPENAI_API_KEY**: …`、`` `DB_PASSWORD`: … ``）会一并识别。关键词后带有其他字符的字段名（如 `max_tokens`、`num_tokens`、`password_min_length`）、单数形式 `max_token=1024` 以及常见分词器特殊 token（`bos_token`、`eos_token`、`pad_token`、`unk_token`、`sep_token`、`cls_token`、`mask_token`）视为配置项，直接跳过。
- **赋值与占位符**：值从分隔符所在行开始（允许水平空白，含不换行空格和全角空格），也支持 YAML 风格的下一行缩进起始。空值（如 `OPENAI_API_KEY=`）、不带引号的布尔或空字面量（`true`、`false`、`yes`、`no`、`on`、`off`、`null`、`none`）以及未展开占位符（`${NAME}` 或 `${{ expression }}`，可带引号）均视为配置项。请求头值在字面量或占位符后即结束且无缩进续行时同样视为配置项；`Cookie: on; session=…`、`Cookie: ${THEME} session=…`、带默认值的 `${DB_PASSWORD:-…}` 和裸 `$value` 仍会按凭据识别。赋值中的 `Bearer` 或 `Basic` 前缀会连同后续凭据一并移除。
- **Authorization 与 Cookie 请求头**：`Proxy-Authorization`、`Set-Cookie`、`X-Forwarded-Authorization` 等带连字符前缀的名称，以及 CGI 风格的 `HTTP_COOKIE`，会优先匹配整段 header 值（含鉴权方案、Cookie 属性与折行续接内容），再匹配普通赋值，同时清除同一 header 行内的附带说明文字。其他带前缀名称（如 `sessionCookie: …` 或 `--cookie=…`）按普通赋值处理，替换至首个空白、`,` 或 `;` 为止，整条输入同样跳过捕获。

</details>

### 跳过捕获与查询脱敏行为

- **自动捕获**：识别到凭据时整条跳过，既不改写 Source 正文，也不沿用原事件 ID 生成回执。未触发跳过的事件保留宿主原有的文本规范化与重试语义。本地诊断仅报告有限枚举原因 `sensitive_content`（Kimi 为 `sensitive`），不输出原文；Pi 可将诊断开关设为 `off` 关闭输出。
- **自动只读准备**：与捕获路径相互独立。即使关闭捕获，构建有界召回查询前仍会将识别出的片段替换为 `[REDACTED]`，再正常检索并返回历史上下文。此替换仅作用于自动查询，不修改已存储的证据或显式工具调用；连接 Server 所需的鉴权请求头照常发送。

> [!NOTE]
> 如需确保任何 prompt 都不离开宿主，请同时关闭自动捕获与宿主的自动准备 Hook 或扩展。仅关闭自动捕获时，自动只读召回仍会发送已脱敏的查询；同时请配置可信端点并妥善管理运维访问权限，本策略仅覆盖自动 prompt 路径，不扫描历史存量 Source 或显式工具写入。

## 工作流平台

[Dify](dify.md) 提供实验性的 HTTP 工具插件。按其平台指南安装，不使用 `powercontext setup <host>`。

## Python Agent 框架

以下适配器均为 `community` 维护，直接安装到 Python 应用环境中运行，无需执行 `powercontext setup <host>`：

| 框架 | 接入方式 | 当前发布状态 |
| --- | --- | --- |
| [Pydantic AI](pydantic-ai.md) | Toolset：Memory 读写和上下文 | `experimental` |
| [LangChain](langchain.md) | Middleware：上下文和可选 Source 采集 | `master_only` |
| [Deep Agents](deepagents.md) | 轻量适配层：为主 agent 与 subagent 增加召回 | `master_only` |
| [LangGraph](langgraph.md) | Recall hook 和 Memory 工具 | `master_only` |

## 评测集成

[Bub 集成](evaluation.md)专门用于基准评测，不计入 Agent Host 或 Python Agent 框架支持列表。

## 能力与发布状态

[集成能力矩阵](capabilities.md)由仓库内的 `integrations/capabilities.toml` 自动生成，汇总了所有集成的发布状态、支持 Profile、压缩前生命周期与声明能力：

- `released`：随带 tag 的正式版本发布。
- `master_only`：实现已合并到 `master` 分支，尚未打包发布。
- `experimental`：处于实验评估阶段，接口与行为可能随时调整。

Server 与集成插件应使用同一发布 tag 或 commit 版本。各平台运行要求见[安装与运行](../get-started/install-and-run.md)；Windows 平台整体处于实验性支持阶段，部分宿主和可选后端仅支持 macOS 与 Linux。
