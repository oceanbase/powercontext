---
title: Observability development
description: Add operational events with stable fields, correct correlation, and failure isolation.
---

# Observability development

Before adding a log, metric, or span, identify the question it answers and the boundary that owns the observation.
Use the [operational field contract](../docs/operate/observability.md) for names, units, outcomes, error categories,
and correlation semantics. [RFC 0046](../rfcs/0046_observability_foundations.md) defines privacy and signal ownership.

For the Desktop host's process-local measurements and native safe export, use the separate
[Desktop session observation contract](desktop-session-observations.md). It does not configure Server logging or tracing.

## Read-only processing inspection

`ProcessingStatusApplication` is a backend inspection layer without a public HTTP endpoint. The Dashboard automatic
processing section supplies the current request context for snapshot-bound Scope authorization and completed audit,
and uses `include_dream=False` to exclude Dream work and history. Embedded callers without a request context must
still enforce the existing selected-Scope read authorization. It opens a consistent
read snapshot under the Runtime lifecycle guard, without entering the usage-flushing scoped
operation, dispatching work, invoking readiness or models, or materializing legacy diagnostics.

| Path | Authoritative evidence | Interpretation |
|---|---|---|
| Memory / Atomic Memory, Experience, Profile Source windows | `SourceCursorRepository`, journal head | Input consumption only; positions and intent generations are different units. |
| Invocation progress | Processing intents projected by `project_processing_observation` | Requested/handled and dirty/clean counters; acknowledgement does not prove publication. |
| Topic Memory | Current cursor/head/target, budget, matching retained block and lease | Read-only frontier projection; legacy exhaustion has no invented block ID or failure timestamp. |
| Dream paths, including tag revision | Family-filtered persisted runs and an independent pending query | Historical outcome and result reference; failure is not a current persistent block, and a running record does not prove a live executor. |
| Executor visibility | `observe_scope` for the exact Scope and binding | Separate, timestamped process-local observation; absent after restart or with an external worker remains unavailable. |

The latest ten Dream records are a bounded history window, not a count of pending work. Queries
filter by operation or tag target Family before applying the limit. Pending work is queried
independently so older queued runs cannot be hidden by recent successful runs. Source progress is
not applicable for explicit-only Families; missing observations remain absent, not zero or healthy.
No artifact-completion percentage is derived. The HTTP contract and Dashboard section/details
presentation are separate deliverables and are not supplied by this inspection layer.

Memory input-budget blocks are read from `pc_memory_work_blocks`, matched to the current cursor. Rejection-time estimates, effective budgets and estimator IDs remain available after restart; provider usage counters are not inferred.

## Add an operational event

Use a module logger and `powercontext._logging.log_safely`. Keep the message fixed and put approved diagnostic values
in structured fields. Log useful state changes and failures; detailed stage completion normally belongs at `DEBUG`.
Existing transport/application instrumentation already counts and times operations; do not duplicate those units.

```python
import logging
from time import perf_counter

from powercontext._logging import log_safely

logger = logging.getLogger(__name__)


def record_search_completion(started_at: float) -> None:
    log_safely(
        logger,
        logging.DEBUG,
        "Memory search completed",
        extra={
            "event": "memory.search.completed",
            "operation": "memory.search",
            "unit": "stage",
            "outcome": "success",
            "duration_ms": max(perf_counter() - started_at, 0) * 1000,
        },
    )
```

Call this after the owning search stage completes successfully. Its operation matches the Runtime stage name;
application events use the declared HTTP operation ID, such as `search_memory`, across HTTP and MCP.
The example uses existing allowed fields and does not require a formatter change. It is not a public instrumentation API.

Record a failure or cancellation at the boundary that observes it. Keep no-op and policy blocks distinct from errors.
Use a registered diagnostic code and the actual mapped status where available; the adapter derives a bounded
`error_category`. Do not turn arbitrary exception messages into codes. Re-raise cancellation.

## Reuse execution identity

Server filters fill a missing `request_id` from the bound request context and attach current trace/span IDs.
Explicit request IDs are preserved. Do not create a request ID in a Runtime method. Trace IDs can exist without
recording/export, so a correlation ID alone is not evidence that a backend stored a trace.

The spawn runner binds assignment-owned worker fields for child events. The supervisor uses the same `worker_id`
for the attempt; each process has its own `service_instance_id`. Scheduled work clears accidental request correlation.
Code running inside a configured worker should emit its event without regenerating these identities.

`artifact_processing.worker.returned` reports the child result. Only
`artifact_processing.worker.acknowledged` reports supervisor verification of durable acknowledgement.
Keep that distinction when adding lifecycle events; process exit alone does not prove business completion.

## Extend structured fields

JSON formatting deliberately ignores unknown extras. When a new field is required:

1. Define its meaning, type, unit, allowed values, and privacy boundary. Counts must identify their counted unit;
   RSS high-water marks must not be presented as per-request allocation.
2. Update the applicable allowlist in `src/powercontext/server/logging.py`: `_OPERATIONAL_FIELDS` for general fields,
   `_PROCESSING_FIELDS` for processing, or `_CODE_FIELDS` for `code.*` events.
3. Verify JSON and console output. `_HumanContextFilter` uses the same allowlists; request, trace, and service
   identities have dedicated console rendering, and code-specific fields appear only on `code.*` events.
4. Update the operational field contract in both locales and add a focused observable-output regression test.
   Review compatibility before renaming or removing published fields or event names.

See [Processing failure diagnostics](processing-failures.md) for the shared failure vocabulary and the
per-Family coverage matrix.

Service identity comes from `src/powercontext/server/telemetry.py`; logs and traces use the same resource identity.
The optional `service_target` / `powercontext.service.target` is the configured scrape endpoint, not a process ID.
API/background profiles select the owning endpoint; Server-created workers inherit it explicitly. Preserve this
mapping when adding a launcher. Credentials and URL paths are rejected, and an unknown target remains absent.
Workers also inherit `service_owner_role` / `powercontext.service.owner_role` for parent-role filtering;
their actual `service_role` remains `worker`. These roles do not add execution identities to metrics.
Error classification comes from `powercontext._logging.error_category`, with domain-owned categories such as `blocked`
set at their owning boundary. Do not create independent vocabularies in each adapter.

## Preserve privacy and ownership

Do not record Source/Memory content, queries, prompts, responses, vectors, credentials, authorization headers,
full database URLs, or sensitive filesystem paths. An allowed field still requires safe values; an allowlist is not
a redaction engine. Do not interpolate those values into the message or include them in a raw provider exception.
Use `exc_info` only after reviewing the error's values and attached context for sensitive data.

The Server configures handlers and format. It supplies `worker_initializer` for automatically composed spawn workers; file output prepares a picklable `WorkerLogging` bootstrap for each launch. Custom bindings own their launcher initialization. Importing or running the Runtime as an SDK must not configure global logging. Keep Runtime observations independent of Server settings, Prometheus, and OTel implementation types.

Operational logs are best-effort. The Server handler isolates filter/formatter/write failures and emits one content-free failure notification per handler. File output uses `RotatingFileHandler` for rotation and retention, with `namer`/`rotator` and `gzip` for compression. The `worker_logging` context reuses the configured Server receiver or owns a worker-only sink for an embedded Server; it must outlive Runtime worker cleanup. Workers apply the field allowlist, identity binding, and formatting before sending. Only rendered UTF-8 output crosses the process boundary; the receiver must not rebind parent identity or serialize original extras. Before each spawn, the bootstrap's `prepare()` context creates a dedicated socketpair and yields the picklable child initializer. The launcher closes its sending end after spawn succeeds or cancellation cleanup completes; the receiver keeps reading until EOF. JSON-line envelopes preserve multiline console output. Malformed or incomplete records retire only their stream and are never echoed. Send waits are bounded. The receiver multiplexes streams into a bounded in-process queue feeding the native handlers. A full queue drops the record and reports a content-free failure. The Server stops Runtime and tracing before draining streams and calling the public `QueueListener.stop()` to finish queued output. The drain deadline bounds Worker-channel cleanup; file writes, compression, and close follow the native logging lifecycle without a separate deadline. Confirmed receiver discards increase the process-local drop counter independently of the once-only notification; clean EOF/reset does not. Logging starts no Manager or other helper process.

Do not use logs or sampled traces as a durable audit, billing, or commit ledger. Request/trace/scope/source/worker identities do not belong in metric labels.

## Verify the behavior

Run the focused logging and real-worker checks:

```bash
uv run pytest tests/test_server_logging.py tests/e2e/test_worker_logging.py -q
```

For new instrumentation, cover the observable outcome that can regress: success, failure/cancellation where relevant,
required field output, sensitive-value exclusion, and failure isolation. A process-boundary claim requires a real
spawned worker; invoking a hook directly or replacing the worker entrypoint cannot prove built-in worker coverage.
Model-provider and OTLP-backend claims require their own real execution evidence. Run `make check` before delivery.

## Child execution and metric observations

Server composition supplies `WorkerTracing.wrap` through the Runtime's optional `worker_entrypoint_wrapper` port.
The wrapper captures the current supervisor execution context at each dispatch. On Linux, wrappers explicitly inheriting from
`ReusableWorkerWrapper` keep stable configuration in the child and replace `worker_context` on every assignment.
`WorkerTracing` shares the child provider until retirement. Other wrapping adapters that change the entrypoint
without opting in still use one process per assignment. Child composition reads
its optional `worker_observability` context to construct instrumented models and runtime stages; it must not import
Server settings or configure a provider itself. Custom launchers remain responsible for their own bootstrap.

Processing observations are emitted after finalized reap, and only verified acknowledgement receives `success`.
Telemetry observers are synchronous, bounded, non-I/O callbacks and cannot change domain outcomes. Queue-loss telemetry
is emitted by the recorder that owns admission/write results. Spawn workers collect per-recorder loss deltas and return
one bounded summary after resource cleanup, including failure results. The supervisor reports it once per attempt;
missing reports remain unknown. Preserve received counters even if subsequent acknowledgement verification fails.
Queue gauges describe the parent recorder only; child loss counters are added without replacing that local snapshot.
Keep observation timestamps distinct from scrape time, and document cache, reset and incomplete-coverage semantics.

A fresh development environment installed with `uv sync` does not include `tracing-otlp`. In that environment,
`make test` skips OTLP worker tests, the tracing cases in worker model-usage tests, and configuration cases
that require the exporter. The missing-exporter rejection still runs. `make check` does not execute
these tests. The `Main` workflow's
`worker-observability` job installs the extra and requires all selected tests to pass without skips:

```bash
uv run --locked --extra tracing-otlp pytest tests/e2e/test_worker_otlp.py \
  tests/e2e/test_worker_model_usage.py tests/test_observability_health.py \
  tests/test_observability_cli.py tests/test_observability_connect.py -q
```

These checks exercise real spawn, OTLP/HTTP, a local model fixture, Pydantic AI propagation and the metrics HTTP
surface. They prove local reception, not storage/query acceptance by an external backend.

The background CLI listener lifecycle requires a disposable OceanBase instance and
`POWERCONTEXT_TEST_MIGRATION_OCEANBASE_URL`. The `E2E harness` workflow's
`atomic-memory-clean-oceanbase-shards` matrix runs
`tests/e2e/test_background_metrics.py` through the clean migration acceptance runner
on three runners, and rejects skipped tests. The legacy-named
`atomic-memory-clean-oceanbase` job only downloads the three shard artifacts and
checks their complete, exactly-once coverage. The test initializes its fresh database
before starting the real background CLI, then checks listener startup, authorized
metrics, absence of business routes and clean SIGTERM shutdown. The listener startup
budget excludes first-run schema and index creation. CI retains
`background-metrics/background.log` in the shard artifact; this group has one node,
so the log is in shard `0`. Startup failures include the child return code and a
bounded log tail. Backend acceptance requires this step to pass. Without the backend
setting, default test runs skip that lifecycle test.

## Prepared-context history

The built-in Server attempts to save each observed prepare execution in the separate diagnostic store described in
[Context diagnostics](dashboard.md#context-diagnostics). It can retain the original prepare query, exact final prepared text and actual stage candidate text. It does not
permit bodies or queries in logs, metrics or traces, and it does not change the public Receipt schema or host response.
