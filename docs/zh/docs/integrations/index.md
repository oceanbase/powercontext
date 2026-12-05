---
title: 接入 Agent
description: 选择插件、MCP、Skills、Gateway、Agent Host 或 Python 框架接入。
---

# 接入 Agent

先选择接入方式，再选择宿主或框架：

- **Plugins** 将宿主需要的配置、工具、Hook 或 Skill 打包。专用插件可接入宿主生命周期；通用 Agent Plugin 提供 MCP 配置和 Skill。
- **MCP** 在 Server 的 `/mcp` 暴露 Agent 工具。MCP 本身不提供自动 Prompt 采集、召回 Hook 或 Skill 安装。
- **Skills** 提供 Agent 可发现的工作指令。安装 Skill 不等于启动 Server，也不会增加宿主工具权限。
  在兼容宿主中使用[通用 Agent Plugin](agent-plugin.md)，或[导出受管理 Skill](../workflows/configure-agent-skill-targets.md)。
- **Gateway** 为兼容的模型流量提供上下文注入和可选的对话采集。宿主把模型请求发给独立运行的 Gateway；
  显式 Agent 工具仍通过 MCP 或插件提供。

## 通过 Gateway 接入模型流量

Gateway 在 `/gateway/v1/chat/completions` 和 `/gateway/v1/responses` 提供 OpenAI 兼容的 Chat Completions 和
Responses 接口，不提供 Anthropic Messages 接口。先阅读[安装 Gateway](../operate/install-gateway.md)，
再按 [Codex](codex.md#把提示词时上下文交给-gateway)、[DeepSeek Harness](dsh.md#把提示词时上下文交给-gateway)、
[Hermes](hermes.md#把提示词时上下文交给-gateway)、[OpenClaw](openclaw.md#把提示词时上下文交给-gateway)、
[OpenCode](opencode.md#把提示词时上下文交给-gateway) 或 [Pi](pi.md#把提示词时上下文交给-gateway) 指南配置并确认限制。
下方的原生安装器清单不代表其中每个宿主都兼容 Gateway。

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

所有集成都连接独立运行的 Server。安装、连接设置、认证和诊断步骤见上表中的各 Agent 文档。
实验性集成已有安装路径，具体限制见各自指南；实验性不等于不支持。
MiniMax Code 已有 PowerContext 原生插件，也可从其插件市场获取。插件不会自动采集全部对话；已测试的 CLI 版本和 MCP 连接要求见 MiniMax 指南。

远程地址配置见[连接远程 Server](../operate/connect-remote-server.md)：PowerContext 客户端默认允许环回 HTTP，
非环回 HTTP 需要显式同意；宿主原生 MCP 策略独立生效。

需要交互选择多个宿主时，可运行：

```bash
powercontext setup
```

使用与 Server 相同的 ref。`powercontext setup codex dsh` 会安装、配置并诊断两个 Agent。更新已安装连接时使用 `powercontext config agent codex dsh`，不会重新安装或启用插件；原生要求见各 Agent 文档。

上表列出有 PowerContext 原生安装器的宿主。其他兼容宿主可使用[通用 Agent Plugin](agent-plugin.md)，包括文档中的 VS Code 加载方式，或连接 Server 的 `/mcp` 端点。这些路径没有 `powercontext setup <host>` 命令，也不代表会自动采集对话。本机没有检测到 CLI，不能据此判断宿主不受支持。

外部社区接入可参考 [Magpie 插件实践](https://powercontext.oceanbase.io/zh/blog/magpie-gateway-powercontext-memory/)。它的版本和验证范围与上面的原生集成分别说明。

## 实验性 MCP 接入

[Cindy](cindy.md)提供统一 Scope 的 Ghost 召回工具，以及可选的自动召回和原始 Prompt 采集，
通过独立原生 MCP 连接访问完整 Server 工具目录。用户无需安装 DSH，目前仍用于评估，不计入已验证 Agent Host 列表。

## 自动 prompt 隐私策略

以下 prompt 适配器默认开启捕获。更新插件时保留已有捕获偏好；本策略增加凭据检查，不改变捕获默认值。

| 宿主 | 自动输入边界 | 关闭捕获 |
| --- | --- | --- |
| Antigravity | `PreInvocation` 的 `lastUserInput` 文本（含 `<USER_REQUEST>` 时解包） | `POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS=false` 或 setup `--no-capture-prompts` |
| Claude Code | `UserPromptSubmit` 文本 | `POWERCONTEXT_CLAUDE_CAPTURE_PROMPTS=false` 或 setup `--no-capture-prompts` |
| Codex | `UserPromptSubmit` 文本 | `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false` |
| DSH | 每轮模型调用前消息中的用户文本 | `POWERCONTEXT_DSH_CAPTURE_PROMPTS=false` |
| WorkBuddy | 宿主提交的拼接 prompt 文本 | `POWERCONTEXT_WORKBUDDY_CAPTURE_PROMPTS=false` |
| OpenCode | 用户文本部分，排除 synthetic 部分 | `POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false` |
| Pi | `before_agent_start` prompt | `POWERCONTEXT_PI_CAPTURE_PROMPTS=false` |
| OpenClaw | `agent_end` 和 `before_compaction` 时的最新用户文本 | 插件配置 `autoCapture=false` |
| ZCode | `UserPromptSubmit` 文本 | `POWERCONTEXT_ZCODE_CAPTURE_PROMPTS=false` |
| Kimi Code（实验性） | `UserPromptSubmit` 中的文本部分 | setup `--no-capture-prompts` |

进程内 Python 适配器在自动路径上使用同样的识别和处理方式，不改变各自的捕获默认值：

| 适配器 | 自动输入边界 | 受检查的自动捕获 | 捕获默认值 |
| --- | --- | --- | --- |
| Hermes | `prefetch` 的 query | 完成轮次的 Source | 开启；`POWERCONTEXT_HERMES_CAPTURE_TURNS=false` 关闭 |
| LangChain | 最新的人类消息 | 完成轮次的 Source | 关闭；`PowerContextMiddleware(auto_capture=True)` 开启 |
| Deep Agents | 主 agent 和每个 subagent 每次模型调用的最新人类消息 | 主 agent 完成轮次的 Source | 关闭；`create_powercontext_deep_agent(auto_capture=True)` 开启 |
| LangGraph | 最新的人类消息 | 无；LangGraph 只通过显式工具写入 | 不适用 |
| Pydantic AI | 最新的文本 User Prompt | `user_prompt` 事件 | 关闭；`POWERCONTEXT_PYDANTIC_AI_CAPTURE_EVENTS=true` 开启 |

用户文本或助手回复中识别到凭据时，整轮跳过完成轮次捕获（Hermes、LangChain、Deep Agents），因为轮次 Source 同时保存两者；
User Prompt 中识别到凭据时跳过 `user_prompt` 事件（Pydantic AI）。Pydantic AI 的模型响应和工具事件继续按键名和
已知凭据值脱敏。Hermes 的压缩前捕获替换每条消息中识别到的凭据并保留该消息，
所以凭据不会导致必需 checkpoint 失败。当前 Server 凭据指适配器配置的 token，或 Hermes 的
Authorization 值。跳过时在 debug 日志中记录原因 `sensitive_content`，不包含被拒绝的文本；完成轮次的跳过还注明
凭据所在的一侧（用户或助手）。

自动捕获前，适配器识别常见凭据赋值（API/access key 和 token、AWS 风格的 access key ID、client/private key、
secret、password、passphrase、authorization、cookie）、至少八个 token 字符的 Bearer 值、常见服务商/Stripe/
GitHub/Slack token 形状、包含未闭合情况的私钥块，以及当前 Server 凭据在输入中的精确出现。这是尽力识别：
未知格式、混淆或没有可识别标记的秘密仍可能通过。保守匹配也会跳过 `password=example` 之类示例；
“token budgets”这样的普通词语不属于赋值。共享合成用例位于 `tests/fixtures/automatic_prompt_privacy.json`，
它定义已测试示例，不能证明任意凭据都能被识别。

赋值的键名必须以凭据标记结尾，前面可以带任意前缀，例如环境变量（`OPENAI_API_KEY=…`、
`DATABASE_PASSWORD=…`）、请求头名（`X-Api-Key: …`）、命令行选项（`--password=…`）和驼峰字段
（`dbPassword: …`）。键名两侧的 Markdown 强调或代码标记也算作键名的一部分，例如 `**Password:** …`、
`- **OPENAI_API_KEY**: …` 和 `` `DB_PASSWORD`: … ``。标记之后还有字符的键名不属于赋值，例如 `max_tokens`、
`num_tokens` 和 `password_min_length`；但单数形式的 `max_token=1024` 会被保守跳过。分词器的特殊 token
（`bos_token`、`eos_token`、`pad_token`、`unk_token`、`sep_token`、`cls_token` 和 `mask_token`）是配置项，
不是凭据。

值从分隔符所在行开始，前面可以有任意水平空白（包括不换行空格和全角空格）；如果下一行有缩进（如 YAML），也可以从下一行开始。
空值不属于赋值，例如 `.env` 模板里的 `OPENAI_API_KEY=`。以下值视为配置项而不是凭据：不带引号的布尔或空值
（`true`、`false`、`yes`、`no`、`on`、`off`、`null` 或 `none`），例如 `reset_password=true` 或 `use_cookie=True`；
以及尚未展开的占位符 `${NAME}` 或 `${{ expression }}`（可带引号），常见于 CI 和 Compose 文件。请求头的值只有在
这类字面量或占位符之后（可带收尾标点）该行结束、且下一行不是缩进的续接行时才视为配置项，所以
`Cookie: on; session=…`、`Cookie: ${THEME} session=…` 以及后面跟着缩进行的配置项仍会按 header 识别。带字面默认值的占位符
（如 `${DB_PASSWORD:-…}`）和裸 `$value` 仍会被识别。赋值里的 `Bearer` 或 `Basic` 鉴权方案词会和后面的值一起
移除。

Authorization 和 Cookie 请求头，包括 Proxy-Authorization、Set-Cookie、X-Forwarded-Authorization 这类用连字符
连接前缀的名称，以及 CGI 形式的 `HTTP_COOKIE`，会先匹配完整的 header 值，包含鉴权方案、Cookie 属性和折行
续接内容，再匹配普通赋值。这种保守处理也会从自动查询中移除同一 header 行的其他说明文字。其他带前缀的名称，
例如 `sessionCookie: …` 或 `--cookie=…`，按普通赋值处理：只替换到第一个空白、`,` 或 `;` 为止的值，但整条输入
仍会跳过捕获。

识别到凭据时整条跳过捕获，不会修改 Source 正文后继续沿用原事件身份或回执。接受的事件保留既有宿主文本
规范化和身份语义，不同事件与重试继续遵守各自宿主契约。本地诊断或已配置的观测只报告有界原因
`sensitive_content`（Kimi 为 `sensitive`），不包含拒绝的文本。Pi 通过配置的诊断输出报告，`off` 表示关闭输出。

自动只读准备与捕获独立：构建有界查询前，识别到的片段会替换为 `[REDACTED]`，关闭捕获时也如此。查询可能
因此降低针对性，但仍可返回并交付有效历史上下文。变化仅作用于自动查询，不改写存储证据或显式工具调用。
鉴权请求头仍按连接要求，将配置的凭据发送给所选 Server。

如果 prompt 不允许离开宿主，需要同时关闭自动捕获和宿主的自动准备 hook/extension。仅关闭捕获仍允许只读
请求，检测器也不是保密保证。不要在 prompt 中放秘密，应配置可信端点并审查运维访问权限。本策略不扫描
存量 Source、不改写不可变 revision、不防御 prompt injection，也不在 Server 上对全部显式 Source 写入分类。

## 工作流平台

[Dify](dify.md) 提供实验性的 HTTP 工具插件。按其平台指南安装，不使用 `powercontext setup <host>`。

## Python Agent 框架

这些适配器均为 `community`，安装到应用环境中，不使用 `powercontext setup <host>`：

| 框架 | 接入方式 | 当前发布状态 |
| --- | --- | --- |
| [Pydantic AI](pydantic-ai.md) | Toolset：Memory 读写和上下文 | `experimental` |
| [LangChain](langchain.md) | Middleware：上下文和可选 Source 采集 | `master_only` |
| [Deep Agents](deepagents.md) | 薄适配层：为主 agent 与 subagent 增加召回 | `master_only` |
| [LangGraph](langgraph.md) | Recall hook 和 Memory 工具 | `master_only` |

## 评测集成

[Bub 仅用于评测](evaluation.md)，不计入 Agent Host 或 Python Agent 框架支持列表。

## 能力与发布状态

[能力矩阵](capabilities.md)由 `integrations/capabilities.toml` 生成。
可用状态和已测试版本见能力矩阵及各集成指南。
`released` 表示可从指定发布 tag 获取，`master_only` 表示当前实现尚未发布，`experimental` 不承诺稳定性。
这些标签与维护归属、Minimal / Recommended / Full 能力等级分别表达不同信息。

Server 和集成使用相同的发布 tag 或 commit。平台要求见[安装与运行](../get-started/install-and-run.md)：
Windows 支持为 `experimental`，这不表示所有宿主和可选后端都支持 Windows。
