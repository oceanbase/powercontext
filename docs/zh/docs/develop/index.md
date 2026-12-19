---
title: 开发与 API
description: 通过 HTTP API、Python Client 或 Core SDK 接入应用。
---

# 开发与 API

如果你想把 PowerContext 接入自己的应用或 Agent 运行时，建议先完成 [API 快速开始](api-quickstart.md)，在本地 Server 上跑通 Source 采集、显式 Memory 写入与 `PreparedContext` 组装（显式写入无需配置模型）。

如果应用自己调用 OpenAI 或 Anthropic，按 [使用原生模型 SDK](native-sdk.md) 把 PreparedContext 加入请求，无需 Agent Host 或框架适配器。

根据应用形态在[接入接口](interfaces.md)中选择合适的集成层：异步 Python Client 和 HTTP API 用于连接独立运行的 Server，Core SDK 用于进程内直接组合，MCP 则向 Agent 提供常用工具子集。

- [HTTP 行为](http-api.md)：认证、请求 ID、错误处理与并发控制。
- [编写插件](plugins.md)：通过插件扩展自定义 Artifact、Source 类型、HTTP/MCP 接口与 Dashboard 页面。
- [HTTP API](/api)：自动生成的完整端点与数据结构参考。
- [Python API](/zh/modules)：自动生成的 Python SDK 与 Core 协议文档。
- [Python Agent 框架](../integrations/index.md#python-agent-框架)：适配 LangChain、LangGraph、Pydantic AI 等框架的生命周期集成。
