---
title: OpenCode
description: 安装 PowerContext OpenCode 插件，配置自动召回、提示词采集和 Server 认证。
status: community
---

# OpenCode

`community`

## 安装或刷新插件

插件要求 OpenCode 1.18.21 或更新的 1.x 版本，或 OpenCode 2.4.1 或更新的 2.x 版本。
插件应与 PowerContext Server、CLI 使用同一 Git ref：

```bash
powercontext setup opencode
```

该命令会全局注册原生插件，并把属于 PowerContext 的 `powercontext-project-context` Skill 安装到 OpenCode 配置目录。
如果同名 Skill 不是 PowerContext 安装的，命令会停止并保留原文件。

setup 按已安装的 OpenCode 写入它加载的布局。OpenCode 1 下，
它把服务端插件写入 `plugins/powercontext-opencode.js`，并把 TUI 插件加入 `tui.json`。
OpenCode 2 下，它把两部分复制到 `plugins/powercontext-opencode/`，并删除 OpenCode 1 的布局。
如果同名目录不是 setup 创建的，命令会停止并保留原目录；你在 setup 创建的目录中添加的文件，setup 和移除都会保留。
它还会移除 OpenCode 2 首次启动时从 `tui.json` 复制到 `cli.json` 的 PowerContext 条目。
把 OpenCode 从 1.x 升级到 2.x 后，请重新运行 setup。
已运行的 OpenCode 2 后台服务会在 setup 改动插件后自动加载、重新加载或卸载它，无需重启。

本地 checkout 同样可以使用：

```bash
powercontext setup opencode --source .
```

启动 Server，再打开新的 OpenCode 会话：

```bash
powercontext server run
opencode
```

## 理解插件行为

每个正常用户回合，插件通过 `POST /v1/context/prepare` 获取一个有界上下文，同时通过
`POST /v1/sources/content` 独立采集符合条件的提示词。召回内容会标记为不可信历史，并在模型分发前临时
注入，不会写入 OpenCode 会话记录。OpenCode 的模型流量经过 gateway 时，请关闭提示词时召回，由 gateway 准备上下文，
见[把提示词时上下文交给 gateway](#把提示词时上下文交给-gateway)。

具名 `pc_*` 工具提供精选的 Memory、Handoff、Experience、Skill 和只读 Candidate 操作。持久化变更前
OpenCode 会要求确认；Candidate 的批准和拒绝仍由用户通过 CLI 显式执行。

插件每轮都会向 OpenCode 提供指引，在任务实际完成或明确中断时调用 `pc_task_outcome`。中间回合、`Stop` 和会话结束本身都不足以触发记录。记录操作使用当前 Scope 和 `record_task_outcome` 权限模式。

这项确认对应 OpenCode 的 `powercontext` 权限，插件将它设为 `ask`。在 OpenCode 1 中，你配置的匹配规则优先，
例如 `permission` 或某个 agent 的 `permission` 中的 `"*": "allow"`。每次请求以操作名作为模式，因此
`"permission": {"powercontext": {"remember_memory": "allow"}}` 会让保存 Memory 时不再询问，其他写入仍会询问。

OpenCode 2 把权限读作有序的 `permissions` 列表，最后一条匹配的规则生效。
插件在每个 agent 的基础规则之后加入 `{"action": "powercontext", "resource": "*", "effect": "ask"}`，
因此你配置的规则仍决定它匹配的操作。每次请求以操作名作为 resource，因此
`"permissions": [{"action": "powercontext", "resource": "remember_memory", "effect": "allow"}]`
会让保存 Memory 时不再询问，其他写入仍会询问。

选择 “Allow always” 只批准当前这一次调用。
OpenCode 2 的终端界面对这些请求只提供 “Allow once” 和 “Reject”。

在 OpenCode 1 的 `opencode run` 中，OpenCode 会拒绝每个权限请求并结束当前回合，
因此非交互运行会停在第一次 PowerContext 写入。
请为这类运行允许它需要的操作，例如 `"permission": {"powercontext": "allow"}`，而不是批准这次运行的所有权限。

## 配置连接

启动 OpenCode 前设置环境变量：

```bash
export POWERCONTEXT_OPENCODE_BASE_URL=http://127.0.0.1:8000
export POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=true
opencode
```

OpenCode 2 在后台服务中运行插件的服务端部分，在终端客户端中运行 TUI 部分。
TUI 部分从启动 `opencode` 的 shell 读取这些变量。服务端部分从后台服务读取，
而后台服务保留它启动时的环境。请同时为服务保存每个变量，然后停止服务，
让 OpenCode 用保存的变量重新启动它：

```bash
opencode service set env POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS true
opencode service stop
```

每个 OpenCode session 按显式的 `POWERCONTEXT_OPENCODE_SCOPE_ID`、持久 Session binding、workspace binding、
Server 默认 Scope 的顺序解析。解析结果会固定到 Session，resume 时继续使用同一边界。显式变量只能指向一个
已存在且由 Server 管理的 Scope。在没有自己 workspace binding 的 linked Git worktree 中，
解析会使用主 checkout 中同一目录的绑定，所以 checkout 的绑定也覆盖它的 linked worktree。这个回退来自 Git 报告的真实路径，
因此只有 checkout 的绑定建立时所用路径不含符号链接，才能匹配。

Server 启用 Bearer 鉴权时，在运行 setup 时提供其 token：
把完整请求头写入 `POWERCONTEXT_OPENCODE_AUTHORIZATION`，或把 token 写入 `POWERCONTEXT_CLIENT_API_TOKEN`。

```bash
export POWERCONTEXT_OPENCODE_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup opencode
```

setup 会把凭据与它配置的 Server URL 绑定，
保存到 `$OPENCODE_CONFIG_DIR/powercontext/credentials.json`（默认为 `~/.config/opencode/powercontext/credentials.json`）。
插件把它发送给该 Server，因此启动 OpenCode 时无需导出鉴权变量。插件的 Server URL 与保存时不同、文件格式错误，
或 POSIX 权限允许组用户或其他用户访问时，插件会忽略已保存的凭据，不发送 Authorization 请求头。
启动 OpenCode 的环境中如有完整的 `POWERCONTEXT_OPENCODE_AUTHORIZATION` 请求头，它会覆盖已保存的凭据，但不会修改它。
不带 token 重新运行 setup 会保留已保存的凭据；提供新 token 则替换它。

不要把凭据写入 URL。环回地址默认允许明文 HTTP；非环回地址使用 HTTPS，或显式设置 `POWERCONTEXT_OPENCODE_ALLOW_INSECURE_HTTP=true`，
HTTPS 证书校验仍然启用。安装与持久化同意见[连接远程 Server](../operate/connect-remote-server.md)。
不应采集当前提示词时，设置 `POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false`。
`POWERCONTEXT_OPENCODE_PROMPT_RECALL` 默认为 `true`；设为 `false` 后，插件不再为每个提示词准备和注入上下文。
关闭召回后，插件也不提供 `pc_prepare_context` 工具；显式检索仍可使用 `pc_search`。

## 把提示词时上下文交给 gateway

本节只在 OpenCode 1 上验证过。OpenCode 2 的 provider 配置方式不同，
它的模型请求尚未与 gateway 一起检查。

OpenCode 的模型请求经过 PowerContext gateway 时，gateway 为每一轮准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on`
后，gateway 也会采集这一轮。启动 OpenCode 前，关闭插件的提示词时召回和提示词采集，并指定 gateway provider：

```bash
export POWERCONTEXT_OPENCODE_PROMPT_RECALL=false
export POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false
export POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER=powercontext-gateway
opencode
```

在 OpenCode 2 中，插件的服务端部分只从后台服务读取这些变量。
请用 `opencode service set env` 保存它们并停止服务，见[配置连接](#配置连接)。

关闭召回后，插件不发送准备请求，不向用户消息添加上下文，也不提供 `pc_prepare_context` 工具。
`POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS` 为
`true` 时插件仍会采集提示词；两项都关闭时，插件不再为提示词发送任何请求。Session Scope、其他 `pc_*` 工具和 TUI
照常工作。OpenCode 直接调用模型时，gateway 不承载这些流量，请保留默认值。

你可以继续已有的 OpenCode 会话。OpenCode 会丢弃提示词时召回添加到用户消息中的上下文，并将
`pc_prepare_context` 工具结果保存在会话历史中。当重发的工具结果包含完整的 PowerContext prepared-context 块时，
gateway 会将该结果的文本替换为 `PowerContext plugin prepared context omitted by the gateway.`，并保留工具调用 ID。
请求和响应仍会经过 Core 的常规检查。

关闭召回后，提示词时上下文只来自 gateway。
`POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER` 指定指向 gateway 的 OpenCode provider，取值为它在 OpenCode 配置 `provider`（OpenCode 2 中为 `providers`）下的键名。
关闭召回时，插件会把 Session 的 Scope（即 `pc_*` 工具使用的 Scope）作为 `X-PowerContext-Scope-ID`，
发送到这个 provider 的每个模型请求上。
gateway 随后在这个 Scope 而不是 `PC_GATEWAY_DEFAULT_SCOPE` 中准备、检查和采集每一轮。
发给其他 provider 的请求不带 Scope 请求头，因此只应填写指向 gateway 的 provider：
关闭召回时，误填的 provider 会在这个请求头中收到 Session 的 Scope ID。
Session 始终使用它最初解析的 Scope，因此它的所有请求都选择同一个 Scope，
恢复会话后也是如此。
即使召回和采集都已关闭，插件需要 Scope 而没有缓存结果时（例如重启后或解析失败后），也会解析 Scope。
在 OpenCode 1 中，每当 OpenCode 报告 Session 已创建或已更新时，插件还会解析 Scope，这在一轮中可能发生多次。
每次解析都发送 `POST /v1/scope-bindings/resolve`；未设置 `POWERCONTEXT_OPENCODE_SCOPE_ID` 时，
还会用 `PUT /v1/scope-bindings` 把结果写为 Session binding。
Session binding 优先于 workspace binding，因此之后的每次解析都返回第一次解析的 Scope。
未设置这个变量，或插件无法解析 Session 的 Scope 时，请求不带 Scope 请求头，
gateway 使用 `PC_GATEWAY_DEFAULT_SCOPE`；未设置这个变量时，请把这个默认值设为插件解析的 Scope。
插件会自行设置这个请求头，因此不要再在 provider 配置中添加它。
如果 Scope 的 ID 无法放入这个请求头（早期版本的 Scope 可能有这样的 ID），请求同样不带 Scope 请求头：
gateway 使用默认 Scope；在 OpenCode 1 中，插件在每个 Session 中记录一次警告，OpenCode 2 不向插件提供日志 API。
请求头的规则见 [Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。

Core 启用鉴权时，把 `PC_GATEWAY_CORE_TOKEN` 设为经过认证的服务身份。
请在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应的 Server 资源上授予它 `server.observer`；
启用采集时，还要在 `PC_GATEWAY_DEFAULT_SCOPE` 以及插件发送的每个 Session Scope 上授予 `scope.contributor`（包含 `scope.read`），
否则 `scope.viewer` 足以完成 gateway 的只读调用。
任何能调用 gateway 的客户端，都能选择 gateway 的 Core 凭据可访问的任何 Scope。
见[网关认证边界](../operate/deploy-server.md#网关认证边界)。

OpenCode 在每个模型请求的 `x-opencode-session-id` 头中发送会话 ID。因此，通过 UDS 连接 Core 的 gateway 默认为
OpenCode 的每一轮准备并注入上下文；独立运行的 gateway 需要设置 `PC_GATEWAY_INJECTION=on`。见
[网关上下文注入](../operate/deploy-server.md#网关上下文注入)。

OpenCode 总是发送流式请求。指向 gateway `/gateway/v1` 的 OpenCode provider 请使用 `@ai-sdk/openai`，它使用
Responses 路由。gateway 以非流式方式向上游模型请求 Responses 结果，再把放行的结果以流式重放，因此在 Core 的任何
[隐私模式](../operate/inference-protection.md#配置受支持的目标)下，流式都不会阻止这一轮完成或被采集。enforcing 模式的
Core 仍会执行它的其他请求和响应规则。`@ai-sdk/openai-compatible` 使用 Chat Completions 路由。
enforcing 模式的 Core 会扣留流式 Chat Completions 响应，gateway 返回 HTTP 400。非 enforcing 模式的 Core
（包括默认的 `disabled` 模式）下，gateway 会原样放行流式响应。设置 `PC_GATEWAY_SEDIMENT=on` 后，
gateway 还会拼接终止流式响应中的助手文本，并采集已完成的回合。

在任何隐私模式下（包括 `disabled`），Core 都需要为 `PC_GATEWAY_UPSTREAM_PROFILE` 指定的 profile（未设置时为
`default`）配置目标。没有目标时，Core 以 `target_unsupported` 扣留每个请求，gateway 对两条路由上的每一轮都返回
HTTP 400，而不只是流式的 Chat Completions 轮次。gateway 响应体的 `reason_codes` 字段写明原因，可据此区分这两种情况。
见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。

## 验证安装

### 恢复失败的更新

如果 setup 报告无法恢复某个目标，请保留报错中列出的备份，按报错路径还原对应目标后再重试。
目标缺失且仍有备份时，setup 不会将其当成首次安装。

如果已有当前 Skill 或多个备份，先比较并整理内容，再选择要保留的版本。请保留个人文件及管理区域外的笔记；
仅为绕过检查而删除备份可能丢失这些内容。恢复后重新执行 setup，并运行下面的检查。
恢复覆盖可捕获的文件操作失败，不保证进程崩溃或并发安装时的恢复。

### 检查插件

```bash
powercontext doctor
powercontext doctor opencode
```

集成专用 doctor 会检查 OpenCode 版本、已安装的插件和 PowerContext 所有的 Skill。
OpenCode 1 下它读取解析后的插件配置；OpenCode 2 下它检查插件目录。
doctor 用自己的环境启动一个独立的 OpenCode server，因此在 OpenCode 2 下，
它看不到用 `opencode service set env` 保存的变量。
如果保存的值被插件拒绝，例如未设置 `POWERCONTEXT_OPENCODE_ALLOW_INSECURE_HTTP=true` 时使用非环回地址的 `http://` URL，
后台服务中的插件会保持未启用，且没有任何提示；doctor 仍可能报告它已启用。
请用 `opencode service get env` 检查保存的值。Server 状态由默认
doctor 单独检查；Server 不可用不会阻止 OpenCode 正常工作。

## 移除插件

```bash
powercontext setup opencode --remove
```

该命令删除 setup 安装在 OpenCode 配置目录中的插件和 Skill、
`tui.json` 或 `tui.jsonc` 以及 OpenCode 2 的 `cli.json` 中的 PowerContext 条目、
setup 克隆的源码 checkout，以及已保存的凭据和 OpenCode 连接。这些文件中的其他条目和注释会保留。
其他链接仍指向的 checkout 会保留：这些文件中的其他条目、DSH profile 中的 package，
或用 `--source` 指向它的 Codex、Claude Code marketplace。
无法读取其他 Agent 的配置时，checkout 也会保留，结果会说明保留的原因。
如果 `PATH` 中没有 OpenCode CLI，移除就找不到配置目录；
它仍会删除已保存的凭据和连接，结果会说明还剩哪些内容。移除会保留哪些内容见 [CLI](../develop/interfaces.md#cli)。

## 自动输入隐私

本宿主的捕获默认值、关闭方式、凭据识别局限及独立只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。识别到凭据的输入会跳过捕获，已接受的 Source 正文和事件身份不被改写。
