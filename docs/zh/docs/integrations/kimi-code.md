---
title: Kimi Code
description: 通过 Kimi Code 原生 MCP 接入项目记忆、任务交接和经过审核的 Experience/Skill 工作流。
status: community
icon: kimi
---

# Kimi Code

`community` · `experimental`

PowerContext 为 Kimi Code 提供实验性原生集成，支持 `minimal`、`recommended` 和 `full` 三档工作流 profile。

默认 `minimal` 档包含 Memory 读写、自动 Source 采集与上下文注入，支持显式单一 Scope 或按工作目录自动隔离 Scope。

## 安装

先安装 Kimi Code 和 Node 24+，在与插件同一份 PowerContext 源码目录中安装 CLI/Server 并启动 Server：

```bash
uv pip install -e ".[cli,server]"
powercontext server run --env-file .env
```

若 Server 开启鉴权，请先设置 `POWERCONTEXT_KIMI_TOKEN` 再运行 `setup`，以便为原生 MCP 写入鉴权配置（无鉴权 Server 无需设置）。已有端点会沿用既定鉴权模式，缺失运行时 token 时会报错。

在另一终端通过 Server、CLI 或 Dashboard 创建或选择一个 Scope ID 后，运行安装与检查命令：

```bash
powercontext setup kimi-code --source /path/to/powercontext --server-url http://127.0.0.1:8000 --scope-id <已有 Scope ID>
powercontext doctor kimi-code
kimi
```

- `--source` 仅支持本地源码根目录或未配置的插件目录，不可将受管理安装目录作为更新源。
- `KIMI_CODE_HOME` 用于指定宿主目录（默认 `~/.kimi-code`）；`kimi` 与 `node` 须位于 `PATH` 中，也可通过 `KIMI_CLI_BIN` 指定 Kimi 二进制或构建后的 `main.mjs`。
- 安装器会将受管理副本写入 `<Kimi home>/plugins/managed/powercontext` 并注册到 `plugins/installed.json`，同时保留模型配置、其他插件与既有禁用状态。若发布失败会自动回滚原插件与注册记录（回滚受阻时会输出备份路径以便手动恢复）。
- 重复执行 `setup` 可升级插件并保留未指定的参数；修改本地源码后须重新运行 `setup` 更新受管理副本。安装或变更配置后请开启**新会话**使新 Skill 与 MCP 配置生效（插件对当前用户全局生效，支持 HTTPS 与环回 HTTP）。

## 鉴权与使用

Server 开启鉴权时，在启动 Kimi 的终端环境中导出裸 Server token（Hook 与 MCP 共用该变量，token 不会写入插件目录）：

```powershell
$env:POWERCONTEXT_KIMI_TOKEN = '<原始 Server token>'
```

Bash 使用 `export POWERCONTEXT_KIMI_TOKEN='<原始 Server token>'`。

在对话中让 Kimi 保存一条项目决策并在新会话中检索即可验证流程。

插件默认提供 `search_memory`、`remember_memory` 和 `get_artifact_revision`（返回 Atomic Memory Artifact 引用，读回时传入实际返回的 `family`、`artifact_id` 和 `revision`）。

### 自动召回与采集行为

- 普通文本请求会自动执行上下文准备和 Source 采集；混合输入仅提取文本，纯媒体或不支持的输入直接跳过。超过长度限制或命中[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)的敏感输入会跳过采集；若需关闭采集，可在安装时传入 `--no-capture-prompts`：

  ```bash
  powercontext setup kimi-code --source /path/to/powercontext --no-capture-prompts
  ```

- Hook 总预算为 4 秒（处于 Kimi 的 5 秒 Hook 超时以内）：各请求共用前 3.7 秒，单次请求上限 3 秒。按时准备好的上下文会通过 Kimi 的 `message` 字段注入（附带本轮 binding 元数据及 Server 信任声明），即使后续采集耗尽剩余预算也不影响注入；请求失败时正常放行对话并向 `stderr` 输出脱敏诊断。已发送采集请求但丢失响应时记录 `unknown` 且不自动重试；每次独立提交均分配独立的 Source ID。
- 显式 Memory 读写不依赖 Generation 模型；自动从 Source 提取 Memory 须在 Server 侧单独配置 Generation 模型，默认通过后台调度处理。仅凭 Source 已接收无法证明 Memory 已生成。Stop 刷新须显式启用（Kimi 登录凭据仅用于 Kimi 自身，不作为 Server 模型凭据）。

## 工作区 Scope 绑定

如需在同一个 Kimi home 下按项目目录自动切换 Scope，请以工作区模式安装或更新：

```bash
powercontext setup kimi-code --source /path/to/powercontext --workspace-scope
node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs" bind --cwd /绝对路径/项目 --scope-id <已有 Scope ID>
node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs" resolve --cwd /绝对路径/项目
powercontext doctor kimi-code --cwd /绝对路径/项目 --json
node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs" unbind --cwd /绝对路径/项目
```

变更模式后请开启新 Kimi 会话。显式 `--scope-id` 与 `--workspace-scope` 互斥（首次安装须指定其一，更新时均省略则保留当前模式）。

Hook、Scope 脚本与 `doctor` 共用 Server 解析顺序：`显式 Scope -> 工作区绑定 -> Server 默认 Scope`。目标缺失或不可用时直接报错，客户端不会自动新建或改用其他 Scope。

### 工作区标识与 Git Worktree 规则

- 绑定写入跨宿主的 `integration: "shared"`、`kind: "workspace"`，`external_id` 为 Git 根目录真实路径的 SHA-256（不在 Git 中时取工作目录的真实路径，不含明文路径）。显式 Scope 模式下 `scope.mjs resolve` 可省略 `--cwd`；工作区模式的 `resolve` 与所有 `bind`/`unbind` 操作均须传入存在的绝对目录。
- 同一 Git 仓库的子目录、symlink/junction 别名与本机所有 PowerContext 宿主共用同一绑定；不在 Git 中的目录，子目录保留各自独立绑定。解析在当前 checkout 和 linked Git worktree 的主仓库两级都先查 `shared` 键，再查旧的 `kimi-code` 目录键；worktree 未单独绑定时使用主仓库的绑定，`bind` 与 `unbind` 仅修改该 worktree 自身的键。
- `unbind` 同时删除 `shared` 键与 Kimi 的旧键，其他宿主在该 checkout 上也随之解绑；仍保留升级前单宿主绑定的宿主会改用各自的旧绑定。
- 路径解析时，POSIX 先跟随符号链接再解释后续 `..` 分量；Windows 在真实路径解析后统一盘符大小写与扩展路径前缀；末尾子目录尚不存在时，先解析最深已存在祖先目录中的符号链接。请绑定已存在且可访问的目录，解析身份变化后需重新绑定。
- `bind`/`unbind` 的 JSON 输出会将写入状态与当前解析结果分开呈现（若同时配置了显式 Scope，`bound_scope_is_current` 会显示 `false`）；写入状态为 `unknown` 时请先重新执行 `resolve` 确认当前生效 Scope。
- `doctor` 会输出当前 `scope_id`、解析策略（`explicit` 或 `workspace_or_default`）与 `matched_key`（`explicit`、`shared:workspace:<id>`、`kimi-code:workspace:<id>` 或 `default`），据此可确认具体命中的绑定。

<details>
<summary>展开查看清除后恢复共享绑定、清理升级前旧绑定的步骤</summary>

- **恢复共享绑定**：执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`，再对每个宿主执行 `powercontext scope resolve --integration <host> --cwd <DIR>` 核对解析结果，也可对照宿主诊断输出交叉检查。
- **清理升级前的单宿主绑定**：为免以后清除时又改用这些旧绑定，请在主仓库（不是 linked worktree）中，按各宿主当初绑定时的目录与路径写法，逐个宿主执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主仓库重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

</details>

## 选择工作流 profile

高级工作流工具须显式启用。首次安装默认 `minimal`；更新时省略 `--profile` 会保留已有选择，切换 profile 也会保留端点、鉴权、Scope、采集偏好和其他 Kimi 插件设置：

```bash
powercontext setup kimi-code --source /path/to/powercontext --profile recommended
powercontext setup kimi-code --source /path/to/powercontext --profile full
powercontext doctor kimi-code --mcp --json
```

仅切换已安装插件的 profile 而不重装文件时，运行 `powercontext config agent kimi-code --profile full`；切换后请开启新会话生效。

| Profile | 工具数 | 工作流 |
| --- | --- | --- |
| `minimal` | 3 | 搜索、显式保存和精确 Artifact 读回。 |
| `recommended` | 27 | 记忆盘点/修改、Source 操作、Work Contract、交接、接续、确认接收和任务结果。 |
| `full` | 44 | recommended 工作流，以及 Experience、托管/外部 Skill、候选检查和决策。 |

较大的 profile 会增加每轮模型调用的工具 schema 上下文开销，请按需启用。注意以下工作流规范：

- **Work Contract 与交接**：写入 Work Contract 前须先核对目标、事实、范围与完成条件。普通交接仅生成临时载体，明确要求持久里程碑时再执行 commit；接续交接须核验实际状态与授权并保留返回的 Receipt `SourceRef`。
- **Experience、Skill 与 Candidate（`full`）**：审核批准或拒绝候选时须传入当前 `expected_version`（发生版本冲突时先重读提案再重新确认）。待审核候选批准后才会成为正式 Artifact，批准后使用返回的精确 `ArtifactRef` 读回。外部 Skill 通过已检查的 `external_skill_id` 和 `fingerprint` 解析导入（Server 的外部注册表与 Kimi 本地 Skill 目录相互独立）。
- **工具调用边界**：所有操作均在当前 Scope 下执行，工具名称以 Kimi 实际原生工具目录为准；工具缺失、被拒绝或报错时应如实保留未完成状态，不通过 shell 或直接 HTTP 写入绕过宿主审批。

## 把提示词时上下文交给 gateway

下例使用受管路由，上游通过 API key 认证。如果在[独立路由](../operate/deploy-server.md#启动确认与独立模型调用)上使用 Kimi 订阅，gateway 会在 Chat Completions 和 Responses 两个接口上实时转发上游 SSE。

Kimi 的模型请求经过 PowerContext gateway 时，gateway 为每一轮准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 也会采集这一轮。在受管路由上，Core 检查 gateway 转发的每个请求，拒绝任何未经 gateway 注入的 prepared-context 块。插件的 Hook 结果带有这样的块，因此 Core 以 HTTP 422 拒绝请求，gateway 返回不可重试的 HTTP 400 `gate_rejected`，`reason_codes` 为 `["context-binding-required"]`，这一轮在模型收到请求前失败。Kimi 直接调用模型时，请保留插件的默认设置。

Kimi 会把一些提醒作为单独的用户消息放在提示词之后：会话第一轮的日期和本插件的会话开始 Skill，以及每一轮 `kimi -p` 的权限模式提醒。gateway 选择这一轮的提示词时会跳过这些提醒：它为提示词准备上下文并注入到提示词中，把提示词采集为这一轮的文本，并把提醒原样转发给模型。

### 选择 Core target

任何隐私模式下，Core 都需要为 `PC_GATEWAY_UPSTREAM_PROFILE` 指定的 profile（未设置时为 `default`）配置 target。没有 target 时，Core 以 `target_unsupported` 暂缓每个请求，gateway 返回 HTTP 400。见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。

Kimi 发送 `max_output_tokens`、`store: false`，并把会话 ID 作为 `prompt_cache_key` 发送，因此当 target 声明 `context_window_tokens`、`max_output_tokens` 和 `validated_utf8_token_bound`，并在 `allowed_cache_retention` 中列出 `provider-default` 时，enforcing 模式的 Core 会接纳它的请求。Kimi 把模型的 `max_output_size` 作为 `max_output_tokens` 发送，所以请把它设为不超过 target 的 `max_output_tokens`（未设置 `max_output_size` 时，Kimi 2.1.1 的源码改用模型的 `max_context_size`）。窗口检查把请求的每个 UTF-8 字节算作一个 token，因此请在 `context_window_tokens` 中为 Kimi 的工具定义、系统提示词和会话留出空间。gateway 在启动时发现 Core 的模式，修改模式后请重启 gateway。选择模式前请阅读[上下文复用与最终准入](../operate/context-protection.md)和[推理隐私保护](../operate/inference-protection.md)。

### 让 Kimi 指向 gateway

在 Kimi 的 `config.toml` 中为 gateway 的 `/gateway/v1` 添加一个 `openai_responses` provider，并把 gateway key 用作它的 API key：

```toml
default_model = "gateway"

[providers.powercontext-gateway]
type = "openai_responses"
base_url = "http://127.0.0.1:8787/gateway/v1"
api_key = "<PC_GATEWAY_API_KEY 的值>"

[providers.powercontext-gateway.custom_headers]
X-PowerContext-Scope-ID = "<插件的 Scope ID>"

[models.gateway]
provider = "powercontext-gateway"
model = "approved-model"
max_context_size = 64000
max_output_size = 32000
capabilities = ["tool_use"]
```

- **使用 Responses API**：Kimi 总是发送流式请求。在本例的受管配置中，gateway 以非流式方式调用模型，再把检查过的响应以流的形式回放给 Kimi，因此这一轮能完成并被采集。在 Chat Completions 路由（`type = "openai"`）上，enforcing 模式的 Core 会扣留流式响应，这一轮会失败。
- **字节与上下文窗口上限**：gateway 接受的模型请求最多为 1 MiB（按注入上下文并加入成本指引之后的大小计算，配置无法提高该上限，见 [Gateway 字节容量](../operate/deploy-server.md#gateway-字节容量)）；到达时超限返回 HTTP 413，注入或加入指引后超限返回 HTTP 403 `request_payload_too_large`。enforcing 模式的 Core 把每个字节计为一个 token（按示例中 `32000` 的 `max_output_size`，`context_window_tokens = 400000` 的目标会以 `context_window_exceeded` 暂缓超过约 368,000 字节的请求）。Kimi 每次发送完整历史，请把 `max_context_size` 设得足够低以提前触发压缩（示例 `64000` 按每 token 约 4 字节计约在 256 KB 压缩；非 enforcing 模式只有 1 MiB 上限，`128000` 约 512 KB 亦在上限内，以上为基于上限的推算值）。
- **Scope 请求头与组合部署**：`X-PowerContext-Scope-ID` 选择 gateway 准备、检查和采集所用的 Scope（未发送时使用 `PC_GATEWAY_DEFAULT_SCOPE`，默认 `gateway:default`）。Kimi 在每个请求中发送 provider 的 `custom_headers`，因此一个 provider 条目对应一个 Scope；请通过 setup `--scope-id` 与请求头保持一致或按项目配置独立 provider（可用 `node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs" resolve --cwd /absolute/project` 查看当前 `scope_id`）。任何能调用 gateway 的客户端都可选择 gateway Core 凭据可访问的任意 Scope，见 [Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。组合部署（`PC_GATEWAY_CORE_UDS`）中，插件的 Server URL 可以指向 gateway 地址。

### 关闭插件的提示词时召回和采集

```bash
export POWERCONTEXT_KIMI_PROMPT_RECALL=false
powercontext setup kimi-code --source /path/to/powercontext --no-capture-prompts
kimi
```

- **生效范围与取值**：Hook 从启动 Kimi 时的环境读取 `POWERCONTEXT_KIMI_PROMPT_RECALL`（setup 不保存，默认 `true`）；`false`/`0`/`no`/`off` 关闭召回，`true`/`1`/`yes`/`on` 保持开启，其余值导致 Hook 跳过提示词并使 doctor 与状态脚本报 `invalid_settings`。
- **关闭后的行为**：Hook 不再发送准备请求或注入内容，Skill 改用 `scope.mjs resolve` 解析 Scope（Kimi 可能请求批准该 shell 命令）；除非同时关闭采集，Hook 仍会采集提示词。MCP 工具与 Skill 照常工作。运行 `powercontext doctor kimi-code --runtime --json` 时 `prepare` 会报告 `skipped: disabled`（运行 doctor 与状态脚本请保持相同 `POWERCONTEXT_KIMI_PROMPT_RECALL`，否则报 `configuration_mismatch`）。

> [!IMPORTANT]
> 修改后请开启新会话。Kimi 会将历史 Hook 结果留在会话中并随后续每轮重发，旧会话保留的插件块会被 Core 拒绝。

### 配置 gateway

- 把 `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 和 `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` 设为 target 的 `endpoint` 和 provider key（未设置 URL 时 Responses 路由返回 HTTP 501 `responses_route_disabled`）；把 `PC_GATEWAY_API_KEY` 设为 Kimi provider 中的 key（监听非回环地址时必填），并设置 `PC_GATEWAY_SEDIMENT=on`。
- Core 启用鉴权时，把 `PC_GATEWAY_CORE_TOKEN` 设为经过认证的服务身份：在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应 Server 资源上授予 `server.observer`，并在 `PC_GATEWAY_DEFAULT_SCOPE` 以及每个通过 `X-PowerContext-Scope-ID` 选择的 Scope 上授予 `scope.contributor`（包含 `scope.read`；启用采集时不要仅授 `scope.viewer`）。见[网关认证边界](../operate/deploy-server.md#网关认证边界)。
- 未发送 `X-PowerContext-Scope-ID` 时，gateway 在 `PC_GATEWAY_DEFAULT_SCOPE` 指定的同一个 Scope 中准备和采集所有会话，请将其设为插件的 Scope。
- 请以组合部署（`PC_GATEWAY_CORE_UDS`）运行 gateway，它默认向 Kimi 的请求注入上下文。Kimi 2.1.1 不发送按会话区分的请求头，gateway 会基于每轮一致的 `instructions` 与首条用户消息推导会话 ID（仅在当前 gateway 进程内用于重放准备结果；`instructions` 与首条用户消息相同的会话共用同一 ID；无会话头时采集无跨重启会话标识，也无法使用前缀提取）。
- 根据其源码，Kimi 2.1.1 把压缩请求发往同一 provider（无法标为内部请求），gateway 会将其当作一轮准备并在 `PC_GATEWAY_SEDIMENT=on` 时采集摘要；压缩后 gateway 可能推导出新会话并重新准备（会话标题请求直连 Kimi Code 服务，不经过该 provider）。
- 独立部署的 gateway（`PC_GATEWAY_CORE_BASE`）只有在 `PC_GATEWAY_INJECTION=on` 时才注入。切勿在 `custom_headers` 中设置固定 `X-PowerContext-Conversation-ID`，否则所有会话会被视为同一会话。

参见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)和[网关认证边界](../operate/deploy-server.md#网关认证边界)。

## 可选的 Stop 处理

默认由 Server 调度 Memory 处理。希望 Kimi 投递 `Stop` 时提前处理，可在安装时启用 `--boundary-flush`。第二条命令可再次关闭。更新时保留原偏好。运行时可通过 `POWERCONTEXT_KIMI_BOUNDARY_FLUSH=true` 或 `false` 覆盖安装设置。

```text
powercontext setup kimi-code --source /path/to/powercontext --scope-id <existing-scope-id> --boundary-flush
powercontext config agent kimi-code --no-boundary-flush
```

启用后，插件在 Kimi 主目录的 `powercontext/pending` 中跟踪已确认接收的提示词 Source 位置。空文件名包含端点、工作区、会话和 Scope 的哈希标识及位置数字。每组端点、工作区和会话最多跟踪 256 条回执。跟踪失败不影响采集。Stop 对照待处理回执核验当前 Scope，跳过重入，网络请求共用 800 毫秒预算。`POST /v1/memory/flush` 可能处理**同一 Scope 内的其他 Source** 并产生 Generation 费用。只清理返回游标已覆盖的位置。在打印模式（`kimi -p`）下，Kimi 有时不会投递 Stop。事件缺失时仍可由后台调度处理。

超时、响应丢失或成功响应无效时，插件保留回执并暂停写入。后续 Stop 会只读查询 `GET /v1/scopes/{scope_id}/processing-status?family=memory`。只有该 Scope 的 Memory 游标已覆盖上次尝试时的全部回执，插件才会解除暂停，并刷新尚未覆盖的新回执。若无法读取状态或确认进度，写入会继续暂停。

下文的本地脚本 `status.mjs` 可显示 `pending.receipt_count` 和 `pending.flush_paused`。省略 `--session-id` 时，脚本选取工作区最近一次观测到的会话和 Scope。以下第一条命令可离线查看指定会话和 Scope。若暂停持续存在（例如 Hook 中断或旧版插件未记录目标位置），请先核对 Server 端结果，再使用第二条命令确认接受结果未知的风险，允许后续 Stop 再次尝试。该命令不发送请求，也不会解除创建未满五秒的暂停标记。

```text
node "<Kimi home>/plugins/managed/powercontext/scripts/pending.mjs" status --cwd /absolute/project --session-id <session-id> --scope-id <scope-id>
node "<Kimi home>/plugins/managed/powercontext/scripts/pending.mjs" resume-flush --cwd /absolute/project --session-id <session-id> --scope-id <scope-id> --accept-unknown-outcome
```

## 诊断与 Hook 运行观测

### 检查安装与 MCP 发现

```bash
powercontext doctor kimi-code
powercontext doctor kimi-code --mcp --json
```

`doctor` 执行只读检查，验证插件注册与启用状态、Node 环境、MCP/Hook 声明、Server 就绪状态与 Scope 可访问性（缺失或错误的 token 会报告 `authentication_failed`）。

加入 `--mcp` 会建立有界 MCP 会话拉取工具列表并核对当前 profile：`mcp` 反映本地安装声明，`mcp_discovery` 反映从 Server 发现的结果（变更配置后需开启新 Kimi 会话加载新工具）。

### 查看 Hook 运行观测

在工作区执行以下命令查看本地 Hook 历史（`--runtime` 仅读取本地历史，不执行写入或刷新）：

```bash
powercontext doctor kimi-code --runtime --json
# 精确查询指定会话（省略 --session-id 时显示该工作区最近记录）：
powercontext doctor kimi-code --runtime --cwd /path/to/workspace --session-id <Kimi session ID> --json
```

也可以运行免 Server、免 token 的只读查询脚本：

```bash
node "<Kimi home>/plugins/managed/powercontext/scripts/status.mjs" --cwd /path/to/workspace --session-id <Kimi session ID>
```

- **阶段状态含义**：`runtime` 会展示匹配的 Scope、时间戳及 `scope`、`prepare`、`capture`、`injection` 各阶段结果。`prepare: ready` 表示获取到有效上下文（`empty` 为正常空结果）；`capture: accepted` 表示 Source 写入已被 Server 接收（Memory 在后台异步提取）；`injection: emitted` 表示 Hook 已向宿主输出历史上下文；采集请求超时未收到回执时记为 `unknown`（不自动重试）。
- **异常标记与隔离存储**：未找到历史记录显示 `not_observed`，配置变更后显示 `configuration_mismatch`，超过 5 分钟记为 `stale`，未写入完成标记记为 `incomplete`。观测记录保存在 `<Kimi home>/powercontext/runtime`，按工作区、会话与配置指纹（覆盖 endpoint、Scope、采集偏好、提示词召回与鉴权模式，不含 token）隔离，且不包含正文、原始路径、Session ID、端点或凭据。每个目录下达到 64 条记录时自动保留最近 32 条已完成记录与未完成尝试（单次检查上限 128 个目录项、单文件上限 4 KiB），存储异常时自动降级不影响正常 Hook 流程。

## 本地测试与验收

在仓库源码目录可执行插件单测与 CLI 测试：

```bash
node --test integrations/kimi-code/plugins/powercontext/tests/plugin.test.mjs
uv run pytest tests/test_cli_kimi_code.py
```

如需运行端到端真实宿主验收，将 `KIMI_CLI_BIN` 指向 Kimi 二进制或构建后的 `main.mjs` 后执行：

```bash
uv run pytest tests/e2e/test_kimi_code_host.py tests/e2e/test_kimi_code_workflows.py
```

上述验收用例使用隔离的 Kimi home、工作区、SQLite 数据库与本地推理服务，无需线上模型 key，也不修改用户现有配置。

CI 配置见 [Kimi Code acceptance 工作流](https://github.com/oceanbase/powercontext/actions/workflows/kimi-code-acceptance.yml)。

## 移除插件

```bash
powercontext setup kimi-code --remove
```

- **清理范围**：从 `plugins/installed.json` 删除 `powercontext` 记录、清理受管理目录 `plugins/managed/powercontext`，并移除已保存的 Kimi Code 连接。
- **重建与凭据**：Scope、采集与 profile 设置保存在受管理目录中，再次 `setup` 时须重新传入 `--scope-id` 或 `--workspace-scope`。集成不持久化保存凭据，也不添加全局 Hook 或项目配置；不再使用时请自行取消导出 `POWERCONTEXT_KIMI_TOKEN`。移除细节见 [CLI](../develop/interfaces.md#cli)。

## 自动输入隐私

捕获默认值、关闭方式、凭据识别范围及只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。命中凭据规则的输入会跳过捕获，已写入的 Source 正文和事件身份保持不变。
