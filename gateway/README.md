# PowerContext Rust Gateway

The optional Rust Gateway adds PowerContext recall and conversation capture to OpenAI-compatible model traffic. Core authorizes local execution at startup or checks each send and release. See [RFC 2199](../docs/en/rfcs/2199-powercontext-gateway.md) for the design.

The Gateway is a stable optional component in PowerContext 1.6.0. Its opt-in prefix extraction can reduce uncached input cost for memory generation by reusing the Agent conversation cache. Actual savings depend on provider cache hits and the size of the retained prefix; see the [release notes](../release/notes/powercontext-v1.6.0.md) for configuration and compatibility.

## Model traffic

The Gateway serves `/gateway/v1/chat/completions` and `/gateway/v1/responses`. At startup it reads `/v1/capabilities`. With both Core access control and inference protection disabled, Core advertises `powercontext.gateway-independent.v1` in `context_protection.check_versions`. A compatible Gateway with a local upstream then forwards model traffic directly. A false `enforcing` flag alone is insufficient. Required target binding, protected deployments and older Core versions keep the two-phase contract.

`GET /gateway/v1/models`, `/v1/models` and `/models` provide the same OpenAI-compatible model list. All three require the Gateway API key when configured. For a single API-key upstream with an explicit Chat or Responses URL and compatible target binding, the Gateway proxies the provider's `/models` using its credential and preserves the status, body and Content-Type. For subscriptions, set `PC_GATEWAY_SUBSCRIPTION_MODELS` or a named subscription channel's `models` to [advertise configured IDs](SUBSCRIPTIONS.md#model-discovery). Without a proxy or a routable configured list, the Gateway returns `{"object":"list","data":[]}`.

On an independent route there are no per-request check calls or periodic probes. Optional recall uses a turn-local snapshot from `prepare` with `include_reuse=false`. Concurrent requests for the same turn share preparation. When concurrent requests return distinct tool calls, their continuations share that snapshot even if they arrive one at a time. A tool result followed by a standalone host reminder still belongs to that tool call. The next question can recall fresh memory as soon as all branches finish, even if a consumed parent stream is still open. Tool continuations reuse the same injection and guidance while they fit the rendered input limit. If guidance has to be omitted, guidance and memory stay out of subsequent requests until the last branch finishes, even if the client shortens earlier tool results.

On independent routes with `stream: true`, the Gateway forwards model output as it arrives using server-sent events (SSE). API-key channels and Kimi, Copilot and Grok subscriptions can stream both Chat Completions and Responses. Qwen subscriptions can stream only Chat Completions, and Codex subscriptions only Responses.

The Gateway collects the final output for optional prefix extraction separately from the unmodified conversation saved as a Source. Completed turns queue asynchronously for batch submission in order per Scope and conversation. A live stream reserves its position before delivering the terminal answer, even if the provider keeps the HTTP response open. Only a complete, successful turn can be saved. At most 128 turns can be pending, including active writes. After a definitive size rejection, the Gateway retries transient failures reading the Source character limit with backoff. The turn keeps its queue position while other conversations proceed. The Gateway splits the batch again only after confirming a smaller limit. A connection refusal before handoff leaves that option open. If any attempt could have committed, retries keep the same batch and Source IDs even if a later attempt hits a smaller limit. Queue overflow and a process crash can lose unsaved turns. Missing prefixes fall back to normal extraction.

If startup discovery fails, model requests return 503 while discovery retries. Inspect `/healthz` for `model_ready` and `last_recall_succeeded`. A running independent route stays usable during a Core outage. Drain and restart the Gateway when changing Core policy, identity or upstream configuration. Policy changes do not invalidate existing snapshots immediately.

Requests with uncertain delivery are not automatically resent. On managed routes when Core is unreachable, the default is to pause model traffic. `PC_GATEWAY_DEGRADE=passthrough` allows marked passthrough only in deployments where Core protection permits it.

The default upstream uses the same API format as the client. [Subscription adapters](SUBSCRIPTIONS.md) provide channel-specific conversions. The Gateway does not serve the Anthropic Messages API.

Blocked calls return HTTP 403. Withheld calls return HTTP 400 unless the executor marks them retryable, in which case they return HTTP 409. Currently, only a nonempty reason list containing exclusively `context-refresh-required` is retryable. Admission expiry also returns HTTP 409. A retry after upstream generation may spend provider quota again.
A Core check rejection with HTTP 400 or 422, its error envelope and a request-level reason code returns HTTP 400 with `{"decision":"gate_rejected","code":...,"reason_codes":[...]}` and is not retryable. Authentication failures (401/403), timeouts (408), throttling (429), conflicts (409), capacity rejections (413), a rejected body that stalls past 2 seconds or exceeds 8 KiB (status-only), 5xx, an unreachable Core and a malformed verdict stay on the retryable HTTP 503 `gate_paused` path. A 401/403 carrying Core's envelope still records its status and code in the call's `core_*` fields and emits one log line.

## Observability

Scrape OpenMetrics at `/gateway/metrics` or at `/metrics` in standalone mode. Set `PC_GATEWAY_OTLP=on`
and configure the OTLP/HTTP endpoint to export sampled model-call traces. The reference Compose stack
includes a Gateway scrape job and Grafana dashboard when configured with a Model Gateway target.
See the [reference stack setup](../docs/en/docs/operate/reference-observability-stack.md#observe-an-existing-model-gateway).

## Memory

In a combined UDS deployment, recall injection is enabled by default for requests with a conversation ID. The Gateway prepares context once per new user message and reuses it for tool continuations in that turn. On managed routes, Core verifies the injected text and its binding. Empty or failed preparation leaves the request uninjected.

Use `X-PowerContext-Conversation-ID` to identify a conversation. The Gateway also recognizes client session headers from OpenCode, Codex and translated Claude Code traffic. A host that sends non-conversation model requests, such as a compaction or branch summary, can mark one with `X-PowerContext-Turn: internal`; the gateway then skips preparation, injection, replay, steering and capture for that request while retaining the before-send check on managed routes, and does not forward the header upstream. Only a single, case-insensitive `internal` is accepted; an empty, repeated or other value is rejected with `400 invalid_turn_header`. Without a conversation header, eligible full-history requests get a process-local identity from their opening messages. It groups preparation replay and orders independent captures even when injection is off. Prefix extraction still requires an explicit conversation identity. See [context injection settings](../docs/en/docs/operate/deploy-server.md#gateway-context-injection) for header precedence and fallback behavior. Standalone deployments inject only when `PC_GATEWAY_INJECTION` is set: `on` injects into every eligible request, and `conversations` limits injection to requests with a conversation ID, matching the combined default. `off` disables injection in either deployment. Values are matched exactly; any other value disables injection and logs a warning.

The Gateway classifies each request tail as `user_turn`, `tool_continuation`, `assistant_only` or `empty`, and records it in call evidence and debug logs. Responses items are classified by their own role and type rather than the verbatim carrier. Every kind other than `user_turn` reuses the turn's prepared block when a replay entry exists and otherwise skips preparation and replay. On independent routes, the next turn can prepare fresh context as soon as the client has received the terminal answer and no sibling tool branch remains. It need not wait for the provider to close the HTTP response.

Send `X-PowerContext-Scope-ID` on Chat or Responses requests to select the Scope for recall, both Core checks on managed routes, and capture. Requests without the header use `PC_GATEWAY_DEFAULT_SCOPE`. Core applies its access rules using the Gateway's Core credentials. See [request Scope settings](../docs/en/docs/operate/deploy-server.md#gateway-request-scope).

Set `PC_GATEWAY_SEDIMENT=on` to capture completed user turns as Sources for later extraction. Capture excludes injected context and provider reasoning ciphertext. Tool continuations remain open until the final response. Long turns are split into Sources, and Core stores all parts in one batch. Independent submission uses one stable terminal call identity across retries. On managed routes with a trusted conversation ID, captures share a turn digest and include a digest of the ordered normalized Source parts in their Source IDs. Distinct terminal records are stored independently; identical normalized parts are idempotent even when provider response IDs or usage change. Existing Sources remain unchanged, and a repeated capture under the former turn-only ID creates a new Source. Capture requires a Core that supports batch capture. Capture failure does not prevent response delivery. Blocked and degraded turns are not captured.

For streaming Chat Completions, each requested choice must finish before delivery counts as complete, including when the provider returns JSON. On independent routes, a client can continue a tool call from any requested choice with the same prepared context. If any choice requests a tool, the gateway delivers all choices and leaves the turn open. It captures the completed continuation once, including its tool history. A text alternative from the earlier response is never written as a separate turn.

## Session Epochs

Session Epoch coordination is opt-in and requires an authenticated Core UDS listener and the Gateway API key. Configure `POWERCONTEXT_SERVER_GATEWAY_STATE_TOKEN` on Core and the same value as `PC_GATEWAY_STATE_TOKEN` on Gateway. Core includes the `000` schema resource only while its state token is configured; removing the option does not remove the table from an existing database.

The trusted Session adapter must explicitly open an Epoch before a conversation reaches the model route. It uses the private Core UDS operations under `/_powercontext/private/gateway-epochs`, with both `X-PowerContext-Gateway-State` and the normal Core bearer token. `GET /process` reads the current process generation. The Session adapter calls `open` with its authorized Scope, stable host conversation ID, establishment reference, expiry and compatibility fingerprint; `resolve` is used for later attaches. The model caller's conversation header only locates this association and never creates one. A missing or incompatible association returns HTTP 409 before a provider request. The private routes are not in the public OpenAPI paths, and the Gateway proxy blocks them.

The Gateway binds each call to the resolved Epoch, claims its sole execution owner before prepare, writes `sending` before provider handoff and checks ownership again before release. A definitely-unsent provider failure or an explicit Core refusal to release a complete provider response releases the owner as `failed`. A refusal permits a new Session request or an Epoch transition. The Gateway never resends the model request after a refusal. An uncertain handoff, truncated reply or interrupted delivery becomes `unknown` and requires explicit recovery.

If Core is temporarily unavailable, the running Gateway retries ownership cleanup with backoff using the same Session, Epoch handle, version, owner and process generation. Core checks for expired records every minute and removes at most 100 per transaction. After a full batch it checks again in one second. Each record must be unowned, with both expiry and last update at least 24 hours in the past.

Requests marked `X-PowerContext-Turn: internal`, including compaction and summaries, must carry the Session's conversation identity and acquire the same Epoch as ordinary turns. A missing identity or a busy Epoch returns `409 epoch_conflict` before provider dispatch. If the supplied session headers yield no valid identity, the Gateway returns `400 invalid_epoch_context`.

The in-memory turn cache includes the resolved Epoch handle. Tool continuations and retries can reuse a prepared block and binding across execution versions within that Epoch. Opening a replacement or transitioning to a successor starts a separate cache partition, even for identical history.

**Development-only durable Recall.** The test Server must explicitly mount `install_gateway_session_dev_routes` on its authenticated UDS listener and provision the `gateway-state` bundle. In a disposable test deployment, configure Epoch coordination, enable injection, and set `PC_GATEWAY_DEV_REPLAY_KEY` to a separate random secret of at least 32 bytes. Keep it stable across Gateway restarts. The default Server does not mount these routes. Do not use production data. Pass a separate, stable, randomly generated 32-byte `storage_key` to the Server route installer from a Server-only secret store. Never share this key with Gateway or derive it from a request. The Server encrypts Recall, its Core binding and metadata together using AES-256-GCM with a fresh random nonce. Session identity, Epoch handle, anchor, ordinal, positions and format version are authenticated. Routing fields, positions and ciphertext lengths remain visible. A missing or wrong key, a modified record or a legacy plaintext row cannot fall back to plaintext. Rebuild disposable development storage when adopting encryption or rotating the key. Existing database files and backups may still contain old plaintext.

For managed Chat Completions and Responses with full history, the Gateway authenticates each original user-message prefix with HMAC-SHA256 scoped to the Epoch. It reads the complete snapshot and prepares only a new user anchor. Chat restores exact bytes at the start of the original text location. Responses requires explicit `store: false` and inline history without provider references. It binds instructions and tools into the prefix, converts plain user text to an `input_text` part and appends Recall as a separate `input_text` part at the recorded part index. Original parts retain their order. A new block is written after the rendered size check and before admission. Storage success grants no model permission. Core checks the final payload and its bindings before send and checks the response before release. Replaying Recall never resends a previous model request automatically.

The experiment reads one block per private request plus one terminal page. It accepts up to 16 snapshots per Epoch, including empty results, and 1 MiB of decoded content and bindings in total. Expired bindings, changed anchored history, missing pages, write conflicts and unsupported routes stop the augmented call. Establish a fresh Epoch to change the history boundary or rotate the key. If the rendered body exceeds the managed byte limit, the Gateway can omit the entire new Recall block before committing it. It re-renders with all original items and committed blocks intact. If the reduced request fits, it records an empty result for that turn. Otherwise it stops before writing or sending. A byte limit alone cannot establish a model window overflow.

For managed Chat and Responses, a deterministic Core withhold with the sole reason `context_window_exceeded` returns HTTP 400 with `error.code=context_length_exceeded`, the original decision and reasons, and no invented usage. The host owns summarization and explicit Epoch changes. The Gateway never truncates committed history, initiates a summary request or retries a provider handoff. The Gateway adds `X-PC-Window-Refusal: no-send` only when its own refusal coincides with zero model sends.

**Opt-in development Harness.** Create `powercontext.client.gateway_compaction.CompactionHarness` with an authenticated Core UDS client, the state token, scope, conversation ID, active handle and full prior conversation. Use one writer per session. Call `send(gateway, path, body, headers=...)` with one pending user message, keeping instructions outside the conversation. This supports non-streaming managed text turns and requires `store: false` for Responses. The Harness resubmits once after a confirmed pre-send window refusal and successful handoff. It never retries a provider error. Bounded local extracts can lose details. A trusted local `summarize(history, blocks)` callback can replace them. Recall and conversation excerpts remain untrusted data.

The private UDS snapshot and adoption routes require the same development installer. Core revalidates retained evidence. Snapshot tickets bind the authenticated session, host-supplied history digest, source version, revision and Recall digest for at most five minutes. Missing or expired Recall stops compaction. After the host adopts a smaller assistant summary, the Server checks the ticket and switches Epochs in one conditional transaction. A competing turn invalidates the snapshot. On a lost acknowledgement call `confirm()` to recover the same successor before continuing. By default the Harness holds history and pending confirmation in memory. Tool turns and independent mode are outside this experiment.

**Host restart and Codex handoff (development only).** On a local POSIX filesystem, pass `checkpoint=HarnessCheckpoint(path, key)` at creation. Use a private directory and an independent random 32-byte key per session, kept outside that directory. This rewrites the full encrypted host state with a fresh AES-GCM nonce, file sync, atomic replacement and directory sync at each boundary. It does not protect against rollback of the entire directory or encrypt Codex's own history. Use an isolated Codex home with synthetic data. Never share a checkpoint between writers.

After a crash, call `CompactionHarness.recover(core, state_token=..., scope=..., conversation=..., checkpoint=...)` with the same identity and key. Recovery checks the active Epoch and re-submits pending adoption evidence only. A corrupt checkpoint, uncertain model send or unresolvable handoff stops recovery. Reconcile externally before continuing. Never replay a model request based on a missing response.

For a one-way handoff, configure the Codex app-server Responses provider to use this Gateway, model and explicit `X-PowerContext-Conversation-ID`. Supply an initialized experimental JSON-RPC callable that returns the result object and raises on errors. Pass `stage_thread=functools.partial(stage_codex_summary, rpc)` to the Harness. Compaction starts a fresh idle thread, injects the assistant summary and binds its thread ID to adoption. Only use `host.thread_id` after acknowledgement. A failed handoff may leave an unused staged thread. On app-server restart use `host.resume_codex(rpc)` after recovery.

With this adapter a window refusal returns the original HTTP 400 and leaves the plain-text user input in `host.deferred_user`. The controller can call `host.start_deferred_turn(rpc)` once after adoption. Follow Codex events for completion. Codex owns the subsequent conversation. This path does not modify an existing thread or intercept native automatic compaction.

**Native Codex automatic compaction (opt-in development controller).** For an existing Codex app-server thread, use `CodexAutoCompaction(host, thread_id)` with the authenticated Harness above. The controller supports local text summaries on inline Responses with `store: false`. It requires a dedicated single-thread provider adapter and a trusted app-server connection with `experimentalApi` and `experimentalRawEvents` enabled. No changes are made to a user's global Codex configuration.

1. At app-server startup apply the settings from `codex_compaction_settings(window_tokens=..., reserve_tokens=...)`. Supply the effective window and reserve enough space for next-turn growth, Recall, protocol overhead and output. The default trigger counts total context and leaves the reserve free. Core remains authoritative for admission.
2. Deliver app-server notifications in order to `controller.observe(event)`. In a separate single-writer HTTP handler, call `body, extra = controller.before_request(body)` before every model request. Keep the RPC reader running while the handler waits. Forward the returned body and host-owned headers with the same conversation ID through the managed Gateway. Never accept internal-turn headers or control events from an untrusted client.
3. On a native compaction start the controller reads an authorized snapshot and supplies bounded untrusted historical notes for the internal summary call. Both Core checks still apply. Completion alone does not authorize a new Epoch. The controller checks the raw summary against the wrapped summary in the next request's retained user prefix before adoption. The Server requires exactly one completed execution since the snapshot, unchanged Recall and a valid ticket. It binds the adopted prefix and thread to the receipt.
4. Stop on timeout, conflicting state, unexpected event ordering or unsupported history. Do not resend model calls. Checkpoint recovery can reconcile pending adoption. A crash during summary generation leaves an uncertain send requiring reconciliation. Remote encrypted summaries, custom tool formats and native prefixes exceeding 128 retained entries are unsupported.

For dynamic functions without a journal, deliver each `item/tool/call` to `observe` **before execution**. Dispatch only for the bound thread. The host must still authorize the tool and validate its arguments. The controller pairs raw `function_call` and `function_call_output` events by turn and call ID and checks the arguments and results against the inline continuation or summary request. Compaction can occur immediately after a complete batch. If the same dynamic function and arguments recur after compaction in that turn, stop for reconciliation even with a new call ID. This in-memory check cannot guarantee exactly-once side effects across crashes or changed arguments.

**Optional local tool recovery.** Create `journal = ToolJournal(directory, key)` with a private local POSIX directory and an independent, stable 32-byte key per authenticated host session. All workers for the session must use the same directory and key. After authorizing the tool and validating its arguments, use `result = controller.run_tool(event, journal, execute)` **instead of** `observe(event)` for the dynamic tool RPC. The zero-argument callback must return a JSON tool result with a boolean `success`. Return that result using the current RPC ID. Deliver all other events to `observe` in order.

The journal locks per turn, syncs an encrypted claim before dispatch and syncs the result before returning it. A restarted worker must receive the trusted raw function call and matching RPC again. The same scope, conversation, thread, turn, call ID, namespace, function and arguments recover the saved result across Epoch switches. A changed payload, an identical invocation with a replacement ID in that turn, or an unresolved claim stops execution. Reconcile externally if the process died after claiming the call. No timeout takes ownership of a pending effect.

Each update rewrites one turn's encrypted records. Retain the data and lock files while redelivery is possible. Deleting or rolling them back removes the protection. This opt-in path does not resume the Codex event stream, coordinate separate machines or guarantee exactly-once external effects.

For a standard Responses backend that preserves output limits, set `CodexAutoCompaction(host, thread_id, max_output_tokens=...)` to supply a missing bound on every request. Smaller bounds are preserved and larger bounds are rejected. With enforcing Core, the Codex subscription adapter preserves this field on the managed Responses route. A missing bound still fails before dispatch with `output_limit_required`. Verify support on the selected endpoint. Opaque reasoning and incomplete responses remain withheld.

For optional earlier compaction, pass a `CompactionTrial` with paired observations at a candidate trigger for the same model and workload. Include cold turns and use equal follow-up horizons. Supply `cached_price_bps` relative to regular input (1,000 means 10%) and convert the entire summary call, including output, to regular input-token equivalents in `summary_cost_tokens`. Exclude that call from follow-up totals to avoid double counting. Only positive net savings can advance the trigger. Never delay beyond the reserve. The calculation does not infer a provider price or forecast a longer session from a short trial.

Run `python -m pytest -q tests/e2e/test_gateway_codex_compaction.py` with Codex CLI on PATH for the isolated app-server example. It uses synthetic usage to trigger automatic compaction, a loopback provider, a disposable Codex home and a managed Gateway with enforcing SQLite Core. The fixture supplies an explicit output bound and allows provider-default cache retention for the loopback target.

Run `uv run pytest -q tests/e2e/test_gateway_http1_lifecycle.py -k 'durable or harness_compacts'` to exercise a real Gateway restart with SQLite, Core over UDS and a controlled upstream.

Core rotates the process generation on startup. If Core restarts while the Gateway is running, Core rejects stale state commands with HTTP 412. The Gateway returns HTTP 503 with `decision: gate_paused` and `detail: gateway_restart_required`. Stop the old Gateway, confirm it has exited, then start a new Gateway against the ready Core. The Session adapter can then read the new generation with `GET /process`.

Use `resolve` with the current process generation to retrieve the handle and version of an `unknown` Epoch, even after expiry. The adapter must use that version to explicitly close or invalidate the Epoch before opening a replacement. Resolving an expired Epoch does not allow another model call.

Epoch calls disable early streaming and optional context-disambiguation calls. With Epoch coordination enabled, the Gateway retains no extraction prefixes and returns `404 prefix_extraction_disabled` on `/gateway/v1/extract` even if `PC_GATEWAY_PREFIX_EXTRACTION=on`. Core uses normal extraction instead of making a second model call outside the Session's execution guard.

Core's normal `gateway.invoke` authorization applies to the Session Scope. Scope or deployment changes need a matching Epoch association; changing target protocol, profile or model without a transition returns 409. Without `PC_GATEWAY_STATE_TOKEN`, existing Gateway behavior is unchanged.

When no choice requests a tool, capture uses choice index 0 regardless of wire order and includes visible refusal text and audio transcripts. A final audio expiry timestamp can follow the finish reason. If audio lacks a usable transcript, the Gateway delivers the reply and skips capture for that turn. Replies with audio or refusal text use ordinary extraction from the Source because a text-only assistant message cannot reproduce those fields.

The Gateway recognizes LF, CRLF and CR delimiters when tracking delivery of the final `[DONE]` event. Independent routes preserve the original SSE bytes for both live and buffered Chat clients. A complete provider error event is delivered to the client and never saved as a successful answer. Truncated live streams still signal interruption. Provider counters retain the last complete usage event within the buffer budget on cancellation, buffer exhaustion or connection loss, even when a single network chunk crosses the limit. They also read usage from JSON error events, including named SSE errors. These counts do not imply successful delivery or capture.

For supported Chat and Responses upstreams, prefix extraction is enabled by default. Independent Chat streams need one completely reconstructed assistant text choice with a `stop` finish reason. Set `PC_GATEWAY_PREFIX_EXTRACTION=off` to disable it. With a subscription this applies to `codex` only, on a Core confirmed as non-enforcing; the extraction requests use the subscription account. Traffic of the other subscriptions uses normal extraction. Capture remains opt-in. Core also needs its gateway callback URL and generation model configured. With that URL configured, the Server defaults to `one_pass` unless a processing mode was explicitly supplied; `POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PROCESSING_MODE=per_candidate` retains the previous mode. Both processing modes can reuse an eligible agent prefix when estimated cheaper, with normal extraction as the fallback. See [prefix extraction settings](../docs/en/docs/operate/deploy-server.md#memory-extraction-over-the-cached-prefix).

Set `PC_GATEWAY_CONTEXT_DISAMBIGUATION=on` to enable one auxiliary model call before context preparation on eligible new user turns. It can skip recall or supply a self-contained query from the request history. The option defaults to off and applies to API upstreams on both model routes. See [follow-up recall settings](../docs/en/docs/operate/deploy-server.md#gateway-recall-for-follow-up-requests).

## Steering

Chat and Responses requests include the [built-in cost guidance](crates/pc-gateway-app/src/default_steering.txt) by default, except requests marked `X-PowerContext-Turn: internal`. When a tool result forces the Gateway to omit guidance to fit the request size limit, guidance stays omitted until all branches of that turn finish, even with memory injection off. Set `PC_GATEWAY_STEERING_FILE` to replace the guidance, or `PC_GATEWAY_STEERING=off` to disable steering even when a file is configured. On Chat, the gateway appends guidance to the first system message or inserts a system message before the first user message. Both `PC_GATEWAY_STEERING` and `PC_GATEWAY_PREFIX_EXTRACTION` accept only `on` or `off` when set. See [instruction settings](../docs/en/docs/operate/deploy-server.md#gateway-instruction).

## Run

Download the matching native archive from the [PowerContext Release](https://github.com/oceanbase/powercontext/releases) and verify its SHA256 before installation. Linux (glibc 2.28+) and macOS 15+ archives cover x86_64 and arm64; macOS archives are unsigned and not notarized. Core and provider CLI requirements apply separately from the Gateway's platform baseline. See [Install the Gateway](../docs/en/docs/operate/install-gateway.md) / [安装 Gateway](../docs/zh/docs/operate/install-gateway.md) for commands, Core configuration, compatibility checks and upgrade steps. `pc-gateway --version` reports release version, source commit and target without connecting to Core. Python packages do not include this executable.

If the selected Release has no Gateway archive, build from its source tag. From the repository root:

```bash
cargo build --locked --manifest-path gateway/Cargo.toml --release
```

For a combined deployment, start Core on a private Unix socket and configure an approved upstream profile and an accessible Scope:

```bash
PC_GATEWAY_CORE_UDS=/path/to/core.sock \
PC_GATEWAY_CORE_TOKEN="$POWERCONTEXT_DEPLOYMENT_TOKEN" \
PC_GATEWAY_UPSTREAM_PROFILE=approved-provider \
PC_GATEWAY_DEFAULT_SCOPE=your-scope \
PC_GATEWAY_UPSTREAM_URL_CHAT=https://provider.example/v1/chat/completions \
PC_GATEWAY_UPSTREAM_API_KEY_CHAT="$PROVIDER_API_KEY" \
./gateway/target/release/pc-gateway
```

The Rust process owns the public listener and forwards other routes to Core over UDS. For a standalone Gateway, set `PC_GATEWAY_CORE_BASE` to the Core HTTP URL instead; standalone mode does not reverse-proxy Core routes.

`PC_GATEWAY_API_KEY` authenticates Chat, Responses and model discovery (including its aliases) and is required on a non-loopback listener. Forwarded Core API, MCP and Dashboard requests retain the client's credentials. `PC_GATEWAY_CORE_TOKEN` authenticates Gateway-initiated Core calls. See [deployment authentication](../docs/en/docs/operate/deploy-server.md#gateway-authentication-boundaries) before exposing the service.

Request size, response buffering and concurrency have separate limits. Independent routes share a memory budget across requests, responses and background work. They respect an explicit deployment input limit. Managed input remains bounded by the Core and parser ceilings. See [byte capacity](../docs/en/docs/operate/deploy-server.md#gateway-byte-capacity) for limits and failure statuses. Operational JSONL omits request and response bodies; its configuration is in [Gateway evidence](../docs/en/docs/operate/gateway-evidence.md).

## Target binding and compatibility

Default `PC_GATEWAY_TARGET_BINDING=compatible` preserves existing URL/profile configuration and permitted memory-free degradation, with a startup warning that sends are not Core-bound. Core upgrades never automatically migrate the mode. Opt in with `PC_GATEWAY_TARGET_BINDING=required`: startup requires target capability and an enforced service identity; every send and retry needs Core's endpoint and matching protocol, with no local URL fallback or degraded sends. Configure separate Chat/Responses profiles when their protocols differ. Claude CLI supports only compatible, non-enforcing deployments.

Model HTTP traffic retains environment proxy support; `PC_GATEWAY_UPSTREAM_PROXY=direct` disables it, or a proxy URL names a trusted hop. Proxy configuration and unauthenticated loopback model access produce fixed startup warnings without exposing configuration values. Explicitly empty API keys and invalid binding/proxy settings fail before listening. These are operational warnings, not per-call binding evidence. See [optional target binding](../docs/en/docs/operate/install-gateway.md#optional-core-target-binding) for role requirements, migration and proxy trust limits.

Named channels can optionally [configure an output-token ceiling per upstream model](SUBSCRIPTIONS.md#multiple-channels). Requests asking for more than the ceiling receive HTTP 400 before forwarding; requests within the ceiling keep the existing Core and provider behavior.

## OAuth subscriptions

`PC_GATEWAY_SUBSCRIPTION` selects `codex`, `copilot`, `grok`, `qwen`, `kimi`, `gemini` or `claude`. HTTP channels require an explicit credential path in `PC_GATEWAY_SUBSCRIPTION_CREDENTIALS`. Copilot, Qwen and Kimi also support `pc-gateway login <provider> <new-file>`. To serve several API-key providers and subscription channels from one process, configure `PC_GATEWAY_CHANNELS` or `PC_GATEWAY_CHANNELS_FILE`, select a channel with `X-PowerContext-Channel` or a `channel/model` ID, and set `PC_GATEWAY_DEFAULT_CHANNEL` for unlisted models.

Run [`pc-gateway subscription-status`](SUBSCRIPTIONS.md#check-local-credentials) as the service user with the same channel settings to check local credentials before sending a request. The `model_ready` field in `/healthz` reports route readiness and can remain true while a channel awaits login.

See [OAuth subscriptions](SUBSCRIPTIONS.md) for login steps, credential renewal, supported routes and protection limits. Gemini disables context injection. Claude CLI requires a confirmed non-enforcing Core deployment. With enforcing Core, Codex requires an explicit `max_output_tokens` and an endpoint that accepts it.

Streaming Responses on an independent Codex subscription can reuse an upstream WebSocket. Clients keep
sending ordinary HTTP requests with full history. Only a matching continuation on a live socket sends a
suffix upstream. The full rendered prefix remains available to memory extraction. Set
`PC_GATEWAY_CODEX_WEBSOCKET=off` to use HTTP upstream. See [Codex continuation](SUBSCRIPTIONS.md#codex-continuation)
for identity, recovery and accounting.

## Layout

| Crate | Responsibility |
| --- | --- |
| `pc-gateway-app` | Listener, ingress, reverse proxy and middleware |
| `pc-gateway-core` | Execution and Core check, prepare, capture and capability calls |
| `pc-gateway-auth` | Provider authentication and credential storage |
| `pc-gateway-types` | Core contract DTOs |
| `pc-gateway-protocol` | Request rendering, provider conversions and SSE framing |
| `pc-gateway-transport` | HTTP and CLI execution, buffering and bounded retry |
| `pc-gateway-evidence` | Call, attempt, usage and delivery records |
| `pc-gateway-embedded` | Placeholder for an embedded executor |

## Tests

Run controlled tests from the repository root:

```bash
cargo test --locked --manifest-path gateway/Cargo.toml --workspace -- --skip live_
```

These tests use local HTTP peers, synthetic credentials and subprocess fixtures. They cover admission, release, protocol conversion, credential rotation and cancellation. [OAuth fixtures](../tests/fixtures/oauth/README.md) and [protocol fixture notes](crates/pc-gateway-app/tests/fixtures/republic/README.md) record their sources and scope.

For live subscription acceptance, run from the repository root. The full suite uses an existing Codex CLI login and GitHub CLI authentication. Select a single channel to use just its credentials.

```bash
cargo build --locked --manifest-path gateway/Cargo.toml -p pc-gateway-app
uv run python tests/e2e/oauth_subscription_acceptance.py
uv run python tests/e2e/oauth_subscription_acceptance.py --channel codex --routes-only
```

The harness uses GPT-6 Luna for Codex and Claude Haiku 5.5 for Copilot Chat, spending subscription usage without starting a login flow. It creates disposable authenticated Core and Gateway processes, temporary SQLite storage and a private UDS. Checks cover native generation and artifact readback, recall injection, conversation capture, API authentication and generation through the Gateway with automatic recall and capture disabled. Inference protection is disabled for native subscription adapters.

Select one channel with `--channel codex` or `--channel copilot`. The report at `.powercontext/oauth-live/report.json` distinguishes native generation from Gateway calls. If Core returns an error during native generation, the harness still exercises the Gateway and reports a failed run. For example, Core's native output budget can require an explicit limit that the Codex endpoint does not support. Use `--routes-only` to check JSON and SSE consumption through the OpenAI SDK for supported Chat and Responses routes. The route report is written to `.powercontext/oauth-live/routes-report.json`.

The four `live_context_check` tests require a separate Core configured with enforcing protection and a `coding` profile. Their current helper targets `127.0.0.1:8000` without a Bearer token; use an isolated test deployment rather than an authenticated personal service.

`make gateway-tck`, run from the repository root, checks pinned upstream SDKs and Open Responses behavior against a direct baseline and the Gateway. Its prerequisites and coverage are in the [TCK README](tck/README.md). Controlled tests do not establish live provider, account or CLI compatibility.

## Execution deadline and cancellation

Independent model calls use connection, input, read and downstream progress timeouts. Continuous output can run beyond 180 seconds. Managed ingress establishes one absolute monotonic deadline before reading the body—180 seconds by default, configurable with `PC_GATEWAY_REQUEST_TIMEOUT_SECONDS` (integer seconds in `1..=86400`). Intake, parsing, preparation, admission, provider sending, release checks, capture, response handoff, and local delivery consume that budget. Admission refreshes and permitted retries keep the original deadline. HTTP and UDS Core RPCs run inline under this control, including connection/pool waits and response framing; repeated reads cannot extend the deadline. Startup capabilities discovery retains its separate 10-second bound. Provider attempts retain their existing 120-second limit, further bounded by remaining call time. Core admission validity and correlation windows remain separate authorization constraints.

Rust callers supply `RequestControl::new(deadline, request_id)`, retain its `lifecycle()`, `cancellation()`, and `observation()` handles, and pass the one-shot control to `Executor::run`. `cancel()` stops pending local execution; `cancel_with(LifecycleStopReason::GatewayShutdown)` also supports the service owner's shutdown cause. `ManagedOutcome::Stopped { reason, model_send }` agrees with the retained execution snapshot. Cancellation intent alone does not rewrite completed terminals. A known interrupted execution has `ExecutionTerminal::Stopped(reason)`; dropping unknown unfinished execution still records `Abandoned`. Before Executor startup, lifecycle interruption retains `NotStarted`.

Ingress attaches the same `RequestLifecycle`, `RequestCancellation`, and `ExecutionObservation` to response extensions for the next local owner. The Executor and ingress own their futures inline and create no request cleanup tasks. Embedding owners that spawn tasks must cancel and join them themselves. The app explicitly drives Hyper HTTP/1 connection futures. Model responses declare `Connection: close`; normal completion of that connection records local completion. The original deadline also bounds pending response writes; expiration can truncate output, and error JSON is best effort. Framework-observed client disconnects stop local work with `request_cancelled`. Unobserved network loss remains bounded by the deadline. Neither observation establishes client receipt, provider billing cancellation, or remote rollback.

The model concurrency permit transfers to the connection owner before ingress starts and is released after Hyper's connection, inline request work, body, and pending write buffers end. Body EOF/drop and response extensions do not establish connection completion. `ExecutionSnapshot::local_delivery` distinguishes `NotStarted`, `InProgress`, `Completed`, and `Interrupted(reason)`; delivery interruption preserves completed execution terminals and model-send facts. Retaining an observation does not retain the permit or payload. Fallback retains its independent quota, body lifetime, authentication, and keep-alive behavior, without the model deadline or forced connection closure. UDS Core connections retain their idle pool. HTTP Core/provider requests use fresh HTTP/1 connections to prevent hidden stale-connection resends. Service-level bounded drain and process exit follow the shutdown policy below.

When an HTTP error can still be returned, deadline expiration maps to 504 and shutdown to 503. An explicit in-process cancellation uses 503 if a response channel remains available; there is no cancellation endpoint or nonstandard cancellation status. The lifecycle JSON contains independent `decision` and `model_send` fields, registered in `openapi/powercontext.yaml`. Stopping preserves possible sending and complete response facts; it does not establish zero cost, remote rollback, safe resend, release authorization, or delivery.

## Retry and Core RPC recovery

The production Executor is the only model retry owner. Among connection failures, only a confirmed TCP refusal allows another attempt within the configured limit. DNS errors, TLS handshake failures and connection timeouts do not trigger another model attempt. Each managed retry obtains a fresh before-send admission and checks its binding and validity. The original deadline and cancellation apply throughout. `Executor::close_model_admission()` permanently closes new attempts, including retries and degraded sends; handed-off calls can still finish within their original lifecycle. `Executor::model_admission()` exposes a one-way atomic closure handle for signal handlers; `close_model_admission()` also synchronizes with committed transport handoffs before the service inspects sending facts. A timeout, partial response, or disconnect after request handoff retains possibly-sent facts and never triggers an automatic resend or fallback. The transport no longer exports `BoundedRetry` or `RetryOutcome`; embedding callers that used them must route model retries through the Executor.

Both Core clients allow at most one eligible transport retry. Check and capabilities are read-only. Capture serializes once and replays the same Scope, content Source identity, body, and full metadata; an existing equal capture returns its original journal position, while changed content or metadata remains conflicting. Prepare reconnects only on proof that zero request bytes were handed off. Missing response headers, EOF, and timeouts do not prove non-execution. Authentication failures, explicit rejections, malformed responses, and capture conflicts are not retried.

HTTP Core operations have one 10-second local budget and UDS operations one 30-second local budget, including connection acquisition, writes, both attempts, response bodies and trailers. Managed calls may stop earlier under their shared deadline/cancellation; startup capabilities keeps its independent 10-second bound. The UDS pool bounds idle connections, not active concurrency, and has no capacity-wait queue. Reqwest automatic retries and redirects are disabled. HTTP Core/provider clients use fresh HTTP/1 connections, also preventing hyper's implicit stale-pool replay; this increases connection and TLS setup cost. UDS retains operation-aware keep-alive reuse.

`cargo test --locked --manifest-path gateway/Cargo.toml --workspace` requires an installed project Python at `.venv/bin/python` (override with `PC_TEST_PYTHON`) for mandatory real-Core UDS recovery acceptance. Core startup failure fails that test. The older optional TCP binding tests still use their separate port-8000 availability check.

## Staged process shutdown

On Unix, SIGTERM or Ctrl-C closes model-attempt admission directly in the signal handler. The first handler invocation records a monotonic timestamp; repeated signals never restart the budget. Before listening, the app installs the handlers and starts a native watchdog thread independent of Tokio. The listener then closes and existing HTTP/1 connections enter graceful shutdown. Established or buffered requests cannot bypass closed model admission. Calls still in intake, prepare, admission, or retry admission stop with `gateway_shutdown` when no model request is outstanding.

Already handed-off managed calls may finish response checks, capture, and local delivery under their original request deadline (`PC_GATEWAY_REQUEST_TIMEOUT_SECONDS`, default 180 seconds) and a common drain deadline after the first signal (`PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS`, default 25 seconds). Normally drained calls retain their business result without a shutdown stop reason. Explicit cancellation and observable disconnect still stop work. A transport attempt subsequently proved unsent cannot retry. Fallback keeps its Core authentication, independent quota, and long connections during normal service; its connections share shutdown deadlines, including long MCP SSE streams.

At drain expiry, the service ends remaining connections, cancels managed tasks, and joins their actual owners. Hyper, inline request/body work, and pending output are destroyed before connection-held permits and controls are released. Owner joins and Tokio runtime destruction must finish before the same signal's total exit deadline (`PC_GATEWAY_SHUTDOWN_EXIT_SECONDS`, default 30 seconds; must be strictly greater than `PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS`; invalid or non-UTF-8 values prevent startup with exit code 2). The watchdog remains armed after the owner set empties. If cleanup cannot finish, it invokes Unix `_exit(1)` without further logging, destructors, atexit hooks, or joins. This covers non-yielding request work and already-running `spawn_blocking` tasks; Tokio cannot preempt them. As with any process deadline, OS scheduling has a finite measurement tolerance.

Abnormal process exit is not proof of per-request cleanup, provider rollback, or client receipt. Known or uncertain remote operations retain their meaning. This executable does not start a Python supervisor, close the Python Core database, or implement restart generations. The RFC 2199 parent must own those responsibilities and confirm the old Rust PID has exited before restart. The Rust embedding API still leaves service signals and process lifetime to its host.
