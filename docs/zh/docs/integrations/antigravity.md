---
title: Antigravity
description: 安装 PowerContext Antigravity 插件，并配置召回、提示词采集、Scope 绑定 MCP 工具和认证。
status: community
icon: antigravity
---

# Antigravity

`community`

## 检查前置条件

先安装 PowerContext 和 Antigravity，并确认执行 setup 的环境可以找到 `python3`：

```bash
powercontext --version
agy --version
python3 --version
```

Antigravity（`agy` CLI 和 Antigravity 桌面应用）使用 setup 解析到的 Python 3.9+ 标准库解释器运行插件 Hook，不需要单独的插件虚拟环境。

Python package 和插件应使用同一个 PowerContext 仓库 ref。Hook 会校验带版本的 Prepared Context contract，因此旧 Server 与新插件混用时，召回可能被禁用，但不会阻塞 Antigravity。

## 安装或更新插件

先按[快速开始](../get-started/quickstart.md)生成配置并启动 Server。在运行 Antigravity 的机器加载客户端文件：

```bash
set -a
. ./.env
set +a
powercontext setup antigravity --server-url "$POWERCONTEXT_ANTIGRAVITY_SERVER_URL"
```

setup 会在 `~/.gemini/config/plugins/powercontext` 安装或更新插件，写入 `powercontext.json`（含 `server_url`、`allow_insecure_http` 和 `capture_prompts`）与 `mcp_config.json`，并在更新时保留用户自定义内容及省略的采集偏好。若目标路径是已识别的开发软链接，setup 会替换为受管副本并保留既有偏好设置和用户指引修改。

使用本地 checkout 时，传入目录：

```bash
powercontext setup antigravity --source ./powercontext
```

安装完成并确认 Server 正在运行后，检查安装并开启新的 Antigravity 会话：

```bash
powercontext doctor antigravity
agy
```

如果安装或更新时 Antigravity 已经在运行，请重新加载窗口或重启 Antigravity，以便加载更新后的 MCP Server 配置和 Hook。`doctor antigravity` 主要检查本地安装状态与 Server 就绪度，完整记忆还需完成[Source 与主题验收](../get-started/quickstart.md#4-按所选模式验收记忆)。

为新 Scope 执行 `.env.next-steps.md` 中的创建请求，把返回的真实 `scope_id` 写入 `.env` 的 `POWERCONTEXT_ANTIGRAVITY_SCOPE_ID`，然后重新加载并开启新会话。客户端加载 `.env` 即可；该文件包含完整安装配置，只应复制到可信机器。

## 理解插件行为

对于每条用户 prompt，`PreInvocation` Hook 会：

1. 结合 `invocationNum` 与会话 transcript 步骤边界对多步工具循环和异步唤醒去重；
2. 按显式、session、workspace 和默认 binding 解析当前 Scope；
3. 每轮最多调用一次 `POST /v1/context/prepare`，严格校验 `powercontext.prepared-context.v1`，并通过 `injectSteps` 注入每轮指引与召回上下文；
4. 独立地将 prompt 采集为普通 Content Source 证据。

召回先对识别到的凭据脱敏并去掉首尾空白，再给 query 定界（最多保留 8192 个字符与 8192 个 UTF-8 字节，超出时保留末尾文本）。凭据脱敏改变 prompt 时会跳过整个采集事件，不会把改写后的文本存为 Source；见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。

成功解析 Scope 后，`PreInvocation` 也会向 Antigravity 提供每轮指引：当任务实际完成或明确中断时，调用可用的 MCP 工具 `record_task_outcome`。中间回合、`Stop` 和会话结束本身都不足以触发记录。

启动上下文是独立且默认关闭的 `SessionStart` 路径：

```bash
export POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_CONTEXT=true
agy
```

启用后，`SessionStart` 按 `powercontext.scope-bootstrap.v1` 最多注入 6 个标记为 `bootstrap-context` 的 active Atomic Memory Artifact（默认预算 4096 bytes，可通过 `POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_MAX_BYTES` 在 512 到 8192 之间调整），也可通过 `POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_HANDOFF` 指定一个 exact committed Handoff。

`PreToolUse` Hook（`hooks/bind_tools.py`）拦截 PowerContext MCP 调用（`call_mcp_tool` 与 `mcp_powercontext*`），校验 Hook 与 `mcp_config.json` 的 Server URL 一致性，并在保持 `"decision": "ask"` 宿主审批规则的前提下，将 `scope_id`、`selection`、`binding_keys` 或会话 `key` 重写为当前会话与工作区绑定的 Scope。在无头运行（`agy -p`）中，Antigravity 默认拒绝未被放行规则覆盖的 MCP 工具；若非交互运行需要调用 PowerContext MCP 工具，请传入显式放行规则：

```bash
agy -p "…" --settings '{"permissions":{"allow":["mcp(powercontext_powercontext/*)"]}}'
```

遇到传输故障或 HTTP 502、503、504 时，`PreToolUse` 可以重试一次只读 Scope 查询。每次查询最多用 3 秒，两次查询使用相同的绑定键和 HTTP 截止时间。
宿主的超时时间为 8 秒，Hook 为启动和输出预留 2 秒，因此 HTTP 请求和重试前的等待合计最多用 6 秒。
仅当剩余时间超过 800 毫秒时，Hook 才会等待 300 毫秒。等待结束后，若剩余时间仍超过 500 毫秒，才会重试。
Hook 不重试绑定写入或 MCP 工具调用。若解析仍然失败，Hook 会拒绝调用。

如果 Server 每次都需要 4 秒才能响应，即使在 `PreToolUse` 的 6 秒 HTTP 时限内，两次查询也都会超时，Hook 会拒绝调用。
将 `POWERCONTEXT_ANTIGRAVITY_HTTP_BUDGET_SECONDS` 调高到默认值 9 秒以上也无法延长这一时限。调低该值则可能导致剩余时间不足以重试。
例如，总预算为 3 秒时，如果首次查询在 3 秒后超时，就没有时间进行第二次查询。

Scope 按以下顺序解析：

1. 显式设置的 `POWERCONTEXT_ANTIGRAVITY_SCOPE_ID`；
2. PowerContext 保存的持久 session binding；
3. PowerContext 保存的持久 workspace binding；
4. Server 的默认 Scope。

自动保存 Session 绑定收到 `403 forbidden` 时，宿主沿用本次解析结果，不新增绑定。
没有已保存的 Session 绑定时，后续解析可能随工作目录改绑而变化。手动绑定命令仍会报告错误。

使用随附 resolver 将 checkout 绑定到一个已知 Scope：

```bash
python3 "${HOME}/.gemini/config/plugins/powercontext/scripts/scope_binding.py" \
  --cwd "$PWD" --bind-scope "SCOPE_ID"
```

- **绑定一次，所有宿主共用**：workspace 指向 Git 根目录，绑定写入跨宿主的 `shared` workspace 键（解析时优先于旧的 `antigravity` workspace 键），本机所有 PowerContext 宿主都会使用该 Scope。
- **清除绑定**：`--clear-scope` 同时删除 `shared` 绑定与 Antigravity 的旧 workspace 绑定，其他宿主在该 checkout 上也随之解绑；仍保留升级前单宿主绑定的宿主会改用各自的旧绑定。
- **Linked worktree**：未单独绑定的 linked Git worktree 使用主仓库的绑定；在 worktree 内绑定或清除只改动该 worktree 自己的绑定。

<details>
<summary>展开查看清除后恢复共享绑定、清理升级前旧绑定的步骤</summary>

- **恢复共享绑定**：执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`，再对每个宿主执行 `powercontext scope resolve --integration <host> --cwd <DIR>` 核对解析结果，也可对照宿主诊断输出交叉检查。
- **清理升级前的单宿主绑定**：为免以后清除时又改用这些旧绑定，请在主仓库（不是 linked worktree）中，按各宿主当初绑定时的目录与路径写法，逐个宿主执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主仓库重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

</details>

## 配置 Server 地址和提示词采集

安装时设置 endpoint 或关闭提示词自动采集：

```bash
powercontext setup antigravity \
  --server-url http://127.0.0.1:9000 \
  --no-capture-prompts
```

环境变量可以只为单次启动覆盖 Hook 进程配置：

```bash
export POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS=false
agy
```

若要切换到不同的 Server URL，请重新运行 `powercontext setup antigravity --server-url …`，不要只单独设置 `POWERCONTEXT_ANTIGRAVITY_SERVER_URL`：`PreToolUse` 会在 Hook 的 URL 与 `mcp_config.json` 不一致时拒绝 PowerContext MCP 调用。

Hook 与随附的 Scope resolver 依次采用以下来源中第一个已设置的 Server URL：

1. `POWERCONTEXT_ANTIGRAVITY_SERVER_URL`，它不影响 MCP 工具；
2. setup 保存在插件 `powercontext.json` 中的地址，其次是 `~/.config/powercontext/clients.json` 中的地址；
3. 插件 `mcp_config.json` 中的地址；
4. `POWERCONTEXT_CLIENT_SERVER_URL`；
5. `http://127.0.0.1:8000`。

因此，运行过 setup 后，`POWERCONTEXT_CLIENT_SERVER_URL` 不会让 Hook 改用其他 Server；但省略 `--server-url` 运行 setup 时，setup 仍会读取该变量。未经 setup 安装的插件副本使用自身 `mcp_config.json` 中的地址，未修改时为 `http://127.0.0.1:8000/mcp/`；如需连接其他 Server，请运行 setup。

在更早的版本中，`POWERCONTEXT_CLIENT_SERVER_URL` 会让 Hook 离开 setup 保存的 Server，`PreToolUse` 随后拒绝所有 PowerContext MCP 调用。请重新运行 setup 更新这类安装，并用 `--server-url` 传入要使用的地址（Server 需要认证时还要提供 token），Hook 与 MCP 工具都会使用该 Server。若它不是该变量指向的 Server，新的提示词不会再采集到变量指向的 Server。

### 关闭提示词召回

每次提交提示词时，`PreInvocation` Hook 会准备上下文并注入当前轮次。若只想停止自动召回、保留提示词采集，可为单次启动设置：

```bash
export POWERCONTEXT_ANTIGRAVITY_PROMPT_RECALL=false
agy
```

如需长期关闭，请在 `~/.gemini/config/plugins/powercontext/powercontext.json` 中加入 `"prompt_recall": false`；重新运行 setup 会保留该值。

关闭后，Hook 不再发送准备请求，也不注入 Prepared Context，但仍会采集提示词，并添加简短的任务结果记录指引。若同时关闭采集，Hook 不发送任何请求，也不添加任何内容。启动上下文与 MCP 工具不受影响，模型仍可在需要时检索 Memory。

## 连接启用认证的 Server

从 secret manager 加载 token，再启动 Server：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

在包含匹配 header 的环境中运行 setup：

```bash
export POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup antigravity
```

setup 会以 `0600` 权限保存与 URL 绑定的凭据，并将规范化后的 `Bearer` header 写入插件 `mcp_config.json`。携带新 token 重新运行 setup 会同时轮换两者；不带 token 重新运行会保留同一 endpoint 已保存的凭据。轮换凭据后请重新加载或重启正在运行的 Antigravity。环回地址默认允许明文 HTTP；连接非环回 HTTP Server 时，请使用 HTTPS 或显式设置 `POWERCONTEXT_ANTIGRAVITY_ALLOW_INSECURE_HTTP=true`。

## 理解失败行为

召回与采集彼此独立，并且都会 fail open。Scope 解析失败时，`PreInvocation` 既不召回也不采集，并以 `scope_resolve` 诊断事件报告失败，不会阻塞 Antigravity。成功解析 Scope 后，即使 Prepared Context 为空或召回失败，Hook 仍会注入任务结果记录指引。

## 环境变量

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_ANTIGRAVITY_SERVER_URL` | setup 保存的地址 | Hook 使用的 Server base URL（`PreToolUse` 要求与 `mcp_config.json` 一致） |
| `POWERCONTEXT_ANTIGRAVITY_ALLOW_INSECURE_HTTP` | `false` | 显式允许非环回明文 HTTP |
| `POWERCONTEXT_ANTIGRAVITY_SCOPE_ID` | 未设置 | 覆盖持久 binding 和 Server 默认 Scope |
| `POWERCONTEXT_ANTIGRAVITY_AUTHORIZATION` | 未设置 | 覆盖已保存 Hook 凭据的完整 `Bearer <token>` header |
| `POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_CONTEXT` | `false` | 在 `SessionStart` 事件中注入精选启动 profile |
| `POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_MAX_BYTES` | `4096` | 启动上下文总预算（512 到 8192 bytes） |
| `POWERCONTEXT_ANTIGRAVITY_BOOTSTRAP_HANDOFF` | 未设置 | 一个 exact committed Handoff 的 JSON 身份（如 `{"artifact_id":"...","revision":3}`） |
| `POWERCONTEXT_ANTIGRAVITY_PROMPT_RECALL` | `true` | 为每个提示词准备并注入上下文 |
| `POWERCONTEXT_ANTIGRAVITY_CAPTURE_PROMPTS` | `true` | 把用户 prompt 采集为普通 Source 证据 |
| `POWERCONTEXT_ANTIGRAVITY_FLUSH_ON_CAPTURE` | `false` | 采集后等待 Source 处理（用于测试） |
| `POWERCONTEXT_ANTIGRAVITY_REQUEST_TIMEOUT_SECONDS` | `6` | Hook 单次请求超时。`PreToolUse` 的每次 Scope 查询最多用 3 秒。 |
| `POWERCONTEXT_ANTIGRAVITY_HTTP_BUDGET_SECONDS` | `9` | 召回、采集和可选 flush 共用的 Hook HTTP 时间预算 |
| `POWERCONTEXT_ANTIGRAVITY_FLUSH_MAX_CALLS` | `4` | 每个 prompt 最多执行的 flush 次数（1 到 16） |

## 移除插件

```bash
powercontext setup antigravity --remove
```

该命令会删除 setup 安装在 `~/.gemini/config/plugins/powercontext` 的插件目录（含已保存的采集偏好）、已保存的 Antigravity 凭据以及已保存的 Antigravity 连接。Server 数据、Scope 绑定以及其他 Antigravity 插件与设置会保留。完成后请重新加载窗口或重启正在运行的 Antigravity。移除会保留哪些内容见 [CLI](../develop/interfaces.md#cli)。

## 自动输入隐私

本宿主的捕获默认值、关闭方式、凭据识别局限及独立只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。
