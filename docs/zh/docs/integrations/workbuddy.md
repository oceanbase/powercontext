---
title: WorkBuddy
description: 通过 Hook、MCP 与 Skill 将 WorkBuddy 接入 PowerContext，检查提示词采集、召回和 Handoff 工具。
status: community
---

# WorkBuddy

`community`

## 前置条件

- 已安装并可运行的 PowerContext。从与下方插件相同的 `master` revision 安装 CLI 和本地 Server：
  `uv tool install --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"`。
  然后执行 `powercontext server run` 启动 Server。
- 支持用户级 hooks、MCP 和 Skills 的 WorkBuddy 桌面应用。
- 用于执行 hook 进程的 Python 3.11 或更新版本，且已加入 `PATH`。
- 本仓库中的插件目录：`integrations/workbuddy/plugins/powercontext`。

该集成不会自行启动或内嵌 Server；它只通过 HTTP 与运行中的 PowerContext Server 通信。

## 使用 PowerContext CLI 安装

WorkBuddy 支持 `setup workbuddy`、`config agent workbuddy` 和 `doctor workbuddy`，也可与其他 Agent 一起操作。

CLI 可以从本地 checkout 或 GitHub 源一键安装 hooks、MCP Server 和 Skill：

```bash
powercontext setup workbuddy
```

对于本地 checkout，把 `--source` 指向仓库根目录或插件目录：

```bash
powercontext setup workbuddy --source /path/to/powercontext
```

安装器会把 hook 驱动和 scope resolver 写入 `~/.workbuddy/hooks`，把 `UserPromptSubmit` hook 合并进
`~/.workbuddy/settings.json`，在 `~/.workbuddy/mcp.json` 中注册 `powercontext` server，并把
`powercontext-project-context` Skill 安装到 `~/.workbuddy/skills`。既有设置和其他 MCP server 会被保留，Skill 中的
命令占位符也会被自动解析。

使用以下命令验证安装：

```bash
powercontext doctor workbuddy
```

然后保持 Server 运行并重启 WorkBuddy：

```bash
powercontext server run
```

## 手动安装（备选）

你也可以手动安装插件。示例使用 `~/.workbuddy/hooks` 作为 WorkBuddy hooks 目录；请替换为你的实际路径，并在下文所有出现
`<WORKBUDDY_HOOKS_DIR>` 的地方使用同一个值。

### 1. 复制插件文件

```bash
PLUGIN=integrations/workbuddy/plugins/powercontext
WORKBUDDY_HOOKS_DIR="${WORKBUDDY_HOOKS_DIR:-$HOME/.workbuddy/hooks}"

mkdir -p "$WORKBUDDY_HOOKS_DIR"
cp "$PLUGIN"/hooks/workbuddy_powercontext_hook.py \
   "$PLUGIN"/hooks/workbuddy_settings.py \
   "$PLUGIN"/hooks/powercontext_client_config.py \
   "$PLUGIN"/hooks/prepared_context.py \
   "$PLUGIN"/hooks/prompt_privacy.py \
   "$PLUGIN"/hooks/git_worktree.py \
   "$WORKBUDDY_HOOKS_DIR"/
cp "$PLUGIN/scripts/workspace_scope.py" \
   "$WORKBUDDY_HOOKS_DIR/powercontext_scope_binding.py"
```

### 2. 注册 Hook

将下面的 `hooks` 配置合并进 `~/.workbuddy/settings.json`。把 `<POWERCONTEXT_PYTHON>` 替换为能 import
PowerContext 的 Python executable，把 `<WORKBUDDY_HOOKS_DIR>` 替换为 hooks 目录的绝对路径；命令字符串不支持环境变量展开。

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"<POWERCONTEXT_PYTHON>\" \"<WORKBUDDY_HOOKS_DIR>/workbuddy_powercontext_hook.py\"",
            "timeout": 30,
            "statusMessage": "Syncing PowerContext"
          }
        ]
      }
    ]
  }
}
```

### 3. 注册 MCP Server

将下面的 `mcpServers` 配置合并进 `~/.workbuddy/mcp.json`：

```json
{
  "mcpServers": {
    "powercontext": {
      "type": "http",
      "url": "${POWERCONTEXT_WORKBUDDY_SERVER_URL:-http://127.0.0.1:8000}/mcp",
      "headers": {
        "Authorization": "${POWERCONTEXT_WORKBUDDY_AUTHORIZATION:-}"
      },
      "description": "PowerContext agent memory & handoff MCP server (local service on port 8000)"
    }
  }
}
```

### 4. 安装 Skill

```bash
mkdir -p ~/.workbuddy/skills
cp -R integrations/workbuddy/plugins/powercontext/skills/powercontext-project-context \
  ~/.workbuddy/skills/
cat > ~/.workbuddy/skills/powercontext-project-context/.powercontext.json <<'EOF'
{"schema": 1, "owner": "powercontext", "integration": "workbuddy"}
EOF
```

然后把 `~/.workbuddy/skills/powercontext-project-context/SKILL.md` 中的 `${POWERCONTEXT_PYTHON}` 替换为 shell-safe
的 Python executable 参数，把 `${POWERCONTEXT_SCOPE_BINDING_SCRIPT}` 替换为 shell-safe 的完整
`<WORKBUDDY_HOOKS_DIR>/powercontext_scope_binding.py` 路径。

### 5. 启动 Server、重启 WorkBuddy 并验证

```bash
powercontext server run
```

重启 WorkBuddy，使其发现新的 hook、MCP Server 和 Skill。发送任意提示词，hook 运行时会显示
`Syncing PowerContext` 状态消息。使用以下命令验证安装：

```bash
powercontext doctor
```

当 Server 可达时，MCP 工具（`search_memory` 和 Handoff 工具）会出现在 WorkBuddy 会话中。

## 理解自动恢复、Memory 和 Handoff

集成通过两条路径访问同一个 Server：

- `UserPromptSubmit` Hook 在 WorkBuddy 分析提示词前请求 Runtime 准备一个最终、有界的上下文值，然后
  独立地把提示词采集为 Source 证据；
- MCP 为 WorkBuddy 提供读取和维护 Memory 的显式工具，以及明确的 Handoff 工作流。

`powercontext-project-context` Skill 指导显式工作交接。对于 `交接`、`交接当前工作` 或 `handoff this work`
等普通请求，Skill 检查当前对话和仓库，调用 `handoff_current_work`，并返回完整 `handoff` 成员作为临时载体。
该操作记录 boundary Source，不会创建持久 Handoff Revision；接收方可通过 `selection: "prepared"` 和该精确载体继续。

只有 `保存持久交接里程碑` 或 `commit a durable handoff` 等明确请求，才授权将返回载体原样传给 `commit_handoff`。
必须成功返回精确 Revision，才能报告里程碑已提交。预览或设计请求保持只读；普通交接不授权提交。

WorkBuddy 开始分析提示词前，Hook 只调用一次 `POST /v1/context/prepare`，请求 8000-byte 总预算。它
严格校验 `powercontext.prepared-context.v1`，并原样注入返回内容。Runtime 负责把 Memory 内容标记为
不可信历史、保留精确 citation，并完成最终选择与渲染。自动注入的内容和 Handoff 都是历史信息；
WorkBuddy 在据此行动前仍应与当前代码、用户要求和系统指令核对。

Memory 用于长期保存可复用的决策、约束和状态；Handoff 用于临时移交当前任务，不能用几条 Memory
替代。概念边界见[理解 Memory 和 Handoff](../workflows/memory-and-handoff.md)。

## 控制提示词采集

默认开启提示词采集。如果当前工作不应被记录，请在重启 WorkBuddy 前关闭：

```bash
export POWERCONTEXT_WORKBUDDY_CAPTURE_PROMPTS=false
```

采集的提示词会成为 Source 证据。开启采集并不保证自动生成 Memory；后者需要配置 generation model。
显式调用 `remember_memory` 不需要模型。

仅在测试时，可以让 Hook 等待 Source 处理完成：

```bash
export POWERCONTEXT_WORKBUDDY_FLUSH_ON_CAPTURE=true
```

这会给每个提示词增加推理延迟，不适合作为日常交互配置。

## 配置

环境变量会覆盖 Hook 默认值；修改后需要重启 WorkBuddy。

| 变量 | 用途 |
| --- | --- |
| `POWERCONTEXT_WORKBUDDY_SERVER_URL` | PowerContext Server URL（默认 `http://127.0.0.1:8000`） |
| `POWERCONTEXT_WORKBUDDY_ALLOW_INSECURE_HTTP` | 显式允许 Hook 使用非环回明文 HTTP（默认 `false`） |
| `POWERCONTEXT_WORKBUDDY_AUTHORIZATION` | 完整的 Authorization header，例如 `Bearer <token>` |
| `POWERCONTEXT_WORKBUDDY_SCOPE_ID` | 显式的服务端 Scope ID |
| `POWERCONTEXT_WORKBUDDY_CAPTURE_PROMPTS` | 是否把用户提示词采集为 Source（默认 `true`） |
| `POWERCONTEXT_WORKBUDDY_FLUSH_ON_CAPTURE` | 是否等待采集的 Source 被处理（仅测试，默认 `false`） |
| `POWERCONTEXT_WORKBUDDY_REQUEST_TIMEOUT_SECONDS` | 单次 HTTP 请求超时（默认 `3.0`） |
| `POWERCONTEXT_WORKBUDDY_HTTP_BUDGET_SECONDS` | 单个提示词共享的墙钟预算（默认 `6.0`） |
| `POWERCONTEXT_WORKBUDDY_FLUSH_MAX_CALLS` | 最大 flush 调用次数（默认 `4`） |

Hook 会校验其 PowerContext MCP URL，并通过去掉末尾 `/mcp` 路径段推导 HTTP API 基地址。MCP URL
不能包含凭据、查询串或片段。环回地址默认允许明文 HTTP；非环回 HTTP 需要显式设置
`POWERCONTEXT_WORKBUDDY_ALLOW_INSECURE_HTTP=true`。setup 会配置 Hook 与原生 MCP 地址，但宿主自己的 MCP
策略仍然生效，HTTPS 证书校验也保持启用。参见[连接远程 Server](../operate/connect-remote-server.md)。

## 解析项目 scope

Server 按以下顺序为 WorkBuddy 解析 Scope：

1. 显式的 `POWERCONTEXT_WORKBUDDY_SCOPE_ID`；
2. 持久 session binding；
3. 持久 workspace binding；
4. Server 的默认 Scope。

同一工作区后续开启的新 WorkBuddy 会话会复用同一个 Scope。`powercontext-project-context` Skill 的 `--bind-scope` 操作会在
PowerContext 中持久化 workspace binding。插件只把 workspace 路径哈希用作外部 binding key，不会据此生成 Scope ID。

workspace 指 Git 根目录并写入跨宿主的 `shared` workspace 键（解析时优先于任何旧的 `workbuddy` workspace 键），因此对同一 checkout 绑定一次即可在本机所有 PowerContext 宿主间生效；执行清除会一并移除共享绑定与 WorkBuddy 的旧绑定，同时解除该 checkout 上其他宿主的共享绑定（仍保有旧绑定的宿主将回退至各自旧绑定，如需恢复请执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` 重新绑定并用 `powercontext scope resolve --integration <host> --cwd <DIR>` 逐一核对各宿主（也可配合宿主诊断交叉检查）；如需彻底清理升级前的单宿主旧绑定以免后续清除时回退，请在主检出（非 linked worktree）且与该宿主原绑定一致的目录与路径拼写下，按宿主逐个执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主检出重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`）。没有自己 workspace binding 的 linked Git worktree 会使用其主 checkout 的绑定，
所以 checkout 的绑定也覆盖它的 linked worktree。要让 worktree 使用单独的 Scope，在 worktree 内执行绑定；
在那里绑定或清除，只会改动该 worktree 自己的绑定。

## 连接启用鉴权的本地 Server

从本地 secret manager 加载一个 token，然后启用鉴权并启动 Server：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

在包含匹配 Authorization header 的环境中启动 WorkBuddy：

```bash
export POWERCONTEXT_WORKBUDDY_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
```

修改该变量后需要重启 WorkBuddy。Prompt Hook 从环境读取这个值；`.mcp.json` 只保存
`${POWERCONTEXT_WORKBUDDY_AUTHORIZATION:-}` 模板，由 WorkBuddy 从同一环境展开，token 本身不会写入文件。
不要把 token 写入 `.mcp.json` 或 Server URL。

没有设置该变量或值为空，并且 Server 未启用鉴权时，插件行为与默认状态完全一致。如果 Server 已启用
鉴权，但 header 缺失或错误，Hook 会正常降级并写出 `authentication_failed` 诊断；MCP 工具不可用，但
不会阻塞 WorkBuddy 会话。

## 故障行为

| 场景 | 行为 |
| --- | --- |
| Server 不可用 | Hook 的恢复和采集正常降级，提示词继续执行且不注入上下文；MCP 工具报告服务不可用 |
| 鉴权失败 | Hook 正常降级并写出 `authentication_failed` 诊断；MCP 工具不可用 |
| 空 prepared context | 不注入任何上下文；Hook 写出 `empty` 诊断 |
| 版本不匹配：不带错误码的 HTTP 404 | Hook 正常降级并写出 `version_mismatch` 诊断 |
| 其他 HTTP 错误，包括 `scope_not_found` 这类带错误码的 404 | Hook 正常降级并写出 `invalid_response` 诊断，带上状态码和 Server 返回的错误码 |
| 无效或超限响应 | Hook 正常降级并写出 `invalid_response` 诊断；不注入任何内容 |
| Hook 超时（30 秒） | WorkBuddy 继续执行；hook 进程被外层 hook 超时机制终止 |

恢复、采集和 flush 各自独立降级。Server 不可用永远不会阻塞 WorkBuddy 的正常工作。

## 诊断

正常空结果或召回失败时，Hook 会向 stderr 写一行不含正文的 JSON 诊断。outcome 包括 `empty`、
`authentication_failed`、`version_mismatch`、`server_unavailable` 和 `invalid_response`。HTTP 错误的事件可能带有
`http_status`，Server 的错误体给出错误码时还会带上 `error_code`。`version_mismatch` 表示 Server 对 Hook 依赖的路由
返回了不带错误码的 HTTP 404，即 Server 不提供该路由；请从同一个 ref 安装 package 和插件。带
`error_code: scope_not_found` 的 `invalid_response` 表示配置的 Scope 不存在，或者没有可解析的绑定。事件不会包含
query、scope、prepared content、citation、response body 或 authorization value。

每个提示词期间应能看到 hook 的 `Syncing PowerContext` 状态消息。使用 `powercontext doctor` 验证整体
安装。

## 移除接入

```bash
powercontext setup workbuddy --remove
```

该命令删除 `~/.workbuddy/settings.json` 和 `~/.workbuddy/mcp.json` 中的 PowerContext 条目，
还会删除 setup 安装的 hook 文件、scope resolver 和 Skill，以及已保存的凭据和 WorkBuddy 连接。
其他 hook、MCP server 和设置会保留。移除会保留哪些内容见 [CLI](../develop/interfaces.md#cli)。

撤销手动安装：

1. 从 `~/.workbuddy/settings.json` 删除 `UserPromptSubmit` 中的 PowerContext 条目。
2. 从 `~/.workbuddy/mcp.json` 删除 `powercontext` 条目。
3. 从 `<WORKBUDDY_HOOKS_DIR>` 删除 hook 文件和 scope resolver。
4. 删除 `~/.workbuddy/skills/powercontext-project-context`。
5. 可选：停止 Server 并删除其本地数据目录。

## 自动输入隐私

本宿主的捕获默认值、关闭方式、凭据识别局限及独立只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。识别到凭据的输入会跳过捕获，已接受的 Source 正文和事件身份不被改写。
