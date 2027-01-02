---
title: Gateway call evidence
description: Read bounded, body-free Rust Gateway call, attempt, usage and HTTP-framework observations.
---

# Gateway call evidence

The Rust Gateway exports `powercontext.gateway-evidence.v1` JSON lines on **stdout** by default.
Operational tracing goes to **stderr**. No external telemetry platform is required. Configure your existing
log collector's rotation and retention; redirecting stdout to a file does not bound that file's size.

```bash
# Keep evidence separate from operational logs; use a collector with bounded retention.
./gateway/target/release/pc-gateway | your-existing-log-collector

# Explicitly disable evidence. The startup diagnostic reports missing evidence coverage.
PC_GATEWAY_EVIDENCE=off ./gateway/target/release/pc-gateway
```

The application composes `JsonEvidenceSink`, not the unbounded `BufferedEvidenceSink` retained for tests/demos.
It keeps at most **1024 queued records plus one worker-owned record**. Each accepted record has bounded identifiers,
typed counts/enums and at most 4096 serialized bytes including the newline. Submission uses `try_send`:
when full, the new record is discarded. There is no request-side I/O, writer join or drain wait.
A stalled stdout can occupy the one exporter thread but cannot accumulate more threads or queue entries.
The rest of the Gateway still has its own request/response buffers and concurrency limits.

Every readable line has `schema`, `operation=gateway.model_call`, `unit` (`call`, `attempt`, `delivery`),
`event` (the same three values), `outcome`, `duration_ms`, `evidence`, and `loss`. The process-local cumulative `loss.dropped`,
`loss.write_failed` and `loss.written` count discarded submissions, failed/unconfirmed record writes, and completed
write-and-flush operations respectively, sampled before that line's write. Recovered output reports earlier losses;
an embedding host can also read `JsonEvidenceSink.stats()` during congestion. No execution IDs are metric labels.
These are best-effort records: overflow can remove a call terminal or an attempt, a failed/partial write can corrupt
one line, and process exit can lose queued records. Readers should skip malformed/blank lines; after a write failure,
the exporter restores a newline boundary before the next record. Counters reset on restart. There is no replay or
billing/audit durability guarantee, and no financial reconciliation, token savings or task-success claim.
The production host also starts one independent stderr health thread. It samples `JsonEvidenceSink.stats()` once
per second: the first nonzero `write_failed` emits `gateway.evidence.write_failed` at ERROR, and the first nonzero
`dropped` emits `gateway.evidence.dropped` at WARN. Each notification occurs at most once per sink. Either first
notification includes a `gateway.evidence.health` summary; thereafter a summary is emitted every 30 seconds even
without new requests or recovered stdout output. Healthy summaries use INFO; summaries with any cumulative loss use
WARN. Normal scheduling and writable stderr are required for timely reporting; `RUST_LOG` filters still apply.

These stderr events contain fixed messages and only three cumulative unsigned record counts: `dropped` (rejected
submissions, including invalid records/full or disconnected queue), `write_failed` (failed/unconfirmed serialization,
write or flush), and `written` (successful write-and-flush operations). They carry no execution identity, writer error,
content, URL, credential or path. Counts reset on process restart and are independent atomic snapshots, not a reconciled
ledger. The embedded JSONL `loss` fields and schema are unchanged. This host-owned tracing output does not add Python
operational fields or change its JSON/console allowlists.

A stalled stdout writer does not stop health reporting. A stalled stderr can occupy the one health thread; that
thread releases its sink reference before I/O, has no record queue, and cannot delay evidence submissions or sink
destruction. Dropping the sink retires the reporter on its next poll; shutdown never joins either potentially blocked
thread, so there is no guaranteed final summary or drain. Keep stderr collected separately from stdout: losing or
filtering both outputs cannot establish that there was no traffic. Embedding hosts that use `JsonEvidenceSink` directly
own their health reporting; the library does not configure logging or start a stderr reporter.
If either worker cannot start, the application reports a fixed diagnostic and uses Noop without changing business results.

## Operational vocabulary and exporter boundary

The [Server operational contract](observability.md) and the managed stack from
[#2388](https://github.com/oceanbase/powercontext/pull/2388) use bounded operation/unit/outcome fields.
Gateway evidence uses the same field meanings with its own operation, `gateway.model_call`: it counts one local
managed model execution, not a Core `context_check` application operation or a worker inference generation.
`unit=call` counts logical executions, `attempt` counts real transport handoffs, and `delivery` describes local
framework observations. Do not sum the three units or count delivery events as additional calls.

| Evidence facts | Top-level operational `outcome` |
| --- | --- |
| Call `release_authorized` or `degraded`, observed upstream status < 400 | `success` |
| Same terminals with observed upstream status >= 400 | `failure` |
| Same terminals with missing upstream status | null |
| Call `blocked`, `withheld`, `admission_expired`, `gate_rejected` | `blocked` |
| Call `send_indeterminate`, `not_sent`, `gate_paused`, or a confirmed `stopped` cause | `failure` |
| Call `abandoned`, regardless of observed interruption intent/deadline | null |
| Attempt `delivered` | `success` |
| Attempt `possibly_sent` on future destruction | null |
| Other terminal attempt outcomes | `failure` |
| Any delivery observation | null |

Null is unavailable classification, not `success` or `noop`. In particular, destruction-time cancellation intent
is not a confirmed cancellation cause and is not projected as `cancelled`. Keep the nested terminal, sending,
interruption and attempt outcome fields: the common outcome does not replace them. `success` here does not prove
strict release authorization for degraded output, client receipt, task adoption or task success.
Top-level `duration_ms` copies call/attempt duration; it is null for delivery, whose `elapsed_ms` has a different origin.

Set `PC_GATEWAY_OTLP_LOGS=on` to also send evidence through OTLP/HTTP JSON. Use
`OTEL_EXPORTER_OTLP_ENDPOINT` for the receiver base URL or `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` for the full logs URL.
Use `OTEL_EXPORTER_OTLP_HEADERS` or `OTEL_EXPORTER_OTLP_LOGS_HEADERS` for authentication. The reference Collector preserves
the complete Gateway JSON body in Loki under `service_name="powercontext-gateway"`. It continues to reduce Server
logs through the Server field allowlist. Gateway stdout can still serve local audit needs. Enable rotation and retention
in the tool that captures stdout, and avoid collecting that stream again into the same Loki deployment.

The OTLP path has its own bounded best-effort queue. Collector failures do not change Gateway request outcomes or stdout.
The `loss` object reports stdout sink counters. Loki retention and export failures can cause gaps in the remote copy.
`PC_GATEWAY_EVIDENCE=off` disables both evidence outputs. Sampled calls include the trace ID in the OTLP JSON body.
Use `trace_id` for Grafana trace and log navigation. For a call without a sampled trace, query
`{service_name="powercontext-gateway"} | json | evidence_call_id="<call-id>"`.
These identifiers remain in the log body.

## Correlation and coverage

`call_id` identifies one execution and joins its `call`, numbered `attempt`, and `delivery` records.
It is generated once in request control and reused through completion and response-body lifetime.
`request_id_fingerprint` is a keyed process-local fingerprint of the **bound** request ID, or null when none exists;
`target_fingerprint` fingerprints the actual transport URL, never the requested model or client-claimed target.
Redirects remain disabled. Fingerprints use a random process-local key and are not portable identities or a
cryptographic anonymization promise. They never export a raw URL, request ID, cache key, conversation ID,
Scope, provider error, model, credential, prompt or response body. Records do not establish task identity or
Source projection coverage. No task association is available unless the embedding host independently supplies it.

Coverage starts when `Executor::run` is polled. Authentication, invalid-body, middleware rejection and other ingress
failures before execution are outside this stream. A complete model response does not imply successful release.
`attempts` counts actual transport handoffs, including a degraded send; an expired admission has zero attempts.
Retries keep one `call_id` and increment attempt numbers only after fresh admission. An uncertain attempt is never
retried. The legacy demo-only `record_not_sent(0, ...)` diagnostics for preparation/capture/degradation are not
exported and are not model-send facts.

## Turn classification

Each `call` record carries `turn_kind`, the classification of the inbound request's tail: `user_turn` (a user
message), `tool_continuation` (a tool result or a tool-call item), `assistant_only` (an assistant message or another
assistant-side item without a tool call), or `empty` (no messages, a system/developer message, or only items of that
kind). It is `null` when the embedding host did not classify the call.

Chat requests anchor on the last user message and classify from the tail after it. Responses requests keep non-user
items verbatim in a `tool` carrier, so their kind comes from the item's own `role` and `type`: client tool calls,
their outputs, and MCP approval round trips are tool continuations; assistant messages, reasoning-like items and
tools the provider already completed are assistant-only; a request with no user message and only system/developer
items is empty. Clients and the gateway's own instruction append system/developer items after the user query, and
such a tail does not hide that user turn. Classification itself reads no message content and adds no provider or Core
request. Only a user turn queries Core for context; every other kind reuses the turn's prepared block when a replay
entry exists and otherwise skips preparation and replay.

`turn_kind` describes the shape of the request. A request can be both
`user_turn` and `internal` when a host sends a user-shaped request that is not a turn.

The executor also emits one debug-level structured event per decision with a `turn_kind` field; raise `RUST_LOG` for
the core crate to record it. Per-kind totals are process-local cumulative counters (`Executor::turn_counters()`) that
cover every classified call, including requests that are not eligible for context injection. The skipped-preparation
count covers calls eligible for injection whose tail is not a user turn and have no replay entry, and user
turns where follow-up disambiguation selected no recall. Counters reset on process restart and stay out of metric
labels and per-record fields. A call that skips preparation this way
sets `prepare_skipped` to `true`; a call that prepares or reuses a replay entry keeps it `false`.
When serving stops, the production host logs one `gateway turn classification totals` event at INFO with the same five
counts (`user_turn`, `tool_continuation`, `assistant_only`, `empty`, `skipped_prepare`). It carries no request identity,
and `RUST_LOG` filtering applies.

## Terminal and send facts

The optional `route` on call and attempt records identifies the Gateway ingress as `chat` (Chat Completions)
or `responses` (Responses). Records omit this field when the evidence sink lacks the route.

The `call` record contains `terminal`, `sending`, `attempts`, `upstream_status`, normalized `usage`, optional
`interruption`, `internal`, `early_release`, `core_status`, `core_error_code`, `core_reason`, and timing fields. `internal` is true when the host marks the request with
`X-PowerContext-Turn: internal` or the Gateway creates a follow-up disambiguation call. Both kinds go through
the model checks and bypass preparation, injection, replay and capture. The auxiliary call has its own
`call_id`, shares the parent request fingerprint when present, and has a null `turn_kind`.
`core_status`, `core_error_code` and `core_reason` are always present; they are `null` unless Core rejected a context
check with HTTP 400 or 422, or answered it with HTTP 401 or 403 carrying Core's error envelope. When present they carry
the HTTP status, Core's error code and its bounded reason code, never request content. A 401/403 rejection remains a
retryable `gate_paused` terminal, but its `core_*` fields and one gateway log line still identify the credential or
access failure. Terminal values are `release_authorized`, `blocked`, `withheld`, `send_indeterminate`,
`not_sent`, `gate_paused`, `gate_rejected`, `degraded`, `admission_expired`, and `abandoned`.
`gate_rejected` is Core's non-retryable 400/422 request rejection with a request-level reason code; it is classified as
`blocked`, not as a retryable pause. A 400/422 with only an access-layer error code stays `gate_paused`.
A known lifecycle stop is encoded as `{"stopped":"deadline_exceeded"}`, `{"stopped":"gateway_shutdown"}`,
or `{"stopped":"request_cancelled"}`.
Lifecycle snapshots and evidence share `ExecutionTerminal` and `ModelSendState` from `pc-gateway-types`;
`ManagedOutcome` has one terminal mapping. Existing Rust import names in core and evidence remain re-exports.
`sending` independently reports `no_send`, `definitely_not_sent`, `possibly_sent`, or `response_received`.
A release refusal or expiry after a response preserves `response_received` and any reported usage.

The execution owner records confirmed deadline, shutdown, or cancellation stops. On pending-future destruction,
evidence preserves the owner's terminal and sending facts; destruction without a known stop remains `abandoned`.
The drop-time `interruption` field reports `cancellation_requested` if the shared cancellation signal was set,
otherwise `deadline_elapsed` if the host deadline has elapsed, otherwise `future_dropped`. This field describes
observations at destruction; the shared execution terminal identifies a confirmed stop cause. Evidence adds no
cancellation authority or timer. Cancellation during transport leaves the send state at `possibly_sent`.
If the client cancels after a complete usage event, both the call and the attempt retain the reported
counts. Missing counts stay unknown.

`early_release=true` means the gateway started forwarding the reply as it arrived
(see [Streamed replies](deploy-server.md#streamed-replies)). Buffered delivery sets it to `false`.
Check the `delivery` records to see how far the HTTP response progressed.

- On a managed route, Core can permit early forwarding. The subsequent `before_release` check and optional
  capture run after forwarding starts. A terminal other than `release_authorized` means capture did not
  complete. The client may already have received output.
- On an independent route, the gateway skips the per-request `before_release` check. A live stream can report
  `early_release=true` and `terminal=release_authorized` with both `release_decision_ms` and
  `release_authorized_ms` set to `null`. This terminal records the execution outcome. Delivery can still be
  interrupted, and background capture can finish separately.

Each `attempt` contains `attempt`, `outcome`, `started_ms`, `duration_ms`, `upstream_status`, normalized `usage`,
`response_first_byte_ms`, and `response_complete_ms`. Outcomes are `possibly_sent` (interrupted pending send),
`delivered`, `upstream_error` (complete HTTP response with status >= 400), `connect_refused`, `connect_failed`,
`tls_untrusted`, `tls_expired`, `tls_hostname`, `tls_handshake`, `proxy_failed`, `rejected_locally`,
`lost_after_handoff`, `timeout_awaiting_response`, and `buffer_limit_exceeded`. Of the connection failures,
only a confirmed TCP refusal (`connect_refused`) permits an automatic retry. Other connection failures without
a more specific diagnosis, such as DNS failures and connect timeouts, use `connect_failed`.

An interrupted response retains any observed status, first-byte timing and usage from complete events.
For example, if the last complete usage event reports 17 input tokens, 5 output tokens and 0 cache-read
tokens, both the call and attempt retain `17`, `5` and `0` even if the stream ends before the final answer.
An explicit zero is a known count. An omitted counter stays unknown. Completion timing is unavailable if the
transport did not reach the end.
`timeout_awaiting_response` covers write, first-event, response-header and read timeouts.
`lost_after_handoff` covers other transport failures after handoff. Neither permits automatic retry.
Known usage survives decoding and release failures.

A response-buffer overflow records one `buffer_limit_exceeded` attempt. Observed status, first-byte timing
and any usage already recovered from complete events remain available. Buffered delivery withholds the reply
without retrying, including during degraded passthrough. With `early_release`, forwarding can finish even
when the gateway cannot retain the reply for capture and the release record. A capacity failure does not
determine whether the provider charged for the request.

The optional `request_body_bytes` field measures the final HTTP entity or serialized WebSocket model message
handed to the transport, after rendering. It excludes headers, framing, upgrade requests and control traffic.
It is known before a write can fail and cannot prove how many bytes the provider received. CLI attempts and
requests that fail before handoff omit the field. A pre-send block has no attempt record.

Only an observed HTTP model response has `http_status`. A WebSocket upgrade or an error inside a socket does
not create an HTTP model response. HTTP `response_complete_ms` measures body EOF and survives later adapter
failures. WebSocket completion measures the end of the converted event stream. A CLI attempt can carry its
execution duration. Only HTTP model responses contribute to the HTTP completion histogram.

The optional `transport` object retains the last observed progress even on cancellation. All times are elapsed
milliseconds from transport start, including connection setup.

| Field | Interpretation |
| --- | --- |
| `protocol`, `stage` | `http` or `websocket` once selected. Stages are `upgrade`, `writing_request`, `awaiting_first_event`, `awaiting_headers`, `streaming` and `complete`. |
| `upgrade_attempts`, `fallback` | Count of body-free upgrade attempts and reason for using HTTP when applicable. |
| `socket_tag`, `reused`, `incremental` | Process-local connection number, whether it was reused and whether this message referenced the preceding response. |
| `write_completed_ms`, `first_event_ms` | Local WebSocket write completion and first application event. Neither proves successful delivery to the client. |
| `failure`, `close_code` | First observed failure and standard WebSocket close code, if available. No peer text, payloads or routing values are recorded. |
| `pings_sent`, `pongs_received` | WebSocket keepalives observed during the active call. They do not advance model progress. |

Transport EOF can coexist with `failure=missing_terminal`. Known usage is still recorded, but a truncated
independent stream does not contribute a complete response or a cache hit. An interrupted request with unknown
usage remains unknown.
In a sampled trace, the `upstream.send` span carries the corresponding `attempt` number.

### Session fingerprint

Set `PC_GATEWAY_SESSION_EVIDENCE=on` to add `session_fingerprint` to call, attempt and delivery records and to
the sampled root span. The Gateway derives it from its existing namespaced host conversation identity and selected
Scope, using a random key local to this Gateway process and its configured Core connection. The same host
conversation and Scope correlate until restart. Distinct processes, Scopes and host identity namespaces use
separate correlation domains. Calls without a host conversation ID and internal turns omit the field. This
includes requests that only carry a provider cache key or use a history-derived preparation replay identity.

Session search uses the JSON body in Loki. The fingerprint is absent from metric labels and Loki stream indexes.
It is an operator correlation value and grants no access. Anyone who can query the telemetry backend can read
fingerprints and associated operational records. Use the authenticated monitoring stack, limit viewer access,
and treat its retention as the lifetime of stored observations.

## Usage mapping

`usage_mapping` is `open_ai_chat` or `open_ai_responses`, selected from the actual wire renderer, not the client model. An unrecognized renderer has null mapping and unknown usage.
Each of `usage.input`, `usage.output`, `usage.cache_read`, and `usage.cache_write` has `tokens` (nonnegative integer
or null) and `completeness` (`known`, `estimated`, `unknown`, `reconciled`). This implementation emits only
provider-reported `known` values or `unknown`; it performs no estimates or reconciliation.

| Quantity | OpenAI Chat | OpenAI Responses |
| --- | --- | --- |
| Input | `usage.prompt_tokens` | `usage.input_tokens` |
| Output | `usage.completion_tokens` | `usage.output_tokens` |
| Cache read | First valid count from `usage.prompt_tokens_details.cached_tokens`, `usage.input_tokens_details.cached_tokens`, or `usage.prompt_cache_hit_tokens`, in that order | `usage.input_tokens_details.cached_tokens` |
| Cache write | Unknown | Unknown |

Input **includes** cached input: do not add cache reads to input or subtract them from the reported input field.
The Claude Code print-mode adapter uses `anthropic` when it receives native usage. It uses
`cache_read_input_tokens` and `cache_creation_input_tokens` directly, and sums those two counts with uncached
`input_tokens` when all three are known. It reads `output_tokens` directly. See the
[Anthropic prompt caching contract](https://platform.claude.com/docs/en/build-with-claude/prompt-caching).
Other current adapters leave cache writes unknown. A count is unknown when all applicable fields are missing, null,
malformed or negative. A reported zero is known zero. `total_tokens` alone cannot establish input/output counts.
SSE uses an explicitly present usage object from a Chat usage chunk or Responses event's `response.usage`.
It retains the last such object, without summing cumulative chunks. Missing/malformed SSE usage remains unknown.
The SSE media type is compared case-insensitively after separating parameters. Usage and first-content inspection
ignore exactly one leading UTF-8 BOM; first-content offsets still refer to the original outgoing bytes, including
that BOM. Response bytes and the original Content-Type are preserved.
This does not expand the Core's accepted streaming protocols.

## Timing and HTTP delivery

All durations are monotonic milliseconds, truncated to integers. Null means unavailable.

| Field/boundary | Meaning |
| --- | --- |
| Call `duration_ms` | Request-control creation to executor terminal/drop; includes ingress time after control creation |
| Attempt `started_ms` | Request-control creation to transport handoff |
| Attempt `duration_ms` | Handoff to transport result or future destruction |
| `response_first_byte_ms` | Transport start to the first nonempty HTTP body chunk or converted WebSocket event |
| `response_complete_ms` | Transport start to HTTP body EOF or the end of the converted WebSocket stream. CLI attempts can report execution duration. |
| `upstream_ttft_ms` | Always null: HTTP JSON/SSE bytes do not establish a model's first token |
| `release_decision_ms` | Request-control creation to the `before_release` result, including error/refusal. Independent routes report `null`. |
| `release_authorized_ms` | Request-control creation to validated, unexpired release after optional capture. Independent routes report `null`. |
| Delivery `elapsed_ms` | Request-control creation to the named framework observation |

The executor handoff and the transport's own send start are separate origins. Their exact offset is not recorded;
`started_ms + response_first_byte_ms` or `started_ms + response_complete_ms` is not an exact call-relative timestamp.

A `delivery` record reports `framework_handoff` when the released/degraded body is placed in the HTTP response,
`first_body_frame` when the framework first polls a nonempty data frame, `first_model_content` when it polls
the frame containing the first encoded byte of recognized model output, `body_completed` when the wrapped body
reports completion, or `body_dropped` if dropped before observed completion. On managed routes, strict release
authorization precedes framework handoff and both first-frame and first-content observations. With early
forwarding, the release check runs later. Independent and degraded responses have no release authorization timestamp.

The content boundary recognizes nonempty assistant text, refusal strings, and function-call names/arguments in
OpenAI Chat/Responses JSON and their supported SSE output, including Responses replay. It skips role-only, usage,
reasoning, error and other control events. An item-added event containing an actual function name or output text
can establish content; the event name alone cannot. The locator inspects the exact buffered outgoing body and passes
only a byte offset to the observer. A reply forwarded under `early_release` has no complete body at handoff: the
observer keeps the frames polled so far, up to 256 KiB, until a complete SSE event establishes content, reports the
boundary with that frame, and then drops them. The observer counts polled data bytes across arbitrary frame splits; it neither
retains content nor changes response bytes. This measures the frame containing the first **encoded** content byte,
which can be a JSON escape, rather than waiting for a complete decoded character or SSE event.

Control-only, empty, malformed and unsupported output has no `first_model_content` event. Neither does a body dropped
before its content frame is polled. Absence is unavailable evidence, not a zero duration; consumers must also account
for the sink's loss counters. The first body frame may contain only `response.created` or other SSE controls, so G8
must consume `first_model_content` separately. Both observations can share a timestamp when one frame contains both.
No boundary proves a socket write, client receipt, rendering or adoption. The current host cannot observe actual
socket writes. Non-streaming Responses JSON's first byte and replayed SSE output are not provider TTFT.

## Deployment and compatibility

Operational diagnostics identify TCP/UDS connection mode without logging the configured Core URL or socket path.
Invalid injection settings omit the supplied value; steering-file rejection uses fixed reasons without a file path.
Operators should inspect their protected configuration for endpoints and paths.
The additive top-level `outcome` and `duration_ms` fields preserve the nested domain records. Consumers must accept
null classifications, including abandoned execution and delivery observations.
The additive `delivery.boundary=first_model_content` value requires consumers with exhaustive enum matching to
accept the new value; consumers must not assume a fixed number of records per call. The additive call `terminal`
value `gate_rejected` likewise requires consumers that match terminal values exhaustively to accept it.
Collectors that previously consumed human tracing from stdout must move that input to stderr and parse evidence
stdout separately. No database migration, new HTTP endpoint, Python operational field or OpenAPI regeneration is
required. The JSON schema is separate from the Server's allowlisted Python log fields and existing exporters.
The Gateway's client-visible HTTP 503 `gate_paused` body normalizes `detail` for Core-unavailable errors to
`gate_unavailable`, and for malformed Core-response errors to `malformed_gate_response`, instead of exposing raw
diagnostic text. Clients must not depend on the former free-form detail; use the status and `decision` for handling.
A Core 400/422 request rejection is instead a non-retryable HTTP 400 body with `decision=gate_rejected`,
Core's `code` when available, and `reason_codes`; a missing or unusable Core code falls back to
`core_http_<status>`. A rejected body that stalls past 2 seconds or exceeds 8 KiB is status-only and, having no Core
envelope, also falls back to retryable `gate_paused`. 401/403, 408, 409, 413 and 429 stay on that path.
Gateway-generated HTTP 502 responses with `{"decision":"send_indeterminate"}` include `x-should-retry: false` while
keeping HTTP 502 and the JSON decision unchanged. Definitively unsent (`not_sent`) responses, upstream error
pass-throughs and other Gateway outcomes do not set this header. Because no HTTP retry header is delivered when a
connection closes before a response is returned (such as on a managed request deadline) or on a transport connection
error, callers needing single submission must still disable SDK retries for connection errors (for example,
`max_retries=0`), as well as configure an explicit retry policy for clients that do not honor `x-should-retry`.
Custom embedding sinks must keep synchronous callbacks bounded, nonblocking and free of I/O; route blocking writers
through `JsonEvidenceSink` and keep one sink per host. Custom writers must return I/O errors without panicking.
Rust integrations consume the nested per-field `CallEvidence.usage` instead of the demo record's former flat token/completeness fields. There is no production record-store migration. They must replace `RawResponse.ttft_ms` with the explicit first-byte/completion fields and handle
`SendOutcome::IncompleteResponse` as indeterminate, preserving its progress and never retrying it.
