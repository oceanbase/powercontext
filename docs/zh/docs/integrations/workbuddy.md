---
title: WorkBuddy
description: 通过 Hook、MCP 与 Skill 将 WorkBuddy 接入 PowerContext，检查提示词采集、召回和 Handoff 工具。
status: community
icon: workbuddy
---

# WorkBuddy

`community`

PowerContext 通过 `UserPromptSubmit` Hook、MCP 服务与 `powercontext-project-context` Skill 接入 WorkBuddy 桌面端，在每轮对话前自动召回有界上下文、采集用户提示词，并提供显式 Memory 与 Handoff 工具。

## 前置条件

- 已安装并启动 PowerContext Server（与下方插件使用同一 `master` revision）：
  `uv tool install --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"`，然后执行 `powercontext server run`。
- 支持用户级 Hook、MCP 与 Skill 的 WorkBuddy 桌面应用。
- 已加入 `PATH` 的 Python 3.11 或更新版本，用于运行 Hook 进程。
- 仓库内的插件目录：`integrations/workbuddy/plugins/powercontext`。

该集成不负责启动或内嵌 Server，仅通过 HTTP 与运行中的 PowerContext Server 通信。

## 使用 PowerContext CLI 安装

WorkBuddy 支持 `setup workbuddy`、`config agent workbuddy` 和 `doctor workbuddy`，也可以与其他宿主一起批量配置。

通过 CLI 从 GitHub 源或本地仓库一键安装 Hook、MCP 配置与 Skill：

```bash
powercontext setup workbuddy
```

使用本地源码仓库时，将 `--source` 指向仓库根目录或插件目录：

```bash
powercontext setup workbuddy --source /path/to/powercontext
```

安装器会完成以下配置（保留既有设置与其他 MCP 服务）：

- 将 Hook 驱动与 scope resolver 写入 `~/.workbuddy/hooks`。
- 将 `UserPromptSubmit` Hook 合并进 `~/.workbuddy/settings.json`。
- 在 `~/.workbuddy/mcp.json` 中注册 `powercontext` 服务。
- 将 `powercontext-project-context` Skill 安装到 `~/.workbuddy/skills`，并自动解析 Skill 中的命令占位符。

验证安装并重启 WorkBuddy：

```bash
powercontext doctor workbuddy
powercontext server run
```

## 手动安装（备选）

如果希望手动部署插件文件，可按以下步骤操作（以下示例使用 `~/.workbuddy/hooks` 作为目标目录；请确保所有 `<WORKBUDDY_HOOKS_DIR>` 保持一致）。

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

将以下 `hooks` 配置合并到 `~/.workbuddy/settings.json`。请将 `<POWERCONTEXT_PYTHON>` 替换为可导入 PowerContext 的 Python 可执行文件路径，将 `<WORKBUDDY_HOOKS_DIR>` 替换为 Hook 目录的绝对路径（命令字符串不支持环境变量展开）。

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

将以下 `mcpServers` 配置合并到 `~/.workbuddy/mcp.json`：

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

随后替换 `~/.workbuddy/skills/powercontext-project-context/SKILL.md` 中的两个占位符：

- `${POWERCONTEXT_PYTHON}`：shell 安全的 Python 可执行文件路径；
- `${POWERCONTEXT_SCOPE_BINDING_SCRIPT}`：`<WORKBUDDY_HOOKS_DIR>/powercontext_scope_binding.py` 的完整路径。

### 5. 启动 Server、重启 WorkBuddy 并验证

```bash
powercontext server run
```

重启 WorkBuddy 以加载新的 Hook、MCP 服务和 Skill。发送任意提示词时，Hook 运行会显示 `Syncing PowerContext` 状态提示。使用以下命令验证整体安装：

```bash
powercontext doctor
```

Server 可达时，`search_memory` 与 Handoff 等 MCP 工具会出现在 WorkBuddy 会话中。

## 理解自动恢复、Memory 和 Handoff

插件通过两条路径协同访问同一台 PowerContext Server：

- **`UserPromptSubmit` Hook**：在 WorkBuddy 解析提示词前，向 Runtime 请求 8000-byte 预算的有界上下文（仅调用一次 `POST /v1/context/prepare`，严格校验 `powercontext.prepared-context.v1` 后原样注入），并独立将提示词采集为 Source 证据。
- **MCP 工具**：为 WorkBuddy 提供显式检索、维护 Memory 与执行 Handoff 工作流的工具能力。

`powercontext-project-context` Skill 规范了工作交接流程：

- 收到“交接”“交接当前工作”或 `handoff this work` 等普通请求时，Skill 引导模型检查当前对话与仓库状态并调用 `handoff_current_work`，返回完整的 `handoff` 对象作为临时载体（记录 boundary Source，不创建持久修订），接收方可通过 `selection: "prepared"` 与该载体继续工作。
- 仅当用户明确提出“保存持久交接里程碑”或 `commit a durable handoff` 时，才可将载体原样传入 `commit_handoff`，并在成功返回精确修订号后报告已提交；预览或设计类请求保持只读。

> [!NOTE]
> 自动注入的内容与 Handoff 均属于历史参考信息，模型行动前须核对当前代码、用户诉求与系统指令。Memory 用于长期沉淀决策、约束与状态，Handoff 用于临时移交当前任务，概念边界见[理解 Memory 和 Handoff](../workflows/memory-and-handoff.md)。

## 控制提示词采集

默认开启提示词采集。若当前任务不应留存提示词记录，请在重启 WorkBuddy 前关闭：

```bash
export POWERCONTEXT_WORKBUDDY_CAPTURE_PROMPTS=false
```

采集的提示词会保存为 Source 证据，后台配置了生成模型后才会进一步抽取为 Memory；显式调用 `remember_memory` 则不依赖生成模型。

仅在测试场景下需要 Hook 同步等待 Source 处理完成时，可开启：

```bash
export POWERCONTEXT_WORKBUDDY_FLUSH_ON_CAPTURE=true
```

该选项会为每条提示词增加处理耗时，日常交互请保持默认的 `false`。

## 控制提示词召回

每轮开始前，Hook 会为提交的提示词准备上下文并注入。若只想停止自动召回、保留提示词采集，请在重启 WorkBuddy 前设置：

```bash
export POWERCONTEXT_WORKBUDDY_PROMPT_RECALL=false
```

此后 Hook 不再发送准备请求，也不注入上下文；MCP 工具仍可使用，模型可在需要时检索 Memory。若同时关闭提示词采集，Hook 不发送任何请求。

## 配置

环境变量会覆盖 Hook 默认值，修改后需重启 WorkBuddy 生效：

| 变量 | 用途 |
| --- | --- |
| `POWERCONTEXT_WORKBUDDY_SERVER_URL` | PowerContext Server URL，覆盖 `setup` 保存的地址（默认 `http://127.0.0.1:8000`） |
| `POWERCONTEXT_WORKBUDDY_ALLOW_INSECURE_HTTP` | 显式允许 Hook 使用非环回明文 HTTP（默认 `false`） |
| `POWERCONTEXT_WORKBUDDY_AUTHORIZATION` | 完整的 Authorization header，例如 `Bearer <token>`，覆盖 `setup` 保存的凭据 |
| `POWERCONTEXT_WORKBUDDY_SCOPE_ID` | 显式的服务端 Scope ID |
| `POWERCONTEXT_WORKBUDDY_PROMPT_RECALL` | 是否为每个提示词准备并注入上下文（默认 `true`） |
| `POWERCONTEXT_WORKBUDDY_CAPTURE_PROMPTS` | 是否把用户提示词采集为 Source（默认 `true`） |
| `POWERCONTEXT_WORKBUDDY_FLUSH_ON_CAPTURE` | 是否等待采集的 Source 被处理（仅测试，默认 `false`） |
| `POWERCONTEXT_WORKBUDDY_REQUEST_TIMEOUT_SECONDS` | 单次 HTTP 请求超时（默认 `3.0`） |
| `POWERCONTEXT_WORKBUDDY_HTTP_BUDGET_SECONDS` | 单个提示词共享的总耗时预算（默认 `6.0` 秒） |
| `POWERCONTEXT_WORKBUDDY_FLUSH_MAX_CALLS` | 最大 flush 调用次数（默认 `4`） |

- **URL 来源**：Hook 依次采用 `POWERCONTEXT_WORKBUDDY_SERVER_URL`、`setup` 保存的地址、`POWERCONTEXT_CLIENT_SERVER_URL` 和默认地址中第一个已设置的值。
- **URL 推导**：Hook 会校验配置的 PowerContext MCP URL，并去掉末尾 `/mcp` 路径段得到 HTTP API 基地址（URL 不能含凭据、查询串或片段）。
- **传输策略**：环回地址默认允许明文 HTTP；非环回 HTTP 需设置 `POWERCONTEXT_WORKBUDDY_ALLOW_INSECURE_HTTP=true`。宿主自身的 MCP 策略独立生效，HTTPS 证书校验始终开启，详情见[连接远程 Server](../operate/connect-remote-server.md)。

## 解析项目 scope

Server 按以下顺序为 WorkBuddy 解析 Scope：

1. 显式的 `POWERCONTEXT_WORKBUDDY_SCOPE_ID`。
2. 持久化 session binding。
3. 持久化 workspace binding。
4. Server 默认 Scope。

通过 `powercontext-project-context` Skill 的 `--bind-scope` 操作可持久化 workspace binding，使同一工作区后续启动的会话复用同一个 Scope。插件仅将工作区路径哈希用作外部 binding key，不会据此生成 Scope ID。

- **绑定一次，所有宿主共用**：workspace 对应 Git 根目录，绑定写入跨宿主的 `shared` workspace 键（解析时优先于旧的 `workbuddy` workspace 键），本机所有 PowerContext 宿主都会使用该 Scope。
- **清除绑定**：清除会同时删除 `shared` 绑定与 WorkBuddy 的旧绑定，其他宿主在该 checkout 上也随之解绑；仍保留升级前单宿主绑定的宿主会改用各自的旧绑定。
- **Linked worktree**：未单独绑定 Scope 的 linked Git worktree 会沿用主仓库的绑定；如需让特定 worktree 使用独立 Scope，请在该 worktree 目录内单独执行绑定或清除操作。

<details>
<summary>展开查看清除后恢复共享绑定、清理升级前旧绑定的步骤</summary>

- **恢复共享绑定**：执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`，再对每个宿主执行 `powercontext scope resolve --integration <host> --cwd <DIR>` 核对解析结果，也可对照宿主诊断输出交叉检查。
- **清理升级前的单宿主绑定**：为免以后清除时又改用这些旧绑定，请在主仓库（不是 linked worktree）中，按各宿主当初绑定时的目录与路径写法，逐个宿主执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主仓库重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

</details>

## 连接启用鉴权的本地 Server

从本地凭据管理器加载 token 后，开启 Server 鉴权并启动：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

运行 `setup` 时提供匹配的 token，可用 `POWERCONTEXT_WORKBUDDY_AUTHORIZATION`（完整请求头）或 `POWERCONTEXT_CLIENT_API_TOKEN`（裸 token）：

```bash
export POWERCONTEXT_WORKBUDDY_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup workbuddy
```

然后重启 WorkBuddy。启动时无需再导出鉴权变量，因为 `setup` 会把凭据写入两处：

- **`~/.workbuddy/powercontext/credentials.json`**：供 Hook 与 scope resolver 使用。若当前 Server URL 与保存时不同、文件损坏或 POSIX 权限过宽，它们会忽略该文件，不发送 Authorization 请求头。
- **`~/.workbuddy/mcp.json` 的 `powercontext` 条目**：供 MCP 工具使用。该条目无法引用已保存的凭据，因此 `setup` 会在其中写入明文的 Server URL 和 `Authorization` 请求头，并在 macOS 和 Linux 上将 `mcp.json` 设为仅所有者可读写。请勿分享或提交该文件。

后续调整方式：

- **轮换 token**：带新 token 重新运行 `setup`；不带 token 重跑则保留已保存的凭据。你自己写入该条目的请求头会一直保留，直到带 token 运行 `setup`。条目中没有已保存的凭据时，`powercontext doctor workbuddy` 会报错。
- **临时覆盖**：在启动 WorkBuddy 的环境中设置 `POWERCONTEXT_WORKBUDDY_SERVER_URL` 或 `POWERCONTEXT_WORKBUDDY_AUTHORIZATION`，只覆盖 Hook 与 scope resolver 使用的保存值；MCP 工具仍使用 `mcp.json` 中的明文值。
- **切换 Server**：带上新 Server 的 `--server-url` 和 token 重新运行 `setup`，Hook、scope resolver 与 MCP 工具会一起切换。不带 token 时，`setup` 会从 `mcp.json` 中去掉原 Server 的凭据；如果条目中的 `Authorization` 请求头与已保存的凭据不一致，`setup` 无法判断它属于哪个 Server，会报错停下并保留原连接。此时请提供新 Server 的 token，或先从条目中删除该请求头。

手动安装没有已保存的凭据，需要在启动 WorkBuddy 的环境中设置 `POWERCONTEXT_WORKBUDDY_AUTHORIZATION`：Hook 直接读取该变量，`mcp.json` 中的模板由 WorkBuddy 展开。请勿将 token 写入 Server URL。

若 Server 未开启鉴权且未配置凭据，插件按匿名模式运行；若 Server 已开启鉴权而请求头缺失或无效，Hook 自动降级并输出 `authentication_failed` 诊断，MCP 工具暂不可用，不阻塞会话。

## 故障行为

恢复、采集与 flush 各自独立降级，Server 不可用时不会阻塞 WorkBuddy 的正常交互：

| 场景 | 行为 |
| --- | --- |
| Server 不可用 | Hook 的恢复和采集自动降级，提示词继续执行且不注入上下文；MCP 工具报告服务不可用 |
| 鉴权失败 | Hook 自动降级并写出 `authentication_failed` 诊断；MCP 工具不可用 |
| 空 prepared context | 不注入任何上下文；Hook 写出 `empty` 诊断 |
| 版本不匹配：不带错误码的 HTTP 404 | Hook 自动降级并写出 `version_mismatch` 诊断 |
| 其他 HTTP 错误，包括 `scope_not_found` 这类带错误码的 404 | Hook 自动降级并写出 `invalid_response` 诊断，带上状态码和 Server 返回的错误码 |
| 无效或超限响应 | Hook 自动降级并写出 `invalid_response` 诊断；不注入任何内容 |
| Hook 超时（30 秒） | WorkBuddy 继续执行；hook 进程被外层 hook 超时机制终止 |

## 诊断

结果为空或召回失败时，Hook 会向 stderr 输出一行不含正文的 JSON 诊断：

- **`outcome`**：`empty`、`authentication_failed`、`version_mismatch`、`server_unavailable` 或 `invalid_response`。
- **`http_status` 与 `error_code`**：适用时附带 HTTP 状态码和 Server 错误码（`scope_not_found` 表示 Scope 不存在或无可用绑定；`version_mismatch` 表示服务端缺少路由，请保持客户端与服务端在同一 ref）。
- **隐私边界**：诊断事件不包含 query、Scope、Prepared Context 正文、citation、响应体或 Authorization 值。

每次提交提示词时界面应显示 `Syncing PowerContext` 状态信息，也可以运行 `powercontext doctor` 检查整体配置。

## 移除接入

```bash
powercontext setup workbuddy --remove
```

该命令会清理 `~/.workbuddy/settings.json` 与 `~/.workbuddy/mcp.json` 中的 PowerContext 条目，删除 Hook 文件、scope resolver、Skill、已保存凭据和 WorkBuddy 连接，保留其他 Hook、MCP 服务与设置。详见 [CLI](../develop/interfaces.md#cli)。

手动安装可通过以下步骤撤销：

1. 从 `~/.workbuddy/settings.json` 删除 `UserPromptSubmit` 中的 PowerContext 条目。
2. 从 `~/.workbuddy/mcp.json` 删除 `powercontext` 条目。
3. 从 `<WORKBUDDY_HOOKS_DIR>` 删除 Hook 文件和 scope resolver。
4. 删除 `~/.workbuddy/skills/powercontext-project-context`。
5. 可选：停止 Server 并删除其本地数据目录。

## 自动输入隐私

捕获默认值、关闭方式、凭据识别范围及独立只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。命中凭据规则的输入会跳过捕获，已写入的 Source 正文和事件身份保持不变。
