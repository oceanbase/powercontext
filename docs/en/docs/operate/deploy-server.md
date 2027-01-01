---
title: Deploy the Server
description: Run PowerContext with persistent data, health checks, authentication, and a safe network boundary.
---

# Deploy the Server

For client address configuration and the `--allow-insecure-http` confirmation, see [Connect to a remote Server](connect-remote-server.md). This is a client option; it does not change the Server listener or authentication configuration.

Windows support is `experimental`.

`powercontext server run` is a foreground process. On a personal macOS, Linux, or Windows workstation, PowerContext can register that same Server runner with the native current-user service manager. Managed deployments should continue to use a container platform or an administrator-owned service manager. To run several Server processes on one OceanBase database, see [Deployment layouts](configuration.md#deployment-layouts).

## Run a persistent personal Server

Install and start the optional current-user service:

```bash
powercontext service install
powercontext service status
```

Linux uses `systemd --user` and writes logs to the user journal. macOS uses a per-user LaunchAgent, and Windows uses a current-user Task Scheduler task; both write stdout and stderr below the PowerContext user data directory. `service status` reports the exact log selector or path.

Personal services support loopback addresses only. Even with authentication enabled, setting `POWERCONTEXT_SERVER_HTTP_HOST` to a non-loopback address makes `service install` reject the installation. To allow access from another machine, use a container or an administrator-owned service manager, or put a same-host reverse proxy in front of the loopback Server.

On Windows, the command asks whether to enable startup at the current user's next login when neither `--start-on-login` nor `--no-start-on-login` is supplied; pressing Enter keeps login auto-start disabled. Use either option for a non-interactive choice.

For an explicit Server configuration, protect the environment file before installing:

```bash
chmod 600 /path/to/powercontext.env
powercontext config validate --env-file /path/to/powercontext.env
powercontext service install --env-file /path/to/powercontext.env
```

The successful installation summary prints the environment file actually used. If Bearer authentication is enabled, read `POWERCONTEXT_SERVER_AUTH_TOKEN` from that file; the command never prints the token value. Authentication is disabled by default, so no token is generated automatically.

On Windows, remove inherited access and grant the file only to the current user, `SYSTEM`, and local `Administrators` before validation, for example:

```powershell
icacls $env:USERPROFILE\powercontext.env /inheritance:r /grant:r "${env:USERNAME}:(F)" "SYSTEM:(F)" "Administrators:(F)"
```

This `icacls` command changes ACLs only; it does not change the file owner. If the owner is not the current user, fix the owner first.

The native definition stores only the absolute file path and non-content file identity metadata. On Windows this includes the current user's owner SID, which is revalidated whenever the launcher starts. It does not copy credentials or the caller's shell environment. Re-run `service install` after upgrading PowerContext or changing the environment file. After an explicit `service stop`, run `service install` from the new environment, passing the same `--env-file` when one is configured. This updates the registration even if the old Python executable has been removed, while keeping the service stopped and automatic activation suppressed. Run `service start` when it is safe to resume. An unverified database migration continues to block registration updates.

Remove the registration without deleting Server data or logs with:

```bash
powercontext service uninstall
```

## Choose the network boundary

The default Server listens on `127.0.0.1:8000` without authentication. This is suitable for clients on the same machine. Do not change the listener to a non-loopback address while authentication is disabled.

For access from another machine:

1. enable bearer authentication;
2. keep the Server behind a TLS-terminating reverse proxy or private network boundary;
3. provide the token through a secret manager or protected process environment;
4. allow access to the data directory only for the Server operator.

The built-in command serves HTTP and has no TLS options. Terminate HTTPS outside PowerContext.

## Run from an installed tool

Install PowerContext as described in [Install and run](../get-started/install-and-run.md), then choose a persistent data directory:

```bash
export POWERCONTEXT_HOME=/srv/powercontext
powercontext server run
```

The process must be able to create and update this directory. The default SQLite database and scheduler state are stored below it. Supply the same environment variables whenever your service manager restarts the process.

`server run` loads `.env` from its current directory when present. Managed deployments should export the variables, configure them in the service manager or container platform, or pass one explicit file so startup does not depend on the working directory:

```bash
powercontext config validate --env-file /etc/powercontext/powercontext.env
powercontext server run --env-file /etc/powercontext/powercontext.env
```

The file may contain provider credentials or a bearer token, so restrict it to the Server operator. For `server run`, process environment variables override same-named file values. `config init` creates a model-free base configuration; see [Enable extraction and vector search](../get-started/configure-models.md) when you need to add inference models and enable the full capability set. See [Configuration](configuration.md) for all configuration parameters and their defaults.

At startup, `server run` and spawned Artifact Workers default OpenBLAS to one thread. An explicit `OPENBLAS_NUM_THREADS` (or an OpenBLAS setting such as `OMP_NUM_THREADS`) takes precedence. Importing the SDK does not change the host process environment. If an embedding application loads OpenBLAS during child bootstrap, configure its thread count before that import.

Whether the Server runs in the foreground, in Docker, or as a personal service, startup or installation output warns that missing models may affect some artifact features and links to the [configuration reference](https://powercontext.oceanbase.io/en/docs/reference/configuration/). The notice is omitted when both generation and embedding models are configured.

## Listen on a Unix domain socket

On Linux and macOS, a same-host proxy or gateway can connect to the Server over HTTP on a Unix domain socket (UDS). Set `POWERCONTEXT_SERVER_HTTP_UDS` to select this listener:

```bash
export POWERCONTEXT_SERVER_HTTP_UDS="$HOME/.pc-run/core.sock"
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN"
powercontext server run
```

Alternatively, pass `powercontext server run --uds /absolute/path/core.sock`. The CLI option overrides the environment setting. With UDS selected, the Server opens no TCP listener and ignores configured `HTTP_HOST` and `HTTP_PORT` values. Explicit `--host` or `--port` options are rejected when combined with an effective UDS setting. With UDS unset, the existing TCP behavior applies. UDS supports the `all` and `api` roles; `api` still requires OceanBase. The `background` role rejects UDS because its infrastructure listener uses TCP.

When a trusted same-user proxy terminates HTTPS and is the sole external entry to this private socket, set `POWERCONTEXT_SERVER_HTTP_UDS_EXTERNAL_SCHEME=https` and preserve the browser-facing `Host` header. This fixed operator declaration makes Dashboard Origin validation use HTTPS and issue Secure cookies. It applies to **every** request on the socket, so do not use it for a proxy that also forwards plaintext external traffic. Unset it for direct HTTP-over-UDS access. Only `http` and `https` are accepted; setting it without `HTTP_UDS` is rejected. The Server still ignores `X-Forwarded-Proto` and `X-Forwarded-For`, even with `FORWARDED_ALLOW_IPS=*`, and does not replace the native UDS peer with a loopback identity. `PUBLIC_URL` advertises an endpoint; it does not grant scheme trust.

Choose a short, private run directory:

- The socket path must be absolute, contain neither `..` nor NUL, and occupy at most 103 bytes in the filesystem encoding. Windows rejects UDS configuration without falling back to TCP.
- The Server creates a missing parent directory with mode `0700`. An existing immediate parent must be a real directory, owned by the Server's effective user, with no group or other access. A symlink parent is rejected. The socket has mode `0600`, so the gateway must run as the same user.
- A `core.sock.lock` file with mode `0600` beside the socket serializes startup and remains after shutdown. Graceful shutdown removes only the socket created by that process. After a crash, restart reclaims a socket only when its identity matches the lock record and a connection attempt confirms it is stale. Files, symlinks, live sockets, and unrecognized sockets are preserved and cause startup to fail. Keep the lock file in place for crash recovery.

Verify readiness and an authenticated API request from the same user:

```bash
curl --fail --unix-socket "$POWERCONTEXT_SERVER_HTTP_UDS" http://localhost/health/ready
curl --fail --unix-socket "$POWERCONTEXT_SERVER_HTTP_UDS" \
  --header "Authorization: Bearer ${POWERCONTEXT_DEPLOYMENT_TOKEN}" \
  http://localhost/v1/capabilities
```

For the Python Client, supply an HTTPX UDS transport:

```python
import asyncio
import os

import httpx

from powercontext.client import PowerContextClient


async def main():
    transport = httpx.AsyncHTTPTransport(uds=os.environ["POWERCONTEXT_SERVER_HTTP_UDS"], retries=0)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as http:
        client = PowerContextClient(
            "http://localhost",
            token=os.environ["POWERCONTEXT_DEPLOYMENT_TOKEN"],
            http_client=http,
            trust_transport_security=True,
        )
        print((await client.get_capabilities()).model_dump_json())


asyncio.run(main())
```

Here `http://localhost` is a routing label; the transport connects to the socket. The existing API paths, request and response schemas, authentication, and authorization still apply. Socket permissions do not replace Bearer authentication. `create_server_app()` creates an application; the CLI above owns the listener and its lifecycle.

Personal `service` commands, local `ops` management, and Desktop local management support TCP listeners only and reject UDS configurations. The configuration wizard also produces TCP configurations. Agent host setup needs an explicit proxy HTTP(S) URL when the Core uses UDS. Remote Skill Receiver endpoints retain their HTTPS or loopback-peer requirement; direct UDS does not supply a loopback peer and does not waive that check.

When the Server uses UDS, `powercontext source-agent` on a device connects to it through the proxy's HTTP(S) URL given with `--server`; it does not infer a TCP endpoint from `HTTP_PORT`. The Server's own collection runner runs inside the Server and needs no address.

This listener provides the Core transport for the [Rust Gateway design (RFC #2199)](https://github.com/oceanbase/powercontext/pull/2199). The Rust executable, joint launcher, gateway settings, private channel authentication, private routes, and gateway state tables remain separate work. The design assigns the original public TCP port to the gateway, which calls the Core over UDS with channel and user authentication.

Install a [prebuilt Gateway](install-gateway.md) to use the Rust executable without a local Rust toolchain. Core remains a separately installed and configured service.

### Gateway authentication boundaries

`PC_GATEWAY_API_KEY` protects `/gateway/v1/chat/completions`, `/gateway/v1/responses` and model discovery at `/gateway/v1/models`, `/v1/models` and `/models`. A non-loopback Gateway listener requires a valid, nonempty key; that startup check does not authenticate other routes. In a combined deployment (`PC_GATEWAY_CORE_UDS`), requests forwarded to Core retain the client's credentials. Core API, MCP and Dashboard requests follow Core's existing authentication and access-control rules. The Gateway key does not grant Core API access, and UDS does not replace Core authentication.

Before exposing a combined deployment, set `POWERCONTEXT_SERVER_ACCESS_MODE=enforced` and configure valid Core authentication credentials, as in the UDS example above. Clients of protected Core routes must use Core credentials. `PC_GATEWAY_CORE_TOKEN` authenticates Gateway-initiated Core calls; the reverse proxy does not substitute it for client credentials.

### Gateway OAuth subscriptions

Choose `codex`, `copilot`, `grok`, `qwen`, `kimi`, `gemini` or `claude` with `PC_GATEWAY_SUBSCRIPTION`. HTTP channels require `PC_GATEWAY_SUBSCRIPTION_CREDENTIALS` to point to a private file. Codex and Gemini reuse CLI logins; Grok coordinates renewal with its CLI. Copilot, Qwen and Kimi can create independent device grants.

From `gateway/`, after building the executable and configuring Core authentication and an approved upstream profile:

```bash
install -d -m 700 /path/to/private/oauth
./target/release/pc-gateway login qwen /path/to/private/oauth/qwen.json

PC_GATEWAY_CORE_UDS=/path/to/core.sock \
PC_GATEWAY_CORE_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN" \
PC_GATEWAY_SUBSCRIPTION=qwen \
PC_GATEWAY_SUBSCRIPTION_CREDENTIALS=/path/to/private/oauth/qwen.json \
PC_GATEWAY_UPSTREAM_PROFILE=approved-qwen \
./target/release/pc-gateway
```

Device login also supports `copilot` and `kimi`. It creates a new `0600` file and refuses to overwrite one. For reauthorization, use a new path and update the service configuration. HTTP channels accept only their supported HTTPS endpoints and do not automatically replay model requests after errors or uncertain delivery.

Before sending a model request, run [`pc-gateway subscription-status`](https://github.com/oceanbase/powercontext/blob/master/gateway/SUBSCRIPTIONS.md#check-local-credentials) as the service user with the same working directory and channel settings. The command checks each subscription locally without contacting the provider or refreshing tokens. For `missing`, complete login or check the path. For `unreadable`, check file permissions, format and login. Rerun after the file appears at the configured path. The Gateway needs no restart. `available` only confirms local checks. Provider access, quota and model entitlement remain unverified. Claude reports `cli_managed`. The `model_ready` field in `/healthz` tracks route readiness independently.

Gemini disables Gateway context injection. Claude CLI accepts fresh text-only turns and requires a confirmed non-enforcing Core deployment. Codex can be withheld when Core requires an output token cap its endpoint cannot enforce. See [Gateway OAuth subscriptions](https://github.com/oceanbase/powercontext/blob/master/gateway/SUBSCRIPTIONS.md) for credentials, routes and Core profile settings.

A single Gateway process can also serve several API-key providers and subscription channels. Set `PC_GATEWAY_CHANNELS` to a JSON array or `PC_GATEWAY_CHANNELS_FILE` to a JSON file. Each entry has an `id`, an optional `profile`, endpoints, server-side credentials, an optional `adapter` (`api_key` by default, or a subscription name) and an optional `models` list or alias map. Select a channel with `X-PowerContext-Channel: <id>` or a `channel/model` model ID; without explicit selection, a uniquely mapped alias applies, then `PC_GATEWAY_DEFAULT_CHANNEL`. Overlapping model names return `ambiguous_model` instead of choosing an account; the same applies when a literal slash alias and a channel-qualified model disagree. Select the intended channel with the header. Conversation identities are scoped to named channels, so use the same channel for related requests. The selected channel supplies its endpoint, model translation, adapter, credentials and Core profile to both checks and the upstream send. The legacy `PC_GATEWAY_SUBSCRIPTION` layout remains a one-channel configuration. Named channels never query the legacy upstream for model discovery. See [multiple channels](https://github.com/oceanbase/powercontext/blob/master/gateway/SUBSCRIPTIONS.md#multiple-channels) for the document schema and precedence.

For a single subscription, set `PC_GATEWAY_SUBSCRIPTION_MODELS` to a JSON list of IDs or a client alias map. For example, use `["kimi-for-coding"]` or `{"coding":"kimi-for-coding"}` if your Kimi account supports that model. For named subscriptions, set each channel's `models` instead. Once routes are ready, `GET /gateway/v1/models` and its aliases list unambiguous subscription IDs. Use the returned ID as `model`. If you selected a channel with `X-PowerContext-Channel`, keep that header on the model request. Discovery reads local configuration without checking account entitlements or spending generation quota. With no configured IDs, the list is empty. Enter a known upstream ID manually in the client's `model` field. See [model discovery](https://github.com/oceanbase/powercontext/blob/master/gateway/SUBSCRIPTIONS.md#model-discovery).

Codex uses an upstream WebSocket by default for eligible independent streaming Responses calls. No client changes
are needed. The Gateway uses an existing thread or session identity, carries provider routing state within a known
task and sends a suffix only after matching the complete history. Managed calls and prefix extraction use HTTP.
If the network rejects an upgrade, the Gateway can use HTTP before sending the model message. Set
`PC_GATEWAY_CODEX_WEBSOCKET=off` to use HTTP directly. Compare `request_body_bytes` and provider-reported
cache reads separately in [Gateway evidence](gateway-evidence.md).

Do not route Core's own generation through automatic Gateway recall or capture without a separate recursion boundary.

### Startup discovery and independent model traffic

The Gateway reads `/v1/capabilities` at startup. When both access control and inference protection are `disabled`, Core includes `powercontext.gateway-independent.v1` in `context_protection.check_versions`. Compatible routes with a local upstream then call the model directly without another switch. Required target binding, access-controlled deployments, other protection settings and older Core releases retain both checks. The `enforcing=false` flag alone cannot enable independent execution.

- **Readiness and recovery.** If initial discovery fails, model requests return 503 while discovery retries in the background. In `/healthz`, `model_ready` indicates model readiness and `last_recall_succeeded` reports the latest recall result or `null` when unknown. Confirmed independent routes do not poll Core and remain usable during an outage. Drain and restart the Gateway alongside changes to policy, identity or upstream configuration. Changing Core alone does not immediately revoke a startup authorization.
- **Memory and caching.** On independent routes, optional recall reads plain context once through `/v1/context/prepare` with `include_reuse=false`. Tool continuations in the same Scope, conversation and user turn reuse the original content or empty result without the five-minute binding deadline. The next user request can recall fresh memory. Codex `session-id` and `prompt_cache_key` preserve upstream cache routing and cannot identify a thread. The provider determines actual cache hits.
- **Transport.** With `stream: true`, the Gateway forwards model output as it arrives using server-sent events (SSE). API-key channels and Kimi, Copilot and Grok subscriptions can stream both Chat Completions and Responses. Qwen subscriptions can stream only Chat Completions, and Codex subscriptions only Responses. Independent requests can continue while making progress. `PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS` sets the HTTP connection and read timeout in seconds (1–86400, default 120). For managed calls it also limits total upstream time within the remaining `PC_GATEWAY_REQUEST_TIMEOUT_SECONDS` deadline. Allow time for checks and delivery. Core's admission validity and correlation windows stay separate authorization constraints: a prepared context whose 300-second correlation window expired is still withheld with `context-refresh-required` (HTTP 409), even when both transport budgets are larger. The gateway shares a budget based on available memory and respects explicit deployment input limits. Oversize input returns 413 and temporary pressure can return 503. A live stream can continue with just terminal and usage tracking when a complete copy would not fit. That turn skips capture. A required SSE-to-JSON conversion without enough space fails with 502 and no retry. Model connections trust valid system roots and bundled public roots. Certificate failures are not retried.
- **Capture.** When enabled, an in-memory queue holds up to 128 pending turns including active writes. It submits batches asynchronously in order per Scope and conversation. After a definitive size rejection the Gateway can look up and cache `/v1/source-limits` to split the turn again. If the write outcome is unknown it retries exactly the same parts, Source IDs and metadata. A full queue can skip turns and a process crash can lose pending writes. A temporary prefix retains the final upstream request and replayable output. The last Source carries the available handle and the Source text excludes injected context. Expired or evicted handles and unfavorable cost estimates use ordinary extraction. Neither capture nor extraction delays delivery.

### Gateway request Scope

Send `X-PowerContext-Scope-ID` on `/gateway/v1/chat/completions` or `/gateway/v1/responses` to select the Scope for recall, both Core checks, and turn capture. Send one Scope ID of 1–256 visible ASCII characters, excluding commas. An invalid or repeated value returns HTTP 400 with `invalid_scope_id`. When the header is absent, the Gateway uses `PC_GATEWAY_DEFAULT_SCOPE` (defaults to `gateway:default`). Clients should send the same Scope on every request in a conversation. The Gateway partitions prepared context replay by Scope and conversation ID.

Use a Gateway with clients trusted to select the Scopes available to its Core credential. Core checks access under that credential according to its configured access mode. A client or a trusted proxy can set the header on each request.

### Gateway context injection

When the gateway connects to the Core over UDS (`PC_GATEWAY_CORE_UDS`, the combined deployment), it injects prepared context by default into Chat and Responses requests that belong to a conversation. It prepares context for a new user message and replays the result while valid during a tool loop.

On managed routes, the Gateway appends two newlines and the prepared block to the last text part of the latest user message. Send the original history on each turn. Chat and Responses requests with a stable content format can preserve the prefix through the user's original text, even when recall changes. Cache hits depend on the provider.

For Responses, use `"content":[{"type":"input_text","text":"…"}]` consistently across turns. When injecting into string content, the Gateway converts it to an `input_text` part. If the client later resends that message as a string in the history, the common JSON prefix ends before the user text.

For recall queries over 8,192 Unicode characters, the Gateway keeps the first 4,096 characters, a newline and the last 4,095 characters. The model still receives the full user text.

On managed routes, concurrent user requests in one Gateway process share a single context preparation when the Scope, conversation identity, history through the last user message, code injection setting and preparation budget (`max_bytes`) match. For example, a large tool definition can leave less room for recall. The Gateway prepares a separate result for a request with a larger recall budget. Each request still has its own Core checks before sending and releasing, and its own model call. If initial preparation fails, waiting requests proceed to the checks without injection and a later request can try again.

A client can shorten or omit `tools` when it sends a tool result. The Gateway uses the tool call ID to find the preparation budget and current result for that branch, including an empty result. It checks the full continuation against its current limits. If the turn has several results and the call ID cannot identify a single one, the Gateway skips replay. Core still enforces required memory.

For managed Chat streams (SSE) without Epoch coordination, the client can submit a tool result as soon as Core permits early delivery and the client receives the tool call. The matching continuation waits within its own deadline for the original request to finish. Other tool calls can proceed. Only a successful release permits replay. If a complete tool call reached the client but release was withheld or interrupted, the Gateway keeps a separate recovery marker with the tool ID fingerprint and budget. A matching full-history continuation can prepare fresh context and must pass both Core checks.

For example, two requests for the same turn and budget can return tool calls A and B. If Core requires a refresh on A, the Gateway discards the rejected block. If the budget stays the same, B can use the refreshed result after its own checks. If B renews the same bytes while A is still running, A’s tool call remains eligible once Core releases it.

If the block expires or Core rejects it, a large tool output from A may leave less room to prepare memory again. If Core releases a response that used this smaller budget and returned tool call C, the Gateway associates C with that result and budget. C can reuse the smaller block while B can still prepare with the original budget. Each continuation must pass the input size limit and both Core checks.

The gateway identifies the conversation from the first of these request headers with a valid value:

| Header | Sent by | Conversation |
| --- | --- | --- |
| `X-PowerContext-Conversation-ID` | a host that integrates with PowerContext | the header value; overrides every other source |
| `x-claude-code-session-id`, with `x-claude-code-agent-id` | Claude Code | the session, separately for each subagent |
| `x-opencode-session-id` | OpenCode | the session; a child session has its own ID |
| `thread-id` (Responses route only) | Codex | the thread; a subagent has its own thread ID |

Headers that a client shares between a parent and its subagents, such as Codex `session-id` and `prompt_cache_key` or OpenCode `x-opencode-session` and `x-session-affinity`, do not identify a conversation. Claude Code speaks the Anthropic Messages API, which the gateway does not serve, so its headers apply only when a proxy in front of the gateway translates its requests to the Chat or Responses route and forwards them.

When none of these headers supplies an ID, the gateway can identify a full-history Chat or Responses request using the route and a hash of the model, leading instructions, and first user message. The opening must contain a user message preceded only by system or developer messages. Responses requests linked through `previous_response_id` or `conversation` need a header for reuse. An inferred ID is local to the gateway process and applies only to preparation replay. Sessions with identical openings can share an inferred ID, so send an explicit conversation header when sessions must be distinct.

A request that carries `X-PowerContext-Turn: internal` is not a conversation turn: the gateway does not infer an ID, prepare, inject or replay context, does not add steering guidance, and does not capture the response as a turn. Managed routes still run the before-send check, and the gateway does not forward the header upstream. Only a single, case-insensitive `internal` is accepted; an empty, repeated or other value is rejected with `400 invalid_turn_header` instead of silently treating the request as a turn.

When Session Epoch coordination is enabled (`PC_GATEWAY_STATE_TOKEN`), use the same conversation ID for ordinary turns and internal requests such as compaction and summaries. Only one request at a time can use the Epoch opened by the trusted Session adapter. If the ID is missing, no Epoch matches, or another request owns the Epoch, the gateway returns `409 epoch_conflict` before contacting the provider. If the supplied session headers yield no valid ID, it returns `400 invalid_epoch_context`.

The gateway caches prepared context and its reuse binding per Epoch handle. Tool calls in the same Epoch can reuse the binding across execution versions. A new Epoch starts with a separate cache even when the history and tool IDs are identical. If Core restarts while the gateway is running, model requests return HTTP 503 with `detail: gateway_restart_required`. Stop the old gateway, confirm it has exited, then start the gateway once Core is ready. Have the Session adapter read the new generation with `GET /process` on the private Epoch API and resolve the Session before continuing. An interrupted send marked `unknown` requires explicit recovery.

When Core explicitly refuses to release a complete provider response, the gateway records `failed`. The Session can accept a new request or transition to another Epoch. If the stream is incomplete, the gateway preserves Core's refusal but records `unknown` and requires explicit recovery. The gateway never automatically resends the refused request. During a temporary Core outage, the running gateway retries ownership cleanup with the original execution identity. Core periodically removes unowned Epochs in batches of up to 100 once both expiry and the last update are at least 24 hours in the past. Retained records, including closed, expired and predecessor rows, count toward default admission bounds of 8 KiB per record, 64 records and 256 KiB per Session, and 16,384 records and 64 MiB overall. When a bound is exceeded, the private `open` and `transition` operations return HTTP 409 with `{"detail":"Gateway epoch conflict"}`. A rejected transition leaves the predecessor active and existing transition results readable.

Without Epoch coordination, the combined deployment default skips injection if no explicit or inferred ID is available and logs `context injection skipped: no conversation identity`. With `PC_GATEWAY_INJECTION=on`, each new user turn with usable text can prepare separately even without an ID. `PC_GATEWAY_INJECTION=off` disables injection and `PC_GATEWAY_INJECTION_RESPONSES=off` disables it for Responses only. Standalone gateways (`PC_GATEWAY_CORE_BASE`) default to injection off. Set `PC_GATEWAY_INJECTION=on` or `PC_GATEWAY_INJECTION=conversations` to enable it. The latter matches the combined default and requires an explicit or inferred conversation ID. If initial preparation fails or returns empty, the Gateway skips injection. Managed requests still require Core checks. A non-user tail without a matching replay identity skips recall. See [Gateway call evidence](gateway-evidence.md#turn-classification).

**Long tool calls.** These renewal and recovery rules depend on the current managed routing contract. Core issues a time-limited reuse binding and must approve each send and each release. [RFC 3392](https://github.com/oceanbase/powercontext/pull/3392) removes the binding and per-call approvals, retaining `before_send` and `before_release` only for content scans. In that design, the first recall result stays fixed until the turn ends. If a tool continuation misses the cache, the Gateway skips recall.

Managed replay lasts up to five minutes or until the Core binding expires, whichever comes first. A tool continuation with full history can renew a previously admitted, nonempty result once it is at least 60 seconds old and has at most 125 seconds left. The fixed 125-second threshold allows for the default 120-second upstream HTTP timeout and five seconds for Core checks. Changing `PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS` does not change this threshold.

- **Before expiry.** The Gateway accepts a new binding only for a byte-identical block. The 512-byte minimum applies only to a new preparation. If the remaining budget falls below that minimum, or renewal fails or returns empty or different content, the Gateway rechecks the original block and binding for the initiating request and each waiter. Each can reuse them only while valid and within its input budget. The original expiry stays in effect, and a later tool step can try again. If the binding expires during generation, Core can still withhold the response and the Gateway returns HTTP 409 `context-refresh-required`.
- **After expiry.** The Gateway can recognize the turn for up to 30 more minutes using the turn key, expiry metadata and a bounded set of tool call ID fingerprints. It prepares again from the last user text, with no expired context, binding or rewritten query. The result can change. Eviction, restart and provider-managed history prevent this recovery.

If preparation fails or returns empty during recovery, Core may still release a new tool call when memory is optional. The Gateway adds a fingerprint of the new tool ID to the recovery marker. The next full-history continuation can try again within the original recovery window.

Without Epoch coordination, concurrent continuations can share preparation. Each request still needs its own Core checks before sending and releasing.

Set `PC_GATEWAY_INJECTION_CODE=on` to include code evidence from the Scope's code index in the prepared context; it is off by default and requires a configured repository for the Scope. When a replayed value no longer passes the check because a cited source changed (for example, the agent edited a cited file), the gateway discards that conversation's replay and prepares once more for the request instead of returning the withhold.

### Check Gateway cache usage

Send two turns through the same Gateway and run the command with the same `PC_GATEWAY_LISTEN` setting (default `127.0.0.1:8787`). It reads `/gateway/metrics` without a model request or API key. Counts cover the process since startup.

```bash
pc-gateway cache
pc-gateway cache --json
```

- **Local replays** (`local.hit_replay`) include empty preparation results. A replay saves a Core lookup and says nothing about how many tokens the provider reused. Failed renewals count toward `local.failed` even when the Gateway reuses a valid block.
- **Provider hits** (`provider.hit_rate`) count positive cache reads among complete main responses with known cache reads. Auxiliary calls are excluded.
- **Cached input** (`provider.token_share`) divides cached tokens by input tokens for responses reporting both. **Usage coverage** (`provider.usage_coverage`) shows what fraction of complete main responses reported both. Missing data or an undefined ratio appears as `unknown` or JSON `null`.

### Gateway recall for follow-up requests

Set `PC_GATEWAY_CONTEXT_DISAMBIGUATION=on` and restart the Gateway to let a model resolve follow-up references before recall. This option defaults to `off` and applies to the Chat and Responses routes using API upstreams. It requires context injection. A new user turn with text and no replay entry adds up to one call to the same upstream and model. Tool continuations, internal requests, replay hits, and requests that reference provider-managed history bypass disambiguation.

The auxiliary request retains the conversation prefix and appends a decision instruction. Its output can select a retrieval query or skip recall. Chat auxiliary requests ask the provider for a JSON object, and the Gateway validates the decision before using it. The main request keeps the user's original wording. On managed routes, both calls receive Core send and release checks. The auxiliary call has up to eight seconds within the parent deadline. If it fails or the decision cannot be parsed, the Gateway uses the original query while the parent request is still active. A handoff with an uncertain outcome is never repeated. Actual cache reuse, latency and cost depend on the provider and the request.

### Gateway instruction

The gateway adds a built-in cost-guidance instruction (S) to every request on the Chat (`/gateway/v1/chat/completions`) and Responses (`/gateway/v1/responses`) routes by default, except requests marked `X-PowerContext-Turn: internal`. The text encourages targeted searches, batched reads, concise edits, and focused validation. `PC_GATEWAY_STEERING=off` disables it; unset or `on` enables it. Other values prevent startup.

`PC_GATEWAY_STEERING_FILE` replaces the built-in text with a custom instruction. When steering is enabled, the gateway reads the file once at startup. It must be UTF-8, non-empty after trimming, at most 4,096 bytes, and free of PowerContext's reserved `BEGIN_POWERCONTEXT_` markers; otherwise the gateway exits at startup instead of running with a different instruction. `PC_GATEWAY_STEERING=off` takes precedence and does not read the file.

On Responses, the text becomes the first content block of the developer message that follows the client's first developer message, which is where Codex places its own `developer_instructions`. Without such a message, the gateway inserts a new developer message after the client's first developer message, or before the first user message when the request has no developer message. On Chat, the gateway appends the guidance to the first system message, or inserts a system message before the first user message. The text is identical on every request, so it stays part of the cached prefix. On managed routes Core checks it as part of the final request like any other request text. It is independent of context injection, capture, and replay.

### Streamed replies

For a background request on `/gateway/v1/responses`, omit `stream` or set it to `false`. Combining `background: true` with `stream: true` returns HTTP 400 before the Gateway contacts the provider. A `queued` or `in_progress` response creates no completed-turn Source.

Independent routes stream as described above. The remaining rules in this section apply to managed routes.

By default the gateway releases a reply only after it is complete and `before_release` has allowed it, so a streaming client receives the whole stream at once when the model has finished.

While Core's protection mode is `disabled`, an allowed `before_send` carries `early_release: true`, and the gateway forwards a streamed Chat Completions reply to the client while it arrives. This applies to a request with `stream: true` on `/gateway/v1/chat/completions` whose provider answers HTTP 200 with `text/event-stream`, on an API-key upstream. The client receives the provider's bytes unchanged. The gateway still buffers the reply, calls `before_release` with the complete body, and captures the turn; these steps run after the client has the reply and no longer delay it. In `shadow`, `advisory` and `enforcing` modes, on a gateway that discovered an enforcing Core at startup, on the Responses route, with an OAuth subscription, and for provider errors or non-streamed replies, the reply is released only when complete. A gateway started against an enforcing Core ignores the permission until it is restarted.

The response body ends when the provider's body ends. A client that disconnects before the provider has finished cancels the call with `request_cancelled`: the provider request is dropped and the turn is not captured. Once the client has been handed the end of the stream (`data: [DONE]`) or the whole provider body, its disconnect no longer cancels the call. The release record and capture then get up to 20 seconds after the connection ends, within the original managed request deadline (`PC_GATEWAY_REQUEST_TIMEOUT_SECONDS`, default 180 seconds) and the shutdown drain limit (`PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS`, default 25 seconds); the model permit stays held until they finish or are stopped. If the provider stops in the middle of a forwarded reply, the gateway ends the client connection abnormally instead of completing the stream, so a partial reply is not mistaken for a complete one.

A forwarded reply that exceeds the response buffer limit is forwarded to its end, but it is not captured and gets no release record; the call record is `withheld` with a `buffer_limit_exceeded` attempt. A release check that fails or a Core that becomes unavailable after the reply was forwarded cannot recall it: the call record shows that outcome together with `early_release`, and the turn is not captured.

### Gateway byte capacity

The Rust gateway discovers `context_protection` once at startup through `/v1/capabilities`. Model routes require the complete `ContextProtectionCapabilities` DTO defined by OpenAPI: `check_versions`, `payload_versions`, `reuse_versions`, `reuse_families`, `enforcing`, and `limits` with `payload_bytes`, `binding_bytes`, `prepared_contexts`, `dependencies`, `send_seconds`, and `correlate_seconds`. Missing or mistyped required fields pause admission even when the input capacity is present. The check/payload versions must include v1, and `limits.payload_bytes` must be a positive integer. A failed query, incompatible version, incomplete DTO, or invalid capacity pauses both model routes with HTTP 503; `/healthz` and configured Core/MCP forwarding remain available. The Gateway retries unsuccessful discovery. After successful discovery, restart to apply configuration changes. The following check limits and absolute deadlines apply to managed routes.

Managed Chat and Responses accept **1 MiB by default** (1,048,576 bytes). To allow larger inputs, edit the existing `POWERCONTEXT_SERVER_INFERENCE_PROTECTION` JSON, keeping its mode, targets and rules. For example, the following command sets a 4 MiB input limit in a shell with that JSON already exported. Apply the change to the Server environment, restart the Server and then restart the Gateway.

```bash
updated=$(printf '%s' "${POWERCONTEXT_SERVER_INFERENCE_PROTECTION:?}" | jq -ce '.max_payload_bytes = 4194304') &&
  export POWERCONTEXT_SERVER_INFERENCE_PROTECTION="$updated"
```

The effective limit is the smallest of Core's `limits.payload_bytes`, `PC_GATEWAY_MAX_BODY_BYTES` (default 16 MiB) and 8 MiB. Setting the Gateway value to zero disables model input with HTTP 503 `input_capacity_disabled`. Upgrade both components to use more than 1 MiB. Size the **entire UTF-8 JSON**, including history, tool results and the Base64 representation of inline images. A 3 MiB image alone encodes to 4 MiB before the JSON wrapper. The enforcing text-and-tools profile still withholds unsupported image content. Provider limits still apply.

Raising `max_payload_bytes` leaves the model window unchanged. In `enforcing` mode, Core budgets at least one token per request byte, plus `protocol_token_reserve` and the requested output limit. A 1.5 MiB text request still returns HTTP 400 `context_window_exceeded` with `context_window_tokens` set to 1,000,000, even with an 8 MiB input limit.

- **Ingress.** The Gateway checks Content-Length and bytes read from chunked bodies. Oversized inputs return HTTP 413. At startup the Gateway sends `X-PowerContext-Check-Limits: 1` to `/v1/capabilities`. A supporting Server also advertises `limits.check_request_bytes` from `http.max_request_body_bytes` (default 16 MiB). The full `before_send` request must fit this separate limit, including bindings and the second layer of JSON escaping.
- **Recall.** The Gateway reserves space for the rendered client request and steering instructions, caps preparation at 8,192 bytes and skips new preparation if fewer than 512 bytes remain after the separator. It rechecks the actual rendered body and check envelope after injection or replay. If a block does not fit, the Gateway submits the intact original without that block for fresh Core admission. A window refusal only allows this when Core explicitly returns `context_window_exceeded` with `optional-context-does-not-fit`. Required context stays mandatory. No client text, image or tool output is shortened. If the original still exceeds either byte limit, HTTP 403 `request_payload_too_large` precedes any model send.
- **Memory.** Each process sets its budget to one third of available memory at discovery, accounting for visible cgroup limits. Managed inputs are charged 16 times their byte length plus JSON structure overhead, with incremental reservations for chunked input. This budget is shared with prefix and capture work. A request too large for the pool returns HTTP 413 `request_body_too_large`. Temporary exhaustion returns HTTP 503 `capacity_busy`.

Provider response buffering defaults to at most 1 MiB for both fixed-length and chunked/SSE responses. The transport's explicit buffer limit can reduce this ceiling. Input `payload_bytes` does **not** declare an output allowance. Core's response configuration, content checks and the JSON/RPC envelope impose their own limits, so even a body below 1 MiB may be refused. The UDS client's 8 MiB RPC-response parser ceiling is a separate direction and is not model-body capacity.

A response buffer overflow discards the response and returns HTTP 400 with `response_buffer_limit_exceeded`. No provider content is released and the call is not retried; a reply that is already being forwarded under [early release](#streamed-replies) is the exception. The execution observation retains `PossiblySent` and a `Withheld` terminal: the provider may already have charged for the call. This is not proof of a complete response or of zero cost. This observation is process-local; this stage does not export a readable call record with attempts and terminal/sending facts. The G5-A requirement to expose possible billing in call evidence remains pending integration and an exported-record regression with [#2506](https://github.com/oceanbase/powercontext/pull/2506). Smaller, completely received responses still pass `before_release` before release.

Transparent Core/MCP forwarding retains the deployment body limit rather than consuming the model input allowance. `PC_GATEWAY_MAX_CONCURRENT` (default 64) applies independently to model calls and fallback calls, so an active fallback SSE connection cannot exhaust the model semaphore. The combined ceiling is therefore up to twice the configured value, excluding exempt health probes; this setting is not a process-wide concurrency ceiling. Model permits stay with the actual HTTP/1 connection owner through local response delivery and the end of related request work, including writes still buffered after body EOF/drop. Model responses declare `Connection: close`; normal connection completion establishes local completion, without proving client receipt. On managed routes an absolute monotonic request deadline (`PC_GATEWAY_REQUEST_TIMEOUT_SECONDS`, default `180` seconds, integer in `1..=86400`) covers intake, execution, and local delivery. Expiration ends the connection without an extra delivery/cleanup window; a response may be truncated and error JSON is best effort. Framework-observed disconnects stop local work with `request_cancelled`, except after a forwarded reply is complete (see [Streamed replies](#streamed-replies)); unobserved network loss is bounded by the deadline. A delivery interruption preserves completed execution and model-send facts, including `ReleaseAuthorized` and `ResponseReceived`. Cancellation does not prove provider rollback or safe resend. The process-local `ExecutionSnapshot::local_delivery` reports model content delivery as `NotStarted`, `InProgress`, `Completed`, or `Interrupted(reason)`; rejection and lifecycle-error responses do not start model content delivery. It is independent of the execution terminal and does not retain response bytes or permits. Fallback permits remain attached to their response body until drop. Fallback retains authentication, keep-alive and streaming behavior without the model deadline or forced connection closure. Provider sends and HTTP Core RPCs use fresh HTTP/1 connections with idle pooling disabled; the UDS Core client retains its bounded idle pool. Gateway shutdown allows up to `PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS` (default `25` seconds, integer in `1..=86400`) to drain and bounds process exit to `PC_GATEWAY_SHUTDOWN_EXIT_SECONDS` (default `30` seconds, integer in `1..=86400`, strictly greater than `PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS`) from the first shutdown signal. Invalid or non-UTF-8 timeout values prevent startup with exit code 2. `/healthz` is exempt from both semaphores. A fallback request with a known oversized Content-Length returns 413 before forwarding. Unknown-length overflow produces a body error: a prefix may already have reached Core, and the proxy returns 502 if forwarding fails. It is not successful truncation, and the gateway does not buffer an entire MCP stream to force a uniform error status.

These are per-body and per-class concurrency limits. They do not measure retained bytes or establish a process RSS ceiling. Process-wide retained-byte accounting and output-capacity discovery belong to the remaining [G5-B work in #2464](https://github.com/oceanbase/powercontext/issues/2464).

### Memory extraction over the cached prefix

When the gateway runs on the same host as the Server, Atomic Memory extraction for a captured turn can reuse the
provider's prompt cache for the agent's conversation instead of sending the transcript again. The gateway enables prefix extraction by default for supported upstreams; `PC_GATEWAY_PREFIX_EXTRACTION=off` disables it, and `on` explicitly enables it. Other values prevent startup. With an OAuth subscription, only `codex` supports it, and only when the Server is confirmed as non-enforcing: the extraction request goes out with the subscription's credentials like the agent's own requests, counts against that account's usage limits, and cannot carry an output limit, which that endpoint rejects. Traffic of the other subscriptions uses normal extraction. Capture and the Server callback must also be configured:

- **Gateway:** Enable capture with `PC_GATEWAY_SEDIMENT=on`; capture remains off by default. The gateway keeps
  the exact request it sent and the terminal response output in
  memory, for at most 30 minutes, at most 64 turns and at most 64 MiB in total; the oldest are dropped first, and a
  turn dropped before extraction goes through normal extraction. It records an opaque handle in the captured Source's metadata,
  with the input and output token counts of that final response. Chat prefix extraction requires a conversation ID and a single completed text reply.
  It also supports a fully reconstructed independent stream ending in `stop`.
  The request and response never enter the Source, evidence, or logs. The captured Source records the turn in full
  (projection `gateway-turn-text.v2`): no field is truncated and no step is omitted, and every argument field of a tool
  call, tool outputs and errors, other messages, and unrecognized items are included. Only the provider's encrypted
  reasoning, IDs, and other transport metadata are left out, and binary data becomes a placeholder with its size.
  Injected memory blocks are not in the Source. A Source holds at most 50,000 tokens by Core's character estimate, or
  the Server's effective Atomic Memory input limit (`POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_INPUT_TOKENS_LIMIT`,
  default 64,000) when that is lower. The gateway reads the limit from the Server at startup; restart the gateway
  after changing it.
  That limit covers the whole extraction input, which also holds the instructions and the Source metadata. When it is
  set near or below 50,000, a Source close to the limit exceeds it together with them, and Atomic Memory processing
  of that Source fails on every attempt.
  A larger turn is captured as consecutive Sources that end at step boundaries. Their metadata `turn` names the turn
  and the part, and the handle is on the last part. The gateway writes every part of a turn to the Server in one batch
  request (`POST /v1/sources/content/batch`): the Server stores all of them or none, and rejects the whole batch when
  the turn is already stored with different content, keeping the first record. The first part always has the turn's
  own Source ID, so this holds when a retried turn splits into a different number of parts. Capture therefore requires a Server
  that offers batch capture. When the Server's capabilities do not report
  `context_protection.limits.capture_batch_sources`, the gateway logs an error at startup and does not capture turns;
  other requests are unaffected. A turn with more parts than that limit is not captured either.
- **Server:** `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL` set to the gateway's listen address, and
  `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_HEADERS` set to `{"Authorization": "Bearer <PC_GATEWAY_API_KEY>"}`
  when the gateway requires a key. A generation model is still required, because normal extraction is the fallback.

With `POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL` configured, the Server defaults Atomic Memory processing to `one_pass` unless a mode was explicitly supplied. Set `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PROCESSING_MODE=per_candidate` to retain per-candidate extraction, or `one_pass` to select one-pass explicitly. A Server without the callback URL and direct SDK configurations keep their existing `per_candidate` default. The gateway cannot discover or configure this URL for a separately started Server.

Cached input is not free: the provider still bills it at a reduced rate. When a processing window holds exactly one
such turn, the Server first estimates both requests. The prefixed request costs Core's instruction plus the final
response's output tokens at the full rate, plus the cached input tokens multiplied by
`POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_CACHED_INPUT_RATIO` (default `0.1`). Normal extraction costs its
instructions plus the Source evidence. The window must hold exactly one whole turn: one Source, or every part of one
turn in order. A turn whose parts do not fit one extraction input together is therefore extracted part by part through
normal extraction: the first attempt on such a window exceeds the input budget, so `/v1/memory/flush` returns an error
and the window shrinks, and later attempts process the parts one at a time; automatic processing retries after its
backoff. The Server uses the prefix only when that estimate is lower. This usually
holds for turns with substantial tool output, and stops holding as a long conversation's prefix grows. It then sends its extraction instruction, the output schema,
and the Source's provenance to `POST /gateway/v1/extract`. The gateway appends them as one user message after the
kept request and response, disables tool selection for the extraction, and sends it to the agent's own target and account.
The request preserves cache-related fields such as tools, `prompt_cache_key`, reasoning settings, and response format.
On managed routes the request passes the Server's normal `before_send` and `before_release` checks. The prefix holds the
memory blocks the gateway injected; the extraction instruction states that content between `BEGIN_POWERCONTEXT_*` and
`END_POWERCONTEXT_*` markers is not evidence for the turn. An enforcing Server withholds a
request that replays the provider's encrypted reasoning, so with Codex and similar clients extraction then falls back
to normal extraction. It is not injected and is not captured. The Server validates the reply with the same schema
and rules as normal extraction. The Server waits for this request as long as for normal extraction,
`POWERCONTEXT_SERVER_INFERENCE_GENERATION_TIMEOUT_SECONDS` (default 30 seconds), and the gateway applies its
managed request deadline (`PC_GATEWAY_REQUEST_TIMEOUT_SECONDS`, default 180 seconds) from the start of request intake. After a timeout the Server falls back to normal extraction,
and the provider may still bill the prefixed request that was already sent.

Any other case falls back to normal extraction: a window that is not exactly one whole turn or has no handle, a prefix that is not
estimated to cost less or whose size is unknown, an expired or unknown
handle, a target mismatch, a withheld or blocked check, a provider or gateway error, or a reply that fails validation.
Each attempt is logged as `atomic_memory.prefixed_extraction`; see
[Logs, metrics, and tracing](observability.md#operational-fields-and-correlation). Model usage, including cached input
tokens, is reported like any other generation.

With `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PROCESSING_MODE=one_pass`, the whole one-pass conversation of such a
window runs after the prefix. The first request carries the one-pass instructions and the Source's provenance. Each
later step sends the same instruction again with a `continuation`: the model's earlier replies and the Server's later
messages, in order, which the gateway appends after the instruction. Every step therefore repeats the prefix and the
earlier steps unchanged, which lets the provider read them from its prompt cache; whether a step is read from the
cache, and its token usage, are decided by the provider and shown in the usage it reports. The conversation runs on
the agent's target and account, not on the Server's generation model: the existing memories that the later steps
compare, and the texts they write, are sent to that target. The one-pass instructions arrive as a user message after
the agent's conversation instead of as system instructions; the Server checks each reply as it does in a normal
one-pass conversation. The estimate compares the first two steps, which every window has: twice the cached input
tokens at the cached rate plus the instruction and the final response's output tokens, against the same two steps
with the Server sending the Source evidence itself. Because the prefix is read at every step, the prefix that still
pays off is about half as long as for prefixed extraction. When any step cannot complete, or a reply still fails
validation after the corrections the request limit allows, nothing of that conversation is kept and the window starts
again as a normal one-pass conversation. A re-check reply that still revises a memory holding several published
identities is handled as in a normal one-pass conversation instead: the created memories it lists are kept unchanged
and the window does not start again. A gateway that does not accept `continuation` rejects the second step, so
such a window pays for one extra first step; upgrade the gateway together with the Server.

## Run with Docker

The image includes `pylibseekdb==1.4.0.post2` and defaults to embedded seekdb. The dependency is pinned to this exact version, so rebuilding the image does not automatically pick up a newer seekdb release. This default applies to Docker; a regular Python installation still defaults to SQLite.

Build the image from the repository root:

```bash
POWERCONTEXT_VERSION=$(uvx --from hatchling --with hatch-vcs hatchling version)
docker build \
  --file docker/Dockerfile \
  --build-arg "POWERCONTEXT_VERSION=${POWERCONTEXT_VERSION}" \
  --tag powercontext-server:local \
  .
```

Run it with a named volume and publish the port only on the host loopback interface:

```bash
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --volume powercontext-data:/data \
  powercontext-server:local
```

The image listens on `0.0.0.0:8000` inside the container, so the host-side address in `--publish` is important. With the image's default `POWERCONTEXT_HOME=/data`, embedded seekdb stores its data in `/data/seekdb`. The named volume persists the database and scheduler state after the container stops or is replaced.

### Use a bind mount or a fixed mount path

The image runs as UID/GID `10001:10001`. Docker initializes a fresh named volume at `/data` from the image's
directory. A bind mount exposes an existing host directory with its own permissions. On a Linux host, prepare a
dedicated directory for the container user. On platforms with user namespace remapping, grant access to the
corresponding mapped IDs.

```bash
sudo install -d -m 0750 -o 10001 -g 10001 /srv/powercontext-state
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --mount type=bind,source=/srv/powercontext-state,target=/state \
  --env POWERCONTEXT_HOME=/state \
  powercontext-server:local
```

If your platform mounts a persistent volume at a fixed path, set `POWERCONTEXT_HOME` to that writable path.
The default seekdb location is `$POWERCONTEXT_HOME/seekdb`. If you already set
`POWERCONTEXT_SERVER_DATABASE_PATH`, keep it pointed at the existing database through its mounted path.
Moving a mount or changing the database path does not migrate the stored data.

A permission error for `seekdb.pc-migration.lock` points to the parent of the configured seekdb path.
A permission error for `cursor-signing.key.lock` points to the PowerContext state directory. The container
user needs write access to both directories.

### Keep an existing SQLite database

When upgrading a deployment that uses SQLite, explicitly set `POWERCONTEXT_SERVER_DATABASE_KIND=sqlite` and reuse its data volume and any existing `POWERCONTEXT_SERVER_DATABASE_URL` override:

```bash
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --volume powercontext-data:/data \
  --env POWERCONTEXT_SERVER_DATABASE_KIND=sqlite \
  powercontext-server:local
```

Without a URL override, this uses `/data/powercontext.db`. Selecting seekdb opens a separate database and does not migrate existing SQLite records. To use embedded seekdb, remove any `POWERCONTEXT_SERVER_DATABASE_URL` setting; SQLAlchemy URLs are not valid for this backend. See [database setup](../get-started/install-and-run.md) for other backend settings.

## Enable authentication

Load a strong token from your secret manager into the Server process environment:

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN"
powercontext server run
```

For Docker, pass the already-loaded variables without putting the token value in the command:

```bash
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --volume powercontext-data:/data \
  --env POWERCONTEXT_SERVER_ACCESS_MODE=enforced \
  --env POWERCONTEXT_SERVER_AUTH_TOKEN \
  powercontext-server:local
```

Clients then send `Authorization: Bearer <token>`. The liveness and readiness endpoints remain public so an orchestrator can probe them. API, MCP, metrics, and `/openapi.json` require authentication. The `/docs` shell remains public, but requests made from the interactive reference require authentication.

Personal or demonstration deployments can additionally set `POWERCONTEXT_SERVER_DASHBOARD_ENABLED=true` to expose `/dashboard/home` on the same port. With `ACCESS_MODE=enforced`, it requires the static Bearer configuration above; startup fails clearly without a token. Local deployments using `ACCESS_MODE=disabled` can open Dashboard without sign-in. When authentication is enabled, browser sign-in uses the Server token, not a model API key. Credentials are stored in an HttpOnly, SameSite=Strict Cookie restricted to `/dashboard`, for up to eight hours. HTTPS sets Secure. Reverse proxies must preserve the external scheme and host for the sign-in same-origin check.

All holders of the static token share one administrator identity. The Dashboard does not support multi-user RBAC or provide accounts, SSO, invitations, or grant management. Deployments injecting an Authentication Provider or AccessControlService must disable the Dashboard; an incompatible enabled configuration is rejected at startup. Disabling it does not affect team API or MCP access. For personal setup, see [Install and run](../get-started/install-and-run.md).

A shared static token does not enforce human review or prevent an Agent from approving its own Candidate. For separate submission and approval, use distinct authenticated Principals and grant review permission only to the reviewer. See [Separate Agent submission from review](../workflows/review-candidates.md#separate-agent-submission-from-review).

### Migrate data written before enforcement

Data accepted while `ACCESS_MODE=disabled` has no Artifact owner and no Candidate owner attestation. After switching to `enforced`, that data stays readable, but modifying it returns `403` and approving its pending Candidates returns `503 artifact_owner_pending`, while data created under enforcement keeps working. The Server never derives ownership, so an administrator migrates the missing attribution explicitly:

1. Back up the database. The offline command below works while the Server is stopped, before or after the switch:
2. Inventory the affected data with `powercontext server access-ownership-migrate --action plan`. The same command also runs before the switch, while `ACCESS_MODE=disabled`. Add `--background-principal service:BACKGROUND_ID` with the future `ACCESS_BACKGROUND_PRINCIPAL_ID` to check every selected Scope for `scope.contribute` and existing Profile write permission. These checks still run after all ownership gaps have been filled. HTTP planning accepts `background_principal` when an Access store is available; otherwise it returns `503 relationship_management_unavailable`. Use the offline command for this check before enabling enforcement. For a configured single-token deployment, the check includes the worker's static Scope preset without creating bindings. An existing Profile still requires its own Artifact write permission.
3. Backfill with an explicitly named owning Principal. For a single-user static-token deployment, use the `server-token` service Principal:

   ```bash
   powercontext server access-ownership-migrate \
     --action apply --owner service:server-token --maintenance-confirmed
   ```

   `apply` requires `--maintenance-confirmed` after stopping every Server process. Pass `--scope-id` to migrate Scopes incrementally on large deployments. Every item is one idempotent write, so interrupted or repeated runs refill only still-missing items. Existing owners and Candidate attestations are preserved and reported as conflicts, never overwritten. Run `apply` again with another `--owner` when different identities must own different Scopes; multi-user deployments keep this identity boundary explicit.

   The inventory includes merged and retired Artifact identities so supported restoration remains authorized. It also includes committed Handoffs and each published Handoff copy under its recorded identity. Offline `apply`, HTTP `apply`, and the HTTP preview report `owner-recovery-pending` or `owner-recovery-delivered_relation_missing` when durable recovery evidence already records an identity. They preserve that evidence and do not replace its owner. Candidate recovery checks cover the families accepted by migration, including Prompt Candidates, independently of which families require standalone Artifact ownership. Complete pending ownership delivery through the [ownership recovery procedure](../workflows/scopes-and-access.md#recover-external-ownership-writes). With an external Access store, migration retains durable ownership delivery work if its audit write fails. Repeating the same HTTP `apply` completes that original audit before reporting success, even if the owner relation already exists. A preview does not replay pending work.

   Without a stopped-deployment window, the same flow is available over HTTP on a running Server: `POST /v1/access/ownership/apply` with `{"owner": {"type": "service", "id": "server-token"}, "dry_run": true}` previews first; in enforced mode both HTTP operations require `server.admin`, and `apply` reports `503 ownership_migration_unavailable` while `ACCESS_MODE=disabled`.
4. Verify: modify a previously immutable Artifact, approve a previously blocked Candidate, and confirm `plan` now reports no ownership gaps. Include the background Principal in the plan and check that `background` is empty. Identities without the required Artifact write or Candidate review authority still receive `403`.

## Check the deployment

Use liveness to determine whether the process can answer HTTP requests:

```bash
curl --fail http://127.0.0.1:8000/health/live
```

Use readiness before sending application traffic:

```bash
curl --fail http://127.0.0.1:8000/health/ready
```

Point the Kubernetes readiness probe or load balancer at `GET /health/ready` on each `api` or `all` instance.
HTTP 200 keeps the instance in rotation. A failed optional inference check or a degraded local Artifact Processing
Supervisor yields `200 / degraded` when the required checks pass. HTTP 503 (`not_ready`) takes the instance out of
rotation when the Runtime, database, or an enabled authentication or access provider is unavailable.

Monitor background processing separately on each `all` or `background` instance using the
[Supervisor metric](observability.md#processing-metrics). For a deployment check that requires all configured
capabilities to be healthy, test the response status explicitly:

```bash
curl --fail --silent --show-error http://127.0.0.1:8000/health/ready \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); print(data["status"]); sys.exit(data["status"] != "ready")'
```

After enabling authentication, verify a protected endpoint as well:

```bash
curl --fail \
  --header "Authorization: Bearer ${POWERCONTEXT_DEPLOYMENT_TOKEN}" \
  http://127.0.0.1:8000/v1/capabilities
```

See [HTTP API](../develop/http-api.md) for request examples and [Configuration](configuration.md) for all Server settings.

## Protect and back up data

- Back up the directory selected by `POWERCONTEXT_HOME`, or the Docker volume mounted at `/data`.
- Stop writes or stop the Server while taking a filesystem-level SQLite backup.
- Stop the Server before taking a filesystem-level backup of embedded seekdb, including the default Docker deployment.
- Keep database backups and bearer tokens out of the repository.
- Test restoration before relying on a backup procedure.
