---
title: DeepSeek Harness
description: 安装 PowerContext DeepSeek Harness 插件，配置 Scope 内的召回和提示词采集，并核对原生工具。
status: community
icon: deepseek
---

# DeepSeek Harness

`community`

PowerContext 为 DeepSeek Harness（DSH）Web 与 Desktop 提供原生插件，接入每轮自动上下文召回、用户提示词采集、原生 `pc_*` 工具与 `/pc` 命令、侧栏诊断控件及内嵌 Dashboard。支持 DSH `0.2.2-rc.1` 及以上版本。

## 直接安装已发布版本（推荐）

发布包已包含预编译代码，安装时无需下载 PowerContext 源码或本地构建：

1. 打开 DSH 的 **Plugins → Add plugin**。
2. 输入 `powercontext-dsh`（如需固定版本，输入 `powercontext-dsh@<version>`）。
3. 点击 **Install**（若国内镜像尚未同步目标版本，可在 Registry 下拉框切换官方 npm 源）。
4. 安装完成后按提示重启 DSH。

![在 DSH 中安装 powercontext-dsh](../../../assets/integrations/dsh/install-plugin-zh.gif)

npm 安装仅安装插件本身，不会启动或配置 PowerContext Server。重启后，DSH Web 和 Desktop 会在账号区域上方显示 PowerContext 状态控件（点击可查看诊断、检查更新或打开侧栏 Dashboard）。

> [!NOTE]
> npm 版本与 PowerContext Release 对应（例如 `1.6.0rc1` 对应 `1.6.0-rc.1`，正式版为 `latest` 标签，预发布版为 `next` 标签）。

## 启动 PowerContext Server

如需自动将 Source 提取为 Memory，请先生成配置并启动独立运行的 Server：

```bash
powercontext config init --output powercontext.env
powercontext config validate --env-file powercontext.env
powercontext server run --env-file powercontext.env
```

配置 generation 与定时处理可开启自动 Memory 提取，embedding 用于向量和混合检索（显式写入 Memory 与全文检索不依赖 embedding；未配置模型时 Server 仍可正常运行）。模型与处理配置见[模型与记忆处理配置](../get-started/configure-models.md)。

## 连接 DSH 与 Server

Server 默认监听 `http://127.0.0.1:8000`。在另一终端设置相同地址后启动 DSH：

```bash
export POWERCONTEXT_DSH_BASE_URL=http://127.0.0.1:8000
dsh web
```

PowerShell 使用 `$env:POWERCONTEXT_DSH_BASE_URL = "http://127.0.0.1:8000"`。环境变量优先级高于插件 patch 配置，且须存在于启动 DSH 的终端环境中。

若 Server 启用了鉴权，在两边配置匹配的 token：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run

export POWERCONTEXT_DSH_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
dsh web
```

切勿将 token 写入 patch 文件或 Server URL。如需显式指定 Scope，设置已存在的 `POWERCONTEXT_DSH_SCOPE_ID`；使用 workspace binding 或 Server 默认 Scope 时无需设置。

## 先做一次最小验证

在 DSH 会话中按以下四步验证端到端链路：

1. 运行 `/pc doctor`，确认 Server、Scope、prepare 与原生 MCP 工具检查通过。
2. 在工具列表中确认存在 `mcp__powercontext__*`，调用 `remember_memory` 写入一条独特事实（例如 `aurora deployment color is violet-cedar-1457`）。
3. 等待调度处理或运行 `/pc flush`，然后在同一 workspace/Scope 下打开新会话询问该事实。
4. 展开该轮的 PowerContext snapshot，核对召回内容与引用。

## 高级用户：从源码安装

需要调试插件、测试未发布改动或固定仓库 commit 时，可从同一源码分支安装 CLI/Server 与插件：

```bash
git clone --branch master https://github.com/oceanbase/powercontext.git powercontext-dsh-dev
git -C powercontext-dsh-dev rev-parse HEAD
uv tool install --force "./powercontext-dsh-dev[cli,server]"
powercontext setup dsh --source ./powercontext-dsh-dev
```

（直接从已安装 CLI 安装发布源码时，也可运行 `powercontext setup dsh` 或 `powercontext setup dsh --source oceanbase/powercontext --ref master`。）本地目录须包含仓库预构建的 `lib/index.js`。

- **指定目标 profile**：未指定 `--profile` 时，setup、doctor 和移除使用当前 DSH 主目录保存的 profile；该主目录没有保存时使用 `web`。也可以显式指定：

  ```bash
  powercontext setup dsh --profile web
  powercontext setup dsh --profile desktop
  powercontext doctor dsh --profile desktop
  ```

- **Desktop 要求**：Desktop profile 必须使用桌面版自带的 `dsh` 命令（macOS 位于 `DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh`，Windows 可通过 `--dsh-command` 指定）；安装前先完全退出 Desktop，安装后重新打开。
- **其他 profile**：每个 profile 安装在 `$DSH_HOME/profiles/<profile>` 下。`desktop` 以外的 profile（例如 `tui` 或其他应用创建的 profile）按 Web 的方式安装：使用 PATH 上的 npm/pnpm 版 `dsh`，或 `--dsh-command` 指定的命令。profile 名称以字母或数字开头，只能包含字母、数字、`.`、`_` 和 `-`。profile 尚不存在时，`dsh plugin` 会用同名 DSH profile 模板的 bundle 创建它；没有同名模板时，使用 DSH 的默认 bundle。在此之前，setup 会把这些 bundle 与 DSH 主目录中已有的 patch 一起检查。
- **安装输出与 patch 合并**：同一 DSH 主目录下的各个 profile 共用 `hosts.dsh` 连接配置及 `$DSH_HOME/powercontext/credentials.json`（`DSH_HOME` 默认 `~/.dsh`）。`setup dsh --json` 通过 `hosts.dsh.result.plugin_path` 输出插件路径并报告 `browser_client`、`client_declaration`、`asset_export` 与 `host_bundle` 状态（缺少浏览器入口时仅侧栏控件不可用，工具与生命周期 Hook 照常工作）。既有界面和模型 patch 会保留，冲突与动态结构限制见[远程连接配置](../operate/connect-remote-server.md)。

### 其他 DSH 主目录

应用可以用自己的 `DSH_HOME` 运行 DSH。
用同一个 `DSH_HOME` 运行 setup、doctor 和移除，即可连接、检查或断开该主目录：

```bash
DSH_HOME="$HOME/Library/Application Support/Example/dsh" powercontext setup dsh --profile example-acp
DSH_HOME="$HOME/Library/Application Support/Example/dsh" powercontext doctor dsh
DSH_HOME="$HOME/Library/Application Support/Example/dsh" powercontext setup dsh --remove
```

每个主目录各自保存 Skill、凭据、profile 和 DSH 命令，连接一个主目录不会替换另一个主目录的连接。
`hosts.dsh` 中的 Server URL 和 HTTP 许可由所有主目录共用，因为插件读取它们时并不知道自己所在的主目录。
运行这些命令时，PATH 上应是管理该主目录的 DSH 命令，或者传入 `--dsh-command`。
不指定 Agent 的 `powercontext doctor` 只在当前主目录有记录时检查 DSH，
因此其他主目录的连接不会显示为 `~/.dsh` 的失败检查。

Client 设置把默认主目录 `~/.dsh` 记录在 `hosts.dsh` 顶层的 `profile` 和 `dsh_command` 字段中，
早期版本也读取这两个字段。其他主目录记录在 `hosts.dsh.homes` 下，键为解析后的绝对路径：

```json
{
  "server_url": "http://127.0.0.1:8000",
  "allow_insecure_http": false,
  "profile": "web",
  "dsh_command": null,
  "homes": {
    "/Users/me/Library/Application Support/Example/dsh": {"profile": "example-acp", "dsh_command": null}
  }
}
```

顶层字段始终属于默认主目录；早期版本保存的记录没有 `homes`，或只有 Server URL，也是如此。
因此，早期版本在 `DSH_HOME` 指向其他目录时保存的记录，会被当作默认主目录的记录读取；
要记录那个主目录，请用该 `DSH_HOME` 和相同的 `--profile` 重新运行 `powercontext setup dsh`；
原来的 setup 用过 `--dsh-command` 时，也要再次传入。
没有记录的主目录在不带 `--profile` 时会记录为 `web`。

## 使用自定义的 Responses API provider

插件把 Server 的 MCP 工具注册到 DSH，DSH 在每次模型请求中都会带上这些工具的定义。
自定义的 `llm-pi-ai` provider 如果声明了 `api: openai-responses`，又没有设置 `compat.supportsStrictMode`，
发出的函数工具就不带 `strict` 字段。OpenAI Responses API 会对缺少该字段的函数工具启用 strict 模式，
而带有 PowerContext 工具定义的请求在这种模式下会失败：响应流以 `server_error` 结束，DSH 报告：

```text
dsh: PI_AI_ERROR: An error occurred while processing your request.
```

请在 profile 的 `cordis.patch.yml` 中为该 provider 打开这个开关：

```yaml
- id: llm-pi-ai
  config:
    providers:
      my-openai:
        displayName: OpenAI
        api: openai-responses
        baseURL: https://api.openai.com/v1
        apiKeyEnv: OPENAI_API_KEY
        compat:
          supportsStrictMode: true
        models:
          - id: gpt-4.1-mini
            contextWindow: 400000
            maxTokens: 8000
```

打开后，DSH 发出的每个函数工具都带 `strict: false`，JSON Schema 保持不变。
如果只有部分模型需要，也可以把同样的 `compat` 写在模型条目上。
DSH 从自带模型目录提供的模型（例如内置 `openai` provider 的模型）本来就发送 `strict: false`；
使用 `api: openai-completions` 的 provider 不受影响。
[PowerContext gateway](#2-让-dsh-指向-gateway) 的 provider 属于自定义的 Responses provider，需要打开这个开关。

## 可选：为 dsh-pet 开启长期记忆

DSH Web 与 Desktop 的桌宠聊天可通过独立 Scope 检索历史偏好，同时保留原有性格设定与本地记录。该适配器支持 DSH `0.2.2-rc.1+` 与 `dsh-pet` `0.4.8+`（以及同版本的适配器与 Server；独立桌宠模式不使用该适配器）。

1. 在 Server 上为每只宠物创建一个[独立 Scope](../workflows/scopes-and-access.md)，并记录宠物实例 ID（默认 `main`）与 Scope ID。如需将问答自动转为记忆，须在 Server 上配置生成模型与 [Memory 处理](../get-started/configure-models.md)。
2. 确保所选 profile 中已启用兼容的 `dsh-pet`，然后在终端运行 `powercontext setup dsh` 并按提示开启桌宠长期记忆、输入实例 ID 与专用 Scope ID（重新运行 `setup` 时省略桌宠参数会保留既有配置）。

在脚本、管道或 `--json` 模式中需同时传入开关与绑定参数（Desktop 请将 `--profile` 改为 `desktop`，并先启动退出过一次 Desktop 以初始化 profile）：

```bash
powercontext setup dsh --profile web --server-url http://127.0.0.1:8000 \
  --dsh-pet-memory on --dsh-pet-bind main=<PET_SCOPE_ID>
```

- **多宠物绑定与鉴权**：多只宠物可重复传入 `--dsh-pet-bind`，每次 `on` 声明该 profile 的完整绑定列表。远程 Server 须使用 HTTPS 与鉴权（凭据需具备目标 Scope 的读写权限；环回无鉴权 Server 不发送已保存的 DSH 凭据）。开启并重启宿主后，可运行 `powercontext doctor dsh --profile web`（或 `desktop`）检查 `dsh_pet_memory` 状态（记忆单槽已有其他 provider 时不会抢占）。
- **上传范围与队列**：仅新完成的文字问答发往 Server（不上传附件或历史记录），每个绑定本地队列最多保留 128 条且超过 7 天不再发送；更换 Server 身份或 Scope 后旧队列不会发往新目标。

停用或清空本地待上传队列：

```bash
powercontext setup dsh --profile web --dsh-pet-memory off
powercontext setup dsh --profile web --dsh-pet-memory off --discard-dsh-pet-pending
```

Desktop profile 请将 `--profile` 替换为 `desktop`（上述命令无法撤回已被 Server 接收的请求，同一 profile 同一时间仅运行一个 DSH Host）。

## 侧栏状态与诊断

侧栏状态控件位于账号区域上方，颜色始终带有无障碍标签：

| 状态 | 含义 |
| --- | --- |
| 灰色 | 未配置、已禁用，或不是已验证的本机所有者宿主 |
| 黄色 | 正在连接、重试，或过期观测正在重新核对 |
| 绿色 | 已通过 liveness、readiness 和所需 PreparedContext 能力 |
| 红色 | 连接、DSH 认证或必要能力失败 |

点击控件打开诊断面板（默认简体中文，右上角语言图标可切换英文，偏好存于浏览器本地存储）。面板复用内存中的 `RuntimeStatus`，不调用模型或轮询 `/pc doctor`：

- **默认视图**：展示连接状态、Server 地址、工作目录和 Scope。
- **技术详情折叠区**：展示会话 ID、部署方式、认证来源（不含凭据）、就绪依赖、context schema、自动处理观测以及 `GET /v1/server-info` 返回的 Server 版本（旧版或未读取时显示“未知”）。

### 桥接安全与刷新策略

状态桥接通过经 DSH 认证的 `GET /powercontext/status` 开放给本机所有者界面（始终先执行 DSH 原有 `requestRejection`）：

- **DSH Desktop**：通过受管 `desktop` profile 上下文识别（使用 Electron 可执行文件运行 Web profile 不视为 Desktop）。
- **DSH Web**：仅接受来自 loopback 且显式开启 `ownerLocal: true`（或 `POWERCONTEXT_DSH_OWNER_LOCAL=true`）的请求；非 loopback、SSH 启动或未配置 Web 宿主会被拒绝或显示灰色。切勿在远程、共享、容器或 SSH 转发宿主上开启。

在 profile 或 home 的 `cordis.patch.yml` 中配置本机 Web 权限：

```yaml
- id: powercontext-dsh
  config:
    ownerLocal: true
```

或通过环境变量启动：`POWERCONTEXT_DSH_OWNER_LOCAL=true dsh web`。

面板可见时每 10 秒刷新（隐藏时暂停，恢复可见立即核对），失败后在 2–30 秒间指数退避，成功观测超过 30 秒标为过期。更新插件保留既有配置；卸载时移除浏览器入口与 `/powercontext/*` 路由、订阅及定时器（无界面宿主保留工具与 Hook）。

### 检查 PowerContext 更新

- **检查周期与通道**：本机 DSH Host 启动后检查一次正式发布版本，之后每小时自动检查（可点击页脚刷新图标立即检查）。默认仅检查稳定版，可在插件补丁中设置 `updateChannel: preview` 包含预览版，或设置 `updateHold: true` 锁定当前版本。
- **后台更新**：检查不会自动安装。当运行中的 Server 已与目标版本匹配且 npm 源可用时，图标变为**更新**；点击后 DSH 在后台为当前 profile 安装（建议等待当前会话结束再按提示重启）。“技术详情”内附有 [Server 升级指引](../get-started/install-and-run.md#更新或替换安装)。

## 在 DSH 中打开 Dashboard

先在 Server 开启 [PowerContext Server Dashboard](../operate/configuration.md)。在选中的 DSH 会话中点击账号区域上方的 **PowerContext → 打开 Dashboard**，即可在右侧栏嵌入 Dashboard（Web 使用 iframe，Desktop 使用隔离 webview）；未选中会话时面板提供**在浏览器中打开**。

- **认证与跳转**：Host 通过 `GET /powercontext/dashboard` 检查可用性（返回 URL 仅含路径与 Scope，不含 token）；Server 启用 token 认证时，直接在内嵌页面登录即可，DSH 不会自动注入凭据。
- **本地同域约定**：使用本地 DSH Web 时，DSH 与 Server Dashboard 应使用同一协议和环回主机名（例如统一使用 `http://127.0.0.1`，避免混用 `localhost` 与 `127.0.0.1` 导致 Cookie 无法保持登录；地址不匹配或 Browser 容器不可用时，面板会提供**在浏览器中打开**按钮）。PowerContext Server 不支持同时启用 Dashboard 与自定义认证 Provider。

## 诊断运行中的配置

在会话内运行 `/pc doctor` 可检查配置来源、liveness、readiness、运行能力、OpenAPI 路由声明、当前 Scope 与只读 `prepare` 操作（摘要仅输出 origin 与前缀状态，不含凭据或正文；Scope 失败不遮蔽健康检查）。

- **原生 MCP 目录检查**：Doctor 会报告可见的原生 MCP 工具状态。`native_mcp_unconfigured` 表示暂无可用工具（可能仍在初始化），若已发现其他工具但缺少 `mcp__powercontext__*` 则报告 `native_mcp_powercontext_missing`。HTTP 生命周期检查与原生 MCP 工具发现分别报告状态，两边均通过后模型才能调用工具；`ok: true` 表示各项只读检查均已通过。
- **CLI 检查**：`powercontext doctor dsh` 在宿主外部检查 profile 注册、协议声明及 CLI 端点处的 Server（不读取已运行 DSH 进程的内存覆盖或工具缓存；修改配置后请重启对应 profile 再在会话内运行 `/pc doctor`）。

| 结果 | 含义和处理方式 |
| --- | --- |
| `invalid_endpoint` | 修正实际使用的 HTTP(S) base URL，移除 userinfo、query 和 fragment，凭据改用 Authorization。 |
| `connection_refused` / `dns_lookup_failed` | 分别检查监听地址是否启动、配置的主机名能否解析。 |
| `request_timeout` | 检查指定操作的 Server 延迟、依赖和实际请求超时设置。 |
| `connection_failed` | 传输失败且未提供更具体原因；检查端点、代理、网络和 Server 日志。 |
| `authentication_failed` / `authorization_failed` | 分别检查宿主凭据、当前主体对该操作和 Scope 的权限。 |
| `not_ready` / `degraded` | 检查报告指出的依赖，例如 `database` 或 `inference.generation`，按该项恢复提示处理。 |
| `required_route_missing` | 必需端点返回无业务错误码的 404；请检查代理路由、base path 与 Server/插件版本是否匹配。 |
| `required_route_undeclared` | Server 的 OpenAPI 文档缺少列出的操作声明。 |
| `memory_protocol_mismatch` / `legacy_memory_operation_unsupported` | 对齐 Server/CLI/插件协议，为实际 profile 重新 setup、重启，再搜索取得 Atomic 引用；不得移除集合 CAS。 |
| `contract_unavailable` | 无法核对路由声明；通过同一 base path 提供 `/openapi.json`，或单独核对部署的契约。 |
| `scope_not_found` / `unscoped` | 检查显式 Scope 覆盖、workspace binding 和 Server 默认 Scope；Doctor 不修改它们。 |
| `invalid_response` | 响应未通过协议校验，即使 HTTP status 是 200。 |
| `extraction_disabled` / prepare `empty` | 正常的受限能力或空结果，不能据此判断 hook 或 Server 故障。 |

失败结果会保留操作名、稳定 code、`protocol_issue`（如适用）、HTTP 状态码与 request ID，以及 `error.details`（不透传原始 Server message，未知错误码不会误判为版本不匹配）。

## 查看最近一次自动执行

在会话内运行 `/pc` 可查看当前 Scope、Server origin 以及 `automatic` 对象中该会话与工作目录最近一次 pre-step 的观测结果（`/pc` 说明“刚才发生了什么”，`/pc doctor` 说明“当前配置与服务是否可用”）：

| 阶段 | 含义 |
| --- | --- |
| `scope` | `resolved` 表示解析成功；失败或跳过时给出具体原因。 |
| `prepare` | `ready` 表示取得通过校验的上下文，附字节数；`empty` 是正常空结果，也可能显示失败或跳过。 |
| `capture` | `accepted` 表示 Server 已接收 Source 请求，随后由后台调度提取 Memory。 |
| `flush` | `completed` / `cursor_reached` 表示处理游标已到达该 Source 位置；`incomplete` / `flush_budget_exhausted` 表示有界调用结束后游标尚未到达，剩余任务交由后续调度继续处理。 |
| `injection` | `appended` 表示插件已将 snapshot 写入返回的 pre-step 消息。 |

- **状态与未确认写入**：各阶段初始为 `not_yet_observed`，执行中为 `running`；跳过时给出具体 `reason`（如 `capture_disabled`、`no_user_text`、`sensitive_content`、`source_too_long`、`scope_unresolved`、`cancelled`、`deadline_exceeded`）。写请求超时或响应体读取失败时标记 `confirmation: unconfirmed`（保留 `http_status`、`request_id` 与 `failure_phase: response_body`），表示请求可能已到达 Server，排查日志后再决定是否重试；收到 HTTP 401/403 时标记 `confirmation: rejected`（不影响先前已成功的捕获或 flush）。
- **时效性与内存缓存**：`freshness: current` 表示观测在 5 分钟内且 Scope 与当前解析一致；超期或 Scope 变更会标为 `stale`。插件在内存中最多保留 64 个会话与工作目录组合的最新尝试（不含输入正文、上下文内容、凭据或原始异常文本），重启或淘汰后恢复为 `not_yet_observed`。手动 `/pc doctor` 探测不会覆盖自动执行观测。

## 验证采集、处理和新会话召回

完成安装与提取配置后，按以下步骤验证完整流程：

1. 运行 `/pc doctor`，确认健康、Scope、prepare 检查通过且自动提取已启用。
2. 发送一条独特项目事实（例如 `The aurora deployment color is violet-cedar-1457.`）。
3. 等待调度器处理或显式运行 `/pc flush`，按[API 检查](../get-started/configure-models.md)确认处理游标到达对应 Source position 并检索到引用该 Source 的 Memory entry。
4. 在同一 workspace/Scope 下开启新会话询问 aurora 的部署颜色，并展开实际召回的 snapshot 核对事实内容。

在仓库源码目录执行 `make dsh-runtime-test`，可运行基于确定性 fixture 的运行时集成测试，验证 Source 接收、处理、新会话召回和 snapshot 持久化；详见[运行时验收说明](https://github.com/oceanbase/powercontext/blob/master/integrations/dsh/plugins/powercontext/tests/runtime/README.md)。

## 理解插件行为

插件通过三条明确边界访问同一台 Server：

- **自动生命周期**：每轮模型调用前请求一次有界上下文（仅在[把提示词时上下文交给 gateway](#把提示词时上下文交给-gateway)模式下关闭），并将用户输入采集为 Source。
- **原生 MCP**：DSH 原生 MCP 客户端连接 `/mcp/`，以 `mcp__powercontext__<operation>` 提供完整 Server MCP 工具（覆盖 Memory 读写、Source、Work Contract、Handoff、Task Outcome、Experience、托管与外部 Skill、候选审查、Scope 管理、绑定与发布；目录由 Server `tools/list` 生成）。
- **控制命令**：`/pc` 命令与诊断通过有界 HTTP 客户端执行。

### 隐私过滤、Scope 绑定与工作流规则

- **自动路径脱敏**：遵循[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)：自动召回前将识别到的凭据替换为 `[REDACTED]`，自动采集命中凭据时跳过整条事件。
- **显式写入拒绝**：显式 MCP 写入（包含嵌套 Handoff 状态、Draft 与准备载体）在审批发送前若检测到凭据或配置 token，会直接以 `secret_rejected` 拒绝（常规词如 `task-runner`、`risk-based` 不受影响）。
- **MCP Scope 约束**：依赖 Scope 的 MCP 工具必须使用本轮路由元数据或运行时上下文中由宿主解析的 Scope（禁止通过 `resolve_scope_binding(allow_default=true)` 另选默认 Scope）；插件会拒绝越界 Scope 参数。
- **转发安全与初始化**：插件启动时最多等待 5 秒完成可选 MCP 初始化（不阻塞正常对话）。原生 MCP 消息仅转发至固定端点并拒绝所有 HTTP 重定向。
- **Scope 解析**：按 `POWERCONTEXT_DSH_SCOPE_ID` -> 当前 checkout 的跨宿主 `shared` workspace binding（取真实 Git 根路径，优先于 DSH 旧的目录 binding）-> Server 默认 Scope 解析（缺少 workspace 时使用 Server 默认 Scope，不以进程工作目录推导 ID）。
- **共享绑定与 Worktree**：通过 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` 或其他宿主的绑定脚本绑定一次 checkout，DSH 在它的子目录与符号链接路径下都会使用该绑定；未单独绑定的 linked Git worktree 使用主仓库的绑定。通过 CLI 或任一宿主清除 checkout 绑定，会删除所有宿主共用的 `shared` 绑定，仍保留升级前单宿主绑定的宿主会改用各自的旧绑定。
- **Handoff 原值传递**：`mcp__powercontext__handoff_current_work` 直接采集边界并返回 `{boundary, handoff}`，将完整 `handoff` 成员按 `selection: "prepared"` 传给 `mcp__powercontext__continue_handoff`；底层 `capture/activate/finalize` 流程也需完整原样传递 `draft` 与最终结果。

<details>
<summary>展开查看清除后恢复共享绑定、清理升级前旧绑定的步骤</summary>

- **恢复共享绑定**：执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`，再对每个宿主执行 `powercontext scope resolve --integration <host> --cwd <DIR>` 核对解析结果，也可对照宿主诊断输出交叉检查。
- **清理升级前的单宿主绑定**：为免以后清除时又改用这些旧绑定，请在主仓库（不是 linked worktree）中，按各宿主当初绑定时的目录与路径写法，逐个宿主执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主仓库重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

</details>

## 排查 MCP 和命令的直接调用失败

当宿主 Scope 解析失败时，依赖 Scope 的原生 MCP 工具和 `/pc` 命令会在请求发出前返回受控失败并清除过期缓存，同时允许普通对话继续。在 DSH 会话内：

- `/pc doctor` 独立检查各层状态（Scope 失败时保留其他层结果并跳过 `prepare`）；`/pc capabilities` 直接查询 Server 能力。
- 裸 `/pc` 输出已解析 Scope 与脱敏 Server origin（解析失败时显示 `scope=unresolved` 与恢复建议）。
- `search`、`remember`、`flush`、`review`、`skills scan` 与 `stats` 均需先成功解析 Scope（`stats` 仅统计当前 Scope）。

| 结果 code | 含义 |
| --- | --- |
| `not_found` | 业务 404。可选的 `error_code` 保留已识别的公开原因，例如 `scope_not_found` 或 `memory_not_found`。 |
| `version_mismatch` | 必需端点返回无业务错误码的 404；请核对 Server 端点配置以及插件与 Server 的版本匹配。 |
| `authentication_failed` | Server 返回 401，应检查 Authorization 配置。 |
| `unavailable` | 连接失败、超时、取消或 HTTP 503。原生诊断使用 `server_unavailable`。 |
| `unscoped` | resolver 执行完成，但没有返回 Scope。 |
| `invalid_response` | 客户端识别到无效的 Server 响应。 |
| `precondition_failed` | tag 或 revision 前置条件已不匹配当前状态，Server 拒绝了本次写入。应重新读取当前引用，用最新的值重试；若 412 响应体带有已公开的业务码，则报告该业务码。 |
| `precondition_required` | 该变更操作要求携带当前 ETag 的 `If-Match`。应读取资源，再用其 ETag 重试。 |
| `invalid_cursor` | Server 拒绝了不合法或与本次请求不匹配的分页 cursor（需从列表开头重新请求；若游标过期则返回 `cursor_expired`）。 |
| `cursor_expired` | Server 拒绝了分页 cursor。应从列表开头重新请求。 |
| `handoff_report_too_large` | 结果超出响应大小上限（Handoff Report 体积超限）；应收窄筛选范围后重试。 |
| `capacity_exceeded` | Server 达到容量上限。应稍后重试。 |

## 排查自动召回和采集

自动阶段的失败通过 `powercontext.dsh` 日志输出（标注 `scope_resolve`、`context_prepare`、`capture_content_source`、`flush_memory` 或 `context_inject`），仅包含固定状态与公开错误码（同类警告 60 秒内去重降噪，logger 自身故障不打断对话）。

在 DSH 0.1.2-rc.1 Web profile 中，如需在启动 `dsh web` 的终端查看警告与 debug 日志，请在 Cordis console exporter（`@deepseek-ai/cordis-plugin-logger-console`）中将 `config.levels.default` 设为 `2`（警告）或 `3`（含 debug）。

- `prepare` 与 `capture` 互相独立（prepare 失败仍可采集，capture 失败不影响已准备的上下文注入）。
- 必需路由返回无业务错误码的 404 时记录 `version_mismatch`；Scope 返回业务 404 时记录 `invalid_response` 与 `error_code: scope_not_found`；未解析到 Scope 时记录 `skipped`（`reason: scope_unresolved`），此时仍可使用 `/pc doctor` 与 `/pc capabilities`。Source 写入成功后由 Server 后台提取 Memory。

## 查看召回的上下文

非空 `PreparedContext` 仅追加一次，消息附带 `source.form=snapshot` 与名为 `PowerContext` 的 section。

在 DSH 0.1.2-rc.1 Web 中，展开已完成轮次的“已思考”内容，再展开“上下文注入 — powercontext-dsh”即可查看实际返回内容、替换说明与信任策略（空结果与自动失败不生成 snapshot）。

## 控制提示词采集

默认开启提示词采集。若当前工作不应留存记录，请在启动 DSH 前关闭：

```bash
export POWERCONTEXT_DSH_CAPTURE_PROMPTS=false
dsh web
```

仅在测试需要等待 Source 处理完成时设置 `export POWERCONTEXT_DSH_FLUSH_ON_CAPTURE=true`（会增加每轮延时）。`timeoutMs`、`requestTimeoutMs`、`maxBytes` 与 `flushMaxCalls` 均为插件 patch 配置项，而非环境变量。

## 把提示词时上下文交给 gateway

当 DSH 的模型请求经过 PowerContext gateway 时，由 gateway 为每一轮准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 会自动采集完成轮次。

Core 在所有隐私模式下（含非 enforcing 模式）都会校验经 gateway 转发的请求，拒绝非 gateway 注入的 `prepared-context` 块：若开启插件召回，快照消息会留在会话历史中并随后续请求发送，导致 Core 返回 HTTP 422、gateway 返回不可重试的 HTTP 400 `gate_rejected`（`reason_codes` 为 `["context-binding-required"]`），该轮在请求发往模型前即失败。

> [!WARNING]
> 经过 gateway 时必须关闭插件召回。

本节适用于通过自定义 `llm-pi-ai` provider 访问 gateway 的 DSH `0.2.2-rc.1+`；直连模型请保持默认配置。

### 1. 选择 Core 目标

无论处于何种隐私模式（包括 `disabled`），Core 均需为 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）配置受支持目标（否则以 `target_unsupported` 拦截请求并返回 HTTP 400），见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。

DSH 请求携带 `max_output_tokens`（取自模型 `maxTokens`）、`store: false` 以及（除非设置 `cacheRetention: "none"`）以会话 ID 作为 `prompt_cache_key`。在 `enforcing` 模式下，目标需满足：

- 声明 `context_window_tokens`、不小于 DSH 模型 `maxTokens` 的 `max_output_tokens` 与 `validated_utf8_token_bound`（由于窗口检查按每 UTF-8 字节计作 1 token，而 DSH 首轮工具定义与系统提示词较大，请设置充足窗口以避免 `context_window_exceeded`）。
- 在 `allowed_cache_retention` 中包含 `provider-default`（若使用 `cacheRetention: "long"` 还须包含 `24h`）。
- 若上游返回的模型名与 `model` 不同，在 `response_models` 中列出对应名称。

```bash
export POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{
  "mode": "enforcing",
  "targets": {
    "default": {
      "endpoint": "https://models.example/v1/responses",
      "model": "approved-model",
      "protocol": "openai-responses",
      "context_window_tokens": 400000,
      "max_output_tokens": 32000,
      "validated_utf8_token_bound": true,
      "allowed_cache_retention": ["provider-default"]
    }
  }
}'
```

请先核实模型上界再启用 `validated_utf8_token_bound`；gateway 在启动时读取 Core 模式，变更模式后需重启 gateway。选型前见[上下文复用与最终准入](../operate/context-protection.md)和[推理隐私保护](../operate/inference-protection.md)。

### 2. 让 DSH 指向 gateway

在 profile 的 `cordis.patch.yml`（如 `$DSH_HOME/profiles/web/cordis.patch.yml`）中完成以下两处配置（若已有 `llm-pi-ai` 条目，请将 provider 合并至已有 `providers` 下）：

- 为 `llm-pi-ai` 添加指向 gateway `/gateway/v1` 的 `powercontext-gateway` provider（使用 `api: openai-responses`）；
- 在 `agent-default-model` 中选中该 provider：

```yaml
- id: llm-pi-ai
  config:
    providers:
      powercontext-gateway:
        displayName: PowerContext gateway
        api: openai-responses
        baseURL: http://127.0.0.1:8787/gateway/v1
        apiKeyEnv: PC_GATEWAY_KEY
        compat:
          supportsStrictMode: true
        models:
          - id: approved-model
            contextWindow: 400000
            maxTokens: 32000
- id: agent-default-model
  config:
    provider: powercontext-gateway
    model: approved-model
```

在启动 DSH 的环境中将 gateway 的 `PC_GATEWAY_API_KEY` 导出为 `PC_GATEWAY_KEY`。

`compat.supportsStrictMode` 让 DSH 发出的工具定义（包括 PowerContext 的 MCP 工具）带上 `strict: false`。
gateway 按 DSH 发来的内容转发工具定义，缺少这个开关时，上游会像
[使用自定义的 Responses API provider](#使用自定义的-responses-api-provider)所述那样失败。

DSH 始终发起流式请求，建议走 Responses 路由（gateway 以非流式请求模型并重放流式结果；若使用 `api: openai-completions`，enforcing 模式拦截流式响应并返回 HTTP 400，非 enforcing 模式原样放行并在 `PC_GATEWAY_SEDIMENT=on` 时采集完成回合）。

### 3. 关闭插件的提示词召回和采集

启动 DSH 前关闭插件侧的提示词召回与采集，并指定 gateway provider（等效于在插件 patch 中配置 `promptRecall`、`capturePrompts` 与 `gatewayProvider`）：

```bash
export POWERCONTEXT_DSH_PROMPT_RECALL=false
export POWERCONTEXT_DSH_CAPTURE_PROMPTS=false
export POWERCONTEXT_DSH_GATEWAY_PROVIDER=powercontext-gateway
dsh web
```

关闭后的行为变化如下：

- **插件侧**：不再发起准备请求，不添加快照消息，也不再注册[只读桌宠记忆服务](#只读桌宠记忆服务)。插件仍解析 Scope 并写入运行时上下文（`<system-reminder>` 仅在首轮及策略变更时发送）；MCP 工具、`/pc` 与侧栏诊断照常工作，`/pc` 中 `prepare` 与 `injection` 显示 `skipped: recall_disabled`。
- **请求头透传**：在常规 agent 循环请求中发送 `X-PowerContext-Conversation-ID`（配合组合部署 `PC_GATEWAY_CORE_UDS` 实现跨重启连续性与前缀提取），并为压缩、会话标题和 auto review 标记 `X-PowerContext-Turn: internal`（gateway 跳过注入与采集，仅过 Core 检查；DSH 会将该头发送给所选任意 provider）。见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)。
- **Gateway Provider**：`POWERCONTEXT_DSH_GATEWAY_PROVIDER` 以 `providers` 下的键指定指向 gateway 的 `llm-pi-ai` provider。关闭召回后，插件会为该 provider 的每个请求（含压缩、会话标题与 auto review 请求）附带 `X-PowerContext-Scope-ID`（在每条提示词首个模型请求前解析一次并沿用于整条提示词，binding 变更自下一条提示词生效）；其他 provider 不带该头（[模型路由](#按会话选择-gateway模型路由)除外）。若 Scope 未解析、ID 无法由请求头携带或请求无法匹配已解析的提示词，请求将改为附带 `X-PowerContext-Turn: internal`（不带 Scope/会话请求头），gateway 跳过准备、注入与采集（不落入 `PC_GATEWAY_DEFAULT_SCOPE`），仅由 Core 在 `PC_GATEWAY_DEFAULT_SCOPE` 中检查；插件会记录 `gateway_scope` 诊断（`scope_unresolved` 或 `scope_id_unsupported`），自身采集与 MCP 工具仍使用该 Scope。详见[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。

> [!IMPORTANT]
> 修改设置后请重启 DSH 并开启新会话。旧会话留存的快照属于用户消息，gateway 仅从工具结果或 Responses `developer` 消息中剔除插件块，无法自动清除历史快照。

### 4. 配置 gateway

以组合部署（`PC_GATEWAY_CORE_UDS`）运行 gateway 并配置以下变量：

- `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 与 `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES`：设为目标 `endpoint` 与供应商密钥（未配置 URL 时 Responses 路由返回 HTTP 501 `responses_route_disabled`）。
- `PC_GATEWAY_API_KEY` 设为 DSH 通过 `apiKeyEnv` 发送的密钥。模型路由即使监听回环地址也需要密钥。
- 受管部署中，将 `PC_GATEWAY_CORE_TOKEN` 设为 Gateway 服务身份的令牌。在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应的 Server 资源上为该身份授予 `server.observer`，在 `PC_GATEWAY_DEFAULT_SCOPE` 及插件通过 `X-PowerContext-Scope-ID` 发送的每个工作区 Scope 上授予 `gateway.user`（`gateway.invoke`）。本指南开启了采集，因此还需在这些 Scope 上分别授予 `scope.contributor`（包含 `scope.read`）。见 [Gateway 服务权限](../operate/deploy-server.md#gateway-服务权限)。
- `PC_GATEWAY_SEDIMENT=on`：由 gateway 采集完成轮次。
- `PC_GATEWAY_DEFAULT_SCOPE`：设为不带 Scope 请求头的请求所用的 Scope（未启用模型路由且未设置 `POWERCONTEXT_DSH_GATEWAY_PROVIDER` 时，设为插件为该工作区解析的 Scope）。

> [!NOTE]
> gateway 密钥本身不限制客户端选择 Scope，任何可访问 gateway 的客户端均可使用凭据有权访问的任意 Scope。Core 启用鉴权时，请在 DSH 进入新工作区前先在对应 Scope 上授予上述角色。请求大小上限与鉴权细节见[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)与[网关认证边界](../operate/deploy-server.md#网关认证边界)。

### 按会话选择 gateway：模型路由

上面的做法对 DSH 的所有模型生效。如果只想让一部分会话经过 gateway，可以让插件把 gateway 登记为一条模型路由，并保留插件的默认设置。启动 DSH 前设置 gateway 的地址和可选的模型。本机安装时，从 `gateway.env` 读取[已保存的 Gateway 密钥](../operate/install-gateway.md#配置-gateway-密钥)，并导出为 `PC_GATEWAY_KEY`。

```bash
export POWERCONTEXT_DSH_GATEWAY_URL=http://127.0.0.1:8787/gateway/v1
export POWERCONTEXT_DSH_GATEWAY_MODELS=approved-model
export PC_GATEWAY_KEY="$(. "$HOME/powercontext/gateway.env"; printf '%s' "$PC_GATEWAY_API_KEY")"
export POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV=PC_GATEWAY_KEY
dsh web
```

- 插件 patch 配置 `gateway`（`baseUrl`、`api`、`apiKeyEnv`、`models`）的作用相同，环境变量优先。`api` 默认是 `openai-responses`，也可以设为 `openai-completions`。gateway 本身仍按[配置 gateway](#4-配置-gateway)运行。
- 仅在使用允许无密钥模型请求的旧版 Gateway 时，才可同时省略 `POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV` 和 `gateway.apiKeyEnv`。此时插件将占位凭据 `POWERCONTEXT_DSH_GATEWAY_UNAUTHENTICATED` 存入 DSH 凭据存储。对于没有凭据服务的 profile（如 headless），请在启动 DSH 前将该变量导出为任意非空字符串。
- **模型上限**：自定义 provider 不继承 DSH 模型目录中同名模型的上限（默认输出 128,000 token，可能超过模型实际接受的上限），请为已知上限的模型在 patch `gateway.models` 或 `POWERCONTEXT_DSH_GATEWAY_MODELS` JSON 数组中显式给出 `contextWindow` 与 `maxTokens`（逗号分隔的模型名沿用 `gateway.models` 上限，profile 中已有上限默认保留）：

  ```bash
  export POWERCONTEXT_DSH_GATEWAY_MODELS='[{"id":"approved-model","contextWindow":400000,"maxTokens":32000}]'
  ```

- **自动登记**：插件通过 DSH 设置服务将 `powercontext-gateway` 写入该 profile 的 `llm-pi-ai` provider（保留已有 provider），模型选择器中会出现 **PowerContext gateway**。无设置服务的 profile（如 headless）不会自动登记，请按[让 DSH 指向 gateway](#2-让-dsh-指向-gateway)手工声明同名 provider。

插件按每一步所选的模型决定自己的行为：

| 行为 | 模型在 `powercontext-gateway` 路由上 | 其他模型 |
| --- | --- | --- |
| 插件的提示词时召回和提示词采集 | 关闭，由 gateway 完成 | 不变 |
| PowerContext 的 MCP 工具 | 对该 Agent 隐藏 | 不变 |
| 系统提示中的 PowerContext 使用指引 | 省略 | 不变 |
| [只读桌宠记忆服务](#只读桌宠记忆服务) | 对该会话返回 `unavailable` | 不变 |
| gateway 请求头 | 发送 | 不发送 |

这条路由遵循与 `POWERCONTEXT_DSH_GATEWAY_PROVIDER` 相同的 Scope 规则（见[关闭插件的提示词召回和采集](#3-关闭插件的提示词召回和采集)）：插件在每条提示词前置步骤中解析 Scope（关闭自身召回与采集），并在每个请求（含压缩、会话标题与 auto review）上以 `X-PowerContext-Scope-ID` 发送 `/pc` 对应的 Scope，使 gateway 在同一 Scope 中准备与采集；若解析失败、超时、无结果或 Scope ID 无法由请求头携带，请求改为附带 `X-PowerContext-Turn: internal`（不带 Scope/会话请求头），gateway 仅转发请求且不落入默认 Scope，由 Core 在 `PC_GATEWAY_DEFAULT_SCOPE` 中检查。

已知限制：

- `powercontext-project-context` Skill 在这条路由上仍然可见（DSH 无按会话隐藏 Skill 接口）；其描述的 MCP 工具在这条路由上不可用，请改用 `/pc` 命令。
- DSH 在单步前置钩子之前确定该步工具集，会话中途切换模型后的第一步可能仍沿用切换前的工具可见性。
- 插件召回过上下文的会话不能切换到这条路由（原因同上文），请新建会话。
- DSH 没有插件卸载钩子。移除插件前请先在会话中运行 `/pc route remove`，否则 `powercontext-gateway` 会留在模型选择器中；只要插件仍然安装并配置了 gateway 地址，下次启动时会重新登记这条路由。

## 连接启用鉴权的本地 Server

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

在设置好完整 Authorization 请求头的环境中启动 DeepSeek Harness（切勿将 token 写入 patch 文件或 Server URL）：

```bash
export POWERCONTEXT_DSH_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
dsh web
```

Server 不可用时，召回和采集会自动降级放行；插件加载仍依赖 DeepSeek Harness 的 peer 模块。

## 验证安装

```bash
powercontext doctor
powercontext doctor dsh
```

`powercontext doctor` 检查已安装包与 Server 状态；`powercontext doctor dsh` 检查 DSH CLI 及 `dump-config` 中是否包含插件 ID `powercontext-dsh`。

## 移除插件

```bash
powercontext setup dsh --remove
powercontext setup dsh --remove --profile desktop
```

移除命令作用于当前 DSH 主目录中已保存或 `--profile` 指定的 profile（卸载 Desktop profile 前请先完全退出 DSH Desktop）：

- **注销与清理**：调用 `dsh plugin --profile <profile> remove` 注销 `powercontext-dsh`（及已注册的 `powercontext-dsh-pet`），清理包链接与临时克隆源码目录（若当前主目录或其他已保存主目录中的 DSH profile、OpenCode 或 Codex/Claude Code 仍在引用，或配置不可读，则保留源码目录）。
- **保留与离线处理**：`cordis.patch.yml`（含插件登记的 `powercontext-gateway` [模型路由](#按会话选择-gateway模型路由)；移除前先运行 `/pc route remove`，patch 中仍留有该路由时移除结果会给出提示，setup 不改写该文件）与 `dsh-pet` 记忆状态会保留；同一主目录中其他 profile 仍使用插件时，该主目录的 Skill、凭据与记录一并保留并列出卸载命令；移除主目录中最后一个 profile 时删除该主目录的记录，共用的 Server URL 与 HTTP 许可只在最后一个主目录的记录删除时一并删除。若 DSH 命令不可用，仍会清理 PowerContext 文件并输出后续 `dsh plugin` 命令（Desktop 请使用内置 `dsh` 或 `--dsh-command`），详见 [CLI](../develop/interfaces.md#cli)。

## 环境变量

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_DSH_BASE_URL` | `http://127.0.0.1:8000` | 插件使用的 Server 地址 |
| `POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP` | `false` | 显式允许非环回明文 HTTP |
| `POWERCONTEXT_DSH_SCOPE_ID` | 未设置 | 在 workspace binding 和 Server 默认值之前显式选择已有 Scope |
| `POWERCONTEXT_DSH_AUTHORIZATION` | 未设置 | MCP 与生命周期 HTTP 请求使用的完整 `Bearer <token>` header |
| `POWERCONTEXT_DSH_PROMPT_RECALL` | `true` | 每次模型调用前准备并添加上下文，并提供桌宠记忆服务；`false` 把提示词时上下文交给 gateway，并发送 gateway 会话请求头和 internal 轮次请求头 |
| `POWERCONTEXT_DSH_GATEWAY_PROVIDER` | 未设置 | 经由 gateway 的 `llm-pi-ai` provider；关闭提示词召回时，它的请求与模型路由上的请求一样，以 `X-PowerContext-Scope-ID` 携带提示词的 Scope，提示词没有可用的 Scope 时带 `X-PowerContext-Turn: internal`；发给其他 provider 的请求不带 Scope 请求头 |
| `POWERCONTEXT_DSH_CAPTURE_PROMPTS` | `true` | 把用户提示词采集为 Source 证据 |
| `POWERCONTEXT_DSH_GATEWAY_URL` | 未设置 | gateway 的 API 根地址；设置后插件登记 `powercontext-gateway` [模型路由](#按会话选择-gateway模型路由) |
| `POWERCONTEXT_DSH_GATEWAY_MODELS` | 未设置 | 路由提供的模型：用逗号分隔的模型名，或带 `contextWindow`、`maxTokens` 的 JSON 数组 |
| `POWERCONTEXT_DSH_GATEWAY_API` | `openai-responses` | 路由使用的协议，也可以是 `openai-completions` |
| `POWERCONTEXT_DSH_GATEWAY_API_KEY_ENV` | 未设置 | 保存 Gateway 密钥的环境变量名，例如 `PC_GATEWAY_KEY`。仅允许无密钥访问的旧版 Gateway 可使用占位凭据。 |
| `POWERCONTEXT_DSH_FLUSH_ON_CAPTURE` | `false` | 采集后等待 Source 处理 |
| `POWERCONTEXT_DSH_OWNER_LOCAL` | 未设置 | `true` 声明 loopback 上的 DSH Web 宿主属于你自己，[侧栏状态](#侧栏状态与诊断)因此接受它；与 patch 配置 `ownerLocal` 相同 |

### 配置取值与校验

- **patch 数值**：`timeoutMs` 与 `requestTimeoutMs` 取 1 到 2147483647 ms 之间的整数，`maxBytes` 取 512 到 32768 之间的整数，`flushMaxCalls` 取 1 到 16 之间的整数。值留空（如 YAML 中只写 `timeoutMs:`）时使用默认值。
- **patch 开关**：`promptRecall`、`capturePrompts`、`flushOnCapture` 与 `ownerLocal` 取不带引号的 `true` 或 `false`；带引号的 `"false"` 是文本，会被拒绝。值留空时视为未设置，使用默认值。
- **布尔环境变量**：表中的布尔变量接受 `true`、`false`、`1`、`0`、`yes`、`no`、`on` 或 `off`，不区分大小写；空值视为未设置，但 `POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP` 会拒绝空值。
- **无效值**：上述 patch 配置或布尔环境变量的值无效时，DSH 在 `invalid config` 日志中写明原因（例如 `POWERCONTEXT_DSH_CAPTURE_PROMPTS must be a boolean`），并且不启动 PowerContext 插件；改正之前不会添加工具、Hook 或 `/pc` 命令。

### 超时预算与传输策略

- 每次模型调用前，Scope 解析、上下文准备与采集共用 `timeoutMs`（默认 `4000` ms，单次请求上限 `requestTimeoutMs` 默认 `3000` ms）。若准备超时，剩余预算仍可用于采集；预算内已准备好的上下文即使采集用完剩余预算也会正常注入（仅宿主取消会撤回）。
- `get_readiness`（含 `/pc doctor`）使用 `max(requestTimeoutMs, 40000)` ms 请求预算（在 `configuration.readiness_request_timeout_ms` 中报告），以容纳冷缓存 30 秒推理探测及最多 5 秒访问控制检查。
- 环回地址默认允许明文 HTTP；非环回 HTTP 须设置 `POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP=true`，HTTPS 证书校验始终开启。地址环境变量按 `BASE_URL` -> `SERVER_URL` -> `ENDPOINT` -> `POWERCONTEXT_CLIENT_SERVER_URL` 顺序读取，修改后需重启 `dsh web`。远程配置见[连接远程 Server](../operate/connect-remote-server.md)。

### Memory 协议升级检查

- **离线检查**：`powercontext doctor dsh` 检查所选 profile 的注册状态与插件协议声明（旧包缺少声明时标为 `degraded` 并提示更新）。
- **会话内检查**：`/pc doctor` 核对 Server 的 Memory 协议声明、Atomic 路由与过期 MCP 工具（恢复时保留 `legacy_memory_operation_unsupported`，不移除 CAS 或自动重放写入）。升级步骤见[协议升级](../operate/atomic-memory-migration.md#客户端与-agent-host-的协议兼容)。

## 只读桌宠记忆服务

宿主插件提供可选 Cordis 服务 `powercontextCompanionMemory`（协议 `powercontext.companion-memory.v1`），供同宿主内受信任插件通过 `ctx.get()` 软查询项目记忆（不新增 HTTP 路由或泄露凭据；[关闭提示词召回](#把提示词时上下文交给-gateway)时不可用，会话模型位于 [`powercontext-gateway` 路由](#按会话选择-gateway模型路由)上时对该会话返回 `unavailable`）。

- **调用方法**：`prepare({ sessionId, query?, maxBytes?, signal?, traceContext? })` 读取真实会话工作目录，复用当前插件的客户端、鉴权、传输策略与 Scope 覆盖设置，并强制使用 `allow_default: false`（必须存在持久 DSH 工作区绑定或显式 Scope）。省略 `query` 时返回 `connected`；传入 `query` 时仅准备 Memory 类别并返回 `ready` 或 `empty`。
- **结果与缓存隔离**：成功响应包含 `bindingId`、`scopeId`、`workspace` 与可选 `content`。当连接凭据、工作区或 Scope 变化时 `bindingId` 会随之更新，调用方应以 `bindingId` 隔离本地缓存。
- **失败边界**：缺少会话、请求期间工作目录变更、无法解析 Scope、畸形响应、取消或超时均会返回脱敏原因（`session-required`、`workspace-unavailable`、`scope-unavailable`、`connection-unavailable`）。该接口仅用于同 DSH 进程内受信任插件的只读项目 Memory 查询，不采集桌宠对话或合并私有记忆。
- **可选追踪传递**：`traceContext: { traceparent }` 接受合法的 W3C version-00 父级（trace ID 与 span ID 非全零），客户端仅在当次 `prepare_context` HTTP 请求中转发（不配置全局 tracer/exporter、不转发任意 baggage，也不将追踪信息写入查询；Server 需单独配置 OTLP exporter 才会记录下游阶段）。
