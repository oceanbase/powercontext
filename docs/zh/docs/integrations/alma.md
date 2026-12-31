---
title: Alma
description: 在 Alma 中自动召回项目历史，将用户原文和助手回复采集到固定、按线程或按项目绑定的 Scope。
icon: mcp
---

# Alma

`experimental`

Alma 原生插件负责自动召回和 Source 采集。[通用 Agent Plugin](agent-plugin.md) 提供显式 MCP 工具和 `powercontext-project-context` Skill。可在运行 Alma Server 的机器上单独安装其中一个，也可以同时安装。Alma 内置记忆使用独立设置。

插件可独立运行，无需等待 [Alma PR #7](https://github.com/yetone/alma/pull/7) 合并。若当前版本提供 **Settings → Memory → PowerContext**，选中该来源后由 Alma 接管自动记忆。即使记忆已关闭或项目未绑定，插件也会暂停召回和两类采集。该提案仅支持采集用户消息。如需使用插件的回复采集或 Bearer 认证，请选择其他记忆来源并配置插件。两种后端各自维护绑定。切换时选择相同的 Server 和 Scope 即可沿用项目历史。

## 安装原生插件

安装 uv、Node.js 22.18+ 和 pnpm 后，在 PowerContext 仓库根目录执行：

```bash
make alma-build
uv run powercontext server run
```

如果 Server 已在运行，使用现有地址即可。在 Alma 中打开 **Settings → Plugins → Install Plugin → Local Folder**，选择 `integrations/alma/dist/powercontext`。启用 PowerContext 并打开 **Configuration**。Alma 负责管理安装，构建出的插件无需 DSH 即可运行。

| 设置 | 默认值 | 行为 |
| --- | --- | --- |
| `serverUrl` | `http://127.0.0.1:8000` | Server 基础地址。非环回地址建议使用 HTTPS。 |
| `allowInsecureHttp` | `false` | 显式允许非环回地址使用 HTTP。消息和凭据将以明文传输。 |
| `useBearer` | `false` | 要求使用绑定到此地址的凭据。 |
| `scopeId` | 空 | 在线程模式下，可为所有符合条件的会话指定固定 ID。 |
| `bindingMode` | `thread` | 使用已注册的线程或项目绑定。选择 `project` 前先清空 `scopeId`。 |
| `recall` | `false` | 发送前查询项目历史。 |
| `capturePrompts` | `false` | 将用户原文采集为 Source。 |
| `captureReplies` | `false` | 将匹配的顶层助手回复采集为单独的 Source。 |
| `maxBytes` | `4096` | 预备上下文的 UTF-8 字节上限，范围为 512 至 8192。 |

插件仅从 Alma 设置读取端点，忽略 `POWERCONTEXT_CLIENT_SERVER_URL` 和 `powercontext setup` 保存的地址。

当 Alma 使用 PowerContext Gateway 作为模型提供方时，请关闭 `recall`、`capturePrompts` 和 `captureReplies`。Gateway 会准备上下文，也能采集对话。其他组件注入的上下文可能导致 Gateway 拒绝请求。

使用 Bearer 认证时，保存地址并启用 `useBearer`。在命令面板运行 **PowerContext token**，输入不带前缀的 token。提交空值可删除凭据。Alma 管理插件秘密存储，操作系统加密不可用时可能使用本地明文文件。更换地址后，为新端点重新保存凭据。详见[连接远程 Server](../operate/connect-remote-server.md)。

## 绑定 Scope

在普通线程中运行 **PowerContext status**。命令会检查当前线程并向 Server 解析绑定。即使缺少绑定，也会显示线程 ID。使用 `list_scopes` 找到希望与其他 Agent 共享的项目，取得 Server 分配的 ID。

如需隔离不同项目，请将 `scopeId` 留空。管理员可替换以下两个占位符后调用 `set_scope_binding`。同一请求体也适用于 `PUT /v1/scope-bindings`。

```json
{
  "key": { "integration": "alma", "kind": "thread", "external_id": "<threadId>" },
  "scope_id": "<scope_id>"
}
```

再次运行 **PowerContext status** 核对 Scope。若所有线程共用一个项目，可直接在 `scopeId` 中填写项目 ID。每次钩子均以 `allow_default: false` 解析 Scope。绑定缺失或失效时跳过自动处理，请在 Server 上修复绑定后重试。

如需按项目共享，选择 `project` 并运行 **PowerContext status**。在上例中使用 `kind: "project"`，将显示的 Project 值填入 `external_id`。普通项目使用工作区 ID，worktree 继承父工作区 ID。项目外的聊天（含临时工作区、会话工作区）使用显式项目键 `default`，可按需单独绑定。未绑定的项目不会继承个人 Scope。同时设置项目模式和固定 ID 时跳过自动处理。

## 启用自动记忆

按需打开各项开关。验证召回时，可先通过 `remember_memory` 保存一条容易辨认的项目事实并核对回执，再到绑定同一 Scope 的另一线程中提问。

- `chat.message.willSend` 核对已存储的用户消息，查询时排除 Alma 添加的时间戳、引用和文本段内的临时上下文，保留末尾同时满足 8192 个字符和 8192 个 UTF-8 字节上限的文本。校验后的历史证据作为独立文本段追加，保留附件。召回为空或失败时原文放行。历史证据不可信，当前指令优先。
- 用户消息采集独立于召回，仅发送原文。助手回复采集使用 `chat.message.didReceive`，重新核对线程、用户消息、Server 和 Scope。需要当前插件实例见过对应轮次，且宿主发出带用量信息的完成事件。插件最多保留 256 个线程的关联信息。重新加载、切换分支、缺少用量信息或开启新一轮都可能导致跳过回复采集。
- 只采集文本。消息身份与内容共同确定 Source ID，完全相同的重放具有幂等性。重新生成时，插件用原问题召回，只采集替换后的回复。插件跳过带历史上下文标记的文本。用户消息命中凭据规则时，插件先将敏感片段替换为 `[REDACTED]`，再截取召回查询，并跳过两类采集。回复单独命中规则时仅跳过该回复。Source 接收成功表示原文已存储。后台提取 Memory 取决于 Server 配置，显式保存仍需调用 `remember_memory`。

仅处理标记为 `metadata.source: "app"` 的交互式用户消息。插件跳过团队会话、聊天桥接、未知来源、自动提交（含 Alma 的 REST `/send`）、恢复和压缩消息。插件从 `GET /api/settings` 读取记忆来源，从当前分支读取最近消息（发送和查询状态时使用 `GET /api/threads/:id?tail=1`，重新生成和处理回复时使用 `tail=2`，每次线程读取上限为 8 MiB），按需从 `GET /api/workspaces/:id` 获取项目身份。以上请求均通过 `127.0.0.1` 上的 `ALMA_PORT`（默认 `23001`）发往本机。自定义无界面启动端口时，将该变量设为实际监听端口。隐身、隔离、无法访问或无法核验的线程会跳过两项自动功能。每次钩子的网络预算为 4 秒，单次 PowerContext 请求上限为 3 秒。启用用户消息采集时，召回提前 500 毫秒截止。失败时聊天继续。**PowerContext status** 显示最近一次观察到的结果。`prepared` 表示钩子已提供上下文。写入结果为 `unknown` 时，重试前先核对 Server 状态。

| 状态 | 处理方式 |
| --- | --- |
| `incognito`、`isolated`、`privacy_unknown` | 使用隐私状态可核验的普通会话。 |
| `sensitive_content` | 为保护凭据，已跳过采集。 |
| `invalid_server` | 检查地址和 HTTP 授权设置。 |
| `credential_unavailable` | 为当前地址保存 token。 |
| `conflicting_scope_settings` | 在项目模式下清空固定 ID。 |
| `unavailable` | 检查本地 Alma API 和 PowerContext Server。 |

## 添加 MCP 和 Skill

首次安装时，在 PowerContext 仓库根目录执行：

```bash
mkdir -p ~/.agents/plugins
cp -R integrations/agent-plugin/powercontext ~/.agents/plugins/
```

重启 Alma，启用 Agents Skill 来源，在对话中选择 `powercontext`。检查是否出现 `powercontext-project-context` 和 `search_memory`。通用配置通过 Streamable HTTP 连接 `http://127.0.0.1:8000/mcp`。使用其他端点或认证时，在 Alma 自身的 MCP 设置中配置同名连接，该连接优先。请勿将凭据写入通用插件包。

原生 MCP 使用独立的权限、凭据和 Scope 选择机制。通过 **PowerContext status** 核对后，显式为 MCP 操作选用相同的 Server 和 `scope_id`。无法确定 Scope 时停止记忆操作。自动隐私检查仅覆盖钩子。

## 验证范围

[验收测试](https://github.com/oceanbase/powercontext/blob/master/tests/e2e/test_alma.py)使用 [Alma 0.4.3030](https://github.com/yetone/alma/tree/0d4ad748c44a5695ee0eccaacd1d9760d25e700b) 的 Node 无界面模式、真实 PowerContext Server 和本地模型桩，覆盖 Skill 和 MCP 发现、线程和项目绑定、文本段内的临时上下文、重新生成、两类 Source 的采集及隐身会话。使用[原生后端](https://github.com/yetone/alma/tree/f504448f82a72d4791a2712fe307751198e27d73)时，还会检查同一条用户消息仅注入一次上下文并产生一条 Source。桌面和移动端 UI、外部 Agent 会话、子 Agent、压缩前流程及真实模型服务均在本次验证范围之外。
