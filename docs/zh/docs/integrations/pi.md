---
title: Pi Coding Agent
description: 为 Pi 安装 PowerContext 原生包，并配置召回、采集和持久记忆写入。
status: community
icon: pi
---

# Pi Coding Agent

`community`

PowerContext 为 Pi Coding Agent 提供原生扩展包，接入自动上下文召回、用户提示词采集、压缩前 checkpoint、原生 `pc_*` 工具集以及 `/pc` 快捷命令。

## 安装或刷新 package

先安装 Pi，再从与 PowerContext CLI 相同的 ref 安装插件包：

```bash
powercontext setup pi
```

使用本地源码仓库安装时传入 `--source`：

```bash
powercontext setup pi --source .
```

`setup pi` 会调用 Pi 原生包安装器并创建 PowerContext 数据目录（不会启动 Server）。启动 Server 后，在项目目录中开启新的 Pi 会话：

```bash
powercontext server run
pi
```

若其他路径下的旧 PowerContext 包配置了 Pi 资源筛选规则，`setup` 会在修改前停止并提示受管理路径；请将该包的注册路径改为提示的受管理路径后再重新执行 `setup`（已位于受管理路径的包在更新时会保留既有筛选）。

## 了解 package 的行为

- **自动召回**：每轮 agent turn 前，扩展以 8000-byte 默认预算调用一次 `POST /v1/context/prepare`（在[把提示词时上下文交给 gateway](#把提示词时上下文交给-gateway)模式关闭召回时除外），校验 `powercontext.prepared-context.v1` 后追加到 system prompt 的 `PowerContext host-supplied context.` 标签之后。内容顶部的信任策略将其标为历史证据，当前指令与仓库规范优先。
- **独立采集与降级**：符合条件的用户提示词独立采集为 Content Source（不同步完整 Pi transcript）。Server 不可用、超时、发生重定向或响应不合契约时，召回、采集与边界 flush 均自动降级放行。
- **Scope 解析**：按 `POWERCONTEXT_PI_SCOPE_ID` -> 当前 checkout 的跨宿主 `shared` workspace binding（取真实 Git 根路径，优先于 Pi 旧的目录 binding）-> Server 默认 Scope 顺序解析。工作区路径仅哈希为外部 binding key。
- **共享绑定与 Worktree**：通过 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` 或其他宿主的绑定脚本绑定一次 checkout，Pi 在它的子目录与符号链接路径下都会使用该绑定；未单独绑定的 linked Git worktree 使用主仓库的绑定。通过 CLI 或任一宿主清除 checkout 绑定，会删除所有宿主共用的 `shared` 绑定，仍保留升级前单宿主绑定的宿主会改用各自的旧绑定。

启用上述能力后，Pi 满足仓库定义的 Full 接入 profile。

<details>
<summary>展开查看清除后恢复共享绑定、清理升级前旧绑定的步骤</summary>

- **恢复共享绑定**：执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`，再对每个宿主执行 `powercontext scope resolve --integration <host> --cwd <DIR>` 核对解析结果，也可对照宿主诊断输出交叉检查。
- **清理升级前的单宿主绑定**：为免以后清除时又改用这些旧绑定，请在主仓库（不是 linked worktree）中，按各宿主当初绑定时的目录与路径写法，逐个宿主执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主仓库重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

</details>

### 压缩前 checkpoint

扩展通过 `session_before_compact` 事件提供 **best-effort** checkpoint：

- **幂等与确认**：turn 开始前以确定性 Source ID 采集符合条件的提示词，事件触发时对已接受的 journal position 执行 flush；仅当合法响应满足 `current_cursor >= position` 时，才将该 position 移出 pending 集合。
- **预算与边界**：每个生命周期边界共享 1 秒总预算，最多调用 `POWERCONTEXT_PI_FLUSH_MAX_CALLS` 次（默认 `4`，范围 `1`–`16`），排队耗时、所有 pending Scope 与重试共用该预算。`session_before_switch` 和 `session_shutdown` 仅刷新已接受的 pending position；预算耗尽时输出不含正文的 `deadline_exceeded` 诊断并保留 pending position。由于扩展失败时不返回 `{ cancel: true }` 阻断压缩，本集成属于 `best_effort`。

## 控制提示词采集

Pi 扩展默认会把符合条件的用户提示词采集为 Source。如果想讨论备选发布日期，又不想自动保存讨论内容，可以在 Pi 中逐行输入以下内容。

```text
We normally release on Wednesday
/pc capture pause
/pc capture status
What if we moved to Thursday?
/pc search release
/pc capture resume
Friday is confirmed for the release
```

扩展只会采集提到周三和周五的两条陈述。扩展在收到 Pi 的 `input` 事件时检查暂停状态，此时本轮的自动压缩和召回尚未开始。
暂停前已提交的输入仍能完成写入和 flush。即使在压缩或召回期间恢复采集，扩展也不会补采暂停期间已提交的输入。

通过 Pi RPC 操作时，请等上一条命令或提示词收到响应后再发送下一条。排在前面的扩展可能延迟向 PowerContext 传递输入，
期间并发的 `resume` 命令可能先执行。暂停状态以 PowerContext 收到输入时为准。即使模板展开或改写后的文本与之前的输入相同，
也不会沿用之前允许采集的决定。

通过 RPC 发送没有附件的纯文本时，请省略 `images`。Pi 0.82.1 的 `input` 和 `before_agent_start` 事件没有共用的提交 ID。
暂停采集时，后置扩展会在纯文本提示词中看到空图片列表。PowerContext 保留原文和图片内容。

只要仍有暂停期间的输入可能在等待启动，扩展就会跳过带图片列表的提示词，包括显式传入的 `[]`。
Pi 将输入排队、拒绝输入或由其他扩展处理输入后，可能不会报告对应的启动事件。
在这种情况下，即使恢复采集，这种歧义也可能持续到会话结束。恢复后，未带图片列表的新提示词仍可采集。召回遵循自身设置。

重复执行 `pause` 或 `resume` 不会改变结果。即使 Server 离线，也能用 `/pc capture status` 查看本地状态。
新会话使用配置的默认值。在同一 Pi 进程中切回已暂停的会话时，该会话仍保持暂停。重启 Pi 会清除所有会话的暂停状态。

暂停只影响 Pi 扩展对用户输入的自动采集。若已开启提示词召回，扩展仍会把召回查询发给 Server。
暂停期间仍可使用 `/pc search`，通过 `/pc remember` 显式保存时仍需确认。Pi 历史记录、模型请求和 Gateway 的独立采集各自遵循原有设置。

若要关闭所有会话的自动采集，请在启动 Pi 前设置以下环境变量。`/pc capture resume` 只能解除当前会话的暂停，无法覆盖此设置。

```bash
export POWERCONTEXT_PI_CAPTURE_PROMPTS=false
pi
```

包含凭据或超过 200,000 UTF-8 bytes 的提示词不会采集。采集开启后会将输入存为 Source，后台配置了 Generation 模型后才会自动提取为 Memory。

仅在测试场景需要同步等待 Source 处理完成时，可启用：

```bash
export POWERCONTEXT_PI_FLUSH_ON_CAPTURE=true
pi
```

该选项会增加交互延迟；未开启时，扩展会记录 Source position 并在会话与压缩边界以短预算异步 flush。

## 把提示词时上下文交给 gateway

当 Pi 的模型请求经过 PowerContext gateway 时，由 gateway 为每一轮准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 会自动采集完成轮次。

Core 在所有隐私模式下（含非 enforcing 模式）都会校验经 gateway 转发的请求，拒绝非 gateway 注入的 `prepared-context` 块：若开启扩展召回，system prompt 中的该块会导致 Core 返回 HTTP 422、gateway 返回不可重试的 HTTP 400 `gate_rejected`（`reason_codes` 为 `["context-binding-required"]`），该轮在请求发往模型前即失败。

经过 gateway 时请关闭扩展自身的提示词召回并配置 gateway 路由；直连模型时保持默认设置。

### 1. 选择 Core 目标

Core 需要为 `PC_GATEWAY_UPSTREAM_PROFILE`（未设置时为 `default`）配置受支持目标。Pi 请求会携带 `max_output_tokens`（来自模型 `maxTokens`）、`store: false`，以及默认（除非 `PI_CACHE_RETENTION=none`）的 `prompt_cache_key`。要通过 `enforcing` 模式 Core 的校验，目标需满足：

- 声明 `context_window_tokens`、不小于 Pi 模型 `maxTokens` 的 `max_output_tokens`，以及 `validated_utf8_token_bound`。
- 在 `allowed_cache_retention` 中包含 `provider-default`（若 Pi 使用 `PI_CACHE_RETENTION=long`，还需包含 `24h`），否则 Core 以 `cache_retention_unapproved` 拦截请求。
- 若上游返回的模型名与配置 `model` 不一致，需在 `response_models` 中列出，否则以 `response_model_mismatch` 拦截。

窗口检查按每 UTF-8 字节记作 1 个 token 计算；Pi 首轮请求（含工具定义与 system prompt）通常即超过 60 KB，因此需预留充足的 `context_window_tokens` 避免触发 `context_window_exceeded`：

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

请先为所用模型核实上下文上界后再启用 `validated_utf8_token_bound`；gateway 在启动时读取 Core 模式，变更模式后需重启 gateway。详见[上下文复用与最终准入](../operate/context-protection.md)和[推理隐私保护](../operate/inference-protection.md)。

### 2. 让 Pi 指向 gateway

在 `~/.pi/agent/models.json` 中添加指向 gateway `/gateway/v1` 的 provider（使用 `api: "openai-responses"`），并将 gateway 的 `PC_GATEWAY_API_KEY` 导出为环境变量 `PC_GATEWAY_KEY`：

```json
{
  "providers": {
    "powercontext-gateway": {
      "baseUrl": "http://127.0.0.1:8787/gateway/v1",
      "api": "openai-responses",
      "apiKey": "$PC_GATEWAY_KEY",
      "models": [{ "id": "approved-model", "contextWindow": 80000, "maxTokens": 32000 }]
    }
  }
}
```

使用 `/model` 或 `pi --provider powercontext-gateway --model approved-model` 选中该模型。

- **容量与压缩阈值**：gateway 单请求上限为 1 MiB（包含注入上下文与成本指引，无法通过配置调高；到达即超限返回 HTTP 413，注入后超限返回 HTTP 403 `request_payload_too_large`），见 [Gateway 字节容量](../operate/deploy-server.md#gateway-字节容量)。enforcing 模式下 Core 的示例目标会在超过约 368,000 字节（`400000 - 32000`）时触发 `context_window_exceeded`。由于 Pi 每次发送完整会话历史，请合理设置 `contextWindow` 让 Pi 提前触发压缩：Pi 会在每轮结束后检测上下文是否超过 `contextWindow - compaction.reserveTokens`（默认 16384），示例中的 `80000` 会在约 63,616 token（约 254 KB）时触发压缩，非 enforcing 模式下设为 `128000` 会在约 111,616 token（约 446 KB）时触发，为注入块与工具结果留出充足余量（设置过小会导致频繁压缩）。
- **使用 Responses API**：Pi 始终发起流式请求。在 Responses 路由上，gateway 以非流式调用上游模型后再重放流式结果，可正常完成检查与采集；若使用 `openai-completions`，enforcing 模式的 Core 会拦截流式响应并返回 HTTP 400（非 enforcing 模式原样放行并在 `PC_GATEWAY_SEDIMENT=on` 时采集完成回合）。
- **组合部署转发**：在组合部署（`PC_GATEWAY_CORE_UDS`）中，gateway 会携带客户端自身凭据转发 Core API 请求，因此 `POWERCONTEXT_PI_BASE_URL` 可直接指向 gateway 地址。

### 3. 关闭 package 的提示词召回和采集

启动 Pi 前关闭扩展侧的提示词召回与采集，并指定 gateway provider：

```bash
export POWERCONTEXT_PI_PROMPT_RECALL=false
export POWERCONTEXT_PI_CAPTURE_PROMPTS=false
export POWERCONTEXT_PI_GATEWAY_PROVIDER=powercontext-gateway
pi
```

关闭召回后，扩展不再发起 `prepare` 请求、不向 system prompt 追加上下文，也不提供 `pc_prepare_context` 工具；其余 `pc_*` 工具、`/pc` 命令与边界 flush 正常可用（若保留 `POWERCONTEXT_PI_CAPTURE_PROMPTS=true` 仍会采集提示词）。

- **自动附带会话与内部轮次头**：扩展会在每个模型请求中附带 `X-PowerContext-Conversation-ID`（Pi 会话 ID），并为压缩及分支摘要请求添加 `X-PowerContext-Turn: internal`（使 gateway 跳过准备、注入与采集，仅过 Core 检查）。即使未附带会话头，组合部署也可从完整历史前缀推导会话；显式会话头可区分同前缀会话并在重启后保持连续。Pi 会将这些头发送给所选的任意 provider，见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)。
- **旧会话迁移**：修改配置后请重启 Pi。只要旧会话尚未把历史 `pc_prepare_context` 工具结果复制进压缩或分支摘要，gateway 都会自动将其替换为占位文本；若已进入摘要文本导致 Core 拒绝，请开启新会话。

- **Gateway Provider Scope 透传**：`POWERCONTEXT_PI_GATEWAY_PROVIDER` 指定 `models.json` 中指向 gateway 的 provider。关闭召回后，扩展会为该 provider 的每个请求（含摘要请求）自动附带工作区 Scope 请求头 `X-PowerContext-Scope-ID`（即 `/pc` 打印的 Scope，按每条提示词重新解析并沿用于整轮工具循环及排队的 steer/follow-up 消息，binding 变更自下一条提示词生效），其他 provider 不带该头。扩展通过内部请求头识别对应 provider 并在发出前移除，因此运行中切换模型时 Scope 随之跟随；注意后注册同一 provider 请求头的扩展会覆盖先注册者。未设置该变量，或扩展因该 provider 的请求头被后注册的扩展覆盖而无法识别其请求时，这些请求不带 Scope 请求头，gateway 使用 `PC_GATEWAY_DEFAULT_SCOPE`。
- **Scope 不可用时标记为内部轮次**：扩展无法解析工作区 Scope，或解析出的 Scope ID 不符合[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)中的请求头语法时，这条提示词发往该 provider 的请求改带 `X-PowerContext-Turn: internal`，不带 Scope 请求头和会话请求头；下一条提示词会重新解析 Scope。gateway 不为 internal 请求准备或注入上下文，也不采集它，因此这一轮既没有召回，也不会被采集，而不是改在 `PC_GATEWAY_DEFAULT_SCOPE` 中准备和采集。gateway 发送请求之前和放行响应之前，Core 仍会在 `PC_GATEWAY_DEFAULT_SCOPE` 中检查该请求。解析失败报告为诊断 `gateway_scope`；不支持的 ID 报告为诊断 `gateway_scope`，原因为 `scope_id_unsupported`，且不回显 ID。

### 4. 配置 gateway

在组合部署（`PC_GATEWAY_CORE_UDS`）下启动 gateway，并配置以下变量：

- `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 与 `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES`：分别设为目标 `endpoint` 与供应商密钥（未配置 URL 时 Responses 路由返回 HTTP 501 `responses_route_disabled`）。
- `PC_GATEWAY_API_KEY`：设为 Pi 发送的 `apiKey`（监听非环回地址时必填）。
- `PC_GATEWAY_CORE_TOKEN`：Core 启用鉴权时配置对应服务身份。
- `PC_GATEWAY_SEDIMENT=on`：由 gateway 将完成的轮次采集为 Source。
- `PC_GATEWAY_DEFAULT_SCOPE`：设为不带 Scope 请求头的请求所用的 Scope。未设置 `POWERCONTEXT_PI_GATEWAY_PROVIDER` 时，将其设为扩展为当前工作区解析出的 Scope（可通过 `/pc` 查看）。

Core 启用鉴权时，请在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）上为 `PC_GATEWAY_CORE_TOKEN` 授予 `server.observer`，并在 `PC_GATEWAY_DEFAULT_SCOPE` 及所有工作区 Scope 上授予 `scope.contributor`（含 `scope.read`；开启采集时须使用 `scope.contributor` 而非 `scope.viewer`）。注意 gateway 密钥本身不限制客户端选择 Scope，任何可访问 gateway 的客户端均可使用凭据有权访问的任意 Scope。详见[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)与[网关认证边界](../operate/deploy-server.md#网关认证边界)。

## 使用显式工具和命令

`powercontext-project-context` Skill 会指导何时调用原生 `pc_*` 工具：

- **Memory 维护**：`pc_search`、`pc_memory_list`、`pc_memory_get`、`pc_memory_revise`、`pc_memory_retire`、`pc_memory_changes`、`pc_stats`、`pc_remember`、`pc_prepare_context`（仅召回开启时提供）、`pc_capture_source`。
- **Handoff 与工作连续性**：`pc_handoff_activate`、`pc_handoff_prepare`、`pc_handoff_finalize`、`pc_handoff_commit`、`pc_handoff_continue`、`pc_work_contract`、`pc_handoff_current`、`pc_handoff_acknowledge`、`pc_task_outcome`。
- **Topic Memory、Experience、Skill 与 Candidate**：`pc_topic_search`、`pc_topic_get`、`pc_experience_generate`、`pc_skill_generate`、`pc_experience_get`、`pc_skill_get`、`pc_review_list`、`pc_review_get`。
- **External Skill**：`pc_external_scan`、`pc_external_list`、`pc_external_resolve`、`pc_external_import`（仅在明确确认后导入或 fork）。

Candidate 查看工具仅用于只读检查，不包含审批、安装或执行操作；Topic Memory 查询只读，结果仅作历史参考。

所有持久化写入在交互式 Pi 会话中均须经交互确认（无交互 UI 时拒绝写入），返回的 Handoff、引用和结果须按原值传递（`handoff_receipt_ref` 只能引用已接受的 committed Handoff Receipt）。

使用 `/pc help` 查看命令列表，使用 `/pc` 查看 Scope 和采集状态。会话控制命令见[控制提示词采集](#控制提示词采集)。
也可以使用 `/pc doctor`、`/pc search <query>`、`/pc remember <text>`、`/pc flush` 和 `/pc stats` 直接检查状态或操作记忆。

## 连接启用鉴权的 Server

在受保护环境中启动开启鉴权的 Server：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

在设置好 `POWERCONTEXT_PI_AUTHORIZATION`（完整请求头）或 `POWERCONTEXT_CLIENT_API_TOKEN`（裸 token）的环境中运行 `setup`：

```bash
export POWERCONTEXT_PI_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup pi
```

`setup` 会将与 Server URL 绑定的凭据写入 `$PI_CODING_AGENT_DIR/powercontext/credentials.json`（默认 `~/.pi/agent/powercontext/credentials.json`），后续启动 Pi 无需再次导出。

若 URL 变更、文件损坏或 POSIX 权限过宽，扩展会忽略已保存凭据。启动时环境变量 `POWERCONTEXT_PI_AUTHORIZATION` 会覆盖文件凭据而不落盘；不带 token 重跑 `setup` 保留现有凭据，提供新 token 则更新。

请勿将凭据写入 `POWERCONTEXT_PI_BASE_URL`。环回地址默认允许明文 HTTP；非环回 Server 请使用 HTTPS 或显式设置 `POWERCONTEXT_PI_ALLOW_INSECURE_HTTP=true`（HTTPS 证书校验始终开启）。详情见[连接远程 Server](../operate/connect-remote-server.md)。

## 验证安装

```bash
powercontext doctor
powercontext doctor pi
```

`doctor pi` 会校验 Pi 可执行文件及扩展包注册状态；修改环境变量后需重启 Pi 生效。

## 移除 package

```bash
powercontext setup pi --remove
```

该命令会调用 `pi remove` 注销扩展包，并删除副本、已保存凭据与 Pi 连接（保留其他 Pi 包）。若 `PATH` 中找不到 Pi CLI，命令会输出手动 `pi remove` 指令；移除细节见 [CLI](../develop/interfaces.md#cli)。

## 环境变量

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_PI_BASE_URL` | `http://127.0.0.1:8000` | Server base URL |
| `POWERCONTEXT_PI_ALLOW_INSECURE_HTTP` | `false` | 显式允许非环回明文 HTTP |
| `POWERCONTEXT_PI_SCOPE_ID` | 未设置 | 在 workspace binding 和 Server 默认值之前显式选择已有 Scope |
| `POWERCONTEXT_PI_AUTHORIZATION` | 未设置 | package HTTP 请求使用的完整 `Bearer <token>` header；覆盖 setup 保存的凭据 |
| `POWERCONTEXT_PI_CAPTURE_PROMPTS` | `true` | 把符合条件的用户提示词采集为 Source 证据 |
| `POWERCONTEXT_PI_PROMPT_RECALL` | `true` | 为每条提示词准备并添加上下文，并提供 `pc_prepare_context`；`false` 时把提示词时上下文交给 gateway，并发送 gateway 会话请求头和轮次请求头 |
| `POWERCONTEXT_PI_GATEWAY_PROVIDER` | 未设置 | 经由 gateway 的 Pi provider；关闭提示词召回时，只有它的请求以 `X-PowerContext-Scope-ID` 携带 workspace Scope，package 没有可用的 Scope 时带 `X-PowerContext-Turn: internal` |
| `POWERCONTEXT_PI_REQUEST_TIMEOUT_MS` | `3000` | 单请求超时，单位毫秒 |
| `POWERCONTEXT_PI_HTTP_BUDGET_MS` | `6000` | 召回/采集共享 HTTP 时间预算，单位毫秒 |
| `POWERCONTEXT_PI_MAX_BYTES` | `8000` | 请求并校验的 PreparedContext byte 上限（`512`–`32768`） |
| `POWERCONTEXT_PI_FLUSH_ON_CAPTURE` | `false` | 在 prompt hook 中等待已采集 Source 的处理 |
| `POWERCONTEXT_PI_FLUSH_MAX_CALLS` | `4` | 一个 lifecycle 边界内所有 pending Scope 共享的最大 flush 调用次数 |
| `POWERCONTEXT_PI_DIAGNOSTICS` | `off` | 失败诊断输出：`off`、`stderr`，或写入 JSON 行的绝对文件路径（支持 `~/`） |

如果 package 拒绝了某个变量或已保存的客户端配置，Pi 仍会启动，但 PowerContext 扩展不生效：
`pc_*` 工具和 `/pc` 不会注册，package 自身也不会召回或采集。每次会话开始时会显示一条警告，指出第一个被拒绝的设置及其可接受的值，
但不会显示被拒绝的值：

```text
Warning: The PowerContext extension is off for this session. POWERCONTEXT_PI_PROMPT_RECALL must be a boolean (true/false, 1/0, yes/no, on/off). Correct it, then restart Pi.
```

print 和 JSON 模式把这条警告写入标准错误，RPC 模式以 `notify` 请求发送。
无论 `POWERCONTEXT_PI_DIAGNOSTICS` 如何设置，这条警告都会出现。

发往 gateway provider 的模型请求仍会照常发送，但不带 package 的 Scope 请求头。
因此 gateway 会在 `PC_GATEWAY_DEFAULT_SCOPE` 而不是工作区 Scope 中准备这些轮次；
设置 `PC_GATEWAY_SEDIMENT=on` 时，也会采集到该 Scope。

> [!TIP]
> Base URL 不能包含凭据、query 或 fragment。由于 Pi 的 TUI 通过光标定位在 stdout 渲染，写入 stderr 会落在输入栏中，因此失败诊断默认关闭；排查时请将 `POWERCONTEXT_PI_DIAGNOSTICS` 设为绝对文件路径并重启 Pi。

## 自动输入隐私

捕获默认值、关闭方式、凭据识别范围及只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。命中凭据规则的输入会跳过捕获，已写入的 Source 正文和事件身份保持不变。
