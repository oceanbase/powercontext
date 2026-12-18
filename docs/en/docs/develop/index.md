---
title: Develop with APIs
description: Connect applications through the HTTP API, Python Client, or Core SDK.
---

# Develop with APIs

Use the [API Quick Start](api-quickstart.md) to connect an application, capture evidence, save Memory, and prepare
context for one request. It uses a local Server and needs no model for explicit writes.

When your application calls OpenAI or Anthropic itself, follow [Use a native model SDK](native-sdk.md) to add
PreparedContext to that request without an Agent host or framework adapter.

Choose an [interface](interfaces.md) for your application: the async Python Client and HTTP API connect to a running
Server, while the Core SDK supports in-process composition. MCP exposes a curated subset for Agents.

- [HTTP behavior](http-api.md): authentication, request IDs, errors, and concurrency.
- [Write a plugin](plugins.md): generate your own Artifacts, define Source types, and provide APIs and Dashboard pages with plugins.
- [HTTP API](/api): generated endpoints and schemas.
- [Python API](/en/modules): generated Python documentation.
- [Python Agent frameworks](../integrations/index.md#python-agent-frameworks): community adapters with their own lifecycles.
