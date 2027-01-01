---
title: Claude Code
description: 安装 PowerContext Claude Code 插件，并配置召回、提示词采集和认证。
status: community
icon: claude-code
---

# Claude Code

`community`

PowerContext 为 Claude Code 提供插件接入方案，包含 `SessionStart` 与 `UserPromptSubmit` Hook、MCP 工具服务以及 `powercontext-project-context` 工作流 Skill。

## 检查前置条件

先安装 PowerContext 和 Claude Code，并确认当前环境可以调用以下三个命令：

```bash
powercontext --version
claude --version
python3 --version
```

Claude Code 使用 `PATH` 中的 `python3` 运行插件 Hook 与状态栏脚本（要求 Python 3.9 及以上版本，仅依赖标准库，macOS 自带系统 Python 即可满足）。

Python 包与插件应来自同一个 PowerContext 仓库 ref。Hook 会校验带版本的 Prepared Context 契约；若旧版 Server 与新版插件混用，召回会自动跳过，但不会阻塞 Claude Code 正常运行。

## 安装或更新插件

先按[快速开始](../get-started/quickstart.md)生成配置并启动 Server，再在运行 Claude Code 的机器上加载环境变量并执行安装：

```bash
set -a
. ./.env
set +a
powercontext setup claude-code --server-url "$POWERCONTEXT_CLAUDE_SERVER_URL"
```

`setup` 会自动完成以下安装步骤：

- 注册或刷新 Marketplace，并以 user scope 安装或更新插件（保留已设置的禁用状态）。
- 将 `server_url` 与 `capture_prompts` 合并写入用户级 `pluginConfigs`（从 `CLAUDE_CONFIG_DIR` 或默认目录解析）。
- 若连接配置失败，仅回滚该阶段的本地连接变更，保留已完成的原生插件安装。

使用本地源码仓库安装时，传入 `--source` 参数：

```bash
powercontext setup claude-code --source ./powercontext
```

### 验证安装与绑定 Scope

安装完成并确认 Server 运行后，检查本地状态并启动新的 Claude Code 会话：

```bash
powercontext doctor claude-code
claude
```

进入会话后，运行 `/hooks` 确认 `SessionStart` 和 `UserPromptSubmit` Hook 已加载，运行 `/mcp` 确认 `powercontext` 服务已连接。`doctor claude-code` 检查本地安装状态，完整记忆链路请按[Source 与主题验收](../get-started/quickstart.md#4-按所选模式验收记忆)验证。

- **绑定 Scope**：按 `.env.next-steps.md` 中的请求创建 Scope，将返回的真实 `scope_id` 写入 `.env` 的 `POWERCONTEXT_CLAUDE_SCOPE_ID`，重新加载环境变量并开启新会话（`claude-code-xxxxxxxx` 是显示标题，不是 Scope ID；`.env` 仅限可信机器使用）。
- **保持端点一致**：MCP 读取 `setup` 保存的 `server_url`，Hook 可由 `POWERCONTEXT_CLAUDE_SERVER_URL` 覆盖；变更地址后请重跑 `setup --server-url` 保持一致。修改配置后请重启 Claude 进程；重复执行 `setup` 不会清除已有数据。

## 理解插件行为

### 每轮 Prompt 召回与采集

对于每条用户输入，Hook 会按以下步骤执行：

1. 按显式环境变量、持久化 session binding、workspace binding 和 Server 默认 Scope 的顺序解析当前 Scope。
2. 最多调用一次 `POST /v1/context/prepare`。
3. 严格校验 `powercontext.prepared-context.v1`，通过 `additionalContext` 原样注入对话。
4. 独立将当前 Prompt 采集为普通 Content Source 证据。

- **查询脱敏与截断**：召回前先脱敏凭据并去首尾空白，再截取有界查询（不超过 8192 字符及 8192 UTF-8 字节；超出时先取末尾 8192 字符，再截断至末尾 8192 字节）。若触发凭据脱敏，采集步骤会直接跳过该事件，详见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。
- **后台提取**：配置生成模型后，后台 Source 管道从 Source 中提取 Memory；Prompt 采集不会直接调用 `remember_memory`，也不标记为 `task-outcome`。
- **任务结果指引**：启用召回或采集且 Scope 解析成功时，`UserPromptSubmit` 会提供每轮指引：仅当任务完成或明确中断时调用 `record_task_outcome`（中间回合、`Stop` 或会话结束不自动触发）。插件不安装 `Stop` Hook，不读取 transcript，也不自动采集助手回复。

### 可选启动上下文（SessionStart）

启动上下文默认关闭，可在启动 Claude Code 前显式开启：

```bash
export POWERCONTEXT_CLAUDE_BOOTSTRAP_CONTEXT=true
claude
```

开启后，插件会在 `startup`、`resume`、`clear`、`compact` 和 `fork` 事件触发时注入项目启动上下文：

- **选择范围**：固定 profile `powercontext.scope-bootstrap.v1` 最多注入 6 条带 `bootstrap-context` 标签的 active Atomic Memory（优先当前 Scope，其次最多 8 个直接 Context References），自动忽略秘密类 Memory。
- **字节预算**：默认 4096 bytes，可通过 `POWERCONTEXT_CLAUDE_BOOTSTRAP_MAX_BYTES` 在 512–8192 间调整。

如需在启动时交接特定进度，可显式指定当前 Scope 中已提交的精确 Handoff 版本：

```bash
export POWERCONTEXT_CLAUDE_BOOTSTRAP_HANDOFF='{"artifact_id":"HANDOFF_ID","revision":3}'
```

- **标签与去重回执**：建议仅通过 [Dashboard](../workflows/manage-artifact-tags.md#在-dashboard-中选择会话启动记忆) 或 Atomic Memory Artifact tag API 为经过审阅的决策、约束、目标或指南打上 `bootstrap-context` 标签。插件在 `${CLAUDE_PLUGIN_DATA}` 下仅保存不含正文的回执：成功注入后，首轮普通查询自动跳过正文已完整交付的精确版本，被截断的条目或新版本仍可召回。
- **降级处理**：准备、校验或回执读取失败时自动降级放行（不注入内容），并在发生配置错误等异常时清理过期回执。

### Scope 解析与 Worktree 绑定

Scope 按以下顺序解析：

1. 显式设置的 `POWERCONTEXT_CLAUDE_SCOPE_ID`。
2. PowerContext 保存的持久化 session binding。
3. PowerContext 保存的持久化 workspace binding。
4. Server 默认 Scope。

使用随附脚本将当前工作区绑定到已知 Scope：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/workspace_scope.py" \
  --cwd "$PWD" --bind-scope "SCOPE_ID"
```

脚本仅将工作区路径哈希用作外部 binding key，不会根据 Git remote 或目录自动生成 Scope ID。

- **绑定一次，所有宿主共用**：workspace 指向 Git 根目录，绑定写入跨宿主的 `shared` workspace 键（解析时优先于旧的 `claude-code` workspace 键），因此子目录与本机所有 PowerContext 宿主都会使用该 Scope。
- **清除绑定**：清除会同时删除 `shared` 绑定与 Claude Code 的旧 workspace 绑定，其他宿主在该 checkout 上也随之解绑；仍保留升级前单宿主绑定的宿主会改用各自的旧绑定。
- **Linked worktree**：未单独绑定的 linked Git worktree 使用主仓库的绑定。如需让某个 worktree 使用独立 Scope，请在该 worktree 目录内单独执行绑定；在那里绑定或清除只改动该 worktree 自己的绑定。

<details>
<summary>展开查看清除后恢复共享绑定、清理升级前旧绑定的步骤</summary>

- **恢复共享绑定**：执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`，再对每个宿主执行 `powercontext scope resolve --integration <host> --cwd <DIR>` 核对解析结果，也可对照宿主诊断输出交叉检查。
- **清理升级前的单宿主绑定**：为免以后清除时又改用这些旧绑定，请在主仓库（不是 linked worktree）中，按各宿主当初绑定时的目录与路径写法，逐个宿主执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主仓库重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

</details>

## 使用显式 Memory 和 Handoff 操作

随附的 MCP Server 提供标准的 PowerContext 工具。Claude 可以主动检索或列出 Memory，仅在用户明确要求持久化变更时才创建、修订或废弃条目。

- **发起交接**：收到“交接”或“交接当前工作”请求时，Skill 引导 Claude 调用 `handoff_current_work`，返回完整 `handoff` 对象作为临时载体（仅记录 boundary Source）。仅当用户明确要求“保存持久交接里程碑”时，才原样传入 `commit_handoff` 并在返回精确修订号后报告已提交；预览类请求保持只读。
- **接续交接**：接收方调用 `continue_handoff`（传入 `selection: "prepared"` 与完整载体，或精确已提交修订号）核验内容，再调用 `acknowledge_handoff` 记录回执，任务完成时通过 `record_task_outcome` 关联该回执。历史上下文与回执仅作参考，不授予执行权限。
- **自动与显式独立**：自动召回独立于 MCP 调用，显式 MCP Memory 写入也不会替代自动 Prompt 采集。

## 配置 Server 地址和提示词采集

可在 `setup` 时统一保存端点与采集开关：

```bash
powercontext setup claude-code \
  --server-url http://127.0.0.1:9000 \
  --no-capture-prompts
```

也可通过环境变量临时覆盖单次 Hook 进程：

```bash
export POWERCONTEXT_CLAUDE_SERVER_URL=http://127.0.0.1:9000
export POWERCONTEXT_CLAUDE_CAPTURE_PROMPTS=false
claude
```

- 仅当需要显式覆盖持久绑定和 Server 默认 Scope 时，再设置 `POWERCONTEXT_CLAUDE_SCOPE_ID`。
- `POWERCONTEXT_CLAUDE_FLUSH_ON_CAPTURE=true` 会让 Hook 同步等待 Source 处理完成，仅建议在调试或测试时开启。
- 超时与 flush 控制见[环境变量](#环境变量)；这些配置作用于 Hook 进程，MCP 客户端仍由 Claude Code 管理。

### 关闭提示词召回

每次提交提示词时，`UserPromptSubmit` Hook 会准备上下文并注入当前轮次。若只想停止自动召回、保留提示词采集，可为单次启动设置：

```bash
export POWERCONTEXT_CLAUDE_PROMPT_RECALL=false
claude
```

如需长期关闭，请在 `~/.claude/settings.json` 中将 `pluginConfigs["powercontext@powercontext"].options.prompt_recall` 设为 `false`；重新运行 setup 会保留该选项。

关闭后，Hook 不再发送准备请求，也不注入 Prepared Context，但仍会采集提示词，并添加简短的任务结果记录指引。若同时关闭采集，Hook 不发送任何请求，也不添加任何内容。启动上下文与 MCP 工具不受影响，模型仍可在需要时检索 Memory。

## 连接启用认证的 Server

从凭据管理器加载 token 后启动受保护的 Server：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

在设置好完整请求头变量的环境中运行 `setup`：

```bash
export POWERCONTEXT_CLAUDE_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup claude-code
```

- **凭据落盘与读取**：`setup` 将与 URL 绑定的凭据写入 `$CLAUDE_CONFIG_DIR/powercontext/credentials.json`（默认 `~/.claude/powercontext/credentials.json`）。Hook 直接读取该文件，MCP 通过 `headersHelper`（`python3` 运行 `scripts/mcp_headers.py`）读取，桌面版新会话无需再次导出变量。若端点不匹配、文件损坏或 POSIX 权限过宽，插件将拒绝加载（已保存凭据仅用于 HTTPS 或环回 Server；非环回 HTTP 需启动前显式导出变量）。
- **覆盖与轮换**：对 Hook，`POWERCONTEXT_CLAUDE_AUTHORIZATION` 临时覆盖文件而不改写磁盘；对 MCP，Claude Code 执行 `headersHelper` 前会过滤敏感变量，因此以已保存凭据优先。轮换 token 时带新变量重跑 `setup`（不带 token 重跑保留原凭据）。切勿将 token 写入 URL、插件选项、`.mcp.json`、Source 元数据或日志。

环回地址默认允许明文 HTTP；连接非环回 Server 建议使用 HTTPS，或显式设置 `POWERCONTEXT_CLAUDE_ALLOW_INSECURE_HTTP=true`，详见[连接远程 Server](../operate/connect-remote-server.md)。

## 理解失败行为

召回与采集彼此独立，均采用自动降级放行策略，不阻塞 Claude Code 运行。Scope 解析失败时跳过召回、采集与任务指引，并以 `scope_resolve` 记录原因；Scope 解析成功但准备为空或失败时，仍会提供任务结果记录指引。

| 条件 | Hook 行为 |
| --- | --- |
| Prepared Context 为空 | 不注入召回内容，并记录 `empty` outcome |
| HTTP 401 | 不注入召回内容，并记录 `authentication_failed` |
| 必需路由返回不带错误码的 HTTP 404 | 不注入召回内容，并记录 `version_mismatch` |
| HTTP 503 或 Server 不可用 | 不注入召回内容，并记录 `server_unavailable` |
| 其他 HTTP 错误，包括 `scope_not_found` 这类带错误码的 404 | 不注入召回内容，并记录带状态码和错误码（如有）的 `invalid_response` |
| 未知 schema、错误 JSON 或超大响应 | 不注入召回内容，并记录 `invalid_response` |

诊断日志仅记录状态、数值元数据及 Server 返回的错误码，不包含 Prompt、Scope、Prepared Context 正文、Authorization 值或响应正文。插件同时拒绝 HTTP 重定向并限制响应体大小与总耗时。

## 诊断或回滚

无需连接 Server 即可离线检查 CLI 与插件安装状态：

```bash
powercontext doctor claude-code
```

若 `setup` 在新建 Marketplace 或插件项后报错，会自动回滚本次新建的条目并保留原有配置；修正提示的问题后可直接重复执行 `setup`。

## 移除插件

```bash
powercontext setup claude-code --remove
```

该命令会依次完成以下清理：

- 卸载 user scope 插件（若无其他插件使用 `powercontext` Marketplace 则一并移除）；
- 清理 PowerContext 状态栏（保留自定义状态栏）、已保存凭据和 Claude Code 连接；从最后一个 scope 卸载时同步删除 `${CLAUDE_PLUGIN_DATA}`。

> [!NOTE]
> 若 `PATH` 中无 Claude Code CLI，命令会保留插件选项并输出手动卸载命令，详见 [CLI](../develop/interfaces.md#cli)。

## 环境变量

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_CLAUDE_SERVER_URL` | `http://127.0.0.1:8000` | Hook 使用的 Server base URL |
| `POWERCONTEXT_CLAUDE_ALLOW_INSECURE_HTTP` | `false` | 显式允许 PowerContext 请求使用非环回明文 HTTP |
| `POWERCONTEXT_CLAUDE_SCOPE_ID` | 未设置 | 覆盖持久 binding 和 Server 默认 Scope |
| `POWERCONTEXT_CLAUDE_AUTHORIZATION` | 未设置 | 完整的 `Bearer <token>` header；Hook 优先使用它而非 setup 保存的凭据，MCP 只在没有已保存凭据时使用它 |
| `POWERCONTEXT_CLAUDE_BOOTSTRAP_CONTEXT` | `false` | 在支持的 `SessionStart` 事件中注入精选启动 profile |
| `POWERCONTEXT_CLAUDE_BOOTSTRAP_MAX_BYTES` | `4096` | 启动上下文总预算；有效范围为 512 到 8192 bytes |
| `POWERCONTEXT_CLAUDE_BOOTSTRAP_HANDOFF` | 未设置 | 一个 exact committed Handoff 的 JSON 身份，例如 `{"artifact_id":"...","revision":3}` |
| `POWERCONTEXT_CLAUDE_PROMPT_RECALL` | `true` | 为每个提示词准备并注入上下文 |
| `POWERCONTEXT_CLAUDE_CAPTURE_PROMPTS` | `true` | 把用户 prompt 采集为普通 Source 证据 |
| `POWERCONTEXT_CLAUDE_FLUSH_ON_CAPTURE` | `false` | 采集后等待 Source 处理 |
| `POWERCONTEXT_CLAUDE_REQUEST_TIMEOUT_SECONDS` | `3` | Hook 单次请求超时 |
| `POWERCONTEXT_CLAUDE_HTTP_BUDGET_SECONDS` | `6` | 召回、采集和可选 flush 共用的 Hook HTTP 时间预算 |
| `POWERCONTEXT_CLAUDE_FLUSH_MAX_CALLS` | `4` | 每个 prompt 最多执行的 flush 次数；有效值为 1 到 16 |

`powercontext setup claude-code` 会将 `server_url` 与 `capture_prompts` 保存为非敏感插件选项，进程中的 `POWERCONTEXT_CLAUDE_*` 环境变量优先级更高。

`UserPromptSubmit` Hook 外层总超时为 10 秒，召回与采集共用总预算并各自降级；显式允许明文 HTTP 不会关闭 HTTPS 证书校验，修改环境变量后需重启 Claude Code。

## 自动输入隐私

捕获默认值、关闭方式、凭据识别范围及只读查询脱敏机制见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。命中凭据规则的输入会跳过采集，已写入的 Source 正文与事件身份保持不变。
