# PowerContext for LangChain

`community`

`powercontext-langchain` connects a LangChain `create_agent` application to a separately running PowerContext Server.
It provides `PowerContextMiddleware`, which recalls bounded context before each model call and can capture the completed
user/assistant turn as Source evidence after a successful agent run.

## Install

```bash
uv tool install --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"
powercontext server run
```

Keep the Server running, then install the middleware in the LangChain application's environment:

```bash
uv pip install "powercontext-langchain @ git+https://github.com/oceanbase/powercontext.git@master#subdirectory=integrations/langchain"
```

Skip the Server installation when the application already connects to a separately managed Server. From a checkout,
install the middleware with `uv pip install ./integrations/langchain`. The package is not currently published on PyPI.

This package owns its Scope, Settings, Client wiring, and Middleware implementation. It neither imports nor depends on
the separate `powercontext-langgraph` adapter. LangChain itself uses LangGraph internally, so installing LangChain may
still install LangGraph as a transitive dependency.

## Use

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
    {"messages": [{"role": "user", "content": "How should we deploy this service?"}]},
    context=PowerContextScope(scope_id="scp_01H..."),
)
```

If `scope_id` is omitted, the middleware uses the Server's default Scope. An explicit value must name an existing
Server Scope. The adapter does not derive Scope IDs from the repository, working directory, Agent, or prompt.

The middleware changes only the current model request, so recalled context never enters agent state or a checkpointer.
Automatic capture is disabled by default. Enable it only when the application's transcript policy permits durable
storage of user and model content: `PowerContextMiddleware(auto_capture=True)`.

Configuration uses `POWERCONTEXT_LANGCHAIN_BASE_URL`, `POWERCONTEXT_LANGCHAIN_TOKEN`,
`POWERCONTEXT_LANGCHAIN_SCOPE_ID`, `POWERCONTEXT_LANGCHAIN_TIMEOUT`, and `POWERCONTEXT_LANGCHAIN_MAX_BYTES`.

Non-loopback HTTP requires explicit consent: set `POWERCONTEXT_LANGCHAIN_ALLOW_INSECURE_HTTP=true` or
`allow_insecure_http=True` on `PowerContextLangChainSettings` or `PowerContextScope`. HTTPS certificate validation
remains enabled. Transport settings resolve from explicit values, host environment, common
`POWERCONTEXT_CLIENT_SERVER_URL` / `POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP`, then the `langchain` entry in
`~/.config/powercontext/clients.json` (overridden by `POWERCONTEXT_CLIENT_CONFIG_FILE`). A host value of `false`
overrides common `true`. Saved consent applies only to its saved Server URL; changing a run's URL does not reuse it.

## Bind the Server's MCP tools

The middleware does not register the Server's MCP tools. When the application binds them itself on the OpenAI
Responses API, send them as non-strict function tools: the API applies strict mode to a tool that omits `strict`, and a
request that carries the full catalog can then fail. `mcp_tool_definitions` returns definitions that set
`strict: false` and keep each input schema; the application's other tools stay as they are.

```python
from powercontext_langchain import McpToolDefinitionsMiddleware, mcp_tool_definitions

bound = model.bind_tools([*mcp_tool_definitions(mcp_tools), *application_tools])

agent = create_agent(
    model,
    tools=[*mcp_tools, *application_tools],
    middleware=[McpToolDefinitionsMiddleware(mcp_tools)],
)
```

[`examples/bind_mcp_tools.py`](examples/bind_mcp_tools.py) is a runnable version of the first form.
