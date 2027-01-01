---
title: Logs, metrics, and tracing
description: Locate requests in logs and inspect Server metrics and traces.
---

# Logs, metrics, and tracing

Use logs to locate an operation, metrics to observe aggregate behavior, and traces to follow a request across stages.
These signals describe service behavior; they do not replace inspection of stored Memory or Source evidence.

For a provisioned local metrics/trace/log backend, see the [reference observability stack](reference-observability-stack.md).

Rust Gateway call evidence uses its own `gateway.model_call` operation with `call`, `attempt`, and `delivery` units.
Its common outcome projection and exporter limits are defined in the [Gateway evidence contract](gateway-evidence.md).
The managed Server OTLP pipeline does not ingest that JSONL stream by default.

## Logs

The foreground Server writes operational logs to its process output. Configure
`POWERCONTEXT_SERVER_LOGGING_LEVEL` (default `INFO`), `POWERCONTEXT_SERVER_LOGGING_FORMAT` (`console` or `json`),
and `POWERCONTEXT_SERVER_LOGGING_ACCESS` (default `true`). Set
`POWERCONTEXT_SERVER_LOGGING_OTLP_ENABLED=true` to send the same allowlisted fields through OTLP/HTTP to Loki or an
OpenTelemetry Collector. The managed `observability up` and `connect` profiles also set the OTLP endpoint, headers and
bounded `OTEL_BLRP_*` batch settings. Console or JSON output remains available for local audit, but is not the
reference Collector input. Export queue exhaustion, an unreachable Collector or an export failure must not change
business results. For a native personal service, run `powercontext service status` to find the journal selector or
log paths. Docker users can inspect container logs.

### File output, rotation, and compression

Enable file output with `POWERCONTEXT_SERVER_LOGGING_FILE=true`. The Server creates the directory and writes operational logs to files instead of stdout. Python's `RotatingFileHandler` defaults to rotation near 20 MiB and retains up to ten gzip archives per active file. Adjust the threshold, retention, and compression to fit the available storage and CPU budget. Restarting appends to the active file; no external rotation tool is required.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_LOGGING_FILE` | `false` | Write managed files instead of stdout |
| `POWERCONTEXT_SERVER_LOGGING_DIRECTORY` | User data directory + `logs/` | Directory for log files; respects `POWERCONTEXT_HOME` |
| `POWERCONTEXT_SERVER_LOGGING_MAX_BYTES` | `20971520` | Positive size threshold for rotation |
| `POWERCONTEXT_SERVER_LOGGING_BACKUP_COUNT` | `10` | Maximum archives per active file; must be at least one |
| `POWERCONTEXT_SERVER_LOGGING_COMPRESSION` | `gzip` | Archive compression: `gzip` or `none` |

```bash
export POWERCONTEXT_SERVER_LOGGING_FILE=true
export POWERCONTEXT_SERVER_LOGGING_DIRECTORY=/var/lib/powercontext/logs
powercontext server run
```

Files are named by the existing Server process role: `all.log`, `api.log`, or `background.log`; explicit configuration without a role uses `server.log`. Workers share their owning Server's file, with execution identity recorded in each entry. Archives are named `all.log.1.gz`, `all.log.2.gz`, and so on, with `.1` being the newest archive. Without compression they use `.1`, `.2`, and so on. Changing compression does not remove archives from the previous policy. The active file remains uncompressed. The size threshold is approximate; one large record can exceed it. Retention applies per active file, not to unrelated files in the directory. `POWERCONTEXT_SERVER_LOGGING_FORMAT` selects readable text or JSON for either stdout or file output.

Workers send already formatted, allowlisted records over dedicated socketpairs to their owning Server. Each channel is created before spawn, and only its sending end is passed to that Worker. The receiver does not listen on a network port or deserialize Python objects. JSON-line envelopes preserve multiline output. Worker identity and request/trace correlation are captured before sending. One receiver thread multiplexes the streams and one writer thread consumes a bounded in-process queue; logging starts no additional processes. Stream-only output keeps the standard stream handlers.

Each file has an exclusive writer lock; a second Server with the same directory and role is rejected. Use separate directories for independent replicas. Stop workers before closing the logging owner. Shutdown drains Worker streams for at most one second, then waits for queued output through `QueueListener.stop()` before closing the handlers. File writes, compression, and close use native logging cleanup without a separate timeout. A stalled file sink can therefore delay Server process exit. Incomplete records are discarded without printing their contents. A failed Worker stream does not stop other streams. Send waits are bounded; a failed send retires that Worker's stream. The receiver handles up to 256 concurrent streams, and JSON-line envelopes are limited to 256 KiB after UTF-8 encoding. Oversized records, full queues, transport failures, and forced process exits can lose logs. Logs remain best-effort.

macOS and Windows personal services enable managed file output by default. An explicit `POWERCONTEXT_SERVER_LOGGING_FILE=false` keeps stream output. Linux personal services keep journal output by default. Host-owned stdout/stderr files still capture startup diagnostics and direct stream writes; those files are outside the managed handler's rotation policy. `powercontext service status` reports the host's diagnostic directory or journal selector; a custom managed directory is selected through `POWERCONTEXT_SERVER_LOGGING_DIRECTORY`.

An unavailable directory or an existing writer prevents file logging configuration. Once running, formatting, transport, queue, write, and compression failures use the same content-free `observability.log_failed` notification as stream failures. Completed gzip archives are published before the original file is removed. SDK Runtime use does not configure logging; embedding applications retain ownership. An embedded Server with file output can own a worker-only sink without reconfiguring the embedding application's loggers.

Use the response's `X-PowerContext-Request-ID` to correlate a failed request with diagnostics. The host guides also
explain content-free recall and capture diagnostics; a missing context result can be valid rather than an outage.

### Operational fields and correlation

For event examples, field extension, and regression checks, see the
[developer guide](../../development/observability.md).

JSON and console logs use the same explicit operational field allowlist. Unrecognized extras are not serialized.
Both formats retain application/transport outcomes and error diagnostics, plus worker correlation on nested events,
including code stages. Code-specific diagnostic fields are included only for `code.*` events.

| Fields | Meaning |
| --- | --- |
| `service_name`, `service_version`, `service_role`, `service_instance_id` | Service name (honors `OTEL_SERVICE_NAME`), installed package version, process role, and generated process identity |
| `service_target` | Optional configured Prometheus `instance` endpoint (`host:port`, with bracketed IPv6); shared by its parent and workers for diagnostic filtering |
| `service_owner_role` | Owning Server role (`all`, `api`, `background`, `server`); workers inherit this role while retaining `service_role=worker` |
| `event`, `operation`, `unit`, `outcome` | Event name, declared application operation or stage, work unit, and result |
| `request_id`, `trace_id`, `span_id` | Bound ingress request and current trace context, when available |
| `receipt_id` | Opaque UUID for one successfully built, opt-in PreparedContext Receipt; join its event to the bound `request_id` without logging query or evidence text |
| `worker_id`, `family`, `binding`, `request_generation`, `supervisor_group` | One worker attempt and its accepted work; correlate child output with supervisor diagnostics. `worker_id` is also the claim that the attempt holds on the Scope's processing intent |
| `duration_ms`, `error_code`, `error_category` | Duration in milliseconds, diagnostic code, and bounded operational error classification |
| `read_started_monotonic`, `read_finished_monotonic` | Start and end of the awaited Dashboard processing read, in monotonic seconds on the emitting process's clock; correlate with pauses in the same clock domain, not calendar time or another host |
| `stage`, `processing_stage`, `failure_reason`, `input_item_count`, `estimated_input_tokens`, `token_estimator_id`, `effective_budget`, `provider_request_id`, `finish_reason`, `failure_location`, `cause_exception_type` | Processing failure stage/reason and safe accounting fields; `stage` names the emitting boundary or domain location (Worker/supervisor stage, domain block name, or `worker` fallback), `processing_stage` the bounded domain stage. See [Processing failure diagnostics](../../development/processing-failures.md) |
| `queue_wait_ms` | Processing observation boundary and nonnegative milliseconds from the put of the Scope into the processing queue to its claim; an unavailable queue duration is omitted |
| `last_error_code`, `last_error_stage`, `last_error_at` | Diagnostic code, stage and ISO-8601 UTC time of the most recent failed attempt before a policy block; omitted when there was no prior failure |
| `last_error_worker_id`, `last_error_trace_id` | Worker and trace from the most recent failed attempt; use them to continue the log or trace investigation, but do not imply the trace was stored |
| `transport`, `status_code` | Transport kind and observed HTTP response code on access events; code diagnostics can also carry their mapped status |
| `provider`, `model_capability` | Bounded SDK provider system and `generation`/`embedding` protocol capability on provider events; OpenAI-compatible routes can use `openai` regardless of the upstream company |
| `provider_retry`, `provider_error_code` | SDK HTTP attempt marker (`initial`, `retry`, `unknown`) and an actual MiniMax numeric business code in the nonnegative signed-32-bit range; neither carries response messages |

`reason` is a bounded cause for a retained-evidence downgrade. The `atomic_memory.evidence.neutral` event reports that
accepted evidence could not be attested and therefore resolved to `untrusted` / `unknown`; it never carries material,
declaration bodies, or requested content. Its `unit` is the retained fact (`source`, `declaration`, `manifest`, or
`revision`), `outcome` is `neutral`, and `reason` is one of `schema_mismatch`, `digest_mismatch`, `no_manifest`,
`decode_failed`, `legacy_unverifiable`, `invalid_declaration`, `manifest_conflict`, `definition_missing`, or
`evidence_mismatch`. Integrity causes are emitted at `WARNING`; expected historical gaps stay at `INFO` or `DEBUG`.
Integrity causes such as `manifest_conflict` are alertable and distinct from an absent declaration.

The `dashboard.processing.failed` warning explains an unsuccessful processing-inspection fragment without logging
its request or response content. Its `reason` distinguishes `deadline_expired` (the fragment's three-second read
deadline actually expired), `api_error` (the internal API returned a read failure), and `unexpected_timeout`
(a `TimeoutError` occurred without that deadline expiring). `duration_ms` measures the fragment operation;
`status_code`, `error_code`, and `error_category` retain its mapped outcome. The fragment still returns its original
empty, non-cacheable error response. This event does not by itself identify why a deadline expired.

Server roles are `all` (API and supervisor), `api`, and `background`; child processes use `worker`. Explicit logging
configuration without a deployment role uses `server`. JSON identity fields correspond to trace resource attributes
`service.name`, `service.version`, `service.instance.id`, and `powercontext.service.role`. `service_version` is absent
when installed distribution metadata is unavailable, such as a source checkout or a frozen bundle. A new process
receives a new instance ID; a worker retry receives a new `worker_id`. None of these execution identifiers are metric
labels.

`service_target` corresponds to the trace resource attribute `powercontext.service.target`, not the generated process
identity. Managed profiles set `powercontext.service.api_target` and, for a split deployment,
`powercontext.service.background_target` in `OTEL_RESOURCE_ATTRIBUTES`. The owning role selects its target and passes
it to spawned workers. An external single-role profile can set `powercontext.service.target` directly.
Use the exact endpoint spelling from Prometheus's `instance` label. Targets exclude credentials, paths and queries.
Unknown targets are omitted. Older untagged logs remain visible with all instances selected but cannot satisfy an
exact-instance filter. No execution identity or new target label is added to application metrics.
`service_owner_role` corresponds to `powercontext.service.owner_role` in trace resources. Role-filtered diagnostic
logs use it so selecting API instances does not include background workers. For older parent logs the view falls
back to `service_role`; an older worker's parent role remains unknown.

The request ID is inherited by nested request logs unless an event provides an explicit ID. Scheduled processing does
not acquire the request ID that happened to be active when the supervisor started, including supervisor control logs.
Trace IDs still exist with recording disabled, but do not imply that a backend has stored the trace.
Child logging alone does not establish cross-process trace propagation.

Common outcomes are `success`, `failure`, `cancelled`, and `noop`; admission blocks use `blocked` rather than success or failure.
If a worker encounters a durable processing block, `artifact_processing.worker.blocked` is emitted at `WARNING`
with outcome and error category `blocked`, preserving the block's diagnostic code and stage.
Topic block `source_after` and known `source_through` are Source journal positions. When the exact selected end is
unknown, block logs omit `source_through`; attempt/request/token counters remain available.
Worker control results can also be `deferred`, `cursor_conflict`, `head_conflict` or `leadership_lost`.
A `deferred` result leaves the request pending without adding a Scope failure or consuming a business attempt.
For deferred work, `artifact_processing.worker.returned` and `artifact_processing.attempt.completed` use
`storage_connection_unavailable` for a database interruption and `model_unavailable` for a model dependency failure.
A request held by an existing pause has no new error code.
An `artifact_processing.worker.returned` event describes the child's result.
`artifact_processing.worker.acknowledged` indicates that the supervisor verified durable acknowledgement. A child
return does not by itself prove business completion. Forced process termination can prevent a child terminal event;
the supervisor records interruption or failure instead.

The supervisor emits `artifact_processing.queued` when it puts a Scope into the processing queue,
`artifact_processing.dispatched` when it has claimed the Scope and starts an attempt, and
`artifact_processing.attempt.completed` when it finalizes that attempt.
The outcome `leadership_lost` means that the attempt no longer held its claim on the Scope when it tried to commit:
another attempt owns the Scope, and this one changed nothing.
On a temporary database interruption the supervisor retains the original outcome and retries settlement
after reconnecting, using the same claim token. Other claim release failures emit
`artifact_processing.claim_release_failed` at `WARNING` and can leave the claim in place until expiry.
An attempt that ends in a control conflict finalizes with outcome `conflict`; its `error_code` is `cursor_conflict` or
`head_conflict`.
`queue_wait_ms` is measured on the database clock, from the put to the claim, and excludes earlier policy waits and retry backoff before the put.
On completion, `duration_ms` measures the supervisor attempt separately from queue time and child execution time.
These are execution diagnostics, not counts of newly published Artifacts.

`error_category` is absent when not applicable. Its vocabulary is `authentication`, `authorization`, `configuration`,
`rate_limit`, `dependency`, `unavailable`, `timeout`, `not_found`, `conflict`, `invalid_request`, `internal`, `cancelled`, and `blocked`.
A database connection failure with code `storage_connection_unavailable` uses category `unavailable`.
Server spans use the same vocabulary in `powercontext.error.category`; each boundary classifies its own observed result.
Existing diagnostic codes remain available for more specific investigation.
Supervisor worker and wait spans preserve the child's bounded failure category across the process boundary.
Policy blocks and child cancellation use `blocked` and `cancelled` outcomes without an error span status;
inference failures retain their timeout, configuration, or dependency classification.
With streamed generation aggregation enabled (`POWERCONTEXT_SERVER_INFERENCE_GENERATION_STREAMING=auto`),
an `inference.generation.usage_missing` WARNING with `unit` `inference` reports one generation request that
completed successfully while the provider did not return usage with the stream; usage statistics for that
request will be missing. The event carries no prompt or response content and does not affect the request result.
When `auto` is set and the model provider prefix is outside `anthropic`, `openai`, `openai-chat`, and
`openai-responses`, an `inference.generation.streaming_not_applied` WARNING with `unit` `inference` reports that
the model stayed on a non-streaming request. The event carries no prompt or response content and does not change
the request result.
With prefixed extraction configured (`POWERCONTEXT_SERVER_INFERENCE_PREFIX_EXTRACTION_GATEWAY_URL`), an INFO
`atomic_memory.prefixed_extraction` event with `operation` `atomic_memory.extract` and `unit` `inference` reports each
attempt for a window that holds one gateway turn with a prefix handle. `outcome` is `success` when the reply over the
cached prefix was used, or `fallback` when normal extraction ran instead; `fallback_reason` is then one of
`not_cheaper`, `prefix_size_unknown`, `prefix_unavailable`, `target_mismatch`, `disabled`, `invalid_instruction`, `output_limit_unsupported`, `credentials_unavailable`, `check_rejected`, `gateway_unavailable`,
`provider_error`, `gateway_error`, or `invalid_output`. Windows without such a turn emit no event. The event carries no handle, prompt,
or response content. In the `one_pass` processing mode the event has `operation` `atomic_memory.one_pass` and reports
the window's whole conversation: `success` when the conversation after the agent's prefix prepared the window, or
`fallback` when the window started again as a normal one-pass conversation. A window whose second step exceeds the
input budget emits neither: its `atomic_memory.one_pass` fallback event reports it, and the per-candidate extraction
that follows reports its own attempt with `operation` `atomic_memory.extract`.
With the `one_pass` processing mode (`POWERCONTEXT_SERVER_RUNTIME_ATOMIC_MEMORY_PROCESSING_MODE`), an INFO
`atomic_memory.one_pass` event with `operation` `atomic_memory.one_pass` and `unit` `inference` reports each Source
window. `outcome` is `success` when the window's operations came from the one conversation, or `fallback` when a step's
input exceeded `atomic_memory_input_tokens_limit` and the window was processed per candidate instead;
`fallback_reason` is then `entries_input_over_budget` (step 1) or `operations_input_over_budget` (step 2),
`estimated_input_tokens` is the estimated input of that request, `effective_budget` the limit in effect, and
`token_estimator_id` the estimator used. The event reports how the window was prepared, not that it was published:
`fallback` is logged before per-candidate processing runs and `success` before publication, so a window that fails
afterwards has still emitted it, and a window that fails during the conversation emits none. Processing failure
diagnostics report failures. The default mode emits no such event. The event carries no Source, memory, prompt, or
response content.
For child cancellation, the supervisor emits `artifact_processing.failed` at `INFO` with outcome/category `cancelled`
and diagnostic code `worker_cancelled`. Application spans classify mapped diagnostic codes even when sensitive
exception values are excluded from logs and traces.

At `DEBUG`, `code.*` events retain `seconds` and add `duration_ms`. Their `operation` is the stage name (`code.<stage>`),
matching the span identity; an existing requested query kind moves to `code_operation`. Code diagnostics can include `selected_count`,
`hit_count`, `hit_count_is_lower_bound`, `cache_bytes`, `status`, `limitations`, and `reason`. Where supported by the OS,
`process_lifetime_max_rss_bytes` and `children_lifetime_max_rss_bytes` are process-lifetime high-water marks in bytes;
they are not per-request allocations or simultaneous process-tree totals, and must not be added together.
Failed code stages retain the diagnostic `error_code` and, for domain errors, `status_code`; logs and spans use these
values to distinguish timeouts, conflicts, and invalid requests from internal failures.

Plugin directory changes are recorded as `plugin.changed` events: `plugin_name` is the plugin, `plugin_event` is
`loaded`, `updated`, `removed`, `check_failed`, or `upgrade_failed`, and `version_digest` and `declaration_digest` are
the content and declaration digests of the version that took effect (or that stays in use after a failed check). Failed
checks record only a known failure category, never the exception message. With reloading on, each scan records a
`DEBUG` `plugin.scanned` event whose `scan_ms` is the scan's duration in milliseconds.

Server-created workers use the configured log level and format. Importing or running the Runtime as an SDK does not
configure global logging; an embedding application owns its logging configuration. Logging bootstrap failure does not
fail processing. The Server handler emits at most one content-free `observability.log_failed` notification to stderr
per handler if formatting or writing fails; it does not dump the failed record. Operational logs remain best-effort,
not a durable audit or billing ledger. The identity/error fields are additive; console lines now include identity.

`scope` identifies the owning Scope on scoped Runtime/worker events and on `application.scope.completed`. The latter uses unit `application` and counts per-Scope involvement, including failures/cancellation after dispatch. Multi-Scope requests emit one involvement event per Scope; these must not be summed as unique requests. Scope identity is also available in `powercontext.scope.id` (single owner) and `powercontext.scope.ids` (application selection) span attributes. The [Business and Scope dashboards](reference-observability-stack.md#scope-and-business-dashboards) expose inventory and scoped activity without adding identity metric labels.

## Metrics and readiness

Metrics are enabled by default at `/metrics` in Prometheus format. In `enforced` mode, `/metrics` and `capabilities`
require authentication as a Principal with `server.observe`. See [Troubleshoot](troubleshoot.md).
On API hosts, `/health/live` and `/health/ready` remain public.

The `background` role exposes `/metrics` and public `/health/live` using `POWERCONTEXT_SERVER_HTTP_HOST` and
`POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT` (default `8001`). It has the same metrics authentication and authorization
as the API host, but no business APIs, MCP, Dashboard, OpenAPI, or `/health/ready`.
Give API and background processes different ports when sharing a host.
`POWERCONTEXT_SERVER_METRICS_ENABLED=false` removes `/metrics`; for `background` it also prevents opening the listener.
Scraping this listener does not run API-host model readiness probes.

`/metrics` exposes Prometheus-format metrics by default. An `Accept: application/openmetrics-text` request
negotiates OpenMetrics, including request/application duration exemplars when Server tracing is enabled and the
current trace is sampled. Exemplar trace IDs are not metric labels. Sampling does not guarantee export or retention;
check trace storage before assuming a linked trace exists. Common metrics include:

### Passive observations and freshness

Metrics collection copies existing, bounded, process-local Runtime/Supervisor observations. Collection does not query
the database, scan backlog, refresh readiness, invoke a model, or wait for a worker. Endpoint authentication and
authorization may still perform bounded database reads. Background pending observation, discovery, and readiness
owners produce the observations independently of scraping. A successful scrape therefore proves neither current
dependency health nor fresh backlog data; scraping never invokes a model.

All metric names below start with `powercontext_server_`. Timestamps are UNIX seconds; durations and ages are seconds;
counts count the named unit. State metrics are one-hot: the matching `state` is `1`, the other supported states are `0`.
Absent observations are not healthy zeroes. Counters and histogram buckets are cumulative for the owning process or
Runtime/Supervisor instance and reset when that owner is recreated; scrapes do not reset them. Use counter-aware
`rate`/`increase` functions and preserve scrape target labels such as `instance` and deployment identity.

| Metric suffix | Labels and meaning |
| --- | --- |
| `transport_requests_total`, `transport_request_duration_seconds` | `transport`, `operation`, `outcome`: external requests and duration |
| `application_operations_total`, `application_operation_duration_seconds` | `operation`, `outcome`: application operations and duration |
| `gateway_epoch_reclaim_sweeps_total` | Scheduled Epoch sweeps by `outcome`: `success` (including empty sweeps) or `failure` |
| `gateway_epoch_reclaimed_total` | Epoch records removed by scheduled sweeps, excluding the Gateway startup sweep |
| `service_role_info` | `role`: `all`, `api`, `background`, or `server`; value `1` identifies this process |
| `runtime_ready` | Compatibility gauge: Runtime admission, not full model availability |
| `runtime_readiness_state` | `state`: `unobserved`, `ready`, `degraded`, `not_ready` |
| `runtime_readiness_observed_timestamp_seconds` | Last completed readiness evaluation; absent before evaluation; may include cached results |
| `dependency_state` | `dependency`, `state`: `unobserved`, `disabled`, `ready`, `unavailable`, `timeout`, `misconfigured`, `not_ready`, `degraded`, `leader`, `standby` |
| `dependency_blocking` | `dependency`: `1` when this dependency blocks readiness |
| `dependency_observed_timestamp_seconds` | `dependency`: last completed actual probe; absent before a completed probe |
| `dependency_last_success_timestamp_seconds` | `dependency`: last actual successful probe; absent before success |
| `dependency_probe_duration_seconds` | `dependency`, `outcome`: actual probes, excluding cache hits |
| `telemetry_collection_timestamp_seconds` | Last successful passive snapshot collection; `0` before collection |
| `telemetry_collection_failures_total` | Failed passive collection attempts; the previous observation is retained |
| `telemetry_log_records_dropped_total` | Observed records that the process-owned handler or Worker receiver failed to deliver; clean EOF/reset is not a loss, and unobserved losses are not counted |
| `http_responses_total{operation,status_code}` | Count actual final REST response headers successfully sent to the ASGI server |
| `http_response_observation_enabled` | `1` when this process observes REST responses; `0` for the background-only listener |

Detailed probe observations cover `database`, `inference.generation`, `inference.rerank`, `inference.decision`, and
`inference.embedding`. The same `dependency_state` family also includes bounded aggregate checks for `runtime`,
`artifact_processing_supervisor`, registered `artifact_processing.<family>` values, `access_provider`, and
`authentication_provider`. Detailed Runtime snapshots take precedence over aggregate state for the same dependency;
each dependency has only one one-hot state set. Probe timestamps and durations remain actual-probe observations,
not aggregate evaluation times. Disabled dependencies have no probe timestamps or samples. Probe outcomes are `ready`,
`unavailable`, `timeout`, `misconfigured`, or `cancelled`; cancellation contributes duration but does not replace the
last completed state/timestamp. A cache hit updates neither actual probe timestamps nor histogram counts. One sample is one complete probe refresh;
provider-internal retries, if any, remain inside that duration and are not counted as separate network attempts.
Built-in cached probes normally retain results for 300 seconds, or 30 seconds for `timeout`/`unavailable`; cache expiry
alone does not run a probe. The aggregate evaluation timestamp, probe timestamps, collection timestamp, and Prometheus
scrape timestamp answer different freshness questions.

HTTP response counts exclude health probes, `/metrics`, the MCP mount and internal bridge calls. Declared operation IDs
are bounded labels; unknown paths, unsupported methods and rejections without an identifiable declared route use
`unmatched`. The counter includes authentication and validation rejections, redirects and responses from the outer
exception handler. It records a status only after the ASGI send succeeds. Cancellation or disconnection before headers
has no HTTP code; it does not synthesize `499` or `500`. These are PowerContext's outgoing REST statuses, not upstream
Provider statuses, proxy rewrites or proof that a client received the complete body.

A stream that sends `200` and then fails retains one `200` response observation. The existing transport counter records
the HTTP application's final execution outcome once, including streaming and response background-task failures;
its duration and in-progress gauge extend until that execution returns. Status counts and execution outcomes are
different units of evidence. Access logs remain best-effort body-completion events and can miss an outer exception
handler's response; they are not the source of the response counter. The reference Collector retains their existing
`transport` and `status_code` fields without promoting either to an indexed Loki label.

The enablement gauge distinguishes an enabled process with no observed responses from an old Server missing this
instrument. Status series appear only after that status is observed; counters reset with the process and cannot recover
historical status distributions. A rate needs at least two samples and cannot recover the first observed counter value.
Service shows status rates and process-lifetime response counts. Rates require sufficient samples; missing metrics
or an idle observation do not establish a zero error fraction. Overview's execution failure fraction includes
transport failures and is distinct from an HTTP 5xx fraction. An absent failure series is zero only when an observed,
positive total execution rate supplies the denominator. Background-only processes have no REST traffic to classify.

`powercontext_server_runtime_ready=1` means the Runtime can accept operations. An authentication or access provider
failure alone can leave this gauge at `1` while the Server returns HTTP 503. For the full Server status, use
`powercontext_server_readiness_state`. For the Runtime's last dependency observations, use
`powercontext_server_runtime_readiness_state` and the corresponding freshness metrics. The Runtime state is
`unobserved` until the first evaluation.

### Processing metrics

To alert on a degraded local Artifact Processing Supervisor, evaluate this expression for each `all` or `background` instance:

```text
powercontext_server_dependency_state{dependency="artifact_processing_supervisor",state="degraded"} == 1
```

For each enabled processing family, also alert on `powercontext_server_artifact_processing_supervisor_alive == 0`.
An unexpectedly stopped scheduler task can still report standby. On a standalone `background` instance, a degraded
Supervisor sets `readiness_state{state="not_ready"}` to 1 and `runtime_ready` to 0.

The dependency check covers family discovery failures, errors caught by the Supervisor loop, and workers whose exit cannot be confirmed.
It retains the Supervisor observation when another dependency also fails. The per-family
`powercontext_server_artifact_processing_degraded` gauge measures discovery failures. The overall Server status can
also be `degraded` from an inference failure alone. With metrics enabled, a standalone `background` process evaluates
readiness before opening its listener and every 30 seconds thereafter. Scrape that process's own `/metrics` endpoint
(default port `8001`) to see its Supervisor. A scrape uses the latest evaluation.

The following suffixes have the prefix `powercontext_server_artifact_processing_`. All per-Family series use `family`;
additional labels are listed explicitly. Only registered, validated Family names are exported. No scope, worker,
request, trace, content, provider error text, or database URL is a metric label.

| Metric suffix | Meaning |
| --- | --- |
| `supervisor_present` | Process-level `0`/`1`; API-only absence is not Supervisor failure |
| `supervisor_running`, `automatic_processing_enabled` | Per-Family `0`/`1` lifecycle/configuration observations |
| `supervisor_role` | Additional `state`: `leader`, `standby` |
| `status` | Additional `state`: `disabled`, `leader`, `standby`, `degraded` |
| `max_workers`, `available_workers`, `used_workers` | Configured capacity and current worker slots |
| `ready`, `retry_wait`, `blocked_wait` | Length of the processing queue, failed Scopes waiting for their retry backoff, and blocked Scopes waiting for a recheck, as the Leader's latest scan of the pending Scopes observed them; zero on a standby |
| `unacknowledged_requests` | Pending Scope count from the latest durable pending snapshot, not the number of request generations or a scrape-time query |
| `requested_snapshot_timestamp_seconds` | Database UTC time of that pending snapshot, in UNIX seconds; `0` before observation |
| `pending_observation_failures_total` | Failed background pending observations, including timeouts; the previous pending Scope count and snapshot timestamp are retained |
| `observed_pending_scopes` | Number of retained first-observed pending keys, bounded to 1000 |
| `oldest_observed_pending_age_seconds` | Approximate local age lower bound for retained pending generations, in seconds; `0` if none retained |
| `last_acknowledgement_timestamp_seconds` | Last verified durable acknowledgement; `0` before any acknowledgement |
| `discovery_seconds`, `last_invocation_seconds` | Legacy latest discovery/invocation duration gauges |
| `completed_total`, `failed_total`, `timeouts_total` | Legacy acknowledged, failed, and timed-out invocation counters |
| `attempt_duration_seconds` | Additional `outcome`: duration of each worker attempt, including retries |
| `discovery_duration_seconds` | Additional `outcome`: duration of each discovery pass |
| `errors_total` | Additional `category`: bounded error categories listed in the log contract above |
| `retries_total` | Additional `reason`: `failure`, `conflict`, `blocked`; retry scheduling decisions, including block rechecks and overflow |
| `admission_blocks_total` | Observed blocked admission decisions; repeated decisions may count again |

Durable pending observations run periodically, independently of worker capacity, with a default interval of 30 seconds
and a 2-second deadline per observation. A full set of occupied worker slots does not pause this observation.
Failures preserve the last successful snapshot and increment `pending_observation_failures_total`; a fresh collection
or scrape does not make that snapshot fresh. These reads run in the background, never during metrics collection.

The pending snapshot reads the existing processing intents and counts pending Scopes for the binding. It does not
store a timestamp per request generation or require a new table or schema migration. Query work scales with the
binding's intents; the retained aggregate snapshot uses O(Families) memory. Before the first successful observation,
a zero snapshot timestamp means unobserved, even when count gauges are zero. Restart and leadership changes require
fresh observations; do not interpret retained or missing measurements as current durable backlog truth.

`oldest_observed_pending_age_seconds` is an approximate **local lower bound**, measured from first local observation
of up to 1000 retained admitted keys. It tracks locally observed pending generations, not request creation time or
exact durable backlog age. Membership may be stale between discovery passes while the local age advances. Unseen
keys can be older; acknowledgement or eviction can remove local observations. Restart and leadership changes reset
this local history. A local age of `0` does not prove an empty durable backlog, and a large value alone never implies
a stall: processing may still be making verified acknowledgement progress. Use pending evidence, snapshot freshness,
verified acknowledgement progress, and startup grace together.

Attempt outcomes are `success`, `hold`, `noop`, `failure`, `cancelled`, `blocked`, `deferred`, `cursor_conflict`, `head_conflict`,
and `leadership_lost`. Discovery outcomes are `success`, `failure`, `cancelled`, and `leadership_lost`. The duration
histograms expose `_bucket`, `_count`, and `_sum`; bucket boundaries are 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1,
2.5, 5, 10, 30, 60, and `+Inf` seconds. `_count` counts attempts/passes, not unique requests or business successes.
A retry contributes another attempt. `hold` and `noop` remain distinct from business success. The legacy
`completed_total` counts verified durable acknowledgements and can include acknowledged holds/no-ops; it is not an
attempt-success or produced-artifact counter. Neither histogram nor acknowledgement counter is a billing ledger.

### Dashboards and alert rules

Choose and record explicit operator thresholds for scrape failure, collection age, probe age, requested-snapshot age,
startup grace, and time without acknowledgement. These are deployment-specific alert policies, not built-in defaults.
For example, an operator may select 120 seconds for collection freshness, 600 seconds for probe freshness, and 900
seconds without acknowledgement while pending work exists; validate those choices against scrape cadence, readiness
traffic, schedules, and expected worker duration. Do not apply a 600-second probe rule to a host that never runs probes.

- First check Prometheus `up`, collection freshness, and collection failures. A fresh scrape can contain an old snapshot
  after collection failure. Missing or zero timestamps need an explicit unobserved branch, separate from stale data
- For dependency alerts, require an observed, sufficiently fresh state. Treat `disabled`, `unobserved`, stale, degraded,
  and unavailable separately; optional-provider failure should not automatically page as database failure
- Separate stopped processing from stalled processing. With a fresh collection, `supervisor_present=1` and
  `supervisor_running=0`, alert on stopped processing when retained local work or a sufficiently fresh positive
  `unacknowledged_requests` snapshot establishes pending work. Do not require a running Leader for this rule. If only
  stale last-known pending evidence remains, report stopped processing with uncertain backlog and investigate;
  a missing target is handled separately through `up`
- For a running Leader, gate possible-stall alerts on a fresh collection and pending-work evidence: current
  `observed_pending_scopes>0` or `used_workers>0`, or a nonzero, sufficiently fresh
  `requested_snapshot_timestamp_seconds` with `unacknowledged_requests>0` from the same target/Family.
  Require sustained pending work and no verified acknowledgement progress for the chosen interval, allowing a startup
  grace period after restart or leadership change. Use `last_acknowledgement_timestamp_seconds` and changes in
  `completed_total` to assess verified progress; process exit or successful attempt duration is not acknowledgement.
  For example, after the startup grace period, 900 seconds of sustained pending evidence without acknowledgement
  can indicate a possible stall; an old locally observed key while acknowledgements advance does not.
  A zero acknowledgement timestamp means never acknowledged, not a UNIX-era outage: use the grace period and a
  sustained observation window instead of subtracting zero from the current time. Account for clock skew when
  comparing timestamps, and do not treat missing observations as zero
- Durable pending observation continues when worker slots are full; observation failures can still leave stale data.
  A stale snapshot must not suppress a possible-stall alert supported by current retained work and absent verified
  progress. The durable count is a last-known background observation; local retained keys and worker slots are not
  a complete durable backlog. `oldest_observed_pending_age_seconds` is only supporting context, never an independent
  stall trigger or a substitute for acknowledgement progress and freshness
- Keep idle healthy instances quiet. Automatic processing disabled is configuration, standby is expected, and missing
  API-only Supervisor data is not a zero-capacity outage. Stale pending snapshots without current local evidence merit a freshness diagnostic, not a
  fabricated backlog conclusion. Watch blocked waits, admission blocks, retry reasons, errors, and worker utilization
- Scrape API and background targets separately. Do not add API and background backlog snapshots or leader and standby
  counts for the same deployment/Family. Select the current running leader for backlog/capacity dashboards; preserve
  deployment/group boundaries when combining Families. Counter rates are process-local and may need aggregation
- With `POWERCONTEXT_SERVER_RUNTIME_ARTIFACT_PROCESSING_QUEUE=database` or `redis`, standby processes run Workers too.
  `used_workers`, `available_workers`, `completed_total`, `failed_total`, `timeouts_total`, the attempt histogram, and
  `last_acknowledgement_timestamp_seconds` describe the scraped process. Add the counts of all background targets of
  the deployment, take the latest acknowledgement time among them, and assess acknowledgement progress over all of
  them, not on the Leader alone. `ready`, `retry_wait`, `blocked`, `blocked_wait`, `unacknowledged_requests`, and the
  discovery values are still produced by the Leader only: read them from the target that reports `leader`
  across role transitions, but the same target must never be scraped twice into the same total
- Alert on increasing pending-observation failures, collection failures, and dropped log records. OTLP SDK queue occupancy and exporter drop counts
  are unsupported here: their absence means unavailable telemetry, not zero pressure or zero loss. Inspect the
  collector/backend's own diagnostics when investigating trace delivery

See [Configuration](configuration.md) for endpoint settings and [Troubleshoot](troubleshoot.md) for recovery.

## Provider call observations

With Server metrics enabled, Runtime-owned inference adapters observe provider HTTP exchanges and final model
operations. Readiness probes are excluded. The optional Runtime observer does not configure SDK logging or tracing.
Custom inference bindings and clients retain their existing behavior and own their observation wiring.

With inference privacy protection enabled, HTTP observations wrap the wire delegate inside the protection boundary.
Rejections before send produce no HTTP exchange. Responses withheld before release retain their actual HTTP status,
while the final model operation records the failure.

| Metric (prefix `powercontext_server_provider_`) | Meaning |
| --- | --- |
| `http_attempts_total{provider,capability,execution,outcome,retry}` | An HTTP exchange that reached response headers or failed before headers; `execution` is `parent` or a received `worker` report |
| `http_responses_total{provider,capability,execution,status_code}` | Actual received response headers, including redirects; timeouts, connection failures and cancellations before headers have no invented status |
| `http_header_duration_seconds{provider,capability,execution,outcome}` | Seconds until headers or pre-header failure; excludes body reading |
| `operations_total`, `operation_duration_seconds` | Final generation/embedding adapter outcomes and full duration, including retries, response-body reading and output validation |
| `business_errors_total{provider,capability,execution}` | Explicit provider business rejection, currently MiniMax native embedding; numeric codes are available in logs/traces instead of unbounded metric labels |
| `http_observation_supported{provider,capability,execution}` | `1` when composition exposes an observable owned HTTPX transport, `0` when unavailable; neither value reports provider health |
| `worker_reports_total{outcome}`, `worker_report_timestamp_seconds` | Received/missing reports and Unix seconds of the latest received report; zero timestamp is unobserved |
| `observations_dropped_total{execution}` | Events omitted by bounded collectors; a positive count means incomplete coverage |

`provider` is the SDK's declared system, normalized to a finite vocabulary or `other`; it is not inferred from a URL
or arbitrary model name. `capability` identifies the generation or embedding protocol; rerank and decision tasks
that use generation remain generation calls. Scope, request, worker, model and endpoint identities are not metric labels.

For SDK-marked `429 → 429 → 200`, expect three HTTP attempts, two attempts marked `retry`, and one successful final
model operation. The marker comes only from the SDK's explicit `x-stainless-retry-count`; a missing marker is `unknown`.
Batching, model-output correction and redirects are not guessed to be SDK retries. Each redirect exchange retains its
SDK marker. Existing timeout, retry, proxy, redirect, TLS and connection-pool settings are preserved.

HTTP 200 followed by a body/validation failure retains its HTTP 200 observation and a separate final model failure or
timeout under the adapter's existing error mapping. MiniMax HTTP 200 with nonzero `base_resp.status_code` also increments
the business-rejection counter. Provider messages, content, credentials and URLs are excluded from these observations.
Events `provider.http.completed`, `provider.operation.completed` and `provider.business.completed` use unit `dependency`,
the same bounded outcome/error vocabulary, duration in milliseconds, and the existing bound log/trace identities.
Recorded spans receive matching content-free events; sampling and storage are separate from having correlation IDs.

When Source processing stops for a model dependency, `processing.dependency.interrupted` reports
`model_capability`, `stage`, `reason` (`transport`, `429`, `5xx` or `shared`) and the remaining local wait in
`retry_delay_seconds`. `processing.recovery.failed` identifies a coordination failure by exception type.
Neither event includes model content, addresses, credentials or the dependency key. A dependency interruption
preserves the pending Scope request and any committed request and token charges.

Native workers collect at most 128 aggregate keys per attempt and return fixed histogram buckets on completion or
failure. The parent merges each report once; repeated scrapes do not re-count it. Worker metric timestamps/rates show
when the parent received observations, not when the remote calls occurred. Running workers have not reported yet;
crashes or forced termination can produce `missing`, which must not become healthy zero. Collector loss is explicit.
Reports do not prove durable acknowledgement or Artifact production. Custom launchers must supply their own reports.
Counters and cumulative histogram distributions belong to the parent process lifetime and reset on restart.

The Providers dashboard starts with selected-window calls, current-process cumulative calls, success/failure/cancelled
fractions, P50/P95 latency, and Worker report coverage. Trend panels separate outcomes, parent/worker execution, latency
and HTTP status. Window counts use counter increases over the selected range. The cumulative call value is independent
of the time picker and resets when the service restarts. Latency stays unknown without completed samples or sufficient
scrapes.

Worker report coverage uses `received / (received + missing)` in the same window. Running workers have not reported and
are outside this fraction; it is not a Provider success rate. Counter increases use scrape extrapolation, so window
counts can be fractional. Batches before the first scrape cannot be reconstructed.

Click a trend point to open logs from five minutes on either side. The log panel applies the point's instance, role,
Provider and capability, then shows per-call duration, HTTP status or final model outcome. Expand a record to open its
trace. Exact-instance filtering requires `service_target` to match the Prometheus `instance`. Missing logs or traces
remain an evidence gap; an ID alone does not establish sampling, export or retention as the cause.

## Gateway telemetry [#gateway-telemetry]

The Rust Gateway exports process-local OpenMetrics at `/gateway/metrics`, and at `/metrics` when running
standalone. With Core forwarding over UDS, `/metrics` continues to use the Server's authentication and metrics
handler. The [reference stack](reference-observability-stack.md) can scrape the Gateway under
`job="powercontext-gateway"`.

The Server logs `gateway_epoch.reclaim.completed` for failed or nonempty scheduled sweeps
(`operation=gateway_epoch.reclaim`, `unit=background`). A success reports the number deleted in `result_count`;
a failure emits a warning without database error text and the next sweep runs at the regular interval.

The `powercontext_gateway_` prefix identifies these metric families. The `route` label uses `chat_completions`
or `responses`.

- With Epochs enabled, `epoch_cleanup_attempts_total{outcome}` counts ownership cleanup attempts, including retries.
  Outcomes are `success`, `unavailable` (temporary failure) or `rejected` (no retry). Failure warnings identify
  the attempted step and error class, not the Session or owner. Startup reclaim failures log a separate warning.
- `calls_total` groups managed model calls by route, turn kind, execution terminal, and send outcome.
  Turn kinds are `user_turn`, `tool_continuation`, `assistant_only`, and `empty`. The `outcome` label uses
  `no_send` (no send attempted), `definitely_not_sent` (confirmed unsent), `possibly_sent` (possibly sent without
  a complete response), `upstream_error` (response with HTTP status 400 or higher), or `response_received`
  (other complete upstream responses). Invalid ingress and extraction requests are outside this counter.
  `attempts_total` counts executor handoffs by route and attempt outcome.
- `in_flight` covers model ingress through framework body observation when available. `admitted_in_flight` counts
  the subset with a validated Core send admission. These process gauges do not establish delivery to the client.
- `tokens_total` sums known and reconciled usage by completeness at call completion.
  `tokens_missing_total` counts missing usage at that same boundary. For upstream activity, use
  `attempt_tokens_total{direction}` for the token sum and
  `attempt_token_observations_total{direction,observation}` for coverage. Both update for complete adapter responses
  (`delivered` or `upstream_error`) and interrupted attempts with valid usage already received. Adapter responses can come from a non-HTTP
  transport. Each direction (`input`, `output`, `cache_read`, `cache_write`) counts a response as
  `known` when the provider reported that value, including an explicit zero. Other complete responses count
  as `missing`.
  Input includes cache reads when reported under the OpenAI contract. Cache writes can remain unknown.
- `call_duration_ms`, `attempt_duration_ms`, `response_first_byte_ms`, `release_decision_ms`,
  `release_authorized_ms`, `prepare_duration_ms`, and both `check_before_*_duration_ms` are histograms in
  milliseconds. Their largest finite bucket is 180,000 ms. Response first byte measures from transport start
  to the first nonempty HTTP body chunk or converted WebSocket event, which can carry protocol metadata. Release milestones are elapsed
  from request-control creation.
- `request_body_bytes` measures the final HTTP body or serialized WebSocket model message handed to the
  transport per attempt. It excludes framing and headers. The [attempt record](gateway-evidence.md) distinguishes
  a full message from a continuation and a local write from a received model event.
  `response_complete_ms` measures the time from HTTP send start to body EOF. Both histograms are unlabelled.
- `upstream_events_total` counts attempts numbered two or higher (`retry`), observed HTTP headers
  (`http_response`), and blocked, withheld, expired or Core-rejected calls with zero attempts (`pre_send_block`).
  At attempt observation, `upstream_http_responses_total{route,status_class}` counts attempts with observed
  HTTP response headers. The classes are `1xx`, `2xx`, `3xx`, `4xx`, `5xx`, and `other`.
  `upstream_http_rate_limited_total{route}` counts HTTP 429 responses, a subset of `4xx`. An attempt can
  report headers even when the response body is incomplete.
  `cache_responses_total{population}` counts complete adapter responses (`complete`), responses with paired
  known input and cache reads (`paired`), responses with any known cache read (`read_known`), and responses
  with positive cache reads (`hit`). Independent SSE streams missing a protocol terminal remain outside these
  populations and the provider cache populations. Their known token usage still counts.
  `cache_reuse_tokens_total` sums input and cache-read tokens from the same paired responses by `direction`.
  `delivery_events_total` counts observed local delivery milestones by `boundary`.
- `protocol_responses_total{route,result}` records model completion separately from HTTP completion on independent routes.
  `delivered_cache_responses_total{population}` counts completed, locally delivered model steps. Use `hit / read_known`
  for request hit rate and `paired / complete` for usage coverage. For those paired samples,
  `delivered_cache_tokens_total{direction}` reports `input`, `cache_read` and `uncached`. Divide the summed cache reads
  by the summed inputs for the token-weighted share. A zero denominator means no data.
- `provider_tokens_total{purpose,direction}` counts known attempt usage separately for `main`, `internal`, `recall_aux`
  and `prefix_extract`. `provider_token_observations_total{purpose,direction,observation}` counts `known` and `missing`
  observations for `input`, `output`, `cache_read` and `cache_write`, including interrupted attempts. Attempts proven
  unsent are excluded. `provider_cache_responses_total{purpose,population}` and
  `provider_cache_tokens_total{purpose,direction}` report complete adapter responses by purpose, including upstream
  errors. They use the same populations and paired token directions as the delivery metrics. Pairing requires known
  input and cache reads with reads no greater than input. Include ordinary extraction observed at Core when comparing
  total task costs. Count each prefix call only once.
- `capture_events_total{event}` reports `queued`, `started`, `retry`, `accepted`, `skipped`, `failed`,
  `prefix_saved`, `prefix_found` and `prefix_missing`. Finding a handle proves only that the local entry was available.
  Divide the increase in `capture_queue_wait_ms_total` by the increase in `started` for average queue delay in ms.
- `context_disambiguation_enabled` reports effective process configuration (1 on, 0 off).
  `main_call_duration_ms{route}` measures completed main pipeline duration in milliseconds, including tool continuations.
  `recall_queries_total{route,path}` counts each eligible user turn once by initial path.
  `rewritten_prepare_total{route,result}` counts recorded results for changed queries, including refreshes.
  `recall_rewrite_total{route,result}` counts auxiliary recall decisions.
  `recall_aux_calls_total{route,terminal}`, `recall_aux_attempts_total{route,status}`,
  `recall_aux_cache_tokens_total{route,direction}` and `recall_aux_cache_responses_total{route,usage}`
  count auxiliary calls, their transport attempts, paired cache tokens and cache usage coverage.
  `recall_aux_duration_ms{route}` and `recall_aux_attempt_duration_ms{route}` record auxiliary pipeline and attempt duration in milliseconds.
  `rewritten_context_bytes{route}` records reusable context size in UTF-8 bytes for changed queries.
  On sampled traces, `recall_path`, `recall_rewrite`, `prepare_prepared`, `prepare_empty`, and `prepare_failed`
  support search by observed path, decision and outcomes. `before_send_result`, `context_handoff` and
  `model_send_outcome` describe gate and transport observations. The `phases_truncated` flag marks traces where the bounded phase buffer filled.
- `prepare_total` counts preparation decisions as `hit_replay`, `prepared`, `skipped`, `failed`, or `empty`.
  `injected_bytes_total` and `injected_contexts_total` count UTF-8 bytes and declared blocks at send admission.
  `context_refresh_total` counts recovery after a stale prepared-context binding.
- `blocked_total` groups blocks and Core request-level rejections by `local`, `core_send`, or `core_release`.
  `withheld_total` groups withholds
  by retryability. `degraded_total`, `send_indeterminate_total`, `evidence_dropped_total`, and
  `evidence_write_failed_total` count degraded calls, calls possibly sent without a complete response, stdout
  evidence queue drops, and stdout evidence write failures respectively.
- `otlp_enabled{signal}` is `1` when the signal exporter is active and `0` otherwise.
  `otlp_queued_events{signal}` measures events waiting for export. `otlp_queue_dropped_total{signal}`
  counts events rejected at queue admission. `otlp_exported_events_total{signal,result}` counts individual
  events in export batches as `success` or `failed`. The `signal` is `logs` (records) or `traces` (spans).
  A successful batch received HTTP 2xx from the receiver. The exporter does not inspect partial-success
  response bodies. Check Loki or Tempo separately to verify records or spans are queryable.

Set `PC_GATEWAY_OTLP=on` to enable OTLP/HTTP JSON traces and configure `OTEL_EXPORTER_OTLP_ENDPOINT` with the
receiver base URL. For a full traces URL, set `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`. Use
`OTEL_EXPORTER_OTLP_HEADERS` or `OTEL_EXPORTER_OTLP_TRACES_HEADERS` for export credentials.
A valid version-00 `traceparent` supplies the parent and sampling flag. Calls without a valid parent start a
Gateway trace when export is enabled. The `gateway.model_call` span uses the evidence `call_id` as an attribute.
Child spans cover classification, enrichment, checks, upstream attempts, and framework delivery as observed.
Export uses a bounded, best-effort queue. An exemplar identifies a sampled call whose trace may still be pending or
may have been dropped. Metrics and spans exclude bodies, credentials, model names, raw URLs, and conversation IDs.
Call identity appears in spans, and trace IDs appear in exemplars. These observations do not establish billing,
token savings, or task success.

Set `PC_GATEWAY_OTLP_LOGS=on` to send Gateway evidence logs to the same Collector. The reference stack stores
these records in Loki with the service label `powercontext-gateway`. See [Gateway evidence](gateway-evidence.md)
for the record format, trace navigation and delivery limits.

## Tracing

Install the `tracing-otlp` extra, enable `POWERCONTEXT_SERVER_TRACING_ENABLED=true`, and configure an OTLP HTTP
receiver. Follow the complete [Phoenix](trace-with-phoenix.md) or [Langfuse](trace-with-langfuse.md) procedure.
Without the extra, enabling tracing fails at startup. PowerContext traces its own transport, application, and model
calls; tracing does not capture unrelated host model calls automatically. Model spans disable automatic exception events
and status descriptions so provider error bodies cannot export Source, prompt, or response content; only a bounded
`error.type` and error status are retained.

For environment-file deployments, put the tracing and OpenTelemetry variables in the explicit file passed to the
Server. See [environment configuration](../get-started/configure-server-environment.md) for precedence rules.

### Background service and observation freshness

Split API/background roles require OceanBase. SQLite and embedded seekdb retain the `all` role.

The `background` role exposes only `/health/live` and `/metrics` on `HTTP_HOST` and the separate
`POWERCONTEXT_SERVER_METRICS_BACKGROUND_PORT` (default `8001`). It does not expose business APIs, MCP, the dashboard,
or OpenAPI. API/all roles continue using their normal HTTP port. Disabling `METRICS_ENABLED` also disables the background
HTTP listener. Authentication and `server.observe` authorization use the same Server profile as the API metrics endpoint;
non-loopback binding follows the existing Server bind policy. Configure the metrics port in the background environment
file when multiple processes share a host.

When metrics are enabled, readiness is evaluated at startup and every 30 seconds. Scraping metrics never invokes a
model, pings the database, or refreshes readiness. Inference probes retain their existing 300-second normal and 30-second
transient caches. `readiness_evaluated_timestamp_seconds` dates the aggregate evaluation, not a fresh provider request;
this timestamp does not bypass or describe the age of an individual cached probe.

| Metric (prefix `powercontext_server_`) | Interpretation |
| --- | --- |
| `readiness_state{state}` | One-hot `ready`, `degraded`, `not_ready`; it follows the same merged aggregate as `/health/ready`, including access and authentication provider failures. The compatible `runtime_ready` still means able to accept operations |
| `dependency_state{dependency,state}` | One-hot bounded results merged with detailed Runtime observations described above. Aggregate-only checks include runtime, supervisor, access and authentication providers; config echo such as `access_mode` stays absent. Detailed disabled/unobserved dependencies retain their explicit states |
| `readiness_evaluated_timestamp_seconds` | Unix seconds of the latest aggregate evaluation, which may use cached probes |
| `artifact_processing_supervisor_alive`, `artifact_processing_leader`, `artifact_processing_degraded` | Local supervisor task, held fence, and discovery health, by registered family. `artifact_processing_degraded` is `1` during database backoff and until the supervisor checks its term after reconnecting. For other discovery errors it switches to `1` after 3 consecutive discovery failures and clears after 2 consecutive tick-spaced successes (or immediately after a successful pass that fills the family's discovery capacity). The first 2 failures still appear in `errors_total`, the `failure` outcome of `discovery_duration_seconds`, `observation.last_failure`, and `artifact_processing.failed` logs, but not in `artifact_processing_degraded` or `/health/ready` |
| `artifact_processing_blocked` | Number of policy-blocked Scopes that the Leader's latest scan found waiting for a recheck; not worker failures |
| `artifact_processing_discovered_timestamp_seconds`, `artifact_processing_unacknowledged_observed_timestamp_seconds` | Unix time of the last successful discovery pass and last unacknowledged-count query, respectively; they are different observations |
| `artifact_processing_last_success_timestamp_seconds` | Latest supervisor-verified acknowledgement, not merely child return |
| `artifact_processing_oldest_observed_pending_timestamp_seconds` | Earliest time at which this Leader's scans first saw a request that is still pending; zero means none observed |
| `artifact_processing_invocation_duration_seconds{family,outcome}` | Histogram of finalized invocation attempts including launch, execution and acknowledgement. A `deferred` outcome and its later retry are separate samples |
| `model_usage_queue_depth`, `model_usage_queue_capacity` | Parent-process recorder queue and capacity in original records; excludes the in-flight batch (up to 32 records) and child queues |
| `model_usage_dropped_records_total`, `model_usage_write_failures_total` | Original records dropped or whose writes failed/have indeterminate outcomes, including received child counters; a failed batch counts every original record, not one transaction; best-effort statistics, not billing |
| `model_usage_worker_reports_total{outcome}` | Invocation attempts with `received` recorder counters or `missing` observations; missing does not mean zero losses |
| `metrics_collection_failures_total` | Failed processing snapshot refreshes; an old snapshot can remain visible |

Processing timestamps use `0` for an observation that has never occurred. All counts, histograms and timestamps belong
to the current process/supervisor lifetime and reset or disappear on restart/removal. The pending timestamp is a local
lower bound on unfinished-work age, not the oldest durable Source or a complete database backlog: undiscovered work,
the bound on retained first sightings, a restart and a change of Leader can remove its history. Combine it with backlog counts and observation freshness.
A healthy idle worker need not have a recent success. Use pending work plus stalled progress/freshness as alert conditions;
keep policy blocks separate from outages. Invocation outcomes are `success`, `failure`, `blocked`, `cancelled`, `conflict`
and `timeout`; a slot retained for leadership cleanup is not counted again as a completed reap.

The Processing dashboard starts with running tasks, queued tasks, the concurrent execution limit, results awaiting
confirmation, failure/timeout fractions and P50/P95 latency. Results awaiting confirmation counts Scopes whose backend
processing result has not been confirmed as written; a sustained positive value can indicate work stuck in the final
confirmation stage. Queued work includes locally admitted Scope tasks waiting for dispatch or retry. The concurrent
execution limit is configured capacity, not a thread or child-process count. Trends cover the
local queue, results awaiting confirmation, execution outcomes, duration and concurrent usage. Only families with waiting or
unacknowledged work appear in the by-family summaries. A policy block is not a failure; acknowledgement does not prove
Artifact production.

The dashboard labels a policy block as “被规则阻止” (“blocked by a rule”). It is not a Worker crash and does not create
another failure; it means the same Source frontier has reached its retry or resource allowance and the system stopped
starting more model work. Common `error_code` values are:

- `window_attempt_limit`: the same frontier has used three attempts and has not completed. Attempts that lost a
  Topic head conflict to a concurrent replace or Dream are not counted. Request and token budgets may still be available.
- `invalid_topic_placeholder` or `invalid_topic_coordination_content`: the frontier used its three attempts and the
  final one was rejected with this [recoverable code](#topic-generation-rejection-codes). When the final attempt failed
  for another reason, the block reports `window_attempt_limit` even if an earlier attempt was rejected with one of
  these codes.
- `window_provider_budget_exceeded`: the same frontier reached its request or token budget.
- `source_complexity_limit`: the Source window exceeds the processing limit.

Start with the `scope`, `source_after`, `source_through`, `attempts`, `requests` and `tokens` in the “被规则阻止” panel,
then expand the record for `last_error_code`, `last_error_stage`, `last_error_worker_id` and `last_error_trace_id`.
Filter all processing logs by the same Scope and inspect `artifact_processing.failed` or
`artifact_processing.worker.failed` to identify the last model, input or execution error. If no trace exists, keep the
trace evidence unknown.

After repair, the backend rechecks metadata after about five minutes, on the next automatic admission, or on a new
explicit flush. If the allowance and input conditions changed, processing can resume without a restart. Refreshing the
page, repeating a flush and restarting the process do not reset the allowance; there is no retry/reset API. A durable
input defect must be handled within the Topic Memory operational boundary, not by skipping evidence or pretending the
attempt succeeded.

A by-family row opens logs for that instance and family. Logs show queue, dispatch, Worker return, acknowledgement and
completion events with available event duration, queue wait, worker identity and trace identity. Expand a record to open
its trace. Links and logs still require `service_target` to match the Prometheus `instance`. Missing logs or traces remain
an evidence gap; an ID alone does not establish sampling, export or retention as the cause.

The worker passes these access and database error codes to the supervisor without a Principal, binding,
exception message or credential. Unclassified failures use `processing_failed`.

| `error_code` | `error_category` |
| --- | --- |
| `access_denied`, `database_access_denied` | `authorization` |
| `access_identity_required` | `authentication` |
| `access_unavailable`, `target_identity_unavailable` | `dependency` |
| `storage_lock_contention` | `conflict` |
| `storage_connection_unavailable` | `unavailable` |
| `domain_validation_failed`, `projection_verification_failed` | `internal` |

A failed or lost database connection is `unavailable`. An unavailable authorization service or an unverifiable
database identity is a `dependency` failure.

For the Memory family, `GET /v1/capabilities` reports the latest observed failure in
`extraction.observation.last_failure`. Its `code` can be any of the six database error codes above.
Use `stage` to distinguish worker execution, supervision, lease renewal and Scope discovery.
A later success does not clear this historical observation.

Per-Scope retry diagnostics in the statistics API are read from the Scope's processing intent, which keeps the latest
failure only; they are not an audit history;
see [Scope and business dashboards](reference-observability-stack.md#scope-and-business-dashboards).

`last_error_worker_id` identifies the failed execution. Optional `last_error_trace_id` reuses that execution's existing
trace ID when the tracing adapter exposes one. They are stored with the failure on the Scope's processing intent, so
they survive restarts and leadership changes and are retained through policy blocks and resumed execution until
verified acknowledgement; the next running worker does not replace them, and a later failure does. A failure before a
Worker was started carries the identity of its claim and may have no trace ID.
A trace ID does not prove sampling or storage. These identities
are available in the Scope statistics response and evidence links, never as metric labels.

Processing labels use registered family names and bounded outcomes, never scope/worker/request identities. Scrapes read
in-memory snapshots; the queue, retry and running values are counts the Supervisor already holds, so a scrape does no work that grows with the database.
Built-in spawned workers return two cumulative loss counters after recorder shutdown, on both success and failure.
The owning supervisor adds each attempt's counters once, independently of acknowledgement and tracing configuration.
Multiple recorders opened during one child invocation contribute to the same report. Scrapes do not recount reports.
Child queue depth/capacity are not live measurements in this endpoint. A running child has not yet reported; a crash,
forced termination, or invocation that never observed a recorder produces a `missing` report rather than known zero losses.
This projection is not durable: parent restart or a lost child report can lose observations. Custom launchers must supply
their own report and observer wiring. An API-only process cannot observe another background service's children.
Scrape every deployed API/background target and keep role/instance attribution in target labels. An absent target or
missing sample must not be interpreted as zero failures. Do not sum process snapshots as if they were one durable ledger.

### Worker execution traces and integration coverage

With tracing enabled and `tracing-otlp` installed, Server-composed workers capture only W3C `traceparent`/`tracestate`
at each dispatch. With `POWERCONTEXT_SERVER_RUNTIME_WORKER_REUSE=true` on Linux, a child keeps its provider and
resource until retirement. Each assignment replaces the previous trace context, including when no parent is present.
Spans can be exported in batches across assignments. Each execution joins its own supervisor trace and instruments its real
family or Topic Memory model composition. Memory processing includes the existing commit stages; Topic Memory adds
`topic_memory.prepare` and `topic_memory.commit`. Explicit Dream dispatch — including the Topic Memory dream branch —
runs under the same child span and shares the same model instrumentation, so instrumented model spans appear for both. The child `artifact_processing.worker.execute` span describes a child
result; the supervisor acknowledgement remains the evidence of verified business completion.

A scheduled/coalesced invocation starts an independent supervisor trace. It does not inherit a capture request ID,
keep an HTTP request open, or claim a durable causal link to all contributing Sources. No incoming context is persisted
for replay. Custom launchers own their bootstrap; SDK-only composition stays unconfigured unless an embedding application
supplies the optional worker wrapper. Parent-based sampling decisions propagate to the child. Child export/shutdown is
best-effort, with at most a one-second shutdown wait; forced termination can leave incomplete spans. Missing exporters
still fail an explicitly configured Server at startup, while child telemetry setup/export failure cannot change its domain result.

| Integration boundary | Coverage |
| --- | --- |
| HTTP and MCP ingress/internal bridge | Existing W3C propagation and logical-operation semantics; infrastructure scrapes are excluded |
| Python Client | Existing outbound spans and context injection under the application's configured provider |
| Pydantic AI capability | Real Agent/capability and Python Client propagation validated against a local HTTP Server/OTLP receiver; fixture model, not an external provider acceptance claim |
| Built-in Memory and Topic Memory spawn workers | Real entrypoints, local provider HTTP success/timeout, child spans and OTLP reception verified |
| Other native host integrations | Host diagnostics remain available; automatic host trace propagation is not claimed by this coverage |

OTLP tests use an actual local protobuf HTTP receiver, not a production trace database. To validate storage and backend
queries, follow the Phoenix/Langfuse instructions or the chosen backend's deployment procedure. Metrics dashboards,
trace storage, log shipping and alert delivery are separate deployment capabilities.

### Final retrieval observations

`retrieval.completed` observes the final application result after filtering and assembly. It reuses the active request/trace/Scope context and emits no query, result content, or arbitrary provider error. `retrieval_family` is one of the supported builtin families, `context`, or `other`. `retrieval_outcome` is `nonempty`, `empty`, `failure`, or `cancelled`; the ordinary `outcome` remains `success` for both nonempty and empty results. `result_count` is the number of final returned entries, and is omitted for context preparation and failures. JSON and console output use the same allowlist.

`powercontext_server_retrieval_requests_total` and `powercontext_server_retrieval_duration_seconds` use only bounded operation/family/outcome labels. The histogram unit is seconds; log duration is milliseconds. They count application dispatch once across an MCP internal HTTP bridge. Entry authentication/validation rejections remain transport observations. Empty/nonempty cannot establish semantic relevance or host adoption. Cancellation is counted separately and still propagates. Metrics reset with the process and logs remain best-effort.

### Direct Artifact read observations

`inference.budget.rejected` records one inference request rejected before dispatch: `operation` is the protected generation operation, `stage` is a Topic Memory stage (empty elsewhere), `budget_dimension` and `budget_phase` name the failing dimension and dispatch phase, `estimated_value`, `limit_value`, and `budget_unit` carry the bounded comparison, `estimator_id` and `estimator_version` name the estimator, and `outcome` is always `rejected`. The record carries no Prompt, message, evidence text, or Scope content, and one exception produces at most one record.

`artifact.read.completed` observes dispatched `get_artifact` and `get_artifact_revision` operations after the conditional-read decision and response assembly. The `family` field is a supported Artifact read family or `other`. The string field `read_outcome` is `success` when content is returned, `not_modified` for HTTP 304, `failure`, or `cancelled`. A 304 keeps the ordinary `outcome` as `success`. Failures retain the mapped `error_code`, `status_code`, and bounded `error_category`. JSON and console output share the allowlist; the reference Collector retains `read_outcome` as a structured field, not an indexed label.

`powercontext_server_artifact_read_duration_seconds` is a histogram in seconds with bounded `operation`, `family`, and `outcome` labels; its `_count` series provides completion counts for each read outcome. Log `duration_ms` uses milliseconds. Timing covers application dispatch and excludes host network time. HTTP/MCP observes each application dispatch once, including conditional reads. Entry authentication/validation rejections remain transport observations. The bound request, Trace and Scope identities are reused only in logs and traces. No content, Artifact ID, ETag, query, or credentials are recorded.

Exact reads do not enter the retrieval denominator or establish semantic relevance or host adoption. Profile reads inside `prepare_context` are not timed individually. Cancellation propagates, telemetry failure cannot change the read result, metrics reset with the process, and logs remain best-effort. A missing series is unknown, not zero reads.

## Topic generation rejection codes

Topic processing may report `invalid_topic_placeholder` for recognizable numbered placeholder bodies or
`invalid_topic_coordination_content` for identity-coordination-only bodies. These content-free diagnostic codes
identify recoverable generation rejection, not successful NOOP. Retries use the existing durable Window budget;
exhaustion retains the pending frontier. A recorded code applies to the attempt that produced it: the next attempt
clears it, so a block names it only when the final attempt was rejected with it. Each attempt's
`artifact_processing.worker.failed` and `artifact_processing.failed` events carry its code with the correlation
fields, so codes from earlier attempts remain in the processing logs.
Source text, generated bodies and provider responses must not be added to operational logs.


LangChain adapter-owned Client spans additionally use content-free GenAI attributes: `gen_ai.provider.name=powercontext`; `gen_ai.operation.name=retrieval` plus logical `gen_ai.data_source.id=powercontext` for prepare-context; bounded custom `powercontext.<operation_id>` operation names for supporting context-service calls. The context is task-local and reset on exit. It changes neither global provider/export configuration nor standalone SDK telemetry. See the LangChain integration guide.
Rust Gateway call/attempt/usage and HTTP-framework observations use a separate
[bounded evidence output](gateway-evidence.md); they do not add Python log fields or establish client receipt.

`vector_backfill.failed` reports a stopped historical vector backfill with `operation=vector_backfill`,
`unit=stage`, `outcome=failure`, `family` and a sanitized `error_code`. It includes no model response
or database exception text. The family status is available through `/v1/capabilities`; this event does
not send an alert or change `/health/ready`.

`vector_backfill.started` records background execution beginning, `vector_backfill.retry` records an
automatic retry of a failed task on restart, and `vector_backfill.completed` records committed completeness
verification. They use the same operation, unit and family fields, with `outcome=success`; a start or retry
event does not mean the family is ready. Already-completed tasks do not emit another completion event.
