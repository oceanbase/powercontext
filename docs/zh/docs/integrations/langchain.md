---
title: LangChain
description: 为 LangChain agent 增加有界 PowerContext 召回和完成轮次 Source 采集。
status: community
icon: langchain
---

# LangChain

`community`

`PowerContextMiddleware` 将 LangChain `create_agent` 连接到独立运行的 PowerContext Server。

每次模型调用前按最新用户消息请求有界 `PreparedContext`；显式开启自动采集后，agent 成功结束时将最新用户消息与最终回答采集为 Content Source。

该实现仅调用 LangChain 公开的 `AgentMiddleware` API。召回内容只注入当前 `ModelRequest`，不会写入 agent state 或 checkpointer。

## 安装

middleware 源码以独立包 `powercontext-langchain` 提供，要求 LangChain 1.3 或更高版本（暂未发布至 PyPI）。

先启动或准备一个独立运行的 PowerContext Server：

此命令从源码安装并编译原生分析器，需要 Rust 1.97.1 和平台 C 工具链（Windows 使用 MSVC）；见[平台支持](../get-started/install-and-run.md#平台支持)。

```bash
uv tool install --python ">=3.11,<3.15" --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"
powercontext server run
```

在 LangChain 应用所在环境中安装 middleware：

```bash
uv pip install "powercontext-langchain @ git+https://github.com/oceanbase/powercontext.git@master#subdirectory=integrations/langchain"
```

如果应用已连接独立部署的 Server，可跳过上述 Server 安装步骤；在仓库源码目录中也可以执行 `uv pip install ./integrations/langchain` 本地安装。

该包内置了 Scope、Settings、Client 连接逻辑与 Middleware 实现，不依赖独立的 `powercontext-langgraph` 适配器（LangChain 自身内部仍会按需引入 LangGraph）。

## 接入 middleware

```python
from langchain.agents import create_agent
from powercontext_langchain import PowerContextMiddleware, PowerContextScope

agent = create_agent(
    model,
    tools=application_tools,
    middleware=[PowerContextMiddleware()],
    context_schema=PowerContextScope,
)

result = await agent.ainvoke(
    {"messages": [{"role": "user", "content": "这个服务应该如何部署？"}]},
    context=PowerContextScope(),
)
```

middleware 同时支持同步 `invoke`/`stream` 与异步 `ainvoke`/`astream`；在异步应用中请使用异步方法，避免在事件循环中阻塞调用同步接口。

## 召回生命周期

在每个模型步骤中，middleware 会按以下流程注入上下文：

1. 读取最新一条用户消息（不修改 state）。
2. 使用解析后的 Scope 与字节上限调用 `/v1/context/prepare`。查询文本为去除首尾空白后的用户消息，识别出的凭据按[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)替换为 `[REDACTED]`；超过 8192 个字符或 8192 个 UTF-8 字节的消息截取末尾文本（先取末尾 8192 个字符，再截断至末尾 8192 字节）。
3. 向当前 system message 追加一个独立文本块，以 `PowerContext host-supplied context` 开头，后接 Server 返回的上下文；顶部的信任策略将其中内容标为仅作参考的历史数据。

在工具循环的后续模型步骤中，middleware 会重新请求最新上下文，因此可以即时获取同一轮中通过工具写入的新 Memory。注入块仅作用于单次模型请求，不会在 checkpoint 历史中累积。

## 完成轮次采集

由于用户与模型内容可能包含敏感信息，`PowerContextMiddleware()` 默认关闭 `auto_capture`。仅当应用的合规与留存策略允许持久化对话时再显式开启：

```python
middleware = PowerContextMiddleware(auto_capture=True)
```

开启后，agent 成功结束时会通过 `/v1/sources/content` 采集最新一条用户消息与最终非空回答（结构化输出从 LangChain 的 `structured_response` 序列化）；召回 system block、工具输出和中间 tool-calling 消息不纳入采集。

采集结果以 Source 证据写入，再由调度器或显式 `flush_memory` 抽取为 Memory，保留完整血缘。

- **隐私跳过**：用户消息或助手回答包含可识别凭据时，整轮跳过采集；应用开启前请先执行自身的输入输出过滤。
- **失败不采集**：模型或工具执行中途报错终止时，LangChain 不会触发 `after_agent`，失败的运行不产生 Source。

## 配置连接和 scope

middleware 使用独立的 `PowerContextScope` 与 `POWERCONTEXT_LANGCHAIN_*` 环境变量前缀，与 LangGraph 适配器互不共享：

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `POWERCONTEXT_LANGCHAIN_BASE_URL` | `http://127.0.0.1:8000` | PowerContext Server 地址 |
| `POWERCONTEXT_LANGCHAIN_ALLOW_INSECURE_HTTP` | `false` | 显式允许非环回明文 HTTP |
| `POWERCONTEXT_LANGCHAIN_TOKEN` | 未设置 | 传给 Client 的裸 bearer token |
| `POWERCONTEXT_LANGCHAIN_SCOPE_ID` | 未设置 | 用于替代 Server 默认 Scope 的现有 Server Scope |
| `POWERCONTEXT_LANGCHAIN_TIMEOUT` | `10` | Client 超时（秒） |
| `POWERCONTEXT_LANGCHAIN_MAX_BYTES` | `8000` | PreparedContext 字节上限 |

- **传输安全**：环回 HTTP 默认可用；非环回 HTTP 需通过上表环境变量，或在 `PowerContextLangChainSettings` / `PowerContextScope` 中设置 `allow_insecure_http=True`。HTTPS 证书校验始终开启，见[连接远程 Server](../operate/connect-remote-server.md)（框架适配器不提供 `powercontext setup`）。
- **Scope 解析**：显式 `PowerContextScope` 优先于环境变量，且须指向 Server 中已有 Scope；均未配置时使用 Server 默认 Scope，不从 Git 仓库、目录路径、Agent 名称或 Prompt 推导。Token 仅保存在 Client 配置中，不进入 agent state 或消息历史。

## 把提示词时上下文交给 gateway

当应用的模型请求经过 PowerContext gateway 时，由 gateway 为每次模型调用准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 会自动采集已完成轮次。

Core 在所有隐私模式下都会校验经 gateway 转发的请求，拒绝非 gateway 注入的 `prepared-context` 块（Core 返回 HTTP 422，gateway 返回不可重试的 HTTP 400 `gate_rejected`，`reason_codes` 为 `["context-binding-required"]`）。因此经过 gateway 的 agent 请勿添加 `PowerContextMiddleware`，由 gateway 负责采集各轮；该 middleware 不将召回内容写入 agent state，已有 thread 可直接继续经 gateway 运行。

Core 会校验经过 gateway 的每个请求，拒绝非 gateway 注入的 `prepared-context` 块（在所有隐私模式下均返回 HTTP 422，gateway 对客户端返回 HTTP 503 `gate_paused`）。

> [!IMPORTANT]
> 经过 gateway 的 agent 请勿挂载 `PowerContextMiddleware`。由于 middleware 从不把召回内容写入 agent state，已有 thread 可以直接切换至 gateway。

模型客户端由应用自行创建，将其指向 gateway 的 Responses 路由，并通过请求头传入会话与 Scope 标识：

```python
import os

from langchain.agents import create_agent
from langchain_openai import ChatOpenAI


def gateway_agent(thread_id: str, scope_id: str):
    model = ChatOpenAI(
        model="approved-model",
        base_url="http://127.0.0.1:8787/gateway/v1",
        api_key=os.environ["PC_GATEWAY_KEY"],
        use_responses_api=True,
        default_headers={
            "X-PowerContext-Conversation-ID": thread_id,
            "X-PowerContext-Scope-ID": scope_id,
        },
    )
    return create_agent(model, tools=application_tools)
```

### 请求头与路由约定

- **鉴权与会话标识**：`PC_GATEWAY_KEY` 填写 gateway 的 `PC_GATEWAY_API_KEY`。`X-PowerContext-Conversation-ID` 应为每个会话提供稳定 ID（例如 checkpointer 的 thread ID，长度 1～256 个可见 ASCII 字符，切勿所有会话共用同一 ID）。组合部署（`PC_GATEWAY_CORE_UDS`）在同一会话中每条用户消息仅准备一次，并在后续工具循环中复用该结果；未携带会话头时，若请求包含完整历史（以 system 消息与一条用户消息开头，`ChatOpenAI` 在未启用 `use_previous_response_id=True` 时默认发送完整历史），gateway 可从历史前缀推导会话用于当前进程内重放。使用显式会话头可区分同前缀会话并在 gateway 重启后保持会话连续性。独立部署的 gateway（`PC_GATEWAY_CORE_BASE`）须设置 `PC_GATEWAY_INJECTION=on` 才会注入。详见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)。
- **Scope 选择**：`X-PowerContext-Scope-ID` 指定 gateway 准备与采集使用的 Scope；请传入该 thread 原先使用的 Scope，确保 gateway 能召回之前采集的 Memory，并在同一会话内保持一致。未携带该请求头时使用 `PC_GATEWAY_DEFAULT_SCOPE`。任何可访问 gateway 的客户端均可选择 gateway 凭据有权访问的任意 Scope，详见[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。
- **使用 Responses 路由**：建议开启 `use_responses_api=True`。gateway 会在 Responses 路由以非流式请求上游模型，完成检查和采集后再向流式客户端重放流式事件；在 Chat Completions 路由上，`enforcing` 模式的 Core 会拒绝流式响应并返回 HTTP 400（非 enforcing 模式下原样放行流式响应，并在 `PC_GATEWAY_SEDIMENT=on` 时采集完成轮次）。

### Core 与 gateway 环境配置

- 除非所有请求均满足 enforcing 规则（包含 `store: false` 与不超过预算的输出上限），请将 Core 运行在非 enforcing 隐私模式（`disabled`、`shadow` 或 `advisory`），否则 gateway 将返回 HTTP 400。gateway 在启动时读取 Core 模式，变更模式后需重启 gateway。
- 无论处于何种隐私模式，Core 均需为 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）配置受支持目标，否则 Core 以 `target_unsupported` 拒绝请求（gateway 返回 HTTP 400）。见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。
- 将 `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 和 `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` 设为供应商的 Responses 端点和密钥，并设置 `PC_GATEWAY_SEDIMENT=on`。
- Core 启用鉴权时，将 `PC_GATEWAY_CORE_TOKEN` 设为服务身份，在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应 Server 资源上授予 `server.observer`，并在 `PC_GATEWAY_DEFAULT_SCOPE` 及所有通过 `X-PowerContext-Scope-ID` 选择的 Scope 上授予 `scope.contributor`（包含 `scope.read`；由于启用了采集，仅 `scope.viewer` 权限不足）。见[网关认证边界](../operate/deploy-server.md#网关认证边界)。
- 将 `PC_GATEWAY_DEFAULT_SCOPE` 设为未携带 `X-PowerContext-Scope-ID` 时使用的默认 Scope；若应用不传该请求头，请将其设为 middleware 原先使用的 Scope。

## 在 Responses API 上绑定 Server 的 MCP 工具

`PowerContextMiddleware` 不会注册 Server 的 MCP 工具。如果应用自己把这些工具绑定到
`ChatOpenAI(use_responses_api=True)`，必须把它们作为非 strict 的函数工具发送。
LangChain 默认不给函数工具带 `strict` 字段。Responses API 会对缺少该字段的函数工具启用 strict 模式，
带有完整 PowerContext 工具目录的请求可能因此失败：服务端返回 HTTP 500，
或者返回 HTTP 200 但响应流以 `response.failed` 结束，模型没有给出回答。

`mcp_tool_definitions` 把这些工具转换成带 `strict: false` 的函数工具定义，输入 schema 保持不变。
它接受 MCP 客户端对 Server 的 `/mcp/` 端点调用 `list_tools()` 返回的工具，也接受由它们构造的 LangChain 工具。
把这些定义和应用自己的工具一起绑定即可，应用自己的工具保持原样：

```python
from langchain_openai import ChatOpenAI
from powercontext_langchain import mcp_tool_definitions

model = ChatOpenAI(model="gpt-4.1-mini", use_responses_api=True)
bound = model.bind_tools([*mcp_tool_definitions(mcp_tools), *application_tools])
```

`create_agent` 会自己绑定工具。照常把可执行的 MCP 工具传给 agent，再用同一批工具添加
`McpToolDefinitionsMiddleware`。每次模型调用时，它按名称把这些工具替换成非 strict 的定义；
agent 执行的仍然是创建时传入的工具：

```python
from langchain.agents import create_agent
from powercontext_langchain import McpToolDefinitionsMiddleware

agent = create_agent(
    model,
    tools=[*mcp_tools, *application_tools],
    middleware=[McpToolDefinitionsMiddleware(mcp_tools)],
)
```

这两个入口都不改动应用的其他工具及其 `strict` 设置，也不会为了适配 strict 模式改写 schema。
它们与 `PowerContextMiddleware` 以及 [LangGraph 适配层](langgraph.md)自带的工具相互独立。

[`integrations/langchain/examples/bind_mcp_tools.py`](https://github.com/oceanbase/powercontext/blob/master/integrations/langchain/examples/bind_mcp_tools.py)
是第一种写法的可运行版本：它从运行中的 Server 列出工具目录，并执行模型调用的 MCP 工具。

## 故障行为与可观测性

召回和采集均采用自动降级放行策略：Server 不可用、响应无效或请求校验失败时，不会中止 agent 或覆盖模型回答。HTTP 401 与 403 仅以 error 级别记录一次（日志不含内容与 token），瞬时网络错误以 debug 级别记录。

### 适配层的 GenAI 追踪

LangChain 中间件会自动为 Scope 解析、上下文召回和完成轮次采集添加 OpenTelemetry 语义，复用应用已配置的 OpenTelemetry provider 与父上下文；中间件自身不初始化 exporter、不配置日志，也不导入 Langfuse。

- **标准属性**：SDK span 携带 `gen_ai.provider.name=powercontext`；召回使用 `gen_ai.operation.name=retrieval` 与 `gen_ai.data_source.id=powercontext`。
- **辅助操作与脱敏**：辅助调用使用 `powercontext.resolve_scope_binding`、`powercontext.capture_content_source` 等有界操作名，不记录查询正文、Scope ID、结果内容、token 数或凭据。Provider/exporter 和服务端遥测由应用与部署方配置。

### 异步回调的父上下文

中间件直接沿用当前 OpenTelemetry 上下文。在 LangChain 1.4.4、`langchain-core` 1.7.6 与 Langfuse 5.0.2 组合中，默认同步 `CallbackHandler` 会在执行器上下文中处理异步回调，使召回与采集节点同整个 LangGraph 子树并列。

如需将召回归属于 `model` 节点、将采集归属于 `after_agent` 节点，请将回调设为内联，并在调用外包裹当前 span 作用域：

```python
from langfuse.langchain import CallbackHandler
from opentelemetry import trace

callback = CallbackHandler()
callback.run_inline = True

with trace.use_span(
    trace.get_current_span(),
    end_on_exit=False,
    record_exception=False,
    set_status_on_exception=False,
):
    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": "这个服务应当怎样部署？"}]},
        config={"callbacks": [callback]},
        context=PowerContextScope(),
    )
```

作用域应覆盖完整的 `await` 调用；使用流式接口时，需保持到流读取完毕或关闭。上述配置在成功、失败或取消后均会恢复调用方的当前 span（被取消模型的 generation span 仍可能缺失，但召回与采集链路可正常恢复）。

### 可选的召回输入、输出采集

传入 `PowerContextMiddleware(trace_content=True)` 可在 `PowerContextMiddleware recall` 观测中记录本次查询和实际返回的上下文文本（默认 `False`，与 `auto_capture` 独立）。

- **记录格式与上限**：采用 OpenInference 的 `input.value`、`output.value` JSON 字符串，每项原文上限为 16 KiB UTF-8 并附截断标记；空结果记录实际 `null` 或空输出，请求失败时不伪造输出。服务端操作 span 仍不记录原文，且不回填历史 span。
- **版本要求**：仅安装 `powercontext` 1.5.0 client 即可使用中间件及 `trace_content=True`。如需完整默认过滤器链路与本地 `powercontext.genai_client` 上下文标记的 GenAI 属性增强，请同步升级 `powercontext` 核心客户端；该标记仅在进程内传递，不通过网络 baggage 传播，也不含凭据。
