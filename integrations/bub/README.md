# PowerContext for Bub

`evaluation`

This package connects Bub to a running PowerContext Server through the public Python client. It adds three tools:

- `powercontext.remember` stores one durable decision, preference, constraint, or procedure.
- `powercontext.search` searches durable memory.
- `powercontext.context` prepares bounded context for a question; it is not offered while prompt recall is off.

Before each model call, the plugin also prepares relevant context and adds it as host-supplied historical evidence,
unless [prompt-time context is left to the gateway](#leave-prompt-time-context-to-the-gateway).
Automatic trajectory capture is opt-in. When enabled, the plugin captures the initial task and completed LLM and tool
events as bounded Content Sources. It periodically flushes those Sources through the Memory pipeline so later model
steps in the same Bub run can recall earlier findings. Provider-hidden reasoning is never available to the hook and is
not captured.

## Configuration

The plugin uses Bub's Pydantic settings extension. Configuration can live in the `powercontext` section of Bub's
configuration file:

```yaml
powercontext:
  base_url: http://127.0.0.1:8000
  capture_events: true
  capture_checkpoint_every: 5
```

Environment variables use the `POWERCONTEXT_BUB_` prefix and take precedence over file values. Values are parsed and
validated by Pydantic before the plugin starts. `POWERCONTEXT_BUB_SERVER_URL` is an alias of
`POWERCONTEXT_BUB_BASE_URL`, which wins when both are set.

| Variable | Default | Purpose |
| --- | --- | --- |
| `POWERCONTEXT_BUB_BASE_URL` | `http://127.0.0.1:8000` | PowerContext Server URL |
| `POWERCONTEXT_BUB_API_TOKEN` | unset | Bearer token for a Server that requires authentication |
| `POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP` | `false` | Explicitly allow non-loopback HTTP for recall, capture, and tools; HTTPS certificate validation stays enabled |
| `POWERCONTEXT_BUB_SCOPE_ID` | unset | Explicit Scope resolved and validated by the Server before use |
| `POWERCONTEXT_BUB_TIMEOUT` | `10` | Client timeout in seconds |
| `POWERCONTEXT_BUB_MAX_BYTES` | `8000` | Maximum prepared-context size |
| `POWERCONTEXT_BUB_CONTEXT_ASSEMBLY` | unset | JSON object selecting prepared-context families and output options |
| `POWERCONTEXT_BUB_PROMPT_RECALL` | `true` | Prepare and inject context before each model call and offer `powercontext.context`; `false` [leaves prompt-time context to the gateway](#leave-prompt-time-context-to-the-gateway) |
| `POWERCONTEXT_BUB_CAPTURE_EVENTS` | `false` | Capture completed Bub events as Content Sources |
| `POWERCONTEXT_BUB_CAPTURE_CHECKPOINT_EVERY` | `5` | Flush Memory after this many captured events |
| `POWERCONTEXT_BUB_CAPTURE_MAX_BYTES` | `8192` | Maximum UTF-8 bytes stored for one captured event |
| `POWERCONTEXT_BUB_CAPTURE_LOG` | unset | Optional JSONL evidence path; records metadata but not event content |
| `POWERCONTEXT_BUB_TRUST_TRANSPORT_SECURITY` | `false` | Vouch for a plaintext non-loopback `BASE_URL` on an operator-controlled network (for example a private Compose bridge); otherwise such URLs are refused |

`PowerContextSettings(allow_insecure_http=True)` also permits non-loopback HTTP. The Server URL and the HTTP consent
resolve from constructor values, the `POWERCONTEXT_BUB_` variables, Bub's configuration file, the common
`POWERCONTEXT_CLIENT_SERVER_URL` / `POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP`, then the `bub` entry in
`~/.config/powercontext/clients.json` (overridden by `POWERCONTEXT_CLIENT_CONFIG_FILE`). A `false` overrides a `true`
from any later source.

Consent in either file applies only to the Server URL in the same file, and so does `trust_transport_security` in
Bub's configuration file. When a variable supplies a different non-loopback HTTP URL, also set
`POWERCONTEXT_BUB_ALLOW_INSECURE_HTTP=true` or `POWERCONTEXT_BUB_TRUST_TRANSPORT_SECURITY=true`. `api_token` is not
tied to a URL: the token in Bub's configuration file is also sent to a URL from a variable, so set
`POWERCONTEXT_BUB_API_TOKEN` as well when that URL is another Server.

The plugin never derives a Scope ID from the current directory, Git metadata, or a workspace path. It asks the Server
to resolve the configured explicit Scope first, then the cross-host `shared` workspace key of the checkout's Git root
ahead of Bub's legacy directory key, then, in a linked Git worktree, the `shared` and legacy keys of the main checkout,
and finally the Server default. Binding a checkout in any host or through `powercontext scope binding set --cwd`
therefore applies to Bub as well, and a checkout's binding covers its linked worktrees until a worktree has a binding of
its own. Clearing a checkout binding from the CLI or any host removes `shared` for every host (hosts that still have
older per-host bindings return to them); re-bind with `powercontext scope binding set <SCOPE_ID> --cwd <DIR>` and verify each host with `powercontext scope resolve --integration <host> --cwd <DIR>` (optionally cross-checking host diagnostics); to retire pre-upgrade per-host bindings so they do not return on a later clear, run `powercontext scope binding clear --cwd <DIR> --integration <host>` once per host in the main checkout (not a linked worktree) at the directory and path spelling that host originally bound, then re-bind the main checkout with `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`. Only the real Scope returned by the Server is cached and used for recall, capture, and
tools.

The recall query is the user's text, trimmed, with recognized credentials, such as `api_key=…` assignments, Bearer
values, and common provider tokens, replaced by `[REDACTED]`. When a prompt longer than 8,192 characters or 8,192
UTF-8 bytes is cut to its most recent text, the replacement happens first, so the cut cannot leave a bare credential.
With capture enabled, an initial task that contains a recognized credential is not captured; the capture log records
a `user_prompt` event with status `skipped` and reason `sensitive_content`, without the text. Bub applies the same
recognition as the other automatic PowerContext integrations, described in the
[automatic prompt privacy](../../docs/en/docs/integrations/index.md#automatic-prompt-privacy) guide. Recognition is
best effort.

Captured tool arguments redact values under credential-like keys. Known credential environment values are also
removed from serialized event content. Keep the PowerContext scope and optional capture log protected because normal
tool output can still contain sensitive project data.

Install the package together with PowerContext and Bub:

```bash
uv pip install -e . -e integrations/bub
```

Legacy context retrieval remains available with `powercontext==0.2.0` when `context_assembly` is unset.
Text assembly requires a core and Server that support it; install the core and plugin together from the same checkout
using the command above. On an older core, configuring assembly raises an explicit upgrade message at startup.

## Leave prompt-time context to the gateway

When Bub sends model requests through the PowerContext gateway, the gateway prepares context for a new user turn,
reuses the first block throughout its tool loop, and captures turns when `PC_GATEWAY_SEDIMENT=on`. Disable the plugin's
prompt recall and event capture to avoid duplicate injection and duplicate capture. Privacy modes inspect any prepared
marker inserted by the plugin as ordinary input. Keep the plugin defaults
when Bub calls its model directly, because the gateway does not carry that traffic.

### Turn the plugin's prompt recall off

Set the switch where Bub starts, or store `prompt_recall: false` in the `powercontext` section of Bub's configuration
file, and leave `POWERCONTEXT_BUB_CAPTURE_EVENTS` unset or `false`:

```bash
export POWERCONTEXT_BUB_PROMPT_RECALL=false
```

With recall off, the plugin sends no preparation request and adds no context to a model call. It also does not offer
`powercontext.context`; calls to that tool are answered as unknown. `powercontext.search` and `powercontext.remember`
keep working. With event capture off, the plugin stores no events and sends no flushes. Gateway-captured turns become
Memory through the Server's scheduled extraction, which needs both a generation model and
`POWERCONTEXT_SERVER_RUNTIME_SCHEDULE_SECONDS`; neither is set by default. See
[Server configuration](../../docs/en/docs/operate/configuration.md#server).

Existing tape content remains historical input. Switching to Gateway injection does not require deleting the tape to
satisfy a context credential or marker-ownership check.

### Point Bub at the gateway

Use the `openai` provider with the gateway's `/gateway/v1` as its API base, and the gateway's `PC_GATEWAY_API_KEY` value
as Bub's API key:

```bash
export BUB_MODEL=openai:approved-model
export BUB_API_BASE=http://127.0.0.1:8787/gateway/v1
export BUB_API_KEY="$PC_GATEWAY_API_KEY"
```

Bub streams every model call. The `openai` provider uses Responses. The `openai-compatible` provider and
`"api_format": "chat"` in `BUB_CLIENT_ARGS` use Chat Completions. With privacy scans disabled, the Gateway forwards
supported streams as they arrive. In `shadow` and `advisory` modes it can forward native Chat Completions streams
live and buffers Responses for replay. In `enforcing` mode use the `openai` provider without `"api_format": "chat"`
and avoid `openai-compatible`. The Gateway rejects streamed Chat requests before calling the model (HTTP 400
`streaming_unsupported`). It buffers Responses and replays them only after the output check passes.
With `PC_GATEWAY_SEDIMENT=on`, the Gateway captures completed turns.

### Choose the privacy mode

Gateway owns its model endpoint and credentials. Core does not require a duplicate Gateway target profile or approve
its model window/output settings. Core's target configuration still applies to Core's own embedding and generation.

`disabled` performs no content scans. `shadow` and `advisory` observe rendered non-recall input before recall without
blocking or output scans. `enforcing` requires complete input and output checks; Core separately checks the final
recall block. Historical blocks carry no binding or fixed lifetime, and source edits do not trigger re-preparation.

Bub 0.6.1 sends `max_output_tokens` on each Responses request, set by `BUB_MAX_TOKENS` (16384 unless set). It sends
neither `store` nor `prompt_cache_key` by default. Enforcing content coverage requires a self-contained Responses
request with `store: false`; omitted or enabled provider-side state is withheld with `provider_state_unsupported`.
Set the argument passed to model calls:

```bash
export BUB_COMPLETION_ARGS='{"extra_body": {"store": false}}'
```

Restart Gateway after changing Core's privacy mode. See
[Context history and privacy checks](../../docs/en/docs/operate/context-protection.md) for the full execution order,
failure behavior and coordinated upgrade requirements.

### Configure the gateway

- Set `PC_GATEWAY_UPSTREAM_URL_RESPONSES` and `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES` to the provider's Responses
  endpoint and key, `PC_GATEWAY_API_KEY` to the key Bub sends, and `PC_GATEWAY_SEDIMENT=on`.
- When Core enforces authentication, set `PC_GATEWAY_CORE_TOKEN` to an authenticated service identity. Grant it
  `server.observer` on the Server resource for `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID` (default `powercontext`),
  and, when capture is enabled, `scope.contributor` (which includes `scope.read`) on `PC_GATEWAY_DEFAULT_SCOPE`
  and on every Scope that requests select with `X-PowerContext-Scope-ID`. Otherwise `scope.viewer` is sufficient for
  the gateway's read-side calls. See
  [Gateway authentication boundaries](../../docs/en/docs/operate/deploy-server.md#gateway-authentication-boundaries).
- The gateway prepares and captures in the Scope that a request selects with `X-PowerContext-Scope-ID`, and uses
  `PC_GATEWAY_DEFAULT_SCOPE` when the header is absent. Bub 0.6.1 sends the `headers` in `BUB_CLIENT_ARGS` with every
  model request, so they can select one Scope for every Bub session, not the Scope this plugin resolves for each
  workspace. Set `POWERCONTEXT_BUB_SCOPE_ID` to an existing Scope, so that `powercontext.search` and
  `powercontext.remember` use the Scope the gateway fills. Either send that Scope in the header:

  ```bash
  export BUB_CLIENT_ARGS='{"headers": {"X-PowerContext-Scope-ID": "<scope-id>"}}'
  ```

  Merge `headers` into any `BUB_CLIENT_ARGS` you already set. Without the header, set `PC_GATEWAY_DEFAULT_SCOPE` to
  that Scope instead. Any client that can call the gateway can select any Scope that the gateway's Core credential can
  access; see [Gateway request Scope](../../docs/en/docs/operate/deploy-server.md#gateway-request-scope).
- Run the gateway in a combined deployment (`PC_GATEWAY_CORE_UDS`), which injects Bub's requests by default. Bub 0.6.1
  sends no per-session header, and headers in `BUB_CLIENT_ARGS` are the same for every session, so the gateway infers
  the conversation from the request instead. Bub sends the session's tape since its last anchor on every request,
  without `previous_response_id` or `conversation`. The input starts with the system prompt as a `system` message,
  followed by the first user message of that tape. The gateway therefore prepares once per user message and replays that
  context to the tool-loop steps.
- The inferred ID is local to the gateway process and serves only this replay. Sessions that open with the same
  system prompt and first user message share one; Bub's first message carries its channel and timestamp. The gateway
  still captures each completed turn. Without a conversation header, capture has no conversation identity that
  survives a gateway restart, and prefix extraction is not available. After `tape.handoff` or `tape.reset` the tape
  opens with a different message, so the gateway can infer a new conversation and prepare again.
- A standalone gateway (`PC_GATEWAY_CORE_BASE`) injects only with `PC_GATEWAY_INJECTION=on`. Do not put a fixed
  `X-PowerContext-Conversation-ID` in `BUB_CLIENT_ARGS`, because the gateway would then treat every session as one
  conversation.

See [Gateway context injection](../../docs/en/docs/operate/deploy-server.md#gateway-context-injection) and
[Gateway authentication boundaries](../../docs/en/docs/operate/deploy-server.md#gateway-authentication-boundaries).
