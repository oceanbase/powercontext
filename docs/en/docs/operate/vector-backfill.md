---
title: Online vector backfill
description: Enable historical Atomic Memory and Topic Memory vectors on one managed Server.
---

# Online vector backfill

A single managed Server can compute missing historical Atomic Memory and Topic Memory embeddings while continuing reads, full-text search and normal writes. Normal writes and revisions still compute embeddings synchronously and commit them with their content. This workflow supports SQLite with sqlite-vec, embedded seekDB and OceanBase.

## First embedding configuration

1. Configure the embedding model, stable profile ID and dimension in `server.env`, following [Configure vector search](../workflows/configure-vector-search.md).
2. Stop the Server and all other writers. Back up the database, then run the existing maintenance commands with the updated configuration:

   ```bash
   powercontext server db-migrate plan --env-file /path/to/server.env --backup manual
   powercontext server db-migrate apply \
     --env-file /path/to/server.env \
     --plan-id REPLACE_WITH_PLAN_ID \
     --backup manual --backup-confirmed --maintenance-confirmed --yes
   powercontext server db-migrate verify --env-file /path/to/server.env
   ```

   The plan includes `embedding_enablement`, even when the schema is already current. Maintenance prepares vector storage and its profile declaration without computing historical embeddings. OceanBase also requires the evidence directory and coordination arguments described in [Database migrations](database-migrations.md).
3. Start the Server:

   ```bash
   powercontext server run --env-file /path/to/server.env
   ```

   Runtime creates and runs backfill automatically. Changing `server.env` alone does not authorize an existing managed database to create vector storage at startup. Empty local databases retain automatic initialization.

## An upgrade adds vectors to an existing family

Keep the existing embedding configuration. Stop writers, upgrade PowerContext, apply and verify the database migration, and restart the Server. Runtime discovers the missing historical vectors and starts backfill without a separate command. Families whose vectors are already complete remain available for vector recall.

## Observe completion

Read `GET /v1/capabilities` using the deployment's normal authentication. `vector_backfill` reports each family independently:

```json
{
  "vector_backfill": {
    "atomic-memory": {"status": "running", "last_error_code": null},
    "topic-memory": {"status": "ready", "last_error_code": null}
  }
}
```

`absent` means no embedding profile; `running` means backfill is pending or computing; `verifying` means completeness is being checked; `failed` includes a sanitized `last_error_code`; `ready` enables vector recall. Backfill status does not alter `/health/ready`.

Until a family is ready, automatic recall uses full-text search and explicit vector/hybrid searches return HTTP 503 with `vector_not_ready`. Atomic Memory extraction continues with full-text search when `atomic_memory_related_mode` is `auto` (the default) or `fts`. Explicit `vector` or `hybrid` modes use full-text search only when `atomic_memory_related_fts_fallback` is enabled. Otherwise extraction waits without consuming Sources. Topic Memory processing uses full-text search for historical candidates and continues generating vectors for new content.

Completion enables vector recall without a restart. After interruption, restarting resumes committed progress. A failed task records an error log and its status; resolve the cause and restart to retry. There are no manual pause/resume commands. Model switching, disabling embeddings and multiple Server replicas are outside this workflow.

## Bound background work

These `server.env` settings apply only to historical backfill and stay independent of online `embedding_batch_size`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_BATCH_SIZE` | `20` | Artifact heads read per scan batch |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_REQUEST_MAX_ITEMS` | `10` | Maximum input texts per model request. Lower this value explicitly if the provider accepts fewer than 10 texts per request |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_REQUEST_MAX_TOKENS` | `8192` | Maximum estimated input tokens per model request (capped by `embedding_input_tokens_per_batch_limit` when unset) |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_CONCURRENCY` | `1` | Maximum concurrent backfill model requests (`1` runs serially; `> 1` uses a bounded pipeline) |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_REQUESTS_PER_SECOND` | `1` | Maximum backfill request start rate |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_COMMIT_MAX_VECTORS` | `5` (SQLite) / `20` (seekDB, OceanBase) | Maximum vectors written per commit transaction (an oversized Topic still commits atomically) |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_WRITE_PAUSE_MS` | `30` (SQLite) / `10` (seekDB, OceanBase) | Pause in milliseconds after each committed write slice (outside locks and transactions) |

An explicit backfill token limit must fit the declared per-batch model token limit. Each model request contains one Scope. Topic vectors may require several requests, but the topic and its saved chunks are published together. An input exceeding the token bound fails explicitly; backfill never truncates content or creates new chunks. Choose limits for the configured model and available capacity; normal writes continue sharing the same provider and database.

All backends default to `concurrency=1` and `requests_per_second=1` to limit the impact on online reads and writes.
Keep SQLite at `concurrency=1` with small commit slices and a nonzero write pause to reduce single-writer contention.
On seekDB and OceanBase, if both the database and the model service have spare capacity, you can explicitly raise
`concurrency` and `requests_per_second`, for example by setting both to `2` while keeping `write_pause_ms=10`.
This can shorten historical backfill at the cost of higher online search tail latency while backfill is active.
