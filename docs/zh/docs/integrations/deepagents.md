---
title: Deep Agents
description: 为 Deep Agents agent 及其声明式 subagent 增加有界 PowerContext 召回。
status: community
icon: langchain
---

# Deep Agents

`community`

`create_powercontext_deep_agent` 将 [Deep Agents](https://github.com/langchain-ai/deepagents) 的 `create_deep_agent` 连接到独立运行的 PowerContext Server。

- **包装层职责**：基于 `powercontext-langchain` 的 `PowerContextMiddleware`，额外确保内置 `general-purpose` subagent 及每个声明式 subagent 也能获取召回上下文。
- **Scope 透传**：Deep Agents 将每个声明式 subagent 编译成独立图，直接传给 `create_deep_agent` 的 middleware 只包裹主 agent；通过 `context=` 传入的 `PowerContextScope` 由 `task` 工具自动转发给 subagent。

## 安装

先安装并运行 PowerContext Server（已有独立 Server 可跳过），再安装 `powercontext-deepagents`（依赖 `powercontext-langchain` 与 `deepagents`）：

此命令从源码安装并编译原生分析器，需要 Rust 1.97.1 和平台 C 工具链（Windows 使用 MSVC）；见[平台支持](../get-started/install-and-run.md#平台支持)。

```bash
uv tool install --python ">=3.11,<3.15" --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"
powercontext server run
```

```bash
uv pip install ./integrations/deepagents
```

## 创建 agent

```python
from powercontext_langchain import PowerContextScope
from powercontext_deepagents import create_powercontext_deep_agent

agent = create_powercontext_deep_agent(
    model,
    tools=application_tools,
    system_prompt="You are a deployment assistant.",
    subagents=[
        {
            "name": "researcher",
            "description": "Reads the repository and reports deployment steps.",
            "system_prompt": "You research deployment steps.",
        }
    ],
    auto_capture=True,
)

result = await agent.ainvoke(
    {"messages": [{"role": "user", "content": "How should we deploy this service?"}]},
    context=PowerContextScope(),
)
```

其余关键字参数会原样转发给 `create_deep_agent`，包括 `backend`、`checkpointer`、`store`、`interrupt_on` 和 `response_format`。

## 适配层工作方式

- **主 agent**：挂载 `PowerContextMiddleware(auto_capture=...)`；如果 `middleware=` 中已包含 `PowerContextMiddleware`，则复用该实例。
- **内置 `general-purpose` subagent**：自动附加 `PowerContextMiddleware(auto_capture=False)`。如果 harness profile 已将其禁用（`GeneralPurposeSubagentProfile(enabled=False)`），适配层会保留该配置，不会重新开启委派能力。
- **声明式 subagent**：在每个声明式 subagent 的 `middleware` 列表末尾附加 `PowerContextMiddleware(auto_capture=False)`；若调用方原本传入了 `auto_capture=True` 的实例，会被替换为只读召回副本，确保委派轮次不被重复采集。适配层会复制配置与 middleware 列表，不修改调用方传入的原始对象。
- **`context_schema`**：默认设为 `PowerContextScope`；若显式传入其他 schema 则原样转发，此时 PowerContext 会使用环境变量配置。

### 主 agent 与 subagent 的不对称设计

- **召回**：在主 agent 与每个 subagent（含内置 `general-purpose`）中均会执行，使用 `context=` 传入的同一 Scope，确保被委派任务看到相同的有界历史。
- **采集**：仅保留在主 agent。所有 subagent 均以 `auto_capture=False` 运行，即使一轮内触发多个 subagent，也只由父级统一记录一次。

已预先编译的 subagent（`{"name": ..., "runnable": ...}`）和远程 `AsyncSubAgent` 自行管理图实例，适配层会原样返回；如需在其中召回，请在对应图中显式挂载 `PowerContextMiddleware`。

召回内容仅修改当前 `ModelRequest`，不会写入 agent state、checkpointer 或 subagent 对话记录，也不会在多轮调用或上下文压缩之间累积。

## 配置连接与 scope

适配层直接复用 LangChain 集成的 Client、Settings 和 Scope 机制。

`POWERCONTEXT_LANGCHAIN_*` 环境变量、Token 处理、远程 Server 授权及“显式 `PowerContextScope` 优先”规则见 [LangChain](langchain.md#配置连接和-scope)。

## 采集与隐私边界

`auto_capture` 默认为 `False`。开启后，主 agent 成功结束时会通过 `/v1/sources/content` 采集最新用户消息和最终非空回答，再由调度器抽取为 Memory。

- **幂等与跳过**：失败、取消、中断或恢复的运行不会采集；Source ID 由 Scope 与该轮文本派生，重试同一轮不会产生重复 Source。
- **凭据脱敏与跳过**：适配层通过 `PowerContextMiddleware` 继承 LangChain 的[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。主 agent 和每个 subagent 的召回 query 会将识别出的凭据替换为 `[REDACTED]`；用户消息或助手回复含可识别凭据时，整轮跳过采集。开启前请配合应用自身的输入输出过滤策略。

## 失败行为

召回与采集均采用自动降级放行策略：Server 不可用、响应非法或请求校验失败时，不中断 agent 执行。HTTP 401 和 403 仅以 error 级别记录一次（不含正文或 token），其余瞬时错误以 debug 级别记录。

## 把提示词时上下文交给 gateway

当 agent 的模型请求经过 PowerContext gateway 时，由 gateway 为每次模型调用准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 会自动采集已完成轮次。

Core 在所有隐私模式下都会校验经 gateway 转发的请求，拒绝非 gateway 注入的 `prepared-context` 块（Core 返回 HTTP 422，gateway 返回不可重试的 HTTP 400 `gate_rejected`，`reason_codes` 为 `["context-binding-required"]`）。由于 `create_powercontext_deep_agent` 会为主 agent、内置 `general-purpose` subagent 及所有声明式 subagent 添加 `PowerContextMiddleware` 且适配层不提供关闭召回的选项，请改用 `create_deep_agent` 创建经过 gateway 的 agent 并从 `middleware=` 与各 subagent 定义中移除 `PowerContextMiddleware`。该 middleware 不将召回内容写入 agent state，已有 thread 可直接继续经 gateway 运行。

Core 会校验经过 gateway 的每个请求，拒绝非 gateway 注入的 `prepared-context` 块（在所有隐私模式下均返回 HTTP 422，gateway 对客户端返回 HTTP 503 `gate_paused`）。

> [!IMPORTANT]
> `create_powercontext_deep_agent` 会自动挂载 `PowerContextMiddleware`。经过 gateway 时请改用 Deep Agents 原生的 `create_deep_agent`，并移除 `middleware=` 及各 subagent 定义中的 `PowerContextMiddleware`。由于 middleware 从不将召回内容写入 agent state，已有 thread 可直接切换。

模型客户端由应用自行创建，指向 gateway 的 Responses 路由，并在请求头中传递会话与 Scope 标识：

```python
import os

from deepagents import create_deep_agent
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
    return create_deep_agent(model, tools=application_tools, subagents=subagents)
```

改用 gateway 后的行为变化如下：

- **召回**：gateway 为经过它的每个模型请求准备上下文。未单独配置 `model` 的声明式 subagent 共用主 agent 模型并携带相同请求头，gateway 会按其任务描述准备上下文；单独配置 `model` 的 subagent 或已编译图只有同样指向 gateway 时才会收到上下文。
- **采集**：`auto_capture` 不再生效。gateway 会将每个放行的非工具调用最终响应采集为一轮（范围从请求中最后一条用户消息到该响应），因此 subagent 的最终回答也会作为独立轮次与主 agent 轮次并存。
- **工具**：本适配层和 `powercontext-langchain` 均不注册 Memory 工具，无需额外移除工具。

### 请求头、路由与环境配置

- **鉴权与会话标识**：`PC_GATEWAY_KEY` 填写 gateway 的 `PC_GATEWAY_API_KEY`。`X-PowerContext-Conversation-ID` 应为每个会话提供稳定 ID（例如 checkpointer 的 thread ID，长度 1～256 个可见 ASCII 字符，切勿所有会话共用同一 ID）。组合部署（`PC_GATEWAY_CORE_UDS`）在同一会话中每条用户消息仅准备一次，并在后续工具循环中复用结果；未携带会话头时，若请求包含完整历史（以 system 消息与一条用户消息开头，`ChatOpenAI` 在未启用 `use_previous_response_id=True` 时默认发送完整历史），gateway 可从历史前缀推导会话用于当前进程内重放（subagent 任务通常从新历史开始，因此拥有独立推导会话；`mode: "fork"` 的 subagent 继承父级历史并共用推导会话）。使用显式会话头可区分同前缀会话并在 gateway 重启后保持连续性。独立部署的 gateway（`PC_GATEWAY_CORE_BASE`）须设置 `PC_GATEWAY_INJECTION=on` 才会注入。见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)。
- **Scope 选择**：`X-PowerContext-Scope-ID` 指定 gateway 准备与采集使用的 Scope；请传入适配层原先使用的 Scope，并在同一会话内保持一致（单独指向 gateway 的 subagent 也须携带该头）。未携带该请求头时使用 `PC_GATEWAY_DEFAULT_SCOPE`。任何可访问 gateway 的客户端均可选择 gateway 凭据有权访问的任意 Scope，见[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。
- **使用 Responses 路由**：建议开启 `use_responses_api=True`。gateway 会在 Responses 路由以非流式请求上游模型，完成检查与采集后再向流式客户端重放流式事件；在 Chat Completions 路由上，`enforcing` 模式的 Core 会拒绝流式响应并返回 HTTP 400（非 enforcing 模式下原样放行流式响应，并在 `PC_GATEWAY_SEDIMENT=on` 时采集完成轮次）。
- **Core 与 gateway 环境**：
  - 除非所有请求均满足 enforcing 规则（包含 `store: false` 与不超过预算的输出上限），请将 Core 运行在非 enforcing 隐私模式（`disabled`、`shadow` 或 `advisory`），否则 gateway 返回 HTTP 400。gateway 在启动时读取 Core 模式，变更模式后需重启 gateway。
  - 无论处于何种隐私模式（包括 `disabled`），Core 均需为 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）配置受支持目标，否则 Core 以 `target_unsupported` 拒绝请求（gateway 返回 HTTP 400）。见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。
  - 将 `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 和 `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` 设为供应商的 Responses 端点和密钥，并设置 `PC_GATEWAY_SEDIMENT=on`。
  - Core 启用鉴权时，将 `PC_GATEWAY_CORE_TOKEN` 设为服务身份，在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应 Server 资源上授予 `server.observer`，并在 `PC_GATEWAY_DEFAULT_SCOPE` 及所有通过 `X-PowerContext-Scope-ID` 选择的 Scope 上授予 `scope.contributor`（包含 `scope.read`；由于启用了采集，仅 `scope.viewer` 权限不足）。见[网关认证边界](../operate/deploy-server.md#网关认证边界)。
  - 将 `PC_GATEWAY_DEFAULT_SCOPE` 设为未携带 `X-PowerContext-Scope-ID` 时使用的默认 Scope；若应用不传该请求头，请将其设为适配层原先使用的 Scope。

## 可运行示例与支持范围

- **示例脚本**：`integrations/deepagents/examples/quickstart.py` 演示单轮采集与召回；`integrations/deepagents/examples/full_flow.py` 演示将采集轮次 flush 为 Memory 并在新会话中通过改写问题实现语义召回（完整流程需为 Server 配置生成模型与 embedding 模型）。
- **提取模型要求**：自动 Source 到 Memory 提取需要具备可靠结构化输出能力的生成模型，过小的模型可能无法满足提取 schema。
- **不支持的场景**：仅支持 Python 版 Deep Agents；暂不提供 JavaScript `deepagents` 适配层，也不支持 LangSmith 托管的 Managed Deep Agents。
