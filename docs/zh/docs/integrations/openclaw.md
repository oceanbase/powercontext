---
title: OpenClaw
description: 为 OpenClaw 安装 PowerContext memory 插件，并控制召回、采集、scope 和持久化写入。
status: community
icon: openclaw
---

# OpenClaw

`community`

PowerContext 为 OpenClaw 提供原生 Memory 插件，支持 `before_prompt_build` 自动召回、`agent_end` 与 `before_compaction` 自动采集、会话结束 flush 以及 5 个显式 Memory 工具。

## 安装或刷新插件

从同一个 `master` revision 安装 CLI 和插件：

```bash
uv tool install --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"
powercontext setup openclaw
```

未显式指定地址时，`setup` 会读取环境变量与已保存的客户端配置（均未配置时默认 `http://127.0.0.1:8000`）。使用本地仓库安装时可传入 `--source`：

```bash
powercontext setup openclaw --source .
```

`setup openclaw` 会完成以下安装与初始化（不启动 PowerContext Server）：

- 通过 `pnpm` 构建并打包插件，再调用 `openclaw plugins install --force --no-enable <archive>` 安装归档。
- 仅补充缺失的激活配置：启用插件、设为 `memory` 插槽、开启 `autoRecall`/`autoCapture` 与会话访问、首次激活时将 PowerContext 工具加入 `tools.alsoAllow`，并重启 OpenClaw gateway。
- 保留既有偏好：若已显式禁用或拒绝插件、在非空 `plugins.allow` 中排除了它，或选择了其他 memory 插件，安装器不会强行覆盖。

启动 PowerContext Server 后开启新会话：

```bash
powercontext server run
openclaw
```

> [!NOTE]
> 本集成要求 OpenClaw 2026.8.1-beta.2 或更高版本。在 `plugins install` 不支持 `--no-enable` 的版本（如 2026.8.1）上，`setup` 会提前校验冲突并使用 `--accept-capabilities`（如支持）安装；若连接配置步骤中断，排查后重跑 `setup` 即可。

## 数据流与捕获控制

插件配置位于 `plugins.entries.memory-powercontext.config`。`autoRecall` 和 `autoCapture` 默认均为 `true` 且相互独立；修改配置后需重启 OpenClaw gateway 生效。

| 事件/入口 | 发送的数据 | 直接接收方 | 默认/触发条件 | 关闭方式 | 关闭后影响 |
| --- | --- | --- | --- | --- | --- |
| `before_prompt_build` | 最新用户文本（或从 prompt 兜底提取的文本），识别出的凭据替换为 `[REDACTED]` 后去掉首尾空白，超过 8192 个字符或 8192 个 UTF-8 字节时保留同时满足两项上限的最近文本；以及 Scope 和 prepare 预算 | 配置的 PowerContext Server；返回上下文进入宿主模型请求 | `autoRecall=true`，符合条件的私密会话 | `autoRecall=false` | 停止自动准备/注入；捕获和显式工具仍独立工作 |
| 成功的 `agent_end` | 加上 `User:` 前缀的最新用户文本、确定性 Source ID 和来源元数据；文本含有识别出的凭据时不发送 | 配置的 PowerContext Server | `autoCapture=true`，符合条件的私密会话 | `autoCapture=false` | 停止新增自动 Source；召回和显式写入仍可用 |
| `before_compaction` | 捕获启用时发送同样有界的最新用户 Source；发送 Scope 执行有界 flush | 配置的 PowerContext Server | best-effort 边界事件 | `autoCapture=false` 关闭新增捕获，不关闭 pending flush | 仍可 flush 已接受的 position；不会阻止压缩 |
| `session_end` / `gateway_stop` | 用于 flush 已接受 pending position 的 Scope；不发送新 transcript | 配置的 PowerContext Server | 存在 pending position 且 extraction 可用 | 没有独立的 flush 关闭设置 | 关闭捕获会阻止新增 Source，但不会取消已有 pending 工作 |
| 显式 search/get/store/revise/retire | 请求的 query、引用或修改载荷 | 配置的 PowerContext Server | 显式工具执行，受宿主控制和访问检查约束 | 不调用，或在 OpenClaw 中限制工具 | 自动召回/捕获开关不会关闭显式工具 |

### 捕获边界与隐私策略

- **会话与长度上限**：自动捕获排除 group、channel 和 incognito 会话。`captureMaxChars` 默认 `4000`（范围 `128`–`20000`）；加 `User: ` 前缀后的最新用户文本超限时按 JS 字符串长度截断，不上传完整 transcript。
- **凭据脱敏与跳过**：遵循[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)，覆盖常见凭据赋值、`Authorization`/`Cookie` 请求头、Bearer 与服务商 token、私钥及 `tokenEnv` 凭据。召回查询截断前替换为 `[REDACTED]`；自动捕获截断前检查全文，命中即整条跳过。
- **完全静默**：如需阻止自动路径发送任何 prompt 文本，请同时关闭 `autoCapture=false` 与 `autoRecall=false`（显式工具仍独立可用）。

### 数据流向与保护配置

OpenClaw 集成的数据流分三步：OpenClaw 向 PowerContext Server 发送查询、Source 与显式请求；Server 按配置调用 embedding、reranking 或 generation 后端；返回的历史上下文注入后进入 OpenClaw 配置的推理模型。

推理隐私保护默认 `disabled`（`shadow`/`advisory` 仅记录观察）；如需拦截敏感外发并校验载荷，请按[配置](../operate/configuration.md)、[推理保护](../operate/inference-protection.md)与[上下文准入](../operate/context-protection.md)启用 `enforcing` 模式并配置受支持目标。

Source 写入与后台提取解耦：关闭 generation 仅暂停自动提取，调整开关也不会删除历史 Source、Memory、revision 或 trace。

### 召回与显式工具

开启自动召回后，插件在每次构建 prompt 前以 8000-byte 预算调用一次 `POST /v1/context/prepare`，返回内容标为历史证据（当前指令与仓库规范优先）。私密会话的用户提示词按确定性 Source ID 幂等采集，Server 故障时自动降级放行。

插件提供 5 个显式 Memory 工具：`powercontext_memory_search`、`powercontext_memory_get`、`powercontext_memory_store`、`powercontext_memory_revise` 和 `powercontext_memory_retire`（写工具受 OpenClaw 工具策略控制）：

- `search` 调用 `/v1/memory/search`（查询上限 8192 字符，返回数量 1–50，默认 10）。
- `get` 直接读取精确的 Atomic Memory Artifact 版本（单次最多返回 120 行、12,000 字符），不经过 `/v1/context/prepare`。

`powercontext_memory_get` 返回正文片段，有剩余内容时还会返回续读位置。
如果一行超过输出预算，沿用原来的 `path` 和 `from`，并把 `nextOffset` 作为 `offset` 传入。
该偏移量按起始行内的 UTF-16 代码单元计数。同一行的片段直接拼接。
工具返回 `nextFrom` 时，把它作为 `from` 传入，省略 `offset`，并用换行符拼接两段正文。

### 压缩前 checkpoint

插件通过 `before_compaction` 事件执行 **best-effort** 压缩前 checkpoint：

- **幂等与确认**：解析一次 Scope 并按规范化 JSON 流式哈希派生确定性 Source ID（不生成全量 transcript 中间字符串），再对同一 Scope 执行有界 flush；仅当合法响应满足 `current_cursor >= position` 时，才将该 position 移出 pending 集合。
- **预算与优先级**：每个边界默认 1 秒总预算，最多调用 `flushMaxCalls` 次（默认 `4`，范围 `1`–`16`；单次超时 `timeoutMs` 默认 `2500` ms）。关闭事件（`session_end`/`gateway_stop`）优先于未开始的压缩前任务；预算耗尽时输出不含正文的 `deadline_exceeded` 诊断并保留 pending position。由于 OpenClaw 在 `before_compaction` 异常后仍会继续压缩，本集成属于 `best_effort`。

### 由当前模型选择值得长期保留的轮次

上表描述默认的 `auto` 模式。试用 `intent` 时，请将以下字段合并到 `plugins.entries.memory-powercontext.config`，并使用启用鉴权的端点。宿主需内置 `node:sqlite`。允许此插件访问对话、注入提示词，在工具策略中放行 `powercontext_mark_turn`（例如将其追加到 `tools.alsoAllow`），然后重启 gateway。

```json
{
  "autoCapture": true,
  "capture": {
    "mode": "intent",
    "userMessages": true,
    "agentReplies": false,
    "toolResults": false
  }
}
```

符合条件的私有会话即使关闭了 `autoRecall` 也会收到简短的选择标准。对已经确定的验证方法，当前模型可以调用 `powercontext_mark_turn({"kind":"decision"})`。普通状态问询应跳过。本地标记只接受 `preference`、`decision` 或 `finding`，不会确认上传。插件将成功的 `after_tool_call` 与已鉴权的 Scope 及宿主的 Agent、会话键、会话 ID、运行 ID 匹配。缺少匹配事件时跳过本轮。插件不会另行调用分类模型。

在 OpenClaw 2026.8.1 上，仅成功的 `agent_end` 可将已标记轮次作为 Source 入队。`before_compaction` 仍可刷新此前已接受的位置。启用的文本取自当前提示词、匹配的标记工具结果之后的最终助手回复，以及 `read` 或 `exec` 的成功文本结果，最多八条，每条 2,000 字符。合并后按 `captureMaxChars` 截断。元数据包括 Agent、不透明会话 ID、运行 ID、类型和时间。凭据检查在截断前执行，敏感提示词导致整轮跳过，敏感的可选字段单独跳过。检查无法识别所有秘密。

活动轮次保存在内存中，有效期 30 分钟，访问时检查。请保护宿主状态目录下的 `memory-powercontext-intent-v1/capture.sqlite`。队列最多保留 64 条已选的**明文**内容，有效期 24 小时，访问时清理。后台任务复核绑定，以固定 Source ID 重试暂时性错误，可在 gateway 重启后继续。对已入队的内容，若 SQLite 短时锁定导致无法取出任务或记录回执，后台任务会退避后自行复查队列，无需新对话。服务暂时不可用时可复用同一进程五分钟内验证过的匹配 Scope。冷启动缺少绑定、鉴权拒绝或队列已满时可能跳过采集。回复无需等待上传和提取。Scope 解析与已开启的召回仍可能访问 Server。

设置 `autoCapture=false` 可停止自动选择和新一轮投递。显式保存和独立 gateway 采集各有开关。移除 `capture` 与额外的工具权限并重启，即可恢复默认行为。

重启会清除会话使用过 `intent` 的内存记录。恢复自动采集后，如果宿主在压缩前提供了历史消息，且最后一条用户消息是此前未标记的问询，插件可能采集这条问询。

## 选择 memory Scope

插件在每次操作前请求 Server 按以下顺序解析已有 Scope：

1. 插件显式配置的 `scopeId`。
2. OpenClaw session、按 host 顺序排列的 active project，以及 agent identity 的持久化绑定。
3. Server 默认 Scope。

`agent_end` 采集使用对应 run 的 active project，`before_compaction` 使用该会话最近一次 prompt 的 project，从而命中同一绑定。插件不会自行根据路径或名称创建 Scope；如需固定所有 OpenClaw 操作使用特定 Scope：

```bash
openclaw config set plugins.entries.memory-powercontext.config.scopeId scp_0123456789abcdefghjkmnpqrs
openclaw gateway restart
```

未配置 `scopeId` 时，如需保留特定宿主身份选择，请在 Server 端预先创建持久化绑定，否则使用 Server 默认 Scope。

## 连接启用鉴权的 Server

在受保护环境中启动开启鉴权的 Server：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

插件从 `tokenEnv` 指定的环境变量（默认 `POWERCONTEXT_CLIENT_API_TOKEN`）读取 Bearer token。请将该变量写入 OpenClaw Gateway 服务环境或 `~/.openclaw/.env`，收紧权限后重启 Gateway：

```dotenv
POWERCONTEXT_CLIENT_API_TOKEN=<同一个 token 的值>
```

```bash
chmod 600 ~/.openclaw/.env
openclaw gateway restart
```

切勿将凭据写入端点 URL。环回地址默认允许明文 HTTP；连接非环回端点请使用 HTTPS，或显式设置 `POWERCONTEXT_OPENCLAW_ALLOW_INSECURE_HTTP=true`（或插件配置 `allowInsecureHttp`），HTTPS 证书校验始终开启。详情见[连接远程 Server](../operate/connect-remote-server.md)。

### 为插件信任私有 CA

当私有 CA 签发 Server 证书，而该 CA 不在 Gateway 的默认信任库中时，让插件使用 PEM CA 包：

```bash
openclaw config set plugins.entries.memory-powercontext.config.caFile /etc/powercontext/private-ca.pem
openclaw gateway restart
```

`caFile` 只在该插件的 HTTPS PowerContext 请求中，将 CA 包追加到 Node.js 默认根证书。它不会改变 Gateway
进程的信任库、其他插件或明文 HTTP 请求。保持未配置时继续使用 Node.js 默认证书校验。该文件必须包含 PEM 证书，
并且 Gateway 进程可读；文件不可读、证书并非由该 CA 签发以及主机名不匹配仍会使请求失败，并作为 PowerContext
请求错误报告。仅当 Gateway 进程中的每个请求都应信任该 CA 时才改用 `NODE_EXTRA_CA_CERTS`。

## 把提示词时上下文交给 gateway

这里的 PowerContext gateway（`pc-gateway`）部署在 OpenClaw 与上游模型之间（注意与 OpenClaw 自身的 Gateway 服务区分）。

当模型请求经过 PowerContext gateway 时，由 gateway 为每次模型调用准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 会自动采集完成轮次。

Core 在所有隐私模式下都会校验经 gateway 转发的请求，拒绝非 gateway 注入的 `prepared-context` 块（Core 返回 HTTP 422，gateway 返回不可重试的 HTTP 400 `gate_rejected`，`reason_codes` 为 `["context-binding-required"]`）。插件的召回在返回内容时会向该次提示词添加这样的块，因此 Scope 中尚无相关记忆时请求可以通过，召回命中后则会被拒绝。经过 gateway 时需关闭插件自身的 `autoRecall` 和 `autoCapture`，并重启 OpenClaw Gateway：

```bash
openclaw config set plugins.entries.memory-powercontext.config.autoRecall false --strict-json
openclaw config set plugins.entries.memory-powercontext.config.autoCapture false --strict-json
openclaw gateway restart
```

显式 Memory 工具仍可正常使用（它们不生成 `prepared-context` 块）。修改开关后请开启新的 OpenClaw 会话，避免旧会话 transcript 中残留插件此前注入的上下文。如果 OpenClaw 直连模型、请求不经过 gateway，请保持默认开启。

在 `~/.openclaw/openclaw.json` 中添加一个指向 gateway `/gateway/v1`、`api: "openai-responses"` 的 provider，并将 `PC_GATEWAY_API_KEY` 导出为 `~/.openclaw/.env` 中的 `PC_GATEWAY_KEY`：

```json5
{
  models: {
    providers: {
      "powercontext-gateway": {
        baseUrl: "http://127.0.0.1:8787/gateway/v1",
        apiKey: "${PC_GATEWAY_KEY}",
        api: "openai-responses",
        models: [
          { id: "approved-model", name: "Approved model", contextWindow: 128000, maxTokens: 32000 },
        ],
      },
    },
  },
}
```

### 路由、容量与环境配置

- **使用 Responses 路由**：在 `openai-responses` 路由上，gateway 以非流式调用上游模型，完成检查与采集后重放流式事件；若使用 `api: "openai-completions"`（Chat Completions 路由），gateway 在非 enforcing 模式下原样放行流式响应并在 `PC_GATEWAY_SEDIMENT=on` 时拼接采集完成回合，enforcing 模式下则会拦截流式响应并返回 HTTP 400。
- **控制 `contextWindow` 触发提前压缩**：PowerContext gateway 的单请求大小上限为 1 MiB（包含注入上下文与成本指引，无法通过配置调大；到达即超限返回 HTTP 413，注入后超限返回 HTTP 403 `request_payload_too_large`），见 [Gateway 字节容量](../operate/deploy-server.md#gateway-字节容量)。由于 OpenClaw 每次发送完整会话历史，建议将 `contextWindow` 设得足够低（OpenClaw 在每轮结束后、下一轮前于上下文超过 `contextWindow` 减去至少 20000 token 预留时触发压缩；示例中的 `128000` 会在约 108,000 token / 约 432 KB 时触发压缩，为注入上下文、工具结果和 JSON 开销留出充足余量）。
- **Core 模式与目标**：由于 OpenClaw 不向自定义 provider 发送 `store` 字段，请让 Core 运行在非 enforcing 模式（`disabled`、`shadow` 或 `advisory`），变更模式后须重启 gateway。无论何种模式，Core 均须为 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）配置受支持目标（否则以 `target_unsupported` 返回 HTTP 400），见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。
- **环境变量与鉴权**：设置 `PC_GATEWAY_UPSTREAM_URL_RESPONSES`、`PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` 和 `PC_GATEWAY_SEDIMENT=on`。Core 启用鉴权时，将 `PC_GATEWAY_CORE_TOKEN` 设为服务身份，在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应 Server 资源上授予 `server.observer`，并在目标 Scope 上授予 `scope.contributor`（包含 `scope.read`；仅 `scope.viewer` 无法写入采集内容）。
- **Scope 与会话推导**：由于 provider 的静态 `headers` 对所有会话相同，可将插件 `scopeId` 设为目标 Scope，并在 `powercontext-gateway` provider 中加入 `headers: { "X-PowerContext-Scope-ID": "<scope-id>" }` 或直接设置 `PC_GATEWAY_DEFAULT_SCOPE`（切勿在静态 `headers` 中写入固定 `X-PowerContext-Conversation-ID`，否则所有会话会被合并为同一会话）。OpenClaw 2026.8.1 不会向自定义端点发送会话头，在组合部署（`PC_GATEWAY_CORE_UDS`）下 gateway 会从完整历史前缀推导会话用于当前进程内重放（系统提示词与首条消息相同的会话会共享推导 ID，且无会话头时不支持重启后会话延续与前缀提取）；独立部署的 gateway（`PC_GATEWAY_CORE_BASE`）须设置 `PC_GATEWAY_INJECTION=on` 才会注入。详见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)、[网关认证边界](../operate/deploy-server.md#网关认证边界)和[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。

## 验证安装

```bash
powercontext doctor
powercontext doctor openclaw
```

`doctor openclaw` 会检查 OpenClaw CLI 是否存在，以及 `openclaw plugins list --enabled --json` 是否将 `memory-powercontext` 报告为已加载并选中 `memory` 插槽。修改 PowerContext 配置后需重启 OpenClaw gateway。

## 移除插件

由于 `setup` 通过 `openclaw config` 修改了 `memory` 插槽与工具白名单且未保留原始快照，`powercontext setup openclaw --remove` 暂不支持自动回滚。如需卸载，请使用 OpenClaw 原生的插件卸载命令。
