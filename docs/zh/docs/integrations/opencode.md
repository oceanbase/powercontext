---
title: OpenCode
description: 安装 PowerContext OpenCode 插件，配置自动召回、提示词采集和 Server 认证。
status: community
icon: opencode
---

# OpenCode

`community`

PowerContext 为 OpenCode 1.18.21 及更高 1.x 版本、OpenCode 2.4.1 及更高 2.x 版本提供原生 HTTP 插件，支持每轮自动召回、用户提示词采集、`pc_*` 工具集、任务结果记录以及 `powercontext-project-context` Skill。

## 安装或刷新插件

保持插件与 PowerContext Server、CLI 使用同一 Git ref：

```bash
powercontext setup opencode
```

该命令会全局注册原生插件，并将由 PowerContext 安装的 `powercontext-project-context` Skill 写入 OpenCode 配置目录；若检测到非 PowerContext 创建的同名 Skill，安装会停止并保留原文件。

`setup` 按已安装的 OpenCode 写入它加载的布局：

- **OpenCode 1**：把服务端插件写入 `plugins/powercontext-opencode.js`，并把 TUI 插件加入 `tui.json`。
- **OpenCode 2**：把两部分复制到 `plugins/powercontext-opencode/`，并删除 OpenCode 1 的布局。如果同名目录不是 `setup` 创建的，命令会停止并保留原目录；你在 `setup` 创建的目录中添加的文件，`setup` 和移除都会保留。`setup` 还会移除 OpenCode 2 首次启动时从 `tui.json` 复制到 `cli.json` 的 PowerContext 条目。
- **升级与后台服务**：把 OpenCode 从 1.x 升级到 2.x 后，请重新运行 `setup`。已运行的 OpenCode 2 后台服务会在 `setup` 改动插件后自动加载、重新加载或卸载它，无需重启。

使用本地仓库安装时传入 `--source`：

```bash
powercontext setup opencode --source .
```

启动 Server 并开启新的 OpenCode 会话：

```bash
powercontext server run
opencode
```

## 理解插件行为

在每个正常用户回合中，插件通过 `POST /v1/context/prepare` 获取有界上下文，并通过 `POST /v1/sources/content` 独立采集符合条件的提示词。

召回内容标为不可信历史并在模型请求前临时注入，不写入 OpenCode 会话历史（流量经过 gateway 时请关闭插件侧召回，见[把提示词时上下文交给 gateway](#把提示词时上下文交给-gateway)）。

### `pc_*` 工具与权限确认

- **工具范围**：提供精选的 `pc_*` 工具，覆盖 Memory、Handoff、Experience、Skill 及只读 Candidate 操作；Candidate 审批仍通过 CLI 显式完成。
- **任务结果**：每轮提示模型仅在任务完成或明确中断时调用 `pc_task_outcome`（中间回合、`Stop` 和会话结束均不触发），遵循当前 Scope 与 `record_task_outcome` 权限模式。
- **权限配置**：写入与记录确认对应 OpenCode 的 `powercontext` 权限，插件将它设为 `ask`，可在配置中按操作名细粒度授权。对话中选择“Allow always”仅批准当前单次调用；OpenCode 2 的终端界面对这些请求只提供“Allow once”和“Reject”。
- **OpenCode 1 规则**：你配置的匹配规则优先，例如 `permission` 或某个 agent 的 `permission` 中的 `"*": "allow"`。每次请求以操作名作为模式，因此 `"permission": {"powercontext": {"remember_memory": "allow"}}` 会让保存 Memory 时不再询问，其他写入仍会询问。
- **OpenCode 2 规则**：OpenCode 2 把权限读作有序的 `permissions` 列表，最后一条匹配的规则生效。插件在每个 agent 的基础规则之后加入 `{"action": "powercontext", "resource": "*", "effect": "ask"}`，因此你配置的规则仍决定它匹配的操作。每次请求以操作名作为 resource，因此 `"permissions": [{"action": "powercontext", "resource": "remember_memory", "effect": "allow"}]` 会让保存 Memory 时不再询问，其他写入仍会询问。

> [!WARNING]
> 在 OpenCode 1 非交互的 `opencode run` 模式下，OpenCode 会自动拒绝权限询问并中止回合，因此运行会停在第一次 PowerContext 写入。如需非交互运行，请提前在配置中允许所需操作（如 `"permission": {"powercontext": "allow"}`），无需批准这次运行的所有权限。

## 配置连接

启动 OpenCode 前可通过环境变量配置连接与采集行为：

```bash
export POWERCONTEXT_OPENCODE_BASE_URL=http://127.0.0.1:8000
export POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=true
opencode
```

OpenCode 2 在后台服务中运行插件的服务端部分，在终端客户端中运行 TUI 部分。TUI 部分从启动 `opencode` 的 shell 读取这些变量；服务端部分从后台服务读取，而后台服务保留它启动时的环境。请同时为服务保存每个变量，然后停止服务，让 OpenCode 用保存的变量重新启动它：

```bash
opencode service set env POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS true
opencode service stop
```

运行中的服务只在加载插件时读取已保存的连接。重新运行 `setup` 会让它重新加载插件；`powercontext config agent opencode` 不会，因此用后者修改连接后，请停止服务。无论用哪种方式修改，都请重启已经打开的终端客户端；在此之前，其中的状态栏和 `/pc` 命令（包括 `/pc remember`）可能仍使用之前的连接。

- **Scope 解析**：按显式 `POWERCONTEXT_OPENCODE_SCOPE_ID`、持久化 Session binding、当前 checkout 的跨宿主 `shared` workspace binding（取真实 Git 根路径，优先于 OpenCode 旧的目录 binding）、Server 默认 Scope 的顺序解析，并在会话建立后固定绑定（`resume` 时沿用同一边界）。显式 Scope ID 必须由 Server 预先创建。
- **共享绑定与 Worktree**：通过 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` 或其他宿主的绑定脚本绑定一次 checkout，OpenCode 在它的子目录与符号链接路径下都会使用该绑定；未单独绑定的 linked Git worktree 使用主仓库的绑定。通过 CLI 或任一宿主清除 checkout 绑定，会删除所有宿主共用的 `shared` 绑定，仍保留升级前单宿主绑定的宿主会改用各自的旧绑定。
- **召回与采集开关**：设置 `POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false` 可关闭提示词采集；`POWERCONTEXT_OPENCODE_PROMPT_RECALL` 默认为 `true`，设为 `false` 后插件不再自动准备上下文，也不提供 `pc_prepare_context` 工具（显式检索仍可使用 `pc_search`）。
- **鉴权配置**：Server 启用 Bearer 鉴权时，可在运行 `setup` 前通过 `POWERCONTEXT_OPENCODE_AUTHORIZATION`（完整请求头）或 `POWERCONTEXT_CLIENT_API_TOKEN`（裸 token）提供凭据：

  ```bash
  export POWERCONTEXT_OPENCODE_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
  powercontext setup opencode
  ```

  `setup` 会将凭据与当前 Server URL 绑定并保存至 `$OPENCODE_CONFIG_DIR/powercontext/credentials.json`（默认 `~/.config/opencode/powercontext/credentials.json`），后续启动无需重复导出。

  若 URL 变更、文件损坏或 POSIX 权限过宽，插件会忽略已保存凭据；环境变量中的 `POWERCONTEXT_OPENCODE_AUTHORIZATION` 会临时覆盖文件而不修改磁盘。

请勿将凭据写入 URL。环回地址默认允许明文 HTTP；非环回地址请用 HTTPS 或设 `POWERCONTEXT_OPENCODE_ALLOW_INSECURE_HTTP=true`（HTTPS 校验始终开启），见[连接远程 Server](../operate/connect-remote-server.md)。

<details>
<summary>展开查看清除后恢复共享绑定、清理升级前旧绑定的步骤</summary>

- **恢复共享绑定**：执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`，再对每个宿主执行 `powercontext scope resolve --integration <host> --cwd <DIR>` 核对解析结果，也可对照宿主诊断输出交叉检查。
- **清理升级前的单宿主绑定**：为免以后清除时又改用这些旧绑定，请在主仓库（不是 linked worktree）中，按各宿主当初绑定时的目录与路径写法，逐个宿主执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主仓库重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

</details>

## 把提示词时上下文交给 gateway

本节只在 OpenCode 1 上验证过。OpenCode 2 的 provider 配置方式不同，它的模型请求尚未与 gateway 一起检查。

当 OpenCode 的模型请求经过 PowerContext gateway 时，由 gateway 为每一轮准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 也会负责采集完成轮次。

启动 OpenCode 前，关闭插件侧的提示词召回和采集，并指定 gateway provider：

```bash
export POWERCONTEXT_OPENCODE_PROMPT_RECALL=false
export POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=false
export POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER=powercontext-gateway
opencode
```

在 OpenCode 2 中，插件的服务端部分只从后台服务读取这些变量。请用 `opencode service set env` 保存它们并停止服务，见[配置连接](#配置连接)。

关闭后，插件不再发起 `prepare` 请求、不再向用户消息追加上下文，也不提供 `pc_prepare_context` 工具；Session Scope、其余 `pc_*` 工具和 TUI 正常运行。

> [!TIP]
> 若只关闭召回而保留 `POWERCONTEXT_OPENCODE_CAPTURE_PROMPTS=true`，插件仍会采集提示词；直连模型时请保持默认开启。

> [!NOTE]
> 你可以继续复用已有 OpenCode 会话。若历史消息中仍留有此前 `pc_prepare_context` 返回的完整 `prepared-context` 块，gateway 会将其文本替换为 `PowerContext plugin prepared context omitted by the gateway.`（保留工具调用 ID），确保通过 Core 校验。

### 让 gateway 使用 Session 的 Scope

`POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER` 指定指向 gateway 的 OpenCode provider，取值为它在 OpenCode 配置 `provider`（OpenCode 2 中为 `providers`）下的键名。关闭召回时，插件会把 Session 的 Scope（即 `pc_*` 工具使用的 Scope）作为 `X-PowerContext-Scope-ID`，发送到这个 provider 的每个模型请求上。gateway 随后在这个 Scope 而不是 `PC_GATEWAY_DEFAULT_SCOPE` 中准备、检查和采集每一轮。

- **固定的 Scope**：Session 始终使用它最初解析的 Scope，恢复会话后也是如此，因此它的所有请求都选择同一个 Scope。发给其他 provider 的请求不带 Scope 请求头，因此只应填写指向 gateway 的 provider（关闭召回时，误填的 provider 会在这个请求头中收到 Session 的 Scope ID）。
- **解析时机**：即使召回和采集都已关闭，插件需要 Scope 而没有缓存结果时（例如重启后或解析失败后），也会解析 Scope。在 OpenCode 1 中，每当 OpenCode 报告 Session 已创建或已更新时，插件还会解析 Scope，这在一轮中可能发生多次。
- **解析请求**：每次解析都发送 `POST /v1/scope-bindings/resolve`；未设置 `POWERCONTEXT_OPENCODE_SCOPE_ID` 时，还会用 `PUT /v1/scope-bindings` 把结果写为 Session binding。Session binding 优先于 workspace binding，因此之后的每次解析都返回第一次解析的 Scope。
- **回退到默认 Scope**：未设置 `POWERCONTEXT_OPENCODE_GATEWAY_PROVIDER`，或插件无法解析 Session 的 Scope 时，请求不带 Scope 请求头，gateway 使用 `PC_GATEWAY_DEFAULT_SCOPE`；未设置这个变量时，请把这个默认值设为插件解析的 Scope。
- **请求头限制**：插件会自行设置这个请求头，不要再在 provider 配置中添加它。如果 Scope 的 ID 无法放入这个请求头（早期版本的 Scope 可能有这样的 ID），请求同样不带 Scope 请求头：gateway 使用默认 Scope；在 OpenCode 1 中，插件在每个 Session 中记录一次警告，OpenCode 2 不向插件提供日志 API。规则见 [Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。

Core 启用鉴权时，把 `PC_GATEWAY_CORE_TOKEN` 设为经过认证的服务身份。请在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应的 Server 资源上授予它 `server.observer`；启用采集时，还要在 `PC_GATEWAY_DEFAULT_SCOPE` 以及插件发送的每个 Session Scope 上授予 `scope.contributor`（包含 `scope.read`），否则 `scope.viewer` 足以完成 gateway 的只读调用。任何能调用 gateway 的客户端，都能选择 gateway 的 Core 凭据可访问的任何 Scope。见[网关认证边界](../operate/deploy-server.md#网关认证边界)。

### Gateway 请求头、Scope 与路由设置

- **会话识别**：OpenCode 会在每个模型请求的 `x-opencode-session-id` 头中发送会话 ID，因此通过 UDS 连接 Core 的 gateway 默认会自动为每轮准备并注入上下文；独立部署的 gateway 须设置 `PC_GATEWAY_INJECTION=on` 才会注入。见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)。
- **Scope 选择**：gateway 在 `X-PowerContext-Scope-ID` 指定的 Scope 中准备和采集，未携带时使用 `PC_GATEWAY_DEFAULT_SCOPE`。插件按[上一节](#让-gateway-使用-session-的-scope)自动发送该请求头。
- **Provider 选择**：OpenCode 始终发送流式请求。指向 gateway `/gateway/v1` 时请使用走 Responses 路由的 `@ai-sdk/openai`：gateway 会以非流式向模型发起请求并重放流式结果，在 Core 的任何[隐私模式](../operate/inference-protection.md#配置受支持的目标)下都能正常完成并采集（enforcing 模式仍会校验其余规则）。若使用走 Chat Completions 路由的 `@ai-sdk/openai-compatible`，enforcing 模式的 Core 会拦截流式响应并返回 HTTP 400；非 enforcing 模式（包括默认的 `disabled`）会原样放行并在 `PC_GATEWAY_SEDIMENT=on` 时拼接助手文本完成采集。
- **目标配置**：无论处于何种隐私模式（包括 `disabled`），Core 均须为 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）配置受支持目标；缺失目标时 Core 以 `target_unsupported` 拒绝请求，两条路由均返回 HTTP 400（可通过响应体 `reason_codes` 字段区分原因）。见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。

## 验证安装

### 检查插件状态

```bash
powercontext doctor
powercontext doctor opencode
```

`powercontext doctor opencode` 会检查 OpenCode 版本、已安装的插件以及由 PowerContext 安装的 Skill：OpenCode 1 下读取解析后的插件配置，OpenCode 2 下检查插件目录。Server 状态由默认的 `powercontext doctor` 检查，Server 不可用不会阻塞 OpenCode 运行。

> [!WARNING]
> doctor 用自己的环境启动一个独立的 OpenCode server，因此在 OpenCode 2 下，它看不到用 `opencode service set env` 保存的变量。如果保存的值被插件拒绝，例如未设置 `POWERCONTEXT_OPENCODE_ALLOW_INSECURE_HTTP=true` 时使用非环回地址的 `http://` URL，后台服务中的插件会保持未启用，且没有任何提示；doctor 仍可能报告它已启用。请用 `opencode service get env` 检查保存的值。

### 恢复失败的更新

若 `setup` 报告某个目标无法自动恢复，请保留报错中列出的备份文件，按提示路径手动还原后重跑 `setup`。存在既有自定义 Skill 或多个备份时，请先比对保留个人笔记再覆盖，切勿直接删除备份。

## 移除插件

```bash
powercontext setup opencode --remove
```

- **清理项**：删除 `setup` 安装的插件与 Skill、`tui.json` / `tui.jsonc` 以及 OpenCode 2 的 `cli.json` 中的 PowerContext 条目（保留其他条目与注释）、已保存凭据和 OpenCode 连接。
- **共享源码与离线清理**：`setup` 克隆的源码目录若仍被 DSH、Codex/Claude Code 等其他配置引用则予以保留。若 `PATH` 中找不到 OpenCode CLI，仍会清理凭据和连接，并提示剩余需手动删除的目录项。详见 [CLI](../develop/interfaces.md#cli)。

## 自动输入隐私

捕获默认值、关闭方式、凭据识别范围及只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。命中凭据规则的输入会跳过采集，已写入的 Source 正文和事件身份保持不变。
