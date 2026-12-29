---
title: Online vector backfill
description: Enable historical Atomic Memory and Topic Memory vectors on one managed Server.
---

# Online vector backfill

This procedure applies to releases that support [startup migrations](upgrade.md) and `server prepare-vectors`.
For older releases, follow the [migration instructions for that release](database-migrations.md).

One Server can backfill historical Atomic Memory and Topic Memory vectors while reads, full-text search and normal writes continue. New writes and revisions compute embeddings synchronously and commit them with their content. This workflow supports SQLite with sqlite-vec, embedded seekDB and OceanBase.

## First embedding configuration

On a new, empty database, configure the embedding profile before the first start. For an **existing managed database without a profile**, follow these steps. The commands show a foreground deployment.

1. If the database needs an upgrade, finish the [standard upgrade](upgrade.md) with the **original configuration** first. Do not enable embeddings while changing the database revision.
2. Stop all Servers, workers, scheduled writers and automatic restarts. If you need rollback, [create a recovery point](database-backup-recovery.md) before changing storage.
3. Keep the database target unchanged. In a protected copy of the main Server configuration, set the [embedding model, stable profile ID and dimension](../workflows/configure-vector-search.md). Use that file for both preparation and startup.

   ```bash
   powercontext server prepare-vectors --env-file /srv/pc/vectors.env
   ```

   Continue only if the command succeeds with `state=prepared`. It prepares vector storage and registers pending work. It does not compute historical embeddings. If interrupted, keep writers stopped, check the reported cause and retry with the same configuration once it is safe.
4. Start **one** Server with the prepared profile.

   ```bash
   powercontext server run --env-file /srv/pc/vectors.env
   ```

   For a personal service, update its registration to use the new file and start the registered service. Do not start a second foreground process.

## An upgrade adds vectors to an existing family

Keep the current embedding profile and follow the [standard upgrade](upgrade.md). The first upgraded Server schedules pending backfill automatically. Skip `prepare-vectors`. Families with complete vectors remain searchable.

## Observe completion

In a second terminal, point the client at the first Server and use the deployment's normal authentication.

```bash
powercontext --json capabilities
```

The CLI requests both families. For direct HTTP access, use `GET /v1/capabilities?include_vector_backfill=true`. The default HTTP response omits `vector_backfill`. This excerpt shows a Server that can accept traffic but still needs to finish Topic Memory backfill.

```json
{
  "vector_backfill": {
    "atomic-memory": {"status": "ready", "last_error_code": null},
    "topic-memory": {"status": "running", "last_error_code": null}
  }
}
```

**Before starting another replica on shared storage**, check the first Server's readiness. With embeddings enabled, also require `status=ready` for **both** `atomic-memory` and `topic-memory`. The `ready` command and the list of search modes alone cannot confirm completion. If a second instance reports `vector_backfill_requires_single_server`, keep it stopped until both families are ready.

| Family status | Action |
| --- | --- |
| `running` or `verifying` | Wait for computation or validation, then query again. |
| `failed` | Check `last_error_code` and the Server logs. Correct the cause, then restart the single Server. |
| `absent` | No embedding profile is active. If embeddings were expected, check the configuration. |
| Missing field, `null` or missing family | Treat the result as unknown. Confirm the endpoint, version and requested fields. |

During backfill for a family, automatic recall uses full-text search and explicit vector/hybrid searches return HTTP 503 with `vector_not_ready`. Atomic Memory extraction continues with full-text search when `atomic_memory_related_mode` is `auto` (the default) or `fts`. Explicit `vector` or `hybrid` modes use full-text search only when `atomic_memory_related_fts_fallback` is enabled. Otherwise extraction waits without consuming Sources. Topic Memory processing uses full-text search for historical candidates and continues generating vectors for new content.

Completion enables vector recall without a restart. After interruption, restarting resumes committed progress. There are no manual pause or resume commands. Changing or disabling the profile and running backfill on multiple replicas are unsupported.

## Bound background work

Backfill and normal writes share the [inference settings](configuration.md) `embedding_batch_size` (default 10),
`embedding_input_tokens_per_text_limit` and `embedding_input_tokens_per_batch_limit`. Without token limits, PC batches by item count alone.
The following `server.env` settings apply only to backfill.

| Setting | Default | Meaning |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_BATCH_SIZE` | `20` | Artifact heads read per scan batch |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_CONCURRENCY` | `1` | Maximum concurrent backfill model requests (`1` runs serially; `> 1` uses a bounded pipeline) |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_REQUESTS_PER_SECOND` | `1` | Maximum backfill request start rate |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_COMMIT_MAX_VECTORS` | `5` (SQLite) / `20` (seekDB, OceanBase) | Maximum vectors written per commit transaction (an oversized Topic still commits atomically) |
| `POWERCONTEXT_SERVER_RUNTIME_VECTOR_BACKFILL_WRITE_PAUSE_MS` | `30` (SQLite) / `10` (seekDB, OceanBase) | Pause in milliseconds after each committed write slice (outside locks and transactions) |

Each model request contains one Scope. Topic vectors may require several requests, but the topic and its saved chunks
are published together. If one input exceeds a configured per-text or per-batch token limit, backfill fails without
truncating content or creating new chunks.

All backends default to `concurrency=1` and `requests_per_second=1` to limit the impact on online reads and writes.
Keep SQLite at `concurrency=1` with small commit slices and a nonzero write pause to reduce single-writer contention.
On seekDB and OceanBase, if both the database and the model service have spare capacity, you can explicitly raise
`concurrency` and `requests_per_second`, for example by setting both to `2` while keeping `write_pause_ms=10`.
This can shorten historical backfill at the cost of higher online search tail latency while backfill is active.
