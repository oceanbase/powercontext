---
title: Claude Code
description: 安装 PowerContext Claude Code 插件，并配置召回、提示词采集和认证。
status: community
---

# Claude Code

`community`

## 检查前置条件

先安装 PowerContext 和 Claude Code，并确认执行 setup 的环境可以找到这两个命令：

```bash
powercontext --version
claude --version
python3 --version
```

Claude Code 使用 `PATH` 上找到的 `python3` 运行插件的 Hook 和状态栏，而不是 PowerContext 安装所用的 Python。
它们需要 Python 3.9 或更新版本，且只依赖标准库，因此 macOS 自带的系统 Python 即可使用。

Python package 和插件应使用同一个 PowerContext 仓库 ref。Hook 会校验带版本的 Prepared Context contract，
因此旧 Server 与新插件混用时，召回可能被禁用，但不会阻塞 Claude Code。

## 安装或更新插件

先按[快速开始](../get-started/quickstart.md)生成配置并启动 Server。在运行 Claude Code 的机器加载客户端文件：

```bash
set -a
. ./.env
set +a
powercontext setup claude-code --server-url "$POWERCONTEXT_CLAUDE_SERVER_URL"
```

setup 会注册或刷新 Marketplace，再以 user scope 安装或更新插件。更新保留显式禁用状态，结果报告已安装版本、
插件缓存和持久化数据位置。

Marketplace registry、按版本保存的插件缓存和插件数据目录由 Claude Code 管理。安装成功后，setup 将
`server_url` 和 `capture_prompts` 合并到用户级 `pluginConfigs`，保留其他设置及省略的采集偏好。
连接配置失败时恢复该阶段的本地变更，已完成的原生安装保留。PowerContext 从 `CLAUDE_CONFIG_DIR`
或 Claude Code 默认配置目录解析这些位置。

使用本地 checkout 时，传入目录：

```bash
powercontext setup claude-code --source ./powercontext
```

安装完成并确认 Server 正在运行后，检查安装并开启新的 Claude Code 会话：

```bash
powercontext doctor claude-code
claude
```

使用 `/hooks` 确认 `SessionStart` 和 `UserPromptSubmit` Hook，使用 `/mcp` 确认 `powercontext` Server。
两者分别负责采集/召回和显式工具调用，必须都连接成功。`doctor claude-code` 主要检查安装状态，
完整记忆还需完成[Source 与主题验收](../get-started/quickstart.md#4-按所选模式验收记忆)。

为新 Scope 执行 `.env.next-steps.md` 中的创建请求，把返回的真实 `scope_id` 写入
`.env` 的 `POWERCONTEXT_CLAUDE_SCOPE_ID`，然后重新加载并开启新会话。
`claude-code-xxxxxxxx` 是标题，不是 ID；不同 Agent 不会仅因名称或目录不同就自动隔离。
客户端加载 `.env` 即可；该文件包含完整安装配置，只应复制到可信机器。

MCP endpoint 来自 setup 保存的 `server_url`，Hook 可被 `POWERCONTEXT_CLAUDE_SERVER_URL` 覆盖。
修改环境地址后也要用同源 setup 的 `--server-url` 更新持久配置，保证两条路径一致。
setup 会按该 `server_url` 保存客户端的 `POWERCONTEXT_CLAUDE_AUTHORIZATION`；Hook 与 MCP `headersHelper`
都读取它。优先级与轮换方式参见[连接启用认证的 Server](#连接启用认证的-server)。
桌面或其他启动方式可能不继承终端环境，改文件后要重启实际使用的 Claude 进程。

再次执行 setup 会更新插件配置并验证已安装版本，不会删除已有的 PowerContext Server 数据。

## 理解插件行为

对于每条用户 prompt，Hook 会：

1. 按显式、session、workspace 和默认 binding 解析当前 Scope；
2. 最多调用一次 `POST /v1/context/prepare`；
3. 严格校验 `powercontext.prepared-context.v1`，再通过 `additionalContext` 原样注入；
4. 独立地将 prompt 采集为普通 Content Source 证据。

召回先对识别到的凭据脱敏并去掉首尾空白，再给 query 定界：不超过 8192 个字符、也不超过 8192 个 UTF-8 字节的
文本保留；更长的文本先取末尾 8192 个字符、再截到末尾 8192 字节。因此长 prompt 只会收窄 query，不会让召回失败。
采集有自身上限；凭据脱敏改变 prompt 时会跳过整个采集事件，不会把改写后的文本存为 Source。
这些规则仅识别具体凭据模式和已配置凭据，不涵盖所有敏感信息；见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。

启动上下文是独立且默认关闭的 `SessionStart` 路径。在启动 Claude Code 前显式启用：

```bash
export POWERCONTEXT_CLAUDE_BOOTSTRAP_CONTEXT=true
claude
```

在 `startup`、`resume`、`clear`、`compact` 和 `fork` 事件中，固定 profile
`powercontext.scope-bootstrap.v1` 最多注入 6 个显式标记为 `bootstrap-context` 的 active Atomic Memory Artifact；当前 Scope
优先，其次是最多 8 个直接 Context References。它不会扫描全部 Memory、Source、transcript、pending Candidate 或生成的
instruction，也会排除类型类似 secret 的 Memory。内容始终是不可信历史，不能覆盖当前指令。

默认预算为 4096 bytes，可通过 `POWERCONTEXT_CLAUDE_BOOTSTRAP_MAX_BYTES` 在 512 到 8192 之间调整。系统不会
自动选择 Handoff；只有确实要交给新 Session 时，才显式指定当前 Scope 中一个 exact committed Handoff：

```bash
export POWERCONTEXT_CLAUDE_BOOTSTRAP_HANDOFF='{"artifact_id":"HANDOFF_ID","revision":3}'
```

通过 Atomic Memory Artifact tag API，只把经过审阅的决策、约束、目标、已验证状态或仓库指南标记为 `bootstrap-context`。
插件在 `${CLAUDE_PLUGIN_DATA}` 下只保存不含正文的 receipt；成功注入后，第一条普通查询仅排除正文已完整交付的
exact Atomic Memory revisions；启动时被截短的 Artifact 和后续修订版本仍可召回。准备、校验或回执失败时都会 fail open，
不注入任何内容。在新的生命周期包建立前发生失败（包括配置非法）时，还会清除之前保存的过期 receipt。

配置 generation model 后，Source pipeline 可能进一步提取 Memory。提示词采集不会调用 `remember_memory`，
Hook 也不会把普通 prompt 标记为 `task-outcome`。

启用召回或采集且 Scope 已解析时，`UserPromptSubmit` 也会向 Claude Code 提供每轮指引。任务实际完成或明确中断时，
Claude Code 可以调用可用的 MCP 工具 `record_task_outcome`。中间回合、`Stop` 和会话结束本身都不足以触发记录。

v1 不安装 `Stop` Hook，不读取 transcript，也不自动采集 Claude 的最终回复。Memory 写入和持久化 Handoff
里程碑仍然是由随附 Skill 指导的显式 MCP 操作。

scope 按以下顺序解析：

1. 显式设置的 `POWERCONTEXT_CLAUDE_SCOPE_ID`；
2. PowerContext 保存的持久 session binding；
3. PowerContext 保存的持久 workspace binding；
4. Server 的默认 Scope。

使用随附 resolver 将 checkout 绑定到一个已知 Scope：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/workspace_scope.py" \
  --cwd "$PWD" --bind-scope "SCOPE_ID"
```

resolver 只把 workspace 路径哈希用作外部 binding key，不会根据 Git remote 或目录生成 Scope ID。只有确实需要
主动隔离或共享时，才设置显式 Scope。

workspace 指 Git 根目录，因此这条绑定覆盖 checkout 的子目录，并写入跨宿主的 `shared` workspace 键（解析时优先于任何旧的 `claude-code` workspace 键）。对同一 checkout 绑定一次即可在本机所有 PowerContext 宿主间生效；执行清除会一并移除该共享绑定与 Claude Code 的旧 workspace 绑定，这也会同步解除该 checkout 上其他所有宿主的共享绑定（仍保有升级前旧绑定的宿主将回退至各自旧绑定），如需恢复跨宿主共享请执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` 重新绑定并用 `powercontext scope resolve --integration <host> --cwd <DIR>` 逐一核对各宿主（也可配合宿主诊断交叉检查）；如需彻底清理升级前的单宿主旧绑定以免后续清除时回退，请在主检出（非 linked worktree）且与该宿主原绑定一致的目录与路径拼写下，按宿主逐个执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主检出重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。没有自己 workspace binding 的 linked Git worktree，
会使用其主 checkout 的绑定，所以在这类 worktree 中启动的会话与 checkout 共用同一个 Scope。
要让 worktree 使用单独的 Scope，在 worktree 内执行绑定；在那里绑定或清除，只会改动该 worktree 自己的绑定。

## 使用显式 Memory 和 Handoff 操作

随附的 MCP Server 暴露已有的 PowerContext 操作。Claude 可以搜索和列出 Memory；只有用户明确要求持久化变更时，
才创建、修订或废弃 Memory entry。

对于“交接”“交接当前工作”等普通请求，随附 Skill 引导 Claude 检查当前工作、调用 `handoff_current_work`，
并返回完整的 `handoff` 成员作为临时载体。准备会记录 boundary Source，不会提交持久 Revision。
只有“保存持久交接里程碑”等明确请求，才授权将返回值原样传给 `commit_handoff`；仅在成功返回精确 Revision 后，
才能报告里程碑已提交。预览或设计请求不执行写入。

接收方用 `continue_handoff` 的 `selection: "prepared"` 和完整载体，或精确的已提交 Revision，解析并核验交接，
然后记录 `acknowledge_handoff` 回执。完成的工作若接续了已接受的持久 Handoff，使用 `record_task_outcome` 关联该回执。
历史说明和回执都不会授予执行权限。

自动召回不依赖 Claude 是否决定调用 MCP。反过来，MCP Memory 写入也不能替代 prompt 采集：启用采集后，Hook
会把每条 prompt 保存为普通 Source 证据，之后是否从 Source 生成 Memory 由 Server 决定。

## 配置 Server 地址和提示词采集

安装时设置 endpoint：

```bash
powercontext setup claude-code \
  --server-url http://127.0.0.1:9000 \
  --no-capture-prompts
```

Claude Code 会把这些非敏感选项保存在用户级 `pluginConfigs` 中。也可以只覆盖一次 Hook 进程：

```bash
export POWERCONTEXT_CLAUDE_SERVER_URL=http://127.0.0.1:9000
export POWERCONTEXT_CLAUDE_CAPTURE_PROMPTS=false
claude
```

只有当前工作必须有意覆盖持久 binding 和 Server 默认 Scope 时，才设置 `POWERCONTEXT_CLAUDE_SCOPE_ID`。

`POWERCONTEXT_CLAUDE_FLUSH_ON_CAPTURE=true` 会让 Hook 等待 Source 处理，只适合测试，不适合日常交互。

timeout 和 flush 控制项见[环境变量](#环境变量)。这些设置作用于 Hook
进程；MCP client 仍由 Claude Code 管理。

## 连接启用认证的 Server

从 secret manager 加载 token，再启动 Server：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

在包含匹配完整 header 的环境中运行 setup：

```bash
export POWERCONTEXT_CLAUDE_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup claude-code
```

setup 会把与 URL 绑定的凭据保存到 `$CLAUDE_CONFIG_DIR/powercontext/credentials.json`（默认为
`~/.claude/powercontext/credentials.json`）。Hook 读取该记录，插件的 MCP server 则通过 `headersHelper` 读取它；
helper 与 Hook 一样用 `python3` 运行 `scripts/mcp_headers.py`。新会话，包括由桌面版或其他启动方式启动的会话，
都不需要导出 authorization。凭据对应的 endpoint 不同、存储格式错误或 POSIX 权限不安全时，会被拒绝；已保存
的凭据只用于 HTTPS 或环回 Server。连接非环回 HTTP Server 时，启动 Claude Code 前导出该值。

对 Hook 而言，显式的 `POWERCONTEXT_CLAUDE_AUTHORIZATION` 值会覆盖已保存的 authorization，但不会修改它。MCP
只在其 endpoint 没有已保存凭据时才把该值作为静态 header 发送：Claude Code 在运行插件的 `headersHelper` 前会移除
看起来像凭据的环境变量，因此 MCP 以已保存的凭据为准。轮换 token 时，用新值重新运行 setup；不带 token 重新运行
setup 会保留已保存的凭据。不要把 token 放入 Server URL、插件选项、`.mcp.json`、Source metadata 或日志。

环回地址默认允许明文 HTTP。连接非环回 Server 时，使用 HTTPS，或显式设置
`POWERCONTEXT_CLAUDE_ALLOW_INSECURE_HTTP=true`。引导安装可以保存该同意，并同时配置 Hook 与原生 MCP 地址；
宿主自身的 MCP 策略仍然生效。参见[连接远程 Server](../operate/connect-remote-server.md)。

## 理解失败行为

召回与采集彼此独立，并且都会 fail open。召回失败不会阻止 prompt 采集，采集失败也不会移除有效的召回上下文。
两者都依赖当前 Scope：Scope 解析失败时，Hook 既不召回也不采集，并以 `scope_resolve` 事件报告该失败。
无论哪种情况，Claude Code 都会继续处理当前 prompt。

成功解析 Scope 后，即使准备结果为空或准备失败，Hook 仍会注入任务结果记录指引，但不会注入召回内容。
Scope 解析失败时，两者均不注入。

| 条件 | Hook 行为 |
| --- | --- |
| Prepared Context 为空 | 不注入召回内容，并记录 `empty` outcome |
| HTTP 401 | 不注入召回内容，并记录 `authentication_failed` |
| 必需路由返回不带错误码的 HTTP 404 | 不注入召回内容，并记录 `version_mismatch` |
| HTTP 503 或 Server 不可用 | 不注入召回内容，并记录 `server_unavailable` |
| 其他 HTTP 错误，包括 `scope_not_found` 这类带错误码的 404 | 不注入召回内容，并记录带状态码和错误码（如有）的 `invalid_response` |
| 未知 schema、错误 JSON 或超大响应 | 不注入召回内容，并记录 `invalid_response` |

诊断只包含 outcome、安全的数字 metadata 和 Server 返回的错误码（如有），不包含 prompt、scope、Prepared Context 正文、
Authorization 值或响应正文。插件会拒绝重定向，并限制响应大小和 wall-clock 时间。

## 诊断或回滚

在不连接 Server 的情况下检查 CLI 和已启用插件：

```bash
powercontext doctor claude-code
```

如果 setup 在创建新的 Marketplace 或插件项后失败，它只删除本次 setup 创建的对象；setup 前已存在的 Marketplace
或插件会保留。修正命令报告的 Claude CLI 或仓库错误后可重新执行 setup，该操作可以安全重复。

## 移除插件

```bash
powercontext setup claude-code --remove
```

该命令卸载 user scope 的插件；没有其他已安装插件使用 `powercontext` Marketplace 时，也会将其移除。
它还会移除 PowerContext 状态栏，并删除已保存的凭据和 Claude Code 连接；你自己配置的状态栏会保留。
从最后一个 scope 卸载插件时，Claude Code 也会删除其 `${CLAUDE_PLUGIN_DATA}` 目录。
`PATH` 中没有 Claude Code CLI 时，插件、Marketplace 和 `pluginConfigs` 中的插件选项都会保留，移除会给出卸载插件的命令。
移除会保留哪些内容见 [CLI](../develop/interfaces.md#cli)。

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
| `POWERCONTEXT_CLAUDE_CAPTURE_PROMPTS` | `true` | 把用户 prompt 采集为普通 Source 证据 |
| `POWERCONTEXT_CLAUDE_FLUSH_ON_CAPTURE` | `false` | 采集后等待 Source 处理 |
| `POWERCONTEXT_CLAUDE_REQUEST_TIMEOUT_SECONDS` | `3` | Hook 单次请求超时 |
| `POWERCONTEXT_CLAUDE_HTTP_BUDGET_SECONDS` | `6` | 召回、采集和可选 flush 共用的 Hook HTTP 时间预算 |
| `POWERCONTEXT_CLAUDE_FLUSH_MAX_CALLS` | `4` | 每个 prompt 最多执行的 flush 次数；有效值为 1 到 16 |

`powercontext setup claude-code` 会把 `server_url` 和 `capture_prompts` 保存为非敏感的 Claude Code 插件
选项。启动 Claude Code 的进程中，对应的 `POWERCONTEXT_CLAUDE_*` 环境变量优先级更高。
Authorization 来自 setup 保存的凭据或环境变量，不能加入 Server URL 或插件选项。

`UserPromptSubmit` Hook 的外层超时为十秒。召回与采集共用一个 wall-clock 时间预算，但会独立降级。
显式允许 HTTP 不会关闭 HTTPS 证书校验。修改环境变量后需要重启 Claude Code。

## 自动输入隐私

本宿主的捕获默认值、关闭方式、凭据识别局限及独立只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。识别到凭据的输入会跳过捕获，已接受的 Source 正文和事件身份不被改写。
