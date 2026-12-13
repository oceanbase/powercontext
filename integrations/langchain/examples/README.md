# Examples

Runnable examples for LangChain applications that use a PowerContext Server.

## `bind_mcp_tools.py`

Binds the Server's MCP tool catalog to `ChatOpenAI(use_responses_api=True)` and answers one prompt, executing the MCP
tools the model calls. The tools are bound through `mcp_tool_definitions` from `powercontext-langchain`, which sends
each one with `strict: false` and its input schema unchanged. By default LangChain leaves `strict` out of the request,
the Responses API applies strict mode to each function tool, and a request that carries the full catalog can fail.

The example is independent of `PowerContextMiddleware`, which does not register MCP tools. It needs a running Server
(`powercontext server run`), `powercontext-langchain`, `langchain-openai`, the `mcp` client, and an API key read from
the environment:

```bash
OPENAI_API_KEY=sk-... uv run --with langchain-openai --with mcp python \
    integrations/langchain/examples/bind_mcp_tools.py "Which PowerContext Scope is the default?"
```

`POWERCONTEXT_MCP_URL` selects the MCP endpoint (default `http://127.0.0.1:8000/mcp/`),
`POWERCONTEXT_MCP_AUTHORIZATION` sets its Authorization header, `OPENAI_MODEL` selects the model (default
`gpt-4.1-mini`), and `OPENAI_BASE_URL` targets another provider of the Responses API.
