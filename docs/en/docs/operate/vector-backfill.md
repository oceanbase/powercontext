---
title: Online vector backfill
description: Enable historical Atomic Memory, Topic Memory and Experience vectors on one managed Server.
---

# Online vector backfill

A single managed Server can compute missing historical Atomic Memory, Topic Memory and Experience embeddings while continuing reads, full-text search and normal writes. Normal writes and revisions still compute embeddings synchronously and commit them with their content. This workflow supports SQLite with sqlite-vec, embedded seekDB and OceanBase.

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

Experience backfill covers all Scopes in the database. A missing `trigger` or `resolution` vector causes both
to be recomputed. They always commit together, even if a request or commit limit is set to one. Prepare uses text
for Experience until verification completes, then switches to hybrid recall. The search API still defaults to text.
See [Search artifacts](../workflows/search-artifacts.md) for details.

## Observe completion

Request `GET /v1/capabilities?include_vector_backfill=true` using the deployment's normal authentication. The default response omits `vector_backfill`. When requested, it reports each family's status.

```json
{
  "vector_backfill": {
    "atomic-memory": {"status": "running", "last_error_code": null},
    "topic-memory": {"status": "ready", "last_error_code": null},
    "experience": {"status": "verifying", "last_error_code": null}
  }
}
```

Read states by family name and allow new keys. If `vector_backfill` is missing or `null`, or omits a family, that family's state is unknown.

`absent` means no embedding profile; `running` means backfill is pending or computing; `verifying` means completeness is being checked; `failed` includes a sanitized `last_error_code`; `ready` enables vector recall. Backfill status does not alter `/health/ready`.

While a configured family is running, verifying or failed, automatic recall uses full-text search and explicit vector/hybrid searches return HTTP 503 with `vector_not_ready`. Atomic Memory extraction continues with full-text search when `atomic_memory_related_mode` is `auto` (the default) or `fts`. Explicit `vector` or `hybrid` modes use full-text search only when `atomic_memory_related_fts_fallback` is enabled. Otherwise extraction waits without consuming Sources. Topic Memory processing uses full-text search for historical candidates and continues generating vectors for new content.

Completion enables vector recall without a restart. After interruption, restarting resumes committed progress. A failed task records an error log and its status; resolve the cause and restart to retry. There are no manual pause/resume commands. Model switching, disabling embeddings and multiple Server replicas are outside this workflow.

## Bound background work

Backfill and normal writes share the [inference settings](configuration.md) `embedding_batch_size` (default 10),
`embedding_input_tokens_per_text_limit` and `embedding_input_tokens_per_batch_limit`. Without token limits, PC batches by item count alone.
The following `server.env` settings apply only to backfill.

| Setting | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_BATCH_SIZE` | `20` | Artifact heads read per scan batch |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_CONCURRENCY` | `1` | Maximum concurrent backfill model requests (`1` runs serially; `> 1` uses a bounded pipeline) |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_REQUESTS_PER_SECOND` | `1` | Maximum backfill request start rate |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_COMMIT_MAX_VECTORS` | `5` (SQLite) / `20` (seekDB, OceanBase) | Maximum number of vectors per write transaction. All vectors for one Topic or both vectors for one Experience commit together even if they exceed this limit. |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_WRITE_PAUSE_MS` | `30` (SQLite) / `10` (seekDB, OceanBase) | Pause in milliseconds after each committed write slice (outside locks and transactions) |

Each model request contains one Scope. A Topic and its saved chunks are published together.
For Atomic Memory and Topic Memory, a single input over the configured per-text or per-batch token limit fails backfill.
For Experience, PC [splits oversized inputs and pools the vectors](../workflows/search-artifacts.md#experience-vector-and-hybrid-search).
Each retry and each request for a split input counts toward the same rate and concurrency limits.
If the provider rejects even a single character for length, backfill fails and the cursor stays at the last commit.

All backends default to `concurrency=1` and `requests_per_second=1` to limit the impact on online reads and writes.
Keep SQLite at `concurrency=1` with small commit slices and a nonzero write pause to reduce single-writer contention.
On seekDB and OceanBase, if both the database and the model service have spare capacity, you can explicitly raise
`concurrency` and `requests_per_second`, for example by setting both to `2` while keeping `write_pause_ms=10`.
This can shorten historical backfill at the cost of higher online search tail latency while backfill is active.
