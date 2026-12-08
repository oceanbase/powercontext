---
title: Pydantic AI
description: 了解当前 Pydantic AI 适配器 API 和安装状态。
status: community
icon: pydantic-ai
---

# Pydantic AI

`community` · `experimental`

`powercontext-pydantic-ai` 将 Pydantic AI Agent 连接到独立运行的 PowerContext Server，提供 Memory 工具、自动上下文准备与可选事件采集。当前处于实验阶段，API 与行为后续仍可能调整。

## 从源码安装

在应用环境中安装同一分支或 tag 的 Client 与适配器（以下示例使用 OpenAI）：

```bash
uv add "powercontext[client] @ git+https://github.com/oceanbase/powercontext.git@master"
uv add "powercontext-pydantic-ai @ git+https://github.com/oceanbase/powercontext.git@master#subdirectory=integrations/pydantic-ai"
uv add "pydantic-ai-slim[openai]>=2.29,<3"
```

按[安装与运行](../get-started/install-and-run.md)从同一 ref 启动独立 Server。适配器要求 `powercontext[client]>=0.0.3`；若使用其他模型供应商，请替换 `openai` extra 与模型标识字符串。

## 挂载 Capability 或 Toolset

将 `PowerContext` Capability 添加到 Agent，即可同时启用自动上下文准备、可选事件采集与 Memory 工具：

```python
from pydantic_ai import Agent
from powercontext_pydantic_ai import PowerContext

agent = Agent(
    "openai:gpt-5.2",
    capabilities=[PowerContext()],
)
```

该 Capability 提供 3 个工具，并在每次 run 开始时自动执行一次上下文准备：

- **显式工具**：`powercontext_search`、`powercontext_remember` 和 `powercontext_context`。
- **自动准备**：根据最新文本 User Prompt 调用 `prepare_context`，最多前置一次不可信历史证据块；即使复用旧 `message_history`，新 run 也会重新准备。
- **查询脱敏与截断**：去除首尾空白后，识别出的凭据按[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)替换为 `[REDACTED]`；超过 8192 个字符或 8192 个 UTF-8 字节时截取末尾文本（先取末尾 8192 个字符，再截断至末尾 8192 字节）。

如果只需向模型提供显式工具，不需要自动上下文准备与事件采集，可仅挂载 Toolset：

```python
from pydantic_ai import Agent
from powercontext_pydantic_ai import PowerContextToolset

agent = Agent("openai:gpt-5.2", toolsets=[PowerContextToolset()])
```

## 设置环境变量与 Scope

```bash
export POWERCONTEXT_PYDANTIC_AI_BASE_URL=http://127.0.0.1:8000
export POWERCONTEXT_PYDANTIC_AI_TOKEN=opaque-server-token
```

| 变量 | 默认值 | 校验与行为 |
| --- | --- | --- |
| `POWERCONTEXT_PYDANTIC_AI_BASE_URL` | `http://127.0.0.1:8000` | HTTP(S)，不能含凭证、query 或 fragment |
| `POWERCONTEXT_PYDANTIC_AI_ALLOW_INSECURE_HTTP` | `false` | 显式允许非环回明文 HTTP |
| `POWERCONTEXT_PYDANTIC_AI_TOKEN` | 未设置 | 以 `SecretStr` 保存的裸可打印 Token |
| `POWERCONTEXT_PYDANTIC_AI_SCOPE_ID` | 未设置 | 最多 256 个字符的已有 Server Scope；未设置时选择 Server 默认 Scope |
| `POWERCONTEXT_PYDANTIC_AI_TIMEOUT` | `10` | 正秒数 |
| `POWERCONTEXT_PYDANTIC_AI_MAX_BYTES` | `8000` | `512` 至 `32768` Context 字节 |
| `POWERCONTEXT_PYDANTIC_AI_CAPTURE_EVENTS` | `false` | 显式同意采集可见事件 |
| `POWERCONTEXT_PYDANTIC_AI_CAPTURE_CHECKPOINT_EVERY` | `5` | 每 `1` 至 `100` 个成功事件 Flush |
| `POWERCONTEXT_PYDANTIC_AI_CAPTURE_MAX_BYTES` | `8192` | 每个事件 `512` 至 `32768` UTF-8 字节 |

与 Codex 和 Claude Code 插件接收完整 Authorization 值不同，本适配器只接收裸 Token（不要带 `Bearer ` 前缀或完整 Header，公共 Client 会自动补全认证头）。

环回 HTTP 默认可用；非环回 HTTP 需通过上表环境变量或 `PowerContextSettings(allow_insecure_http=True)` 启用，HTTPS 证书校验始终开启。

远程连接配置见[连接远程 Server](../operate/connect-remote-server.md)（框架适配器不提供 `powercontext setup`）。

`PowerContext` 与 `PowerContextToolset` 均支持传入 `PowerContextSettings`、稳定 `id`（默认 `powercontext`），以及静态或回调形式的 `scope_id`：

```python
from pydantic_ai import RunContext
from powercontext_pydantic_ai import PowerContext, PowerContextSettings

settings = PowerContextSettings(timeout=5, max_bytes=4096)


def tenant_scope(ctx: RunContext[dict[str, str]]) -> str:
    return ctx.deps["powercontext_scope_id"]


capability = PowerContext(settings=settings, scope_id=tenant_scope)
```

Scope 解析规则如下（回调在每个 Agent run 内仅执行一次）：

- **优先级**：构造器字符串或回调 > 环境变量 `POWERCONTEXT_PYDANTIC_AI_SCOPE_ID` > Server 默认 Scope。
- **run 内复用**：每个 run 调用一次 `resolve_scope_binding`，并在该 run 的 Recall、Capture、Flush 与工具调用中复用返回的 Scope ID，不会从当前目录、Git 元数据或文件路径推导。

## 事件采集与故障处理

事件采集默认关闭。仅当允许将初始用户文本、可见模型输出、工具调用及参数结果发送至目标 Scope 时，才将 `POWERCONTEXT_PYDANTIC_AI_CAPTURE_EVENTS` 设为 `true`（thinking/reasoning 内容不会采集）。

- **凭据清洗与过滤**：含可识别凭据的用户 prompt 跳过采集（见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)）；其余事件按敏感键、已知环境凭据与 Codex 凭据清洗，并按字节上限以 `powercontext.pydantic-ai-capture-event/v1` schema 写入。请同时做好 Server、Scope、数据库与日志的访问控制。
- **检查点与 Flush**：每次成功采集推进 run-local Source position，达到阈值时执行 checkpoint Flush，run 结束时由 `after_run` 刷新剩余事件；并发工具结果在本地锁下分配唯一序号。
- **降级与告警**：Recall、Capture 与 Flush 遇 Server 故障时自动降级放行，显式工具调用失败转为 `ModelRetry`。首次出现 HTTP 401 或 403 时仅记录一条不含凭据的配置告警。

## 把提示词时上下文交给 gateway

当 Agent 的模型请求经过 PowerContext gateway 时，由 gateway 为每次模型调用准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 会自动采集已完成轮次。

Core 在所有隐私模式下都会校验经 gateway 转发的请求，拒绝非 gateway 注入的 `prepared-context` 块（Core 返回 HTTP 422，gateway 返回不可重试的 HTTP 400 `gate_rejected`，`reason_codes` 为 `["context-binding-required"]`）。本适配器有两处会产生该块：

Core 会校验经过 gateway 的每个请求，拒绝非 gateway 注入的 `prepared-context` 块（在所有隐私模式下均返回 HTTP 422，gateway 对客户端返回 HTTP 503 `gate_paused`）。经过 gateway 时需做两处调整：

- 改用 `PowerContextToolset` 替代 `PowerContext` Capability，避免 Capability 在每次运行时注入上下文块。
- 构造 Toolset 时传入 `include_context_tool=False`，移除 `powercontext_context` 工具及其说明，防止其结果留存在消息历史中触发拦截。

`openai:` 简写字符串默认选择 Responses 模型；指向 gateway 的 `/gateway/v1` 时请显式构造 Provider：

```python
import os

from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.providers.openai import OpenAIProvider
from powercontext_pydantic_ai import PowerContextToolset

model = OpenAIResponsesModel(
    "approved-model",
    provider=OpenAIProvider(base_url="http://127.0.0.1:8787/gateway/v1", api_key=os.environ["PC_GATEWAY_KEY"]),
)
toolset = PowerContextToolset(include_context_tool=False)
agent = Agent(model, toolsets=[toolset])

result = await agent.run(
    prompt,
    message_history=history,
    model_settings={
        "extra_headers": {
            "X-PowerContext-Conversation-ID": conversation_id,
            "X-PowerContext-Scope-ID": scope_id,
        },
    },
)
```

> [!NOTE]
> 切换至 gateway 时请使用全新的消息历史。此前经 `PowerContext` Capability 或 `powercontext_context` 生成的历史会包含被拒绝的上下文块；经过 gateway 运行后的历史则可直接复用。

### 请求头、路由与环境配置

- **鉴权与会话标识**：`PC_GATEWAY_KEY` 填写 gateway 的 `PC_GATEWAY_API_KEY`。`X-PowerContext-Conversation-ID` 应为每个会话提供稳定 ID（长度 1～256 个可见 ASCII 字符，切勿所有会话共用同一 ID）。组合部署（`PC_GATEWAY_CORE_UDS`）在同一会话中每条用户消息仅准备一次，并在后续工具循环中复用结果；未携带会话头时，若请求包含完整历史（以 system 消息与一条用户 prompt 开头，Pydantic AI 在未设置 `openai_previous_response_id` 或 `openai_conversation_id` 时默认发送完整历史），gateway 可从历史前缀推导会话用于当前进程内重放。使用显式会话头可区分同前缀会话并在 gateway 重启后保持连续性。独立部署的 gateway（`PC_GATEWAY_CORE_BASE`）须设置 `PC_GATEWAY_INJECTION=on` 才会注入。见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)。
- **Scope 选择**：`X-PowerContext-Scope-ID` 指定 gateway 准备与采集使用的 Scope；请传入 Toolset 解析出的 Scope，确保工具检索写入与 gateway 召回落在同一 Scope，并在同一会话内保持一致。未携带该请求头时使用 `PC_GATEWAY_DEFAULT_SCOPE`。任何可访问 gateway 的客户端均可选择 gateway 凭据有权访问的任意 Scope，见[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。
- **使用 Responses 路由**：建议使用 `OpenAIResponsesModel` 走 Responses 路由，gateway 会以非流式请求上游模型，完成检查与采集后再向流式客户端重放流式事件；使用 `openai-chat:` 走 Chat Completions 路由时，`enforcing` 模式的 Core 会拒绝流式运行（`run_stream`）并返回 HTTP 400（非 enforcing 模式下原样放行流式响应，并在 `PC_GATEWAY_SEDIMENT=on` 时采集完成轮次）。
- **Core 与 gateway 环境**：
  - 除非所有请求均满足 enforcing 规则（包含 `store: false` 与不超过预算的输出上限），请将 Core 运行在非 enforcing 隐私模式（`disabled`、`shadow` 或 `advisory`），否则 gateway 返回 HTTP 400。gateway 在启动时读取 Core 模式，变更模式后需重启 gateway。
  - 无论处于何种隐私模式，Core 均需为 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）配置受支持目标，否则 Core 以 `target_unsupported` 拒绝请求（gateway 返回 HTTP 400）。见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。
  - 将 `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 和 `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` 设为供应商的 Responses 端点和密钥，并设置 `PC_GATEWAY_SEDIMENT=on`。
  - Core 启用鉴权时，将 `PC_GATEWAY_CORE_TOKEN` 设为服务身份，在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应 Server 资源上授予 `server.observer`，并在 `PC_GATEWAY_DEFAULT_SCOPE` 及所有通过 `X-PowerContext-Scope-ID` 选择的 Scope 上授予 `scope.contributor`（包含 `scope.read`；由于启用了采集，仅 `scope.viewer` 权限不足）。见[网关认证边界](../operate/deploy-server.md#网关认证边界)。
  - 将 `PC_GATEWAY_DEFAULT_SCOPE` 设为未携带 `X-PowerContext-Scope-ID` 时使用的默认 Scope；若应用不传该请求头，请将其设为 Toolset 解析的 Scope。

## 与 MCP 备选方案及功能范围比较

通过原生 MCP 连接 PowerContext 无需安装额外适配器包，但仅提供显式工具调用，不包含自动 `prepare_context`、轨迹采集或 run 结束 Flush 能力。

当前实验版支持标准的 Pydantic AI run，暂不支持 Temporal、DBOS、Prefect 等 durable execution 框架；Handoff、Candidate Review、Experience 与 Skill 操作也不在本适配器范围内。
