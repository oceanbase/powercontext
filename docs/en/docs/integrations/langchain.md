---
title: LangChain
description: Add bounded PowerContext recall and completed-turn Source capture to a LangChain agent.
status: community
icon: langchain
---

# LangChain

`community`

`PowerContextMiddleware` connects a LangChain `create_agent` agent to a separately running PowerContext Server. Before
each model call it requests one bounded `PreparedContext` for the latest user message. With automatic capture enabled,
it captures the latest user message and final assistant response as one Content Source after a successful agent run.

The middleware uses LangChain's public `AgentMiddleware` API. Recalled content modifies only the current
`ModelRequest`; it never enters agent state or a checkpointer.

## Install

The middleware source is packaged separately as `powercontext-langchain` and requires LangChain 1.3 or later. It is
not currently published on PyPI:

This installs from source and compiles the native analyzer, so it needs Rust 1.97.1 and a platform C toolchain (MSVC on Windows); see [Platform support](../get-started/install-and-run.md#platform-support).

```bash
uv tool install --python ">=3.11,<3.15" --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"
powercontext server run
```

Keep the Server running, then install the middleware in the LangChain application's environment:

```bash
uv pip install "powercontext-langchain @ git+https://github.com/oceanbase/powercontext.git@master#subdirectory=integrations/langchain"
```

Skip the Server installation when the application already connects to a separately managed Server. From a repository
checkout, install the middleware with `uv pip install ./integrations/langchain`.

The package owns its Scope, Settings, Client wiring, and Middleware implementation. It does not import or depend on
the separate `powercontext-langgraph` adapter. LangChain itself uses LangGraph internally, so LangGraph can still
appear as LangChain's transitive dependency.

## Add the middleware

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
    context=PowerContextScope(),
)
```

The middleware supports synchronous `invoke` and `stream`; an async application must use the async agent methods
instead of calling a synchronous method inside its event loop.

## Recall lifecycle

For every model step, the middleware:

1. reads the latest human message without changing state;
2. calls `/v1/context/prepare` with the resolved scope and configured byte limit. The query is the message, trimmed,
   with recognized credentials replaced by `[REDACTED]` as described in
   [automatic prompt privacy](index.md#automatic-prompt-privacy);
   a message longer than 8,192 characters or 8,192 UTF-8 bytes recalls from its most recent text, cut to the last
   8,192 characters and then to the last 8,192 bytes;
3. appends a separate text block to the current system message;
4. starts the block with `PowerContext host-supplied context`, followed by the Server's prepared content. The trust
   policy at the top of that content marks everything after it as untrusted historical data.

Tool loops can therefore receive fresh context on later model steps, including Memory explicitly written by a tool
during the same run. The override is local to each model request and cannot accumulate in checkpointed message history.

## Completed-turn capture

`PowerContextMiddleware()` disables `auto_capture` by default because user and model content can contain credentials or
other sensitive data. Enable it only when the application's transcript policy permits durable storage:

```python
middleware = PowerContextMiddleware(auto_capture=True)
```

Once enabled, a successful agent run captures the latest user message and final non-empty assistant response through
`/v1/sources/content`. A successful structured result is serialized from LangChain's `structured_response`. Capture does
not store the recalled system block, tool outputs, or intermediate tool-calling model messages.

Capture creates Source evidence, not an inferred Memory entry. The configured scheduler or an explicit
`flush_memory` operation performs the normal Source-to-Memory extraction later. This keeps lineage intact and avoids
treating raw model output as an already reviewed durable fact. A turn whose user message or assistant response
contains a recognized credential is skipped as a whole. Detection is best effort, so captured content is not
guaranteed to be free of secrets; applications must apply their own input and output policy before opting in.

LangChain does not run `after_agent` when a model or tool aborts the run, so a failed run without a final response is
not captured.

## Configure connection and scope

The middleware owns `PowerContextScope` and uses its own `POWERCONTEXT_LANGCHAIN_*` settings; it does not reuse the
LangGraph adapter's scope or environment prefix:

| Variable | Default | Purpose |
| --- | --- | --- |
| `POWERCONTEXT_LANGCHAIN_BASE_URL` | `http://127.0.0.1:8000` | PowerContext Server URL |
| `POWERCONTEXT_LANGCHAIN_ALLOW_INSECURE_HTTP` | `false` | Explicitly permit non-loopback plaintext HTTP |
| `POWERCONTEXT_LANGCHAIN_TOKEN` | unset | Bare bearer token passed to the Client |
| `POWERCONTEXT_LANGCHAIN_SCOPE_ID` | unset | Existing Server Scope to use instead of the Server default |
| `POWERCONTEXT_LANGCHAIN_TIMEOUT` | `10` | Client timeout in seconds |
| `POWERCONTEXT_LANGCHAIN_MAX_BYTES` | `8000` | Prepared-context size limit |

Loopback HTTP is allowed by default; non-loopback HTTP requires explicit consent through the environment variable
above or `allow_insecure_http=True` on `PowerContextLangChainSettings` or `PowerContextScope`. HTTPS certificate
validation stays enabled. Common environment settings and endpoint-bound saved consent are described in
[Connect to a remote Server](../operate/connect-remote-server.md). The framework adapter does not have a setup installer.

An explicit `PowerContextScope` value wins over environment configuration and must identify an existing Server Scope.
If neither is set, the Server default Scope is used. The adapter never derives a Scope ID from Git, a path, the Agent,
or the prompt. The token remains in Client configuration and never enters agent state or message content.

## Leave prompt-time context to the gateway

When the application sends its model requests through the PowerContext gateway, the gateway prepares and injects context
for each model call and, with `PC_GATEWAY_SEDIMENT=on`, captures the turn. Core checks every request the gateway
forwards and rejects a prepared-context block that the gateway did not inject, in every privacy mode: Core answers HTTP
422 and the Gateway returns a non-retryable HTTP 400 `gate_rejected` with `reason_codes: ["context-binding-required"]`. The middleware adds such a block to each model call, so leave
`PowerContextMiddleware` out of an agent whose model goes through the gateway. The gateway captures the turns instead.
The middleware never stores recalled context in agent state, so an existing thread can continue behind the gateway.

The application owns the model client. Point it at the gateway's Responses route, name the conversation in an
`X-PowerContext-Conversation-ID` header, and select the Scope in an `X-PowerContext-Scope-ID` header:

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

`PC_GATEWAY_KEY` holds the gateway's `PC_GATEWAY_API_KEY` value. Use one stable ID per conversation, such as the
checkpointer's thread ID, of 1 to 256 visible ASCII characters; never one ID for every conversation. A combined
deployment (`PC_GATEWAY_CORE_UDS`) prepares once per user message of a conversation and replays that context to the
tool-loop steps of the message. Without the conversation header, it infers the conversation from the opening of the
request: `ChatOpenAI` sends the thread's full history on every call unless `use_previous_response_id=True`, and a
history that opens with system messages and a user message qualifies. The conversation header still keeps apart
conversations that open the same way, and gives capture and prefix extraction a conversation identity that stays the
same across gateway restarts; an inferred ID is local to the gateway process and serves only preparation replay. A
standalone gateway (`PC_GATEWAY_CORE_BASE`) injects only with `PC_GATEWAY_INJECTION=on`. See [Gateway context
injection](../operate/deploy-server.md#gateway-context-injection).

`X-PowerContext-Scope-ID` selects the Scope in which the gateway prepares and captures the conversation, and Core
checks each of its requests in that Scope. Pass the Scope the middleware used for the thread, so that the gateway
recalls the Memory captured before, and send the same Scope on every request of a conversation. Without the header,
the gateway uses `PC_GATEWAY_DEFAULT_SCOPE`. Any client that can call the gateway can select any Scope that the
gateway's Core credential can access; see [Gateway request Scope](../operate/deploy-server.md#gateway-request-scope).

Use the Responses route (`use_responses_api=True`). There the gateway calls the model without streaming, captures the
checked response, and replays it as a stream to a client that streams. On the Chat Completions route, an enforcing Core
withholds a streamed response and the gateway returns HTTP 400. With a non-enforcing Core, the gateway releases the
stream unchanged and, with `PC_GATEWAY_SEDIMENT=on`, captures the completed turn from it.

Configure Core and the gateway as well:

- Run Core in a non-enforcing privacy mode (`disabled`, `shadow`, or `advisory`) unless every request meets the
  enforcing rules: an enforcing Core withholds a Responses request without `store: false` or without an output limit
  within the target's token budget, and the gateway returns HTTP 400. Restart the gateway after changing the mode,
  because it discovers the mode at startup.
- Core needs a target for the profile that `PC_GATEWAY_UPSTREAM_PROFILE` names (`default` unless set), in every privacy
  mode. Without one, Core withholds each request with `target_unsupported` and the gateway returns HTTP 400. See
  [Configure a supported target](../operate/inference-protection.md#configure-a-supported-target).
- Set `PC_GATEWAY_UPSTREAM_URL_RESPONSES` and `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` to the provider's Responses
  endpoint and key, and set `PC_GATEWAY_SEDIMENT=on`.
- When Core enforces authentication, set `PC_GATEWAY_CORE_TOKEN` to an authenticated service identity. Grant it
  `server.observer` on the Server resource for `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID` (default `powercontext`),
  and `scope.contributor` (which includes `scope.read`) on `PC_GATEWAY_DEFAULT_SCOPE` and on every Scope
  that requests select with `X-PowerContext-Scope-ID`. Because this guide enables capture, use `scope.contributor`
  rather than `scope.viewer`. See
  [Gateway authentication boundaries](../operate/deploy-server.md#gateway-authentication-boundaries).
- Set `PC_GATEWAY_DEFAULT_SCOPE` to the Scope for requests without `X-PowerContext-Scope-ID`. If the application does
  not send the header, set it to the Scope the middleware used, so that the gateway recalls the Memory captured before.

## Bind the Server's MCP tools on the Responses API

`PowerContextMiddleware` does not register the Server's MCP tools. An application that binds them itself to
`ChatOpenAI(use_responses_api=True)` must send them as non-strict function tools. By default LangChain leaves
`strict` out of every function tool. The Responses API applies strict mode to a function tool that omits the field,
and a request that carries the full PowerContext catalog can then fail: the provider answers HTTP 500, or HTTP 200
with a stream that ends in `response.failed`, and the model returns no answer.

`mcp_tool_definitions` turns the tools into function tool definitions that set `strict: false` and keep each input
schema unchanged. It accepts the tools an MCP client's `list_tools()` returns for the Server's `/mcp/` endpoint, and
LangChain tools built from them. Bind the definitions next to the application's own tools, which stay as they are:

```python
from langchain_openai import ChatOpenAI
from powercontext_langchain import mcp_tool_definitions

model = ChatOpenAI(model="gpt-4.1-mini", use_responses_api=True)
bound = model.bind_tools([*mcp_tool_definitions(mcp_tools), *application_tools])
```

`create_agent` binds its tools itself. Pass the executable MCP tools to the agent as usual and add
`McpToolDefinitionsMiddleware` with the same tools. For each model call it replaces those tools, by name, with their
non-strict definitions; the agent still executes the tools it was created with:

```python
from langchain.agents import create_agent
from powercontext_langchain import McpToolDefinitionsMiddleware

agent = create_agent(
    model,
    tools=[*mcp_tools, *application_tools],
    middleware=[McpToolDefinitionsMiddleware(mcp_tools)],
)
```

Neither helper changes the application's other tools or their `strict` settings, and neither rewrites a schema to fit
strict mode. They are independent of `PowerContextMiddleware` and of the tools of the
[LangGraph adapter](langgraph.md).

[`integrations/langchain/examples/bind_mcp_tools.py`](https://github.com/oceanbase/powercontext/blob/master/integrations/langchain/examples/bind_mcp_tools.py)
is a runnable version of the first form that lists the catalog from a running Server and executes the MCP tools the
model calls.

## Failure behavior

Recall and capture are best-effort. Server unavailability, an invalid response, or request validation failure does not
replace the model response or stop the agent. HTTP 401 and 403 are logged once at error level without content or token
values; transient and unexpected failures are available at debug level.


### Adapter-owned GenAI tracing

The LangChain middleware marks its own scope-resolution, recall and optional completed-turn capture calls as GenAI context-service dependencies. It reuses the application-owned OpenTelemetry provider and current parent context. It does not create an exporter, configure logging or import Langfuse. Applications keep their normal middleware configuration; no span allowlist or private Langfuse export predicate is required for these client spans.

Within that adapter-owned context, client spans carry `gen_ai.provider.name=powercontext`. Recall uses `gen_ai.operation.name=retrieval` and the logical `gen_ai.data_source.id=powercontext`. Supporting calls use bounded custom operation names such as `powercontext.resolve_scope_binding` and `powercontext.capture_content_source`; they are not labeled as LLM inference or model-selected tool calls. These attributes contain no query, scope identifier, source body, result, token count or credentials. Standalone SDK calls outside the scoped adapter retain their existing operational-only semantics.

A configured provider/exporter and server-side telemetry are still application/deployment responsibilities. Semantic visibility does not configure a destination or guarantee export by an arbitrary backend. Success, errors, cancellation and fail-open recall behavior are unchanged.

### Async callback parent context

The middleware follows the current OpenTelemetry context. An exported parent tree alone does not establish that
this context matches the active LangChain node. With LangChain 1.4.4, `langchain-core` 1.7.6 and Langfuse 5.0.2,
the default synchronous `CallbackHandler` runs async-agent callbacks in executor contexts. Its LangGraph spans can be exported while the
middleware still sees the outer application span; recall and capture then appear beside the LangGraph subtree.

Applications using that combination can configure their own callback through public APIs:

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
        {"messages": [{"role": "user", "content": "How should we deploy this service?"}]},
        config={"callbacks": [callback]},
        context=PowerContextScope(),
    )
```

Keep the scope around the complete awaited invocation. For streaming, keep it open until the stream is consumed
or closed. Inline dispatch binds recall to the model node and capture to the `after_agent` node. The invocation
scope restores the caller's current span on success, error or cancellation: inline dispatch alone is insufficient
because LangChain can shield completion callbacks in a separate task. The middleware does not mutate application
callbacks, initialize a provider or require Langfuse. Its `auto_capture` and `trace_content` settings remain independent.

Local validation used an actual PowerContext ASGI/SQLite runtime and deterministic models, including tool rounds,
concurrent runs and cancellation. A cancelled model's generation span may still be absent with that external callback
combination; caller-context cleanup and PowerContext recall/capture behavior do not prove complete callback export.

### Optional recall input/output

Use `PowerContextMiddleware(trace_content=True)` to record the latest recall query and the returned context on the
`PowerContextMiddleware recall` observation. This is separate from `auto_capture`, which writes completed turns to
PowerContext storage. The default is `False`: recall text may contain private user and memory content.
The adapter owns this observation; its parent follows the current OpenTelemetry context, including the async
callback considerations above. Applications configure their exporter and any application-owned callbacks.
Input and output use OpenInference `input.value` / `output.value` JSON strings, each bounded to 16 KiB of UTF-8
content with explicit truncation flags. Empty results record the returned null or empty output and the actual context status.
Request failures do not fabricate an output. This observation is not a model inference or model-selected tool call.
Server operational spans remain content-free, and historical spans cannot be backfilled from this setting.

The adapter owns its tracing helpers and imports with the released PowerContext 1.5.0 client alone;
installing a Server in a separate tool environment does not update the application's core client.
Adapter-owned optional recall I/O works with that core. SDK dependency-span enrichment requires a core
implementing the local `powercontext.genai_client` OTel context marker (included with this change).
A 1.5.0 core ignores the marker and retains its existing operational spans and consumer filtering behavior;
install matching core/adapter artifacts to obtain the complete default-filter tracing fix.
The marker is local execution context, not network baggage, credentials, or a provider/exporter configuration.

The `tracing-tests` dependency group pins the optional Langfuse consumer and OTLP exporter for CI.
The `worker-observability` job also runs the LangChain consumer regressions and rejects skipped cases.
Adapter-only LangChain edits select both that job and standalone installation validation.
Content bounds and cancellation cleanup tests remain in the default suite without consumer extras.
