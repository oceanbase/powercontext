---
title: LangGraph
description: 把 LangGraph 图连接到运行中的 PowerContext Server，获得持久 Memory 与有界召回。
status: community
icon: langgraph
---

# LangGraph

`community`

`powercontext-langgraph` 通过公开 Python Client 将 [LangGraph](https://langchain-ai.github.io/langgraph/) 图连接到独立运行的 PowerContext Server。

它在节点与工具层接入，仅使用 LangGraph 稳定公开 API，不启动或内嵌 Server。

## 安装

该包尚未发布到 PyPI，请从源码安装并搭配独立运行的 Server 使用：

```bash
uv pip install "powercontext-langgraph @ git+https://github.com/oceanbase/powercontext.git@master#subdirectory=integrations/langgraph"
powercontext server run
```

在仓库源码目录中也可以直接本地安装：`uv pip install ./integrations/langgraph`。

该包仅依赖 `powercontext[client]`、`langgraph`、`langchain-core` 和 `pydantic-settings`，不会引入 Server 依赖。

## 三个核心组件

- `powercontext_tools()`：返回 `langchain_core.tools.BaseTool` 实例列表（`powercontext_search`、`powercontext_remember` 和 `powercontext_context`），供模型显式检索或写入 Memory，可直接加入 `ToolNode` 或任意工具列表。
- `PowerContextRecall`：一个 `pre_model_hook`，读取最新一条用户消息，向 Server 请求有界 `PreparedContext`，并在 `llm_input_messages` 通道中组装有序的模型输入（将准备好的上下文作为唯一前置系统消息，后接本轮对话消息）。该上下文仅送达当前模型调用，不会写入持久化的 `messages` 历史，也不会在 checkpointer 中跨轮累积。
- `PowerContextScope`：用于图 `context_schema` 的 dataclass，为单次运行提供持久化 Scope 与可选连接覆盖配置。

在 `create_react_agent` 中将其作为 `pre_model_hook` 传入，即可自动对接 `llm_input_messages` 通道：

```python
from langgraph.prebuilt import create_react_agent
from powercontext_langgraph import PowerContextRecall, PowerContextScope, powercontext_tools

agent = create_react_agent(
    model,
    tools=powercontext_tools(),
    pre_model_hook=PowerContextRecall(),
    context_schema=PowerContextScope,
    checkpointer=my_checkpointer,
)
await agent.ainvoke(state, context=PowerContextScope())
```

召回 Hook 与 Memory 工具均为异步接口，请使用 `ainvoke` 或 `astream` 驱动图运行；同步的 `invoke` 和 `stream` 无法执行异步节点。

在自定义图中，需要为 state 增加 `llm_input_messages` 通道，并让模型节点优先读取它：

```python
from typing import Annotated
from typing_extensions import TypedDict
from langchain_core.messages import BaseMessage
from langgraph.graph import StateGraph, START
from langgraph.graph.message import add_messages
from powercontext_langgraph import PowerContextRecall, PowerContextScope

class AgentState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]
    llm_input_messages: list[BaseMessage]

def call_model(state: AgentState):
    model_input = state.get("llm_input_messages") or state["messages"]
    ...

builder = StateGraph(AgentState, context_schema=PowerContextScope)
builder.add_node("recall", PowerContextRecall())
builder.add_node("model", call_model)
builder.add_edge(START, "recall")
builder.add_edge("recall", "model")

graph = builder.compile(checkpointer=my_checkpointer)
await graph.ainvoke(state, context=PowerContextScope())
```

召回 Hook 和工具均从 LangGraph runtime 读取当前 `PowerContextScope`，因此只需在 `context=` 传入一次即可作用于整轮运行。在图运行上下文之外（例如单独调用某个工具时），适配器会自动读取下方的环境变量配置。

## 配置连接

连接配置通过 `pydantic-settings` 从 `POWERCONTEXT_LANGGRAPH_*` 环境变量读取：

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `POWERCONTEXT_LANGGRAPH_BASE_URL` | `http://127.0.0.1:8000` | PowerContext Server 地址 |
| `POWERCONTEXT_LANGGRAPH_ALLOW_INSECURE_HTTP` | `false` | 显式允许非环回明文 HTTP |
| `POWERCONTEXT_LANGGRAPH_TOKEN` | 未设置 | 转发给 `PowerContextClient` 的裸 token |
| `POWERCONTEXT_LANGGRAPH_SCOPE_ID` | 未设置 | 用于替代 Server 默认 Scope 的现有 Server Scope |
| `POWERCONTEXT_LANGGRAPH_TIMEOUT` | `10` | Client 超时（秒） |
| `POWERCONTEXT_LANGGRAPH_MAX_BYTES` | `8000` | 准备上下文的大小上限 |

可通过 `PowerContextScope(base_url=..., token=..., timeout=...)` 按单次运行覆盖上述配置；留为 `None` 的字段会使用环境变量默认值。

环回 HTTP 默认可用；非环回 HTTP 需通过上表环境变量，或在 `PowerContextLangGraphSettings` / `PowerContextScope` 中设置 `allow_insecure_http=True`。

HTTPS 证书校验始终开启，详情见[连接远程 Server](../operate/connect-remote-server.md)（框架适配器不提供 `powercontext setup`）。

> [!NOTE]
> `POWERCONTEXT_LANGGRAPH_TOKEN` 接收**裸 token**（非完整 `Authorization` 请求头），这与 Codex、Claude Code 和 DSH 的 `POWERCONTEXT_*_AUTHORIZATION` 约定不同。`PowerContextClient` 会自动拼接 `Authorization: Bearer <token>`，Token 不会进入图状态或消息历史。

## 解析 scope

适配器在每次操作时按以下优先级请求 Server 解析 Scope：

1. `PowerContextScope` 中显式指定的 `scope_id`，或 `POWERCONTEXT_LANGGRAPH_SCOPE_ID`。
2. 上述均未设置时，使用 Server 默认 Scope。

Scope ID 由 Server 统一分配与管理，适配器不会根据工作目录、Git remote 或文件系统路径推导 Scope ID。显式指定的 ID 在执行前会由 Server 校验，请通过 Scope API 获取既有 ID，切勿本地自行构造。

## 召回 query

`PowerContextRecall` 提取去除首尾空白的最新一条用户消息，将识别出的凭据按[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)替换为 `[REDACTED]`。

超过 8192 个字符或 8192 个 UTF-8 字节的消息截取末尾文本（先取末尾 8192 个字符，再截断至末尾 8192 字节）。

## 把召回内容当作不可信历史

`PowerContextRecall` 将准备好的上下文作为前置系统消息注入，以 `PowerContext host-supplied context` 开头，顶部的信任策略将后续内容标为仅作参考的历史证据。模型行动前须核对当前代码、用户请求与系统指令。

Server 返回空结果时，节点不新增任何消息，原样返回图状态。

## Server 不可用时自动降级放行

Server 不可用时不会中断图执行：

- **`PowerContextRecall`**：内部捕获 Client 异常并原样返回状态，让图继续运行。
- **日志级别**：HTTP 401 或 403 等配置错误以 error 级别记录一次，其余瞬时故障以 debug 级别记录。
- **Memory 工具**：返回简短的 `(PowerContext unavailable: ...)` 字符串而非抛错，便于模型重试或切换策略。

## 把提示词时上下文交给 gateway

当图的模型请求经过 PowerContext gateway 时，由 gateway 为每次模型调用准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 会自动采集已完成轮次。

Core 在所有隐私模式下都会校验经 gateway 转发的请求，拒绝非 gateway 注入的 `prepared-context` 块（Core 返回 HTTP 422，gateway 返回不可重试的 HTTP 400 `gate_rejected`，`reason_codes` 为 `["context-binding-required"]`）。本包有两处会产生该块：

Core 会校验经过 gateway 的每个请求，拒绝非 gateway 注入的 `prepared-context` 块（在所有隐私模式下均返回 HTTP 422，gateway 对客户端返回 HTTP 503 `gate_paused`）。在本适配器中有两处会生成该块，经过 gateway 时需做如下调整：

- 移除 `PowerContextRecall` Hook，改由 gateway 统一准备和注入上下文。
- 不要提供 `powercontext_context` 工具，只提供 `powercontext_search` 和 `powercontext_remember`，以免工具返回体中的 `prepared-context` 块留存在 `messages` 历史中触发拦截。

```python
import os

from langchain_openai import ChatOpenAI
from langgraph.prebuilt import create_react_agent
from powercontext_langgraph import PowerContextScope, powercontext_remember, powercontext_search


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
    return create_react_agent(
        model,
        tools=[powercontext_search, powercontext_remember],
        context_schema=PowerContextScope,
        checkpointer=my_checkpointer,
    )
```

> [!NOTE]
> `PowerContextRecall` 从不将召回内容写入 checkpoint，已有 thread 可直接切换至 gateway。若旧 thread 调用过 `powercontext_context` 并保留了返回内容，请改用新 thread。在自定义图中，请移除召回节点并让模型直接读取 `messages`。

### 请求头、路由与环境配置

- **鉴权与会话标识**：`PC_GATEWAY_KEY` 填写 gateway 的 `PC_GATEWAY_API_KEY`。`X-PowerContext-Conversation-ID` 应为每个会话提供稳定 ID（例如 thread ID，长度 1～256 个可见 ASCII 字符，切勿所有会话共用同一 ID）。组合部署（`PC_GATEWAY_CORE_UDS`）在同一会话中每条用户消息仅准备一次，并在后续工具循环中复用结果；未携带会话头时，若请求包含完整历史（以 system 消息与一条用户消息开头，`ChatOpenAI` 在未启用 `use_previous_response_id=True` 时默认发送完整历史），gateway 可从历史前缀推导会话用于当前进程内重放。使用显式会话头可区分同前缀会话并在 gateway 重启后保持会话连续性。独立部署的 gateway（`PC_GATEWAY_CORE_BASE`）须设置 `PC_GATEWAY_INJECTION=on` 才会注入。见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)。
- **Scope 选择**：`X-PowerContext-Scope-ID` 指定 gateway 准备与采集使用的 Scope；请传入工具为本次运行解析的 Scope（见[解析 scope](#解析-scope)），确保工具检索写入与 gateway 召回落在同一 Scope，并在同一会话内保持一致。未携带该请求头时使用 `PC_GATEWAY_DEFAULT_SCOPE`。任何可访问 gateway 的客户端均可选择 gateway 凭据有权访问的任意 Scope，见[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。
- **使用 Responses 路由**：建议开启 `use_responses_api=True`。gateway 会在 Responses 路由以非流式请求上游模型，完成检查与采集后再向流式客户端重放流式事件；在 Chat Completions 路由上，`enforcing` 模式的 Core 会拒绝流式响应并返回 HTTP 400（非 enforcing 模式下原样放行流式响应，并在 `PC_GATEWAY_SEDIMENT=on` 时采集完成轮次）。
- **Core 与 gateway 环境**：
  - 除非所有请求均满足 enforcing 规则（包含 `store: false` 与不超过预算的输出上限），请将 Core 运行在非 enforcing 隐私模式（`disabled`、`shadow` 或 `advisory`），否则 gateway 返回 HTTP 400。gateway 在启动时读取 Core 模式，变更模式后需重启 gateway。
  - 无论处于何种隐私模式，Core 均需为 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）配置受支持目标，否则 Core 以 `target_unsupported` 拒绝请求（gateway 返回 HTTP 400）。见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。
  - 将 `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 和 `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` 设为供应商的 Responses 端点和密钥，并设置 `PC_GATEWAY_SEDIMENT=on`。
  - Core 启用鉴权时，将 `PC_GATEWAY_CORE_TOKEN` 设为服务身份，在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应 Server 资源上授予 `server.observer`，并在 `PC_GATEWAY_DEFAULT_SCOPE` 及所有通过 `X-PowerContext-Scope-ID` 选择的 Scope 上授予 `scope.contributor`（包含 `scope.read`；由于启用了采集，仅 `scope.viewer` 权限不足）。见[网关认证边界](../operate/deploy-server.md#网关认证边界)。
  - 将 `PC_GATEWAY_DEFAULT_SCOPE` 设为未携带 `X-PowerContext-Scope-ID` 时使用的默认 Scope；若应用不传该请求头，请将其设为工具解析的 Scope。

## 为什么本包不实现 `BaseStore`

LangGraph 的 `BaseStore` 接口要求 `batch` 同时实现 `GetOp`、`PutOp`（upsert 与删除）和 `SearchOp`。

PowerContext 的 Memory 由 Server 统一分配身份与版本，仅匹配 `SearchOp`，不支持按调用方自定义 key 精确读取、upsert 或删除。为避免编译期通过检查却在运行时报错，本适配器在节点和工具层集成，不占用 `compile()` 的 `store` 参数。

## 当前范围

- **已支持**：Memory 读写（`powercontext_search`、`powercontext_remember`）及有界上下文准备（`PowerContextRecall`、`powercontext_context`）。
- **未包含**：自动轨迹采集、checkpointing、Handoff、Artifact Candidate 审核，以及 Experience 或 Skill 生成。需要显式写入时请调用 `powercontext_remember`。
