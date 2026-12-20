---
title: ZCode
description: 安装 PowerContext ZCode 插件，验证自动生成 Memory、新会话召回和 MCP 记忆读写。
status: community
icon: zai
---

# ZCode

`community`

PowerContext 为 [开源 ZCode CLI](https://github.com/zai-org/ZCode) 与 ZCode Windows 桌面版提供集成插件，通过 `UserPromptSubmit`、`SessionStart`、`Stop` Hook 及原生 MCP 工具接入自动上下文召回、提示词采集、Memory 读写和 Handoff 工作流。

可重复执行的 CLI 验收套件见 [ZCode 验收说明](https://github.com/oceanbase/powercontext/tree/master/integrations/zcode/acceptance)。

## 安装匹配的 Server 和插件

先安装开源 ZCode CLI 或官方 macOS/Windows 桌面版，并确保 Hook 可通过 `PATH` 找到 Node.js 24 或更高版本。使用同一个 PowerContext 源码目录提供 Server 与插件以保持契约一致：

```bash
powercontext setup zcode --source /path/to/powercontext
```

若通过 GitHub 源安装，请用 `--source owner/repository --ref <git-ref>` 指定与已安装 Server 相同的 commit 或发布 tag（避免使用动态移动分支造成两端版本不一致；省略 `--source` 时使用默认 PowerContext 仓库）。

安装器会将插件复制到 `~/.zcode/cli/plugins/powercontext`，并将路径添加到 `~/.zcode/cli/config.json` 的 `plugins.dirs`（保留既有模型、Provider 与其他插件配置；重复运行会更新插件副本）。安装器依次检查 `ZCODE_CLI_BIN`、`PATH` 中的 CLI 与桌面版默认路径（macOS 检查 `/Applications/ZCode.app` 及 `~/Applications/ZCode.app` 内的 `Contents/Resources/glm/zcode.cjs`；Windows 检查 `%LOCALAPPDATA%\Programs\ZCode\ZCode.exe`）。使用源码构建的 CLI 或自定义安装路径时，先设置 `ZCODE_CLI_BIN`：

```powershell
$env:ZCODE_CLI_BIN = 'C:\path\to\ZCode\apps\zcode-cli\packages\cli\dist\zcode.cjs'
powercontext setup zcode --source 'C:\path\to\powercontext'
```

安装完成后请完全退出 ZCode（包括 Windows 系统托盘进程）并重新打开，以确保重新加载插件。

## 启动 Server 和宿主

如需自动从 Source 提取 Memory，请先为独立运行的 Server 配置 Generation、Source 窗口与 Memory 定时处理：

```bash
powercontext config init --output powercontext.env
```

例如，使用 Z.ai GLM Coding Plan API Key 为编程项目配置 `powercontext.env`（注意勿将密钥文件提交至 Git）：

```dotenv
POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:glm-5.3-flash
OPENAI_BASE_URL=https://api.z.ai/api/coding/paas/v4
OPENAI_API_KEY=<你的 Coding Plan API Key>
POWERCONTEXT_SERVER_RUNTIME_SCHEDULE_SECONDS=60
POWERCONTEXT_SERVER_RUNTIME_MEMORY_SCHEDULE_SECONDS=60
```

两个调度均须开启：前者处理已采集的 Source 窗口，后者执行 Memory 生成。

> [!NOTE]
> BigModel 国内 Coding Plan 的 `OPENAI_BASE_URL` 应使用 `https://open.bigmodel.cn/api/coding/paas/v4`（Coding Plan 专用端点不可与通用端点混用，见 [ZCode 官方模型配置](https://zcode.z.ai/cn/docs/configuration)）。`ZCODE_CODING_PLAN_API_KEY` 不会自动映射为 Server 的 `OPENAI_API_KEY`。

校验配置并启动 Server：

```bash
powercontext config validate --env-file powercontext.env
powercontext server run --env-file powercontext.env
```

> [!TIP]
> 对已有持久化数据库首次开启 Generation 处理时，若启动提示 `incompatible_processing_configuration`，请先执行只读 `powercontext server processing-migrate --action plan --env-file powercontext.env`，备份数据库并停止旧 Server/Worker 后按[后台处理状态迁移](../operate/artifact-processing-migration.md)完成 `apply` 与 `verify`（`ready: true` 后再启动）。

未配置生成或向量模型时，Server 仍支持显式 `remember_memory` 写入与全文检索；配置后可在 `/health/ready` 确认 `inference.generation: ready`，详见[配置模型与完整记忆](../get-started/configure-models.md)。

### 远程端点与 Scope 准备

- **端点配置**：Hook 与 MCP 共用安装时保存在 `powercontext.json` 中的 Server URL（默认 `http://127.0.0.1:8000`）。更换地址请重跑 `powercontext setup zcode --server-url https://host --source /path/to/powercontext`（非环回明文 HTTP 须额外传入 `--allow-insecure-http`；仅修改终端中的 `POWERCONTEXT_ZCODE_SERVER_URL` 不会覆盖已安装的 MCP 地址）。
- **HTTPS 与私有 CA**：远程连接应在远端启用访问控制并置于有效证书的 HTTPS 反向代理后；使用私有 CA 时，为 ZCode 进程设置 `NODE_EXTRA_CA_CERTS`（Node 探针共用），Python API 核验设置 `SSL_CERT_FILE`，保持证书校验开启。
- **Scope 与鉴权隔离**：启动 ZCode 前准备好已有 Scope（使用 Server 默认 Scope、workspace/session 绑定或 `POWERCONTEXT_ZCODE_SCOPE_ID`），详见[Scope 与访问控制](../workflows/scopes-and-access.md)。ZCode 自身的模型凭据由宿主管理，与 Server 的 `OPENAI_API_KEY` 相互独立；`powercontext setup --env-file .env zcode` 仅提供安装参数，不会让 ZCode 进程自动加载 `.env`，启动 ZCode 时须确保进程环境中已提供 `POWERCONTEXT_ZCODE_AUTHORIZATION`。

## 诊断安装与运行中的配置

```bash
powercontext doctor zcode --json
```

该命令分别检查 ZCode CLI/桌面版入口、插件注册、Hook 语法、MCP 声明、Server 就绪状态、受保护 API 与 Scope 解析（`ok: true` 仅代表静态与只读检查通过）。修改配置后请完全退出并重启 ZCode，再在新会话中确认 PowerContext 工具已出现。

| 失败项 | 检查方向 |
| --- | --- |
| `zcode` | 确认 CLI 在 `PATH`、`ZCODE_CLI_BIN` 指向构建文件，或官方桌面版安装在可检测路径。 |
| `plugin` | 检查 `plugins.dirs` 中的 PowerContext 路径，以及插件的 `.zcode-plugin/plugin.json`。 |
| `hooks` | 检查 `node --version`、`hooks/hooks.json` 和 `hooks/user_prompt_submit.mjs`。 |
| `mcp` | 检查安装后的 `.mcp.json` 与 `powercontext.json` 是否指向同一 Server，鉴权占位符是否匹配。 |
| `server` | 启动 Server，核对监听地址及 `/health/ready`；这个检查不执行 Memory 读写。 |
| `protected_api` / `scope_probe` | 检查启动诊断进程的鉴权、CA、Scope 权限与显式 Scope（`scope_probe` 报告 `scope_id`、`session_key_used` 与 `matched_key`）；不要关闭证书校验。 |
| `runtime` | 检查实际 data 路径、时间、配置一致性与各阶段状态。 |

## 查询 Hook 运行观察

Hook 会将不含正文的观测状态写入宿主提供的 `ZCODE_PLUGIN_DATA/runtime`（本轮绑定元数据中包含实际的 `status_script` 与 `plugin_data_dir`）：

```powershell
node '<已安装的 status_script>' --cwd (Get-Location).Path --session-id '<精确 session ID>' --data-dir '<实际 plugin_data_dir>'
# 查询该工作区最近历史（不限于当前会话）：
node '<已安装的 status_script>' --cwd (Get-Location).Path --latest --data-dir '<实际 plugin_data_dir>'
powercontext doctor zcode --runtime-data-dir '<实际 plugin_data_dir>' --prepare --json
```

- **状态与阶段**：`powercontext.zcode.runtime-status.v1` 区分 `observed`、`not_observed`、`configuration_mismatch` 与 `invalid_state`（超过 5 分钟记为 `stale`，未写入完成标记记为 `incomplete`，写请求响应丢失记为 `unknown`）。`emitted` 表示 Hook 已写出 `additionalContext` JSON；`accepted` 表示 Server 已返回 Source 回执（后台提取异步进行）；`prepare` 失败不影响 `capture` 成功。
- **探测边界**：`--prepare` 使用固定只读查询探测准备接口，不采集 Source 或写入 Handoff；`mcp` 反映本地安装声明，`mcp_session` 反映最近观测到的会话工具状态。缺失或过期的可选历史不会导致安装/连接检查失败。
- **隔离与保留上限**：记录不包含正文、回答、原始路径、Session ID 或凭据。每类最多保留 64 条已完成记录与未完成尝试（单目录最多枚举 256 个观察文件或 512 个目录项，单条上限 64 KiB），目录不可写时仅降级观测而不阻塞正常 prepare/capture。

## 查看自动执行的证据

ZCode 集成不提供 DSH 风格的 `/pc` 会话内命令，排查会话时请分别核对 Server 请求、Source 记录与模型输入：

| 阶段 | 成功证据 | 说明 |
| --- | --- | --- |
| Scope | resolver 返回已有 `scope_id` | 没有 Scope 时本轮跳过注入和采集。 |
| 准备上下文 | `context/prepare` 返回非空 `ready` | `empty` 表示正常无匹配结果。 |
| 采集 | `sources/content` 返回 `202 accepted`，Source 可按 ID 回读 | Source 已持久化，后台提取由调度器异步执行。 |
| 注入 | 模型请求包含以 `PowerContext context for this request` 开头的历史上下文 | 历史内容仅作参考，当前指令和仓库状态仍优先。 |

Hook 会按 Scope、session、turn 与文本计算幂等 Source ID（若宿主未提供 `turnId`，同会话内重复发送完全相同的文本会复用 Source ID）。超过 4 秒内部总预算（单次请求上限 3 秒，宿主总超时 5 秒）后停止发起新请求，其中 prepare 与采集互相独立降级。

## 会话生命周期与可选边界处理

- **`SessionStart`**：在 `startup`/`clear` 时仅解析 Scope 并记录事件；在 `resume`/`compact` 时使用固定查询 `Current project decisions, constraints, and outstanding work` 准备最多 8000 字节历史上下文（注意 ZCode 部分版本在 `/compact` 时可能不会派发 `SessionStart(compact)` 事件）。
- **可选 `Stop` 边界处理（`boundary_flush`）**：默认 `false`。开启后会在 `Stop` 边界向 `POST /v1/memory/flush` 发送一次有界请求（总预算 1000 ms，网络使用前 800 ms，宿主超时 1500 ms；5 秒 claim 窗口避免重复发送）：

  ```powershell
  $env:POWERCONTEXT_ZCODE_BOUNDARY_FLUSH = 'true'
  powercontext setup zcode --source 'C:\path\to\powercontext'
  # 完全退出宿主并从同一终端重新启动
  ```

  > [!NOTE]
  > 实测边界：ZCode 4.0.0 macOS 桌面版内置 CLI（0.18.0）执行 `/compact` 与 `resume` 会触发 `SessionStart` 并注入准备好的上下文（不额外采集 Source）；开源 CLI 0.16.9 与 Windows 桌面版 3.14.3 执行 `/compact` 暂不触发 `SessionStart(compact)`。开启 `boundary_flush` 后若在桌面版 `Stop` 超时（如 778 ms），仅代表有界处理已停止等待并保留 `unknown`/`pause` 跟踪，不代表后端处理已完成。

  已接受的 Source receipt 按 Scope/session/profile/endpoint 隔离保存（上限 256 条 receipt/tracking、512 个目录项，单条 16 KiB）。若发送 flush 期间超时、断连或响应无效，状态保留 `pause`（记为 `unknown`）以防重复执行；向 Server 核对状态后，运行 `pending_script` 解除暂停：

  ```powershell
  node '<已安装的 pending_script>' resume-flush --cwd (Get-Location).Path --session-id '<精确 session ID>' `
    --data-dir '<实际 plugin_data_dir>' --scope-id '<当前精确 Scope ID>' --accept-unknown-outcome
  ```

  （`claim_busy` 表示需等待当前 claim 窗口结束再运行恢复命令；无法核对归属的损坏 pause 文件不会自动清除。）

## 主动操作的 Scope 与工作流

Hook 会在每轮提供 `current-request binding metadata`，包含当前 Scope、session 与已安装的 `scope.mjs` 路径。在模型调用主动工具前或外部排查时，可执行以下命令核对绑定：

```powershell
$plugin = Join-Path $HOME '.zcode/cli/plugins/powercontext'
node (Join-Path $plugin 'scripts/scope.mjs') resolve --cwd (Get-Location).Path --session-id '<当前精确 session ID>'
```

- 省略 `--session-id` 时仅按 workspace binding 解析（实际会话中若存在 session binding 会优先于 workspace binding）。
- 执行 `bind --scope-id <精确 ID>` 或 `unbind` 修改当前工作区绑定后，重新运行 `resolve` 确认当前生效 Scope（远程工作区模式下不支持本地绑定写入，需显式设置 `POWERCONTEXT_ZCODE_SCOPE_ID`）。
- 插件 Skill 按需加载 Scope/Memory、Work Handoff 与候选审核三份指引：普通交接返回临时载体，明确要求持久里程碑时才提交；修改 Memory 须传入当前 citation，审核候选须传入当前 `expected_version`（发生版本冲突先重读再决策）；工具缺失或失败时应保留未完成状态，不通过 shell 或直接 HTTP 调用绕过宿主机制。

## 验证流程与本地测试

### 1. 验证自动采集、提取与新会话召回

不调用 `remember_memory` 或手动 flush，按以下步骤端到端验证：

1. 准备一个干净的独立 Scope 并绑定至目标 ZCode workspace（或设为 Server 默认 Scope）。
2. 在 ZCode 会话中发送包含独特代号的持久决策或约束，核对 `POST /v1/sources/content` 返回 `202 accepted` 且同一 Scope 下可查到该 Source。
3. 等待 Server Memory 调度处理完成，通过 `POST /v1/memory/entries/list` 或 `POST /v1/memory/search` 找到新生成的条目，核对 `source_refs` 指向第 2 步采集的 Source。
4. 在同一 Scope 下开启全新 ZCode 会话并提问（不带原代号），同时核对该轮 `context/prepare` 返回 `ready`、模型输入包含注入事实，以及最终回答包含正确代号。

### 2. 验证显式写入与新会话召回

1. 在新会话中明确要求调用 `remember_memory`，传入目标 `scope_id` 与合成事实（例如“项目 aurora 的验证颜色是 violet-cedar-1457”），核对工具返回成功回执。
2. 通过 `POST /v1/memory/search` 或 `search_memory` 工具确认可检出该 Memory 条目。
3. 在同一 Scope 下开启全新会话提问该事实，同时核对 `context/prepare` 返回与注入内容。

### 3. 运行本地自动化测试

在仓库源码目录运行插件与宿主集成测试（运行 `host.test.mjs` 时需将 `ZCODE_CLI_BIN` 指向已构建的开源 CLI）：

```bash
node --test integrations/zcode/plugins/powercontext/tests/plugin.test.mjs
node --test integrations/zcode/plugins/powercontext/tests/host.test.mjs
```

CI 自动化配置与报告说明见[可重复 CLI 验收](https://github.com/oceanbase/powercontext/blob/master/integrations/zcode/acceptance/README.md#continuous-integration)。

## 理解插件行为

插件通过两条路径访问同一个 Server：

- **`UserPromptSubmit` Hook**：在模型分析提示词前请求最多 8000 字节的 `PreparedContext`（严格校验后注入），并独立将提示词采集为 Source。
- **原生 MCP 客户端**：加载插件 `.mcp.json` 提供显式 Memory 与 Handoff 工具（首次 Handoff 的 `base` 与 `generation` 可为 `null`，后续调用需原样传递 `PreparedHandoff`；读取结果标为 `untrusted_history`）。

- **Scope 解析顺序**：`POWERCONTEXT_ZCODE_SCOPE_ID` -> session binding -> 当前 checkout 的跨宿主 `shared` workspace binding（优先于旧的 `zcode` workspace binding）-> Server 默认 Scope。Scope ID 为最多 256 个 Unicode 字符的非空白不透明字符串。
- **共享绑定**：`bind` 写入 `shared` 键，本机所有 PowerContext 宿主共用该 Scope；`unbind` 同时删除 `shared` 键与 ZCode 的旧键，其他宿主在该 checkout 上也随之解绑，仍保留升级前单宿主绑定的宿主会改用各自的旧绑定。
- **Worktree 与远程工作区**：未单独绑定的 linked Git worktree 共享主仓库绑定（如需隔离请在 worktree 内单独 `bind` 或 `unbind`）。远程工作区需在启动前设置 `POWERCONTEXT_ZCODE_REMOTE_WORKSPACE=true` 并指定 `POWERCONTEXT_ZCODE_SCOPE_ID`。

<details>
<summary>展开查看清除后恢复共享绑定、清理升级前旧绑定的步骤</summary>

- **恢复共享绑定**：执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`，再对每个宿主执行 `powercontext scope resolve --integration <host> --cwd <DIR>` 核对解析结果，也可对照宿主诊断输出交叉检查。
- **清理升级前的单宿主绑定**：为免以后清除时又改用这些旧绑定，请在主仓库（不是 linked worktree）中，按各宿主当初绑定时的目录与路径写法，逐个宿主执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主仓库重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

</details>

## 排查 MCP 工具与自动 Hook

- **MCP 工具未出现或调用失败**：先完全退出并重启 ZCode，再核对 `plugins.dirs`、插件目录与 `.mcp.json`。在 Windows 上需确保运行桌面版的系统账户对插件目录具有读取权限（用桌面版账户运行 `Test-Path <插件目录>\.zcode-plugin\plugin.json` 验证）。
- **自动 Hook 诊断**：Hook 失败时自动降级放行不阻塞对话，并将脱敏的 `component=powercontext.zcode`、阶段和 `code` 输出至 `stderr`；显式 MCP 写入请以工具返回的成功结果为准：

| code | 含义与恢复 |
| --- | --- |
| `scope_unresolved` | 检查显式 Scope、session/workspace binding 或 Server 默认 Scope。 |
| `server_unavailable` / `timeout` | 检查 Server 是否运行、保存的 URL、网络和请求耗时。 |
| `unauthorized` / `forbidden` | 检查运行中的 ZCode 进程是否取得完整 Authorization header，以及主体权限。 |
| `not_found` / `conflict` | 核对 Scope、路由及相关业务状态。 |
| `invalid_response` / `invalid_server_url` | 核对 Server 响应契约或重新运行 setup 保存有效地址。 |
| `invalid_settings` | 修正取值无效的布尔环境变量，见[环境变量](#环境变量)。 |

## 控制提示词采集

默认开启提示词采集。关闭可在安装时传入 `--no-capture-prompts`，或在启动 ZCode 前设置环境变量（修改后需重启 ZCode 生效；关闭采集不影响召回与显式 MCP 工具）：

```powershell
$env:POWERCONTEXT_ZCODE_CAPTURE_PROMPTS = 'false'
```

## 把提示词时上下文交给 gateway

当 ZCode 的模型请求经过 PowerContext gateway 时，由 gateway 为每一轮准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 也会采集完成轮次。Core 在所有隐私模式下都会校验经 gateway 转发的请求，拒绝非 gateway 注入的 `prepared-context` 块（若保留插件提示词 Hook，Core 返回 HTTP 422、gateway 返回不可重试的 HTTP 400 `gate_rejected`，`reason_codes` 为 `["context-binding-required"]`）。直连模型时请保留默认设置。

> [!NOTE]
> 在较长的工具循环中，ZCode 会在工具结果后追加自身提醒消息（例如连续三次相同调用或连续十条 assistant 消息未使用 TodoWrite）。gateway 在选择本轮提示词时会自动跳过这些提醒，将其原样转发给模型，仅针对真实提示词准备、注入并在工具循环各步重放上下文。以上行为已在开源 ZCode CLI 0.16.9 与真实 Server/gateway 上实测验证。

### 1. 让 Core 运行在非 enforcing 模式

ZCode 在 Responses 路由上不发送 `store: false`（provider 配置亦无法添加该字段），而 enforcing 模式的 Core 会以 `provider_state_unsupported` 拒收请求并返回 HTTP 400。请将 Core 推理保护设为 `disabled`、`shadow` 或 `advisory` 模式，并为 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）配置目标（否则返回 `target_unsupported` / HTTP 400），详见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)、[上下文复用与最终准入](../operate/context-protection.md)与[推理隐私保护](../operate/inference-protection.md)：

```bash
export POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{
  "mode": "advisory",
  "targets": {
    "default": {
      "endpoint": "https://models.example/v1/responses",
      "model": "approved-model",
      "protocol": "openai-responses"
    }
  }
}'
```

修改模式后请重启 gateway（gateway 仅在启动时检查 Core 是否处于非 enforcing 模式）。

### 2. 让 ZCode 指向 gateway

ZCode 0.16.9 仅首次将 `~/.zcode/cli/config.json` 复制到 `~/.zcode/v2/provider_config.json`，后续请直接编辑 `~/.zcode/v2/provider_config.json`（保留既有规则，妥善保管其中的 API key），添加指向 `/gateway/v1` 的 `openai-responses` provider 规则、模型规则及默认模型选择：

```json
{
  "schemaVersion": 1,
  "config": {
    "providerConfigRules": {
      "providerRules": [
        {
          "providerId": "powercontext-gateway",
          "config": {
            "group": "standard-personal",
            "access": { "type": "api-key", "apiKey": "<PC_GATEWAY_API_KEY 的值>" },
            "api": {
              "type": "openai-responses",
              "baseUrl": "http://127.0.0.1:8787/gateway/v1",
              "headers": { "X-PowerContext-Scope-ID": "<插件的 Scope ID>" }
            },
            "personalModelIds": ["approved-model"],
            "modelOrder": ["approved-model"]
          }
        }
      ]
    },
    "modelConfigRules": {
      "providerModelRules": [
        {
          "providerId": "powercontext-gateway",
          "modelId": "approved-model",
          "config": { "properties": { "contextWindow": 128000 } }
        }
      ],
      "manualProviderModelRules": []
    },
    "defaultModelSelection": {
      "providerId": "powercontext-gateway",
      "modelId": "approved-model",
      "options": { "reasoningLevel": "high" }
    }
  }
}
```

- **流式与 Responses API**：ZCode 始终发起流式请求，请使用 Responses 路由（gateway 以非流式调用上游模型后再重放流式响应）。
- **容量与压缩阈值**：受管路由的请求 JSON 默认上限为 1 MiB，最高可调至 8 MiB，见 [Gateway 字节容量](../operate/deploy-server.md#gateway-字节容量)。入站时超限返回 HTTP 413。若加入可选召回内容后超限，gateway 会移除这部分内容并将请求交给 Core 重新检查。若含成本指引的请求或检查报文仍超出各自的字节上限，则返回 HTTP 403 `request_payload_too_large`。

  ZCode 每次发送完整历史，其对这两类错误的处理尚未验证。ZCode 0.16.9 会在 `contextWindow - 34000`（示例 `128000` 约为 `94000` token，按每个 token 约 4 字节估算，未计 JSON 开销时约为 376 KB）时触发压缩，为注入内容留出充足余量。
- **Scope 请求头**：`X-PowerContext-Scope-ID` 应设为 `node ~/.zcode/cli/plugins/powercontext/scripts/scope.mjs resolve --cwd /absolute/project` 输出的 `scope_id`（并在启动环境同步设置 `POWERCONTEXT_ZCODE_SCOPE_ID`）；未发送该头时 gateway 使用 `PC_GATEWAY_DEFAULT_SCOPE`（默认 `gateway:default`）。注意任何可调用 gateway 的客户端均能使用凭据有权访问的任意 Scope，见[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。在组合部署（`PC_GATEWAY_CORE_UDS`）中，插件的 Server URL 可直接指向 gateway 地址。

### 3. 关闭插件的提示词时召回和采集

在启动 ZCode 的环境中关闭插件侧的提示词召回与采集（已在 CLI 上验证，桌面应用是否透传环境变量未验证）：

```bash
export POWERCONTEXT_ZCODE_PROMPT_RECALL=false
export POWERCONTEXT_ZCODE_CAPTURE_PROMPTS=false
```

```powershell
$env:POWERCONTEXT_ZCODE_PROMPT_RECALL = 'false'
$env:POWERCONTEXT_ZCODE_CAPTURE_PROMPTS = 'false'
```

关闭召回后，提示词 Hook 与 `SessionStart` 不再发送准备请求或注入绑定元数据（Skill 主动操作前按[主动操作的 Scope 与工作流](#主动操作的-scope-与工作流)解析 Scope；若两项均关闭则提示词不再发起任何请求）。运行状态脚本或 `powercontext doctor zcode --runtime-data-dir` 时须保持这两个环境变量一致，否则会报告 `configuration_mismatch`。修改后请重启 ZCode（ZCode 不在后续轮次重发历史 Hook 上下文，已有会话可继续经 gateway 使用）。

### 4. 配置 gateway

以组合部署（`PC_GATEWAY_CORE_UDS`）运行 gateway（独立部署 `PC_GATEWAY_CORE_BASE` 仅在 `PC_GATEWAY_INJECTION=on` 时注入）：

- `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 与 `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES`：设为目标 `endpoint` 与供应商密钥（未配置 URL 时 Responses 路由返回 HTTP 501 `responses_route_disabled`）。
- `PC_GATEWAY_API_KEY`：设为 ZCode provider 中的 key（监听非环回地址时必填）。
- `PC_GATEWAY_SEDIMENT=on`：由 gateway 采集完成轮次。
- `PC_GATEWAY_CORE_TOKEN`：Core 启用鉴权时设为服务身份，在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应 Server 资源上授予 `server.observer`，并在 `PC_GATEWAY_DEFAULT_SCOPE` 及所有通过 `X-PowerContext-Scope-ID` 选择的 Scope 上授予 `scope.contributor`（包含 `scope.read`；开启采集须用 `scope.contributor` 而非 `scope.viewer`）。
- **会话推导与压缩**：ZCode 不使用 `previous_response_id` 或 `conversation`，且 gateway 不读取 `x-session-id` / `x-zcode-session-type`，因此 gateway 按请求前缀（system 消息与 Skill 列表）在同一进程内推导会话 ID（请勿在 provider `headers` 中固定 `X-PowerContext-Conversation-ID`；无会话头时不支持跨重启会话标识与前缀提取）。gateway 通常在同一用户消息的工具循环中复用上下文。在受管路由上，携带完整历史的工具续写可在绑定临近过期或过期后重新准备上下文。压缩请求以及 `subagent` / 标题请求会按各自的请求流单独准备和采集。

参见[网关上下文注入与长时间工具调用](../operate/deploy-server.md#网关上下文注入)与[网关认证边界](../operate/deploy-server.md#网关认证边界)。
## 连接启用鉴权的本地 Server

Server 启用访问控制后，在设置好完整 Authorization 请求头的环境中运行 `setup`，使 MCP 配置通过 `${POWERCONTEXT_ZCODE_AUTHORIZATION}` 引用运行时环境变量（启动 ZCode 的进程也须带有该变量，切勿将 token 写入 `.mcp.json`、`powercontext.json` 或 Server URL）：

```powershell
$env:POWERCONTEXT_ZCODE_AUTHORIZATION = "Bearer $env:POWERCONTEXT_LOCAL_TOKEN"
powercontext setup zcode --source 'C:\path\to\powercontext'
```

Server 鉴权与访问控制配置见[部署认证](../operate/deploy-server.md)。

## 环境变量

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `ZCODE_CLI_BIN` | 未设置 | 显式指定 CLI 入口，优先于 PATH 和 macOS 或 Windows 桌面版的标准安装位置。 |
| `POWERCONTEXT_ZCODE_SCOPE_ID` | 未设置 | 在 session/workspace binding 与默认 Scope 前显式选择已有 Scope。首尾空白会被去除，空白值视为未设置。 |
| `POWERCONTEXT_ZCODE_REMOTE_WORKSPACE` | `false` | 远程工作区禁用本地路径 binding；需同时设置 Scope ID。 |
| `POWERCONTEXT_ZCODE_CAPTURE_PROMPTS` | 安装时设置，默认 `true` | 在运行时覆盖提示词采集开关。 |
| `POWERCONTEXT_ZCODE_PROMPT_RECALL` | `true` | gateway 注入上下文时设为 `false`，停止提示词时召回；参见[把提示词时上下文交给 gateway](#把提示词时上下文交给-gateway)。 |
| `POWERCONTEXT_ZCODE_BOUNDARY_FLUSH` | 保存值，默认 `false` | 开启有预算的 Stop Memory 处理；setup 保存显式环境值。 |
| `POWERCONTEXT_ZCODE_AUTHORIZATION` | 未设置 | Hook 与 MCP 使用的完整 `Bearer <token>` header。 |

`POWERCONTEXT_ZCODE_REMOTE_WORKSPACE`、`POWERCONTEXT_ZCODE_CAPTURE_PROMPTS`、`POWERCONTEXT_ZCODE_PROMPT_RECALL` 与 `POWERCONTEXT_ZCODE_BOUNDARY_FLUSH` 接受 `true`、`1`、`yes`、`on` 和 `false`、`0`、`no`、`off`，不区分大小写，首尾空白会被去除。
空值视为未设置，使用保存值或默认值。
其他取值（例如 `flase`）会使插件拒绝整份设置：

- **Hook**：不发送 Server 请求，不注入上下文，也不记录运行观察；向 `stderr` 写出 `invalid_settings`，ZCode 对话照常继续。
- **诊断**：`powercontext doctor zcode` 的 `server`、`protected_api`、`scope_probe` 与 `runtime` 检查报告 `invalid_settings`；状态脚本和 Scope 脚本以同一 code 失败。
- **安装**：`POWERCONTEXT_ZCODE_BOUNDARY_FLUSH` 取值无效时，`powercontext setup zcode` 报错并保留已保存的设置。

Server URL、非环回明文 HTTP 同意与默认采集设置由 `setup zcode` 保存在插件的 `powercontext.json` 中。`POWERCONTEXT_ZCODE_SERVER_URL` 仅在插件未保存 URL 时作为 Hook 默认值，修改地址请重跑 `setup` 并重启 ZCode。

## 移除插件

```bash
powercontext setup zcode --remove
```

该命令从 `~/.zcode/cli/config.json` 的 `plugins.dirs` 移除 PowerContext 路径，删除受管理插件目录及已保存连接，保留 Server 数据与 ZCode 模型配置。完成后请完全退出并重新打开 ZCode，详见 [CLI](../develop/interfaces.md#cli)。

## 自动输入隐私

捕获默认值、关闭方式、凭据识别范围及只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。命中凭据规则的输入会跳过捕获，已写入的 Source 正文和事件身份保持不变。
