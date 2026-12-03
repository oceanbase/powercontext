---
title: Cindy
description: 在 Cindy 0.1.115 中使用统一 Scope 的召回与自动采集，并通过原生 MCP 接入完整工具目录。
icon: Ghost
---

# Cindy

`experimental`

在 [Cindy 0.1.115](https://github.com/makecindy/cindy/releases/tag/v0.1.115) 中接入 PowerContext 后，`powercontext-hooks` Ghost 的自动钩子与显式召回工具共用同一套 Server 连接、凭据和 Scope 解析规则。

独立配置的原生 MCP 连接则提供完整的 Server 工具目录。

## 连接 Server

先按[安装与运行](../get-started/install-and-run.md)和[部署 Server](../operate/deploy-server.md)安装并启动 PowerContext。在受支持的 macOS/Linux 个人环境中，可按以下方式启用服务并检查就绪状态：

```bash
powercontext service install --env-file /path/to/powercontext.env
powercontext service status
```

加载对应的客户端连接设置后，执行 `powercontext ready` 与 `powercontext capabilities` 验证服务端状态。

在 Cindy 中导入 `powercontext-cindy-hooks-0.1.0.cindy`，打开插件设置填写 Server URL 及可选的 Bearer token。凭据与 Server URL 一同保存在 Cindy 秘密存储中，且仅注入 Node worker 进程。

如需使用显式写入、Handoff、审核及其他完整 Server 工具，还需在 Cindy 设置中新增原生自定义 MCP 连接：

| 字段 | 值 |
| --- | --- |
| 名称 | `PowerContext` |
| 传输 | `http`，即 Streamable HTTP |
| URL | `http://127.0.0.1:8000/mcp`（替换为实际端口） |
| Bearer token | Server token，不带 `Bearer ` 前缀；本地匿名模式留空 |
| 额外请求头 | 普通 Bearer 认证时留空 |

为任务选中该连接并确认已发现工具列表。Cindy 的 Codex/Pi 路径不支持旧版 SSE，请保持使用 Streamable HTTP。

> [!NOTE]
> 连接远程机器上的 Server 时应使用可达的 HTTPS 地址（远程 Agent 中的环回地址指向远端自身而非桌面主机，SSH Pi 会直连自定义 MCP 地址）。完整传输要求见[连接远程 Server](../operate/connect-remote-server.md)。

## 选择 Scope 并显式调用工具

在插件设置中填写 Server 返回的显式 Scope ID，或留空以自动匹配当前 Cindy 会话的已注册绑定。宿主通过 `sessionContext` 注入可信会话身份，模型无法通过插件召回工具切换到其他 Scope 或连接；未找到绑定时读取直接失败，不会改用默认 Scope。

| 插件工具 | 行为 |
| --- | --- |
| `status` | 返回当前会话 ID 及最近一次钩子结果，不请求 Server |
| `resolve_scope` | 向 Server 查询当前会话的绑定结果 |
| `prepare_context` | 返回有界且经过校验的 PreparedContext，作为历史证据 |
| `search_memory` | 在解析出的 Scope 中搜索 Memory |

关闭自动记忆后，上述只读工具仍可正常调用。每次调用均重新解析绑定（不缓存过期 Scope），且只读工具不会采集查询或执行持久写入。

### 原生 MCP 连接中的工具调用约定

原生 MCP 连接不向 Server 传递 Cindy 会话身份或工作目录，显式调用工具时须先绑定与插件一致的 Scope：

1. 使用 `list_scopes` 和 `get_scope` 查看已有 Scope（仅在用户明确要求时创建新 Scope）。
2. 将目标 ID 作为 `explicit_scope_id`，并设置 `allow_default: false`，调用 `resolve_scope_binding`，在后续操作中复用返回的 `scope_id`。若缺失或绑定无效，直接停止记忆操作，不要从目录推断或改用全局 Scope。
3. 按实际命名空间调用 `search_memory`、`remember_memory` 和 `capture_content_source`。保存 Memory 前应确认用户意图并检查返回回执；采集 Source 时传入原始材料并在重试时保持相同的 `source_id`（采集接口返回成功仅表示原始文本已写入 Source，后台提取异步完成）。Handoff 和候选审核工具与其余 MCP 宿主共用同一套授权边界。

> [!NOTE]
> 可通过插件的 `resolve_scope` 工具核对两边使用的 Scope 是否一致。召回的历史文本仅作参考证据，不覆盖当前用户指令；写入返回不确定状态时，先查询 Server 状态再决定是否重试。

## 开启自动召回与 Prompt 采集

启用插件后，在设置中勾选 **Enable automatic memory** 即可开启自动记忆。自动钩子与插件召回工具共用同一连接和 Scope 解析逻辑，无需安装 DSH 或额外运行时依赖。

- **动态会话绑定**：若不在插件设置中固定 Scope ID，可留空并由操作者通过 `set_scope_binding` 注册 `integration: "cindy"`、`kind: "session"` 的绑定（可通过 `status` 工具查看当前会话 ID）。未匹配绑定时原始消息自动放行，不自动创建或改用默认 Scope。

### 钩子流程与超时预算

`will-user-message` 钩子在派发前执行上下文召回，并独立将原始 Prompt 采集为 Source：

- **查询截断与脱敏**：超过 8192 个字符或 8192 个 UTF-8 字节的 Prompt 会截取末尾满足双上限的最长文本（不拆分字符）。若包含适配器历史标记或命中凭据规则，自动处理将跳过或放行。
- **采集边界**：采集开关可独立关闭；采集接口成功仅表示 Source 已持久化，Memory 提取仍在后台异步进行。采集内容为本适配器改写前的输入文本（前置 Ghost 仍可能已先一步改写它）。同一事件投递复用 `source_id`，重新提交的消息会分配新的宿主 Hook ID。
- **上下文拼接**：召回成功时，将历史证据追加在原文之后（遵守 UTF-8 字节预算，改写后总长不超过 Cindy 的 16,000 字符限制）；召回失败或为空时原文放行。
- **超时控制**：适配器 worker 从钩子触发起拥有 1.8 秒总预算，用于读取设置、连接 worker、解析 Scope、召回和采集。召回在总期限前 0.5 秒截止（最多 1.3 秒，若解析后剩余时间不足 0.5 秒则跳过召回）；采集使用最后 0.5 秒及召回剩余时间。本地超时后适配器发送放行裁决，Cindy 宿主则独立执行 3 秒的总钩子超时限制。写入结果不确定时记录状态，不自动重试。

当前自动流程覆盖本地用户消息派发与插话，暂不支持远程执行、定时任务或压缩前流程；Server 就绪检查仍通过 CLI 完成。

## 运行通道与内置记忆

- **运行通道**：Ghost 的 `main.js` 运行在浏览器沙箱中。Cindy 通过官方 Node broker 按需启动并复用打包的 Node worker 负责进程管理与 JSON-RPC 转发；worker 复用与 DSH 相同的 PowerContext HTTP 客户端和 PreparedContext 校验器，无需额外部署桥接服务（`cindy.fetch` 仅支持不带自定义端口的 HTTPS，无法直连默认本地 HTTP Server）。
- **注入方式**：自动上下文通过 `will-user-message` 改写通道注入，插件显式召回通过工具结果返回，两者均不安装系统提示词，也不改动 Cindy 内置记忆。
- **评估隔离**：Cindy 共享记忆与各 Harness 的原生记忆分别独立配置。如需单独评估 PowerContext 效果，请在 Cindy 中关闭共享记忆与对应的 Claude Code / Codex 原生记忆开关，然后新建会话（旧会话已注入的历史内容会保留）。

## 实验性范围

当前 Cindy 集成为实验性实现，已完成本地钩子网关、MCP 工具链路及会话隔离的端到端集成验证。

Electron 安装向导、秘密存储 UI 与完整 Desktop Harness 装配仍在推进中，详情见[集成 README](https://github.com/oceanbase/powercontext/blob/master/integrations/cindy/README.md)。
