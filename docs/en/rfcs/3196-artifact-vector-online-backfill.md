---
title: "RFC 3196: Online Artifact vector backfill"
description: "Backfill historical Atomic Memory and Topic Memory embeddings while a single Server runs; keep reads and full-text search available after storage preparation and enable vector recall per family once historical vectors are verified complete."
---

- Proposal Name: `artifact_vector_online_backfill`
- Start Date: 2026-12-07
- RFC PR: https://github.com/oceanbase/powercontext/pull/3196
- Tracking Issue: https://github.com/oceanbase/powercontext/issues/3188

# Summary

Managed Servers validate vector configuration, storage schema, and historical vector completeness at startup. Adding
an `EmbeddingProfile` directly to an existing text-only database, or having historical records without vectors in a
vector-enabled family, fails startup validation. Targeting single-Server deployments, this proposal addresses
historical vector backfill for two scenarios: configuring an `EmbeddingProfile` for the first time, and upgrading a
deployment with an existing `EmbeddingProfile` when an Artifact family gains vector capability.

The goal is to keep historical vector computation out of the offline maintenance window so that, once required storage
preparation is complete, the service can continue serving reads and full-text search during backfill and enable vector
recall for each family once its historical vectors are verified complete.

# Motivation

A user may have already accumulated many Artifacts in a text-only deployment. Editing `server.env` to configure an
`EmbeddingProfile` changes runtime configuration only; the existing managed database's storage declaration, schema, and
historical data do not automatically satisfy startup requirements, so the Server refuses to start. Another scenario to
support is a deployment with an existing `EmbeddingProfile` that upgrades to a version adding vector capability to a
previously text-only Artifact family whose historical records also need vectors.

Computing historical vectors depends on record volume, input length, model throughput, and rate limits. Waiting for
complete backfill inside a maintenance window interrupts otherwise usable reads and full-text search for a long time;
conversely, enabling vector recall before historical vectors are complete silently omits unbackfilled content.

While the service runs, Artifacts continue to be created, revised, deleted, or transitioned through their lifecycle.
Backfill writebacks must ensure vectors match currently eligible content without making deleted or ineligible records
recallable again or applying an old revision's vectors to a newer revision.

Backfilling historical vectors while serving traffic requires answering three questions:

1. Who prepares vector storage on initial enablement or upgrade?
2. After the Server starts, who discovers missing vectors, executes backfill, and recovers interrupted work?
3. When backfill runs concurrently with normal writes, how do we ensure results match current content and decide when
   vector recall can be enabled?

# Guide-level explanation

## Concepts used here

| Name | Meaning in this proposal |
| --- | --- |
| Artifact family | For example, Atomic Memory or Topic Memory. Vector recall readiness is tracked independently per family |
| Scope | The business scope to which a Memory belongs. Backfill for a family covers every Scope in the database |
| revision | A content version of an Artifact. Revising produces a new revision while retaining prior history |
| head | The row recording an Artifact's current revision and lifecycle state, stored in `pc_artifact_heads` |
| projection | Search data derived from content, including full-text data and vectors |
| EmbeddingProfile | Declaration of the active embedding model and vector dimensions, stored in `pc_server_storage_profile` |
| Runtime | The runtime executing writes and recall; each process holds vector readiness in its own memory, with child worker initialization rules defined in the execution carrier section |
| Backfill Manager | Internal component added by this RFC within Server Runtime, responsible for missing-vector discovery, background execution, completeness verification, and in-memory readiness switching |

## Scope and ownership boundaries

The initial scope covers **single-Server deployments** on managed databases for Atomic Memory and Topic Memory across
SQLite (with sqlite-vec), embedded seekDB, and OceanBase. Backfill uses the active `EmbeddingProfile` across every
Scope of each target family. Families become ready independently: Atomic Memory can enable vector recall once verified
without waiting for Topic Memory.

Deployment premise and write boundary: stop all writers during maintenance. After upgrade or initial enablement, this
proposal guarantees that writes executed through the upgraded Server and its background worker processes follow the
synchronous vector publication rules; older processes or direct writers bypassing those rules are unsupported.

Ownership is strictly separated into two layers:

- **Migration / Schema layer (`db-migrate`)**: creates vector tables, columns, indexes, and triggers, maintains the
  existing `pc_server_storage_profile` declaration, and creates the schema for the `pc_vector_backfill_state` table.
  `db-migrate` never calls embedding models and never creates, advances, or resets backfill tasks.
- **Server / Runtime layer (Backfill Manager)**: inspects `pc_vector_backfill_state` at startup for every
  vector-capable family. Complete families enter `ready` immediately; families with missing historical vectors
  automatically start background backfill, emit alert logs on failure, resume from checkpoints across restarts, and
  flip main-process in-memory readiness to `ready` once completeness verification passes.

Explicitly out of scope for this proposal: multi-Server coordination, online or offline model switching, disabling
embeddings, reverting a `ready` family back to unready online, per-Scope switches, manual pause/resume CLI controls,
third-party plugins, vectors for historical revisions, and asynchronous embeddings for normal writes.

## Scenario one: Configure embeddings for the first time

Applies to a single-Server managed database that has no `EmbeddingProfile` registered yet.

1. Edit `server.env` following [Configure vector search](../docs/workflows/configure-vector-search.md) to set the model,
   a stable profile ID, the vector dimension, and required connection parameters.
2. Stop all writer processes and run `db-migrate plan` and `db-migrate apply` following the existing
   [database migrations](../docs/operate/database-migrations.md) workflow (backup policies `auto` / `manual` / `skip`
   and OceanBase maintenance arguments follow the existing rules). `db-migrate apply` prepares vector structures and
   storage declarations and runs migration checks without calling the embedding model; maintenance downtime still
   includes any chosen backup, schema preparation, and verification, but excludes historical embedding model
   computation.
3. Run `powercontext server run` to start the Server. The Backfill Manager checks vector-capable families and starts
   background backfill whenever historical vectors are missing. Normal writes include vectors, unready families serve
   full-text search, and once verified each family flips to `ready` in memory without restarting the Server.
4. Observe each family's backfill and readiness status via `/v1/capabilities`.

> If the Server is started directly after editing `server.env` without running migration first, startup checks refuse
> startup and prompt the operator to prepare vector storage first.

## Scenario two: Existing EmbeddingProfile, upgrade adds vector capability to an existing family

Applies to a deployment with an existing `EmbeddingProfile`: after an upgrade, an Artifact family that previously
supported full-text search only gains vector capability, leaving its historical Artifacts without vectors. `server.env`
and `EmbeddingProfile` remain unchanged.

1. Stop the Server and all writers, then upgrade PowerContext using the existing installation method.
2. Run `plan`, `apply`, and `verify` through the existing `db-migrate` upgrade workflow. The upgrade migration reuses
   the existing model configuration to prepare vector structures for the newly capable family without calling the
   embedding model or affecting already-ready families. `db-migrate verify` validates post-migration storage
   requirements; passing it does not mean historical vectors are complete. Completion of online backfill is determined
   by completeness verification after the Server starts.
3. Run `powercontext server run` to start the Server: already-complete families keep using vector recall, and the newly
   vector-capable family automatically runs background backfill when historical vectors are missing, enabling vector
   recall once verified complete (see Reference-level Section 3 for the full startup initialization rules).

If the deployment has no `EmbeddingProfile` during the upgrade, the family remains `absent` with no dedicated vector
structures or backfill.

## End-to-end flow from storage preparation to completion

The single-Server workflow proceeds as follows:

```mermaid
sequenceDiagram
    participant U as User
    participant M as db-migrate
    participant D as Database
    participant R as Runtime and Backfill Manager
    participant E as Embedding model

    alt First-time embedding configuration
        U->>M: Edit server.env, stop writers, and run db-migrate apply
        M->>D: Prepare vector schema, declarations, and checksum transition
    else Existing profile, upgrade adds vector capability to existing family
        U->>M: Stop writers, upgrade binary, run db-migrate apply
        M->>D: Prepare new family vector schema using existing profile
    end

    Note over U,M: Starting Server before migration is rejected with guidance to run db-migrate apply

    U->>R: Start powercontext server run
    R->>D: Read pc_vector_backfill_state
    alt Matching completed row exists
        Note over R: Set in-memory ready immediately without backfill
    else No state row exists and read-only completeness verification passes
        R->>D: Write completed
        Note over R: Set in-memory ready immediately with zero model calls
    else Missing historical vectors found, or running / verifying / failed row exists
        R->>D: Record or resume task state; keep memory unready
        loop Rate-limited per-Scope backfill (one Scope per model request; skip scan on verifying recovery)
            R->>D: Short read-only transaction reads a batch
            R->>E: Compute missing embeddings
            E-->>R: Return vectors
            R->>D: Lock heads, verify revisions, commit vectors and cursor together
        end
        R->>D: Full completeness verification from heads
        R->>D: Commit family completed
        Note over R: Update main-process memory ready; recall uses vector/hybrid search
    end
```

## Normal writes and recall

Whether an API writes a Memory directly or a background processor creates or revises one from Sources, normal writes
continue to compute embeddings synchronously:

```text
Prepare content; also prepare chunks for Topic Memory
→ call the embedding model and wait (without holding a database transaction)
→ open a transaction and verify revision and lifecycle
→ write content, head, full-text data, and vectors in the same transaction
→ commit; only then does the new revision become visible
```

If the model call fails, the write or revision fails without publishing a new revision missing vectors; if the database
commit fails, content and vectors roll back together. New writes arriving during backfill therefore never introduce new
records missing vectors.

The following table describes normal writes and public recall. Whether background extraction proceeds follows the
background processing rules in Section 5.

| Family vector readiness | Normal creation and revision | Automatic recall mode selection | Explicit vector or hybrid query |
| --- | --- | --- | --- |
| `absent` (vectors disabled) | Save content and full-text data | Full-text search | Existing not-enabled error |
| Not ready (`running` / `verifying` / `failed`) | Compute vectors with active `EmbeddingProfile` and commit with content | Full-text search | Vector-not-ready error; HTTP 503 |
| `ready` (verified complete) | Continue computing and committing vectors with content | Vector or hybrid search per configuration | Normal execution |

Explicit text queries always use full-text search. While a family is not ready, even a cached query embedding cannot
bypass readiness to enable vector recall. `ready` guarantees historical completeness only; subsequent model timeouts or
errors follow existing error and fallback rules without re-triggering backfill.

## Observability and failure handling

Backfill runs automatically when the Server starts. Operators use the status endpoint to check whether each family is
backfilling, complete, or stopped due to an error; on failure, committed progress is preserved and resumes after
resolving the fault and restarting the Server.

- **Status endpoint (`/v1/capabilities`)**: inspect each family's state via `/v1/capabilities`: `absent` means vectors
  are disabled; `running` means backfill is in progress; `verifying` means completeness verification is running;
  `failed` means backfill has stopped and the operator should inspect the error category and alert logs; `ready` means
  vector recall is enabled.
- **Failure recording**: on unrecoverable failure (such as data anomalies, invalid model configuration, or exhausted
  retries), the family is marked `failed`, preserving committed vectors and checkpoint progress, and a structured error
  log is recorded. Backfill failure by itself does not affect reads or full-text search.
- **Restart resume after recovery**: after resolving external faults (such as restoring provider quota or fixing
  connectivity/connection settings without changing `EmbeddingProfile`) and restarting `pc server`, the Backfill
  Manager automatically resumes from the last committed checkpoint without recomputing committed batches.

# Reference-level explanation

## 1. Migration layer and startup admission

Managed databases continue to store the active vector profile declaration in the existing `pc_server_storage_profile`
table and render layouts from `ServerVectorProfile` (`profiles/vector.json`), without adding a separate global vector
state table.

### Startup admission

The table below defines the startup admission rules proposed by this RFC. `stored = None` means no `EmbeddingProfile`
is registered yet under the existing `read_embedding_profile()` rules and does not include corrupted declarations.
`prepare_server_storage()` compares `stored = read_embedding_profile(connection)` against
`configured = configured_embedding_profile(settings)`:

| Database `stored` | Config `configured` | Startup behavior |
| --- | --- | --- |
| `None` | `None` | Validate as text-only managed database and start |
| `P1` | `P1` | Validate schema, fingerprints, and content integrity and start |
| `None` | `P1` (Scenario one) | Reject startup (`migration_required`) and instruct operator to stop writers and run `powercontext server db-migrate apply` |
| `P1` | `P2` (Model switch) | Reject startup (`embedding_profile_mismatch`); model switching is out of scope |
| `P1` | `None` (Disable) | Reject startup (`embedding_profile_mismatch`); disabling embeddings is out of scope |

SQLite, embedded seekDB, and OceanBase share this admission contract.

### `db-migrate` preparation and validation boundary

- **First-time enablement transition**: when a managed database has no `EmbeddingProfile` registered yet but
  configuration declares a valid `EmbeddingProfile` (even when the database schema revision is already at head),
  `db-migrate plan/apply` must recognize this as a supported one-way schema enablement and complete the following while
  writers are stopped:
  1. Create backend vector tables, columns, indexes, and triggers, and write `pc_server_storage_profile`.
  2. Transition an existing valid `fts` declaration (`pc_topic_memory_retrieval_shape`) to `hybrid` with the active
     model fingerprint; when there is no Topic Memory history and the declaration is not yet initialized, create the
     declaration; when Topic Memory history exists without a declaration, still reject as a data anomaly. Preserve
     existing content, chunks, publication timestamps, and full-text indexes. This declaration records storage shape
     only; whether vector recall is enabled remains governed by Runtime in-memory readiness.
  3. Reuse existing migration recovery mechanisms to record and identify an incomplete first-time enablement
     transition; having written vector structures or the profile does not imply completion.
  4. On interruption recovery, follow the backend's existing recovery workflow to regenerate a plan and resume (for
     example, OceanBase confirms the prior remote run ended and supplies `--acknowledge-previous-run`), still verifying
     source configuration and historical checksums without unconditionally overwriting checksums.
  5. Allow the Server to start only after vector structures, profile declaration, and maintenance evidence all verify.
- **Upgrade adding a family**: the versioned migration checks whether `pc_server_storage_profile` exists and, if so,
  creates the new family's vector structures using that profile without clearing other families' vectors or creating,
  advancing, or resetting `pc_vector_backfill_state`.
- **Distinguishing missing historical vectors from corruption**: `db-migrate verify`, `server_vector_domain.validate`
  (which may only read completion state from `pc_vector_backfill_state`), and Runtime startup checks
  (`atomic_index.validate_current`, `TopicMemoryRepository.initialize`) relax **only** the requirement that historical
  records already carry vectors (NULL `embedding` for Atomic, missing vector rows for Topic) when that family is not
  yet marked `completed` in `pc_vector_backfill_state`. The following remain hard failures:
  - Existing vectors whose `profile_fingerprint` mismatches the active profile or whose byte length/dimension is wrong;
  - Missing `pc_atomic_memory_current` content projections, or missing `pc_topic_memory_active_topics`,
    `pc_topic_memory_active_chunks`, or `pc_topic_memory_revision_publications`;
  - Corrupted vector structures, triggers, or `pc_topic_memory_retrieval_shape` declarations.

## 2. Source and target tables

Backfill fills vectors only for currently recall-eligible revisions. It never alters authoritative content, revisions,
heads, lineage, publication timestamps, saved chunks, or full-text indexes.

| Existing table | Purpose | Online backfill handling |
| --- | --- | --- |
| `pc_artifacts`, `pc_artifact_heads` | Content revisions and current revision/lifecycle state | Locate current records from heads; lock heads before writeback without modifying them |
| `pc_atomic_memory_current` | Current Atomic Memory search data, PK `(scope_id, artifact_id)` | Update `embedding`, `profile_fingerprint`, and `embedding_input_hash` together for the current revision |
| `pc_topic_memory_active_topics` | Current Topic revision, title, summary, and full-text fields | Read title and summary as model input; keep row intact |
| `pc_topic_memory_active_chunks` | Current Topic chunk text, ordinal, offsets, and `policy_version` | Read chunks in original order without re-chunking; keep rows intact |
| `pc_topic_memory_vector_topics`, `pc_topic_memory_vector_chunks` | Current Topic and chunk vector records | Commit the Topic vector and all chunk vectors for one revision atomically |
| `pc_topic_memory_revision_publications` | Publication timestamp per published revision | Verify publication status without altering timestamps |

Input formatting and fingerprint calculation reuse normal write paths:
- **Atomic Memory**: input is `kind + "\n" + text`, using `atomic_memory_profile_fingerprint()`.
- **Topic Memory**: computes one vector for `title + "\n" + summary` and one per existing chunk, using
  `topic_memory_embedding_profile_fingerprint()`. Because Topic vector tables do not store `embedding_input_hash`, the
  executor computes an in-memory digest covering revision, title, summary, and all chunks (ordinal, text, offsets,
  `policy_version`) on read and re-verifies it after locking the head before writing.

Backend vector storage follows existing implementations:

| Backend | Atomic Memory | Topic Memory |
| --- | --- | --- |
| SQLite | Updating `pc_atomic_memory_current` synchronizes `pc_atomic_memory_current_vec` via existing triggers in the same transaction | Maintain both vector tables plus `pc_topic_memory_topic_vec` and `pc_topic_memory_chunk_vec` (`vector_id = rowid`) in the same transaction |
| seekDB / OceanBase | Write `pc_atomic_memory_current.embedding`; native vector index is maintained by the database | Write directly to the `embedding` column of both vector tables |

## 3. Backfill state table and initialization lifecycle

Add one table, `pc_vector_backfill_state` (accumulated into the unpublished migration revision `000` per the database
migration policy), with at most one row per vector-capable family. The migration layer creates the table schema and
migration verification may read completion status read-only; **Runtime / Backfill Manager exclusively owns creating,
advancing, verifying, and updating task rows**:

| Column | Meaning |
| --- | --- |
| `family` (PK) | Artifact family name (for example `atomic-memory`, `topic-memory`) |
| `profile_fingerprint` | Per-family model fingerprint (using each family's existing algorithm) |
| `status` | `running`, `verifying`, `failed`, or `completed` |
| `cursor_json` | Contiguous committed scan frontier `(scope_id, artifact_id)` |
| `progress_json` | Cumulative processed, written, skipped-by-reason, and failed counters |
| `last_error_code` | Redacted error category from the latest failure (no content, credentials, or raw provider errors) |
| `verified_at` | Timestamp when completeness verification passed |
| `updated_at` | Timestamp of the latest committed state or progress update |

When no `EmbeddingProfile` is configured (`stored = None` and `configured = None`), the Runtime directly sets every
vector-capable family to `absent` in memory without reading or writing `pc_vector_backfill_state` or starting
backfill. Once startup storage admission passes and `EmbeddingProfile` is active, the Backfill Manager initializes each
registered vector-capable family:

| `pc_vector_backfill_state` row at startup | Startup behavior |
| --- | --- |
| `completed` with matching `profile_fingerprint` | After startup admission, Backfill Manager reuses the matching `completed` row to build in-memory `ready` directly without running an extra backfill completeness scan |
| Row absent (first-time enablement, newly capable family, or already-complete DB upgrading to this version) | Run the same read-only completeness verification standard defined in Section 5 (0 model calls): as soon as missing historical vectors are found, insert `running`, mark memory unready, and hand off to background backfill; commit `completed` and mark `ready` only when all recall-eligible records are verified valid and complete (0 model calls); fail and reject if content corruption, mismatched fingerprints, or invalid vector values are found |
| `running` (interrupted by process exit or restart) | Mark memory unready; resume background backfill from `cursor_json` |
| `verifying` (interrupted during verification) | Mark memory unready; restart full completeness verification before publishing `ready` |
| `failed` (stopped by prior error) | Mark memory unready, log alert, and automatically retry from `cursor_json` (retaining committed vectors and progress); remain `failed` and alert if it fails again |
| `profile_fingerprint` differs from active profile | Treat as anomalous state and refuse startup |

> If the Server crashes after receiving model output but before database commit, that batch is recomputed on restart and
> may incur duplicate model billing; writeback idempotency checks keep database state safe.

## 4. Scanning, batching, rate limiting, and concurrent writeback

### Scanning and rate limiting

- Read current heads in deterministic `(scope_id, artifact_id)` cursor order inside short read-only transactions,
  releasing the connection before calling the model; skip records that already have complete matching vectors.
- Include only one Scope per embedding request so Scope-level privacy checks and usage attribution
  (`model_usage_observer`) remain accurate.
- Batch multiple Atomic Memory records from the same Scope. If a Topic Memory exceeds a per-request limit, split its
  inputs across model requests and commit the Topic and all its chunk vectors together after all vectors are validated.
- Never hold database connections, transactions, or head locks while awaiting embedding model responses.
- Advance `cursor_json` only to the contiguous frontier where all preceding batches have committed; never advance past
  failed or pending earlier batches. Record skip reasons (revision changed, ineligible, already complete); model
  failures and invalid inputs must never be counted as skips.

Historical backfill uses controls independent of the online `embedding_batch_size`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `batch_size` | `20` | Artifact heads per scan page |
| `request_max_items` | `10` | Maximum items per backfill request, independent of online batch size |
| `request_max_tokens` | `8192` | Maximum estimated input tokens per model request (capped by the model's declared `embedding_input_tokens_per_batch_limit` when unset) |
| `concurrency` | `1` | Maximum concurrent backfill model requests (`1` runs serially, `> 1` uses a bounded pipeline) |
| `requests_per_second` | `1` | Maximum model request start rate |
| `commit_max_vectors` | `5` (SQLite) / `20` (seekDB, OceanBase) | Maximum vectors per writeback transaction (an oversized Topic still commits atomically) |
| `write_pause_ms` | `30` (SQLite) / `10` (seekDB, OceanBase) | Pause in milliseconds after each committed write slice, outside locks and transactions |

The writeback protocol below applies to each commit slice of a completed batch.

On seekDB and OceanBase, increase concurrency and request rate together only when both the database and model have
spare capacity and online traffic can tolerate higher tail latency. Keep the default write pause when tuning these
settings. See [Section 6](#benchmark-observations-and-default-selection) for the measurements and default rationale.

### Concurrent writeback protocol

Within a single Server, live API requests, background extraction workers, and the backfill executor may concurrently
modify an Artifact. All writers lock the same `pc_artifact_heads` row via `ArtifactRepository.lock_heads()`
(`SELECT ... FOR UPDATE` on seekDB/OceanBase; no-op revision `UPDATE` write lock on SQLite) in a consistent lock
order. Keep SQLite writeback transactions short to limit write-lock contention.

When a batch's model results return:

1. Start a write transaction and lock the batch's heads (if a head was deleted before locking, roll back, exclude it,
   record the skip, and retry remaining items).
2. Re-read current `revision`, lifecycle, and `governance_generation` under the lock (seekDB/OceanBase must read fresh
   post-lock data rather than an older snapshot).
3. If the revision changed, the Artifact was deleted, or it is no longer recall-eligible, discard the stale result and
   record a skip without reinserting content or full-text rows.
4. Re-read the current projection and verify model inputs (including Topic chunk digest and `policy_version`). If the
   revision is unchanged yet content/chunks mismatch, roll back and set the family to `failed` (data anomaly).
5. Skip if the current revision already has complete matching vectors; otherwise atomically write all required vector
   columns/rows for that backend.
6. Update `pc_vector_backfill_state` progress and contiguous cursor in the same transaction, then commit and release
   locks.

| Concurrency sequence | Outcome |
| --- | --- |
| Normal revision commits revision 2 first | Backfill acquires lock, sees revision 1 is stale, discards result; revision 2 already has vectors |
| Backfill locks revision 1 first | Normal revision waits for lock; after backfill commits, normal revision commits revision 2 content and vectors together |
| Memory forgotten or retired without changing revision | Lifecycle/governance check under lock discards result; ineligible data is not re-indexed for recall |
| Topic Memory revised from 3 chunks to 4 | Entire old result group is discarded; vectors are never applied to the new revision by matching `chunk_ordinal` |

## 5. Completeness verification, execution carrier, and in-memory readiness

### Completeness verification

Reaching the end of the scan or matching expected counts does not prove completeness. Once scanning finishes, the
executor transitions the family to `verifying` and runs a consistent-snapshot check starting from `pc_artifact_heads`
across all recall-eligible records (scanning only vector tables misses records with no vector row at all, and equal row
counts do not rule out simultaneous missing and stale rows):

- **Atomic Memory**:
  - current projection `revision` matches the head;
  - `profile_fingerprint` matches the family's active model fingerprint;
  - `embedding_input_hash` matches the digest recomputed from current `kind` and `text`;
  - `embedding` satisfies the active profile's dimension, numeric validity, and normalization requirements.
- **Topic Memory**: every eligible Topic and all of its saved chunks map one-to-one with current-revision vector rows
  matching the active model fingerprint with no leftover old-revision vectors, and every Topic and chunk vector
  satisfies the same dimension, numeric validity, and normalization requirements.
- **Backend structures**: native vector indexes or SQLite `vec0` mappings align with base tables without missing
  structures or Scope mismatches.

To keep the snapshot short and reduce contention with online traffic, verification uses non-locking reads (no
`FOR UPDATE`) to load authoritative records, projections, tags, and backend helper entries in bounded batches, while
startup discovery stops at the first record with missing vectors and switches from a single-record probe to batched
scans only if that probe finds no missing vectors.

Normal writes remain allowed during verification because they always commit complete vectors. Any newly discovered
missing vectors are backfilled and re-verified; authoritative content corruption, mismatched fingerprints, or invalid
vector values transition the family to `failed` with an alert.

Once verification passes, a short transaction commits `status = 'completed'` and `verified_at` in
`pc_vector_backfill_state`. Immediately after commit, the Backfill Manager flips the family to `ready` in the main
process's `BuiltinRuntime` memory, enabling vector/hybrid recall.

### Execution carrier and process boundaries

Backfill Manager runs as an in-process asynchronous task managed by Server `lifespan`, reusing the database connection
pool, embedding model, and usage recorder, and updating main-process memory directly upon completion.

During shutdown, stop dispatching new batches, cancel batches awaiting the embedding model, and allow batches already
in a writeback transaction to finish as commit or rollback before releasing resources; only committed progress is used
for restart recovery.

- **Main-process recall paths**: `index.capabilities` stays enabled so normal writes continue saving vectors. All
  recall paths (search, context preparation, multi-turn recall) read in-memory readiness once before opening a read
  transaction (never querying state tables) and retain that decision for the duration of the transaction.
- **Spawned processing workers (`ArtifactProcessingSupervisors`)**: even in a single Server,
  `ArtifactProcessingSupervisors` spawns short-lived per-window child processes (`run_family_worker`,
  `run_topic_memory_worker`). Each worker invocation obtains its readiness snapshot at startup (if passed via worker
  spec, it must be updated per invocation rather than permanently reusing Server-startup state). After the main process
  finishes backfill, already-running child processes may keep their original full-text decision while subsequent
  invocations receive the new state.

The following background processing rules apply when an `EmbeddingProfile` is configured but the corresponding family
is not yet `ready`. In this state, Atomic Memory's `atomic_memory_related_mode=auto` selects the search mode based on
current vector readiness (using full-text search while unready, consistent with public automatic recall); when
explicitly configured as `vector` or `hybrid`, the existing `atomic_memory_related_fts_fallback` setting determines
whether full-text fallback is allowed. Neither setting's default changes.

| Background operation | `atomic_memory_related_mode` | `atomic_memory_related_fts_fallback` | While the corresponding family is not ready |
| --- | --- | --- | --- |
| Atomic Memory extraction and reconciliation | `auto` or `fts` | Any | Use full-text search and continue processing |
| Atomic Memory extraction and reconciliation | `vector` or `hybrid` | `true` | Use full-text search and continue processing |
| Atomic Memory extraction and reconciliation | `vector` or `hybrid` | `false` | Defer this processing attempt |
| Topic Memory historical candidate recall | Not applicable | Not applicable | Use full-text search and continue processing |
| Topic Memory historical candidate search during coordination | Not applicable | Not applicable | Use full-text search and continue processing |

Deferring means ending the attempt before calling the extraction model, preserving pending work without advancing
Source consumption progress, and rechecking readiness on a later scheduled invocation. Do not keep a Worker waiting,
spend model request budget on the wait, or classify unready vectors as an unrecoverable error; synchronous invocations
of the same processing flow follow the same rules. Atomic Memory defaults to `auto + false`, so background extraction
continues using full-text search while unready (and still computes and commits vectors for newly published Memories);
deferral applies only when `vector` or `hybrid` is explicitly required with FTS fallback disabled, while Source capture
and direct Memory creation and revision remain available.

For Topic Memory, these rules govern historical candidate searches only and do not disable the embedding model;
vectors for new content are still computed and committed with that content. Once a family becomes `ready`, subsequent
invocations resume the search mode selected by the original configuration, while already-started invocations retain
their startup readiness snapshot.

## 6. Cost estimation, benchmark observations, and observability

For N total vector inputs (1 per Atomic Memory, 9 for a Topic Memory with 8 chunks), B inputs per model request,
latency L per request, and concurrency C, ideal model time is approximately `N / B × L / C`. Per-Scope batch boundaries,
rate limits, retries, database locking, and final verification add overhead.

| Illustrative assumption (10 items/batch, 500ms/batch; not measured) | 1 worker | 4 concurrent ideal |
| --- | --- | --- |
| 10,000 vector inputs | 8m 20s | 2m 5s |
| 100,000 vector inputs | 83m 20s | 20m 50s |

### Benchmark observations and default selection

#### Test setup and scope

Tests used a single managed Server over HTTP and the real 1024-dimensional `qwen3.7-text-embedding` model. The
standard dataset held 512 Atomic records, 16 Topics, and 166 chunks (694 historical vectors). SQLite also had a
4-Scope test and a scale test with 2,000 Atomic records, 50 Topics, and 540 chunks. OceanBase ran on version 4.6.1.0
with a 2-CPU, 6 GiB tenant. Concurrent traffic totaled 13.5 QPS (8 Atomic FTS, 2 Topic FTS, 2 Atomic `auto`,
1 Atomic `create`, and 0.5 Atomic `revise`), plus `/v1/capabilities` polling. Measurements on a shared host describe
online contention within each backend. They do not rank databases or establish production latency guarantees.

#### Measured results

The model provider accepted 20 items in about 4.9 s and rejected 21 items with HTTP 400, confirming a hard limit of
20 items per request.

In the table, `C` is backfill request concurrency, `RPS` is the backfill request start rate, `commit` is the vector limit
per writeback slice, `pause` is the post-commit pause, and `items` is the model request item limit. HTTP-to-ready time
runs from HTTP availability until both families report `ready`. A dash means the time is not reported here. P95 ratios
are relative to the same-round baseline without backfill unless otherwise noted. Native-backend comparisons include
single-run timings as well as medians, so they show observed tradeoffs rather than isolating the effect of each setting.

| Backend | Backfill settings | HTTP-to-ready time | Online failures and latency |
| --- | --- | --- | --- |
| SQLite (`sqlite-vec`) | `C=1, RPS=1, commit=5, pause=30ms, items=10` | 115.7–132.2 s across 3 standard runs | No query or write failures in the standard, 4-Scope, or scale tests. Atomic FTS P50 rose from 49 ms to 61 ms on the standard set and from 77 ms to 112 ms on the scale set. The scale test passed 8/8 phase P95 checks, but not all checks passed on the standard set. |
| SQLite | `C=1, commit=5, pause=0ms` | — | No query or write failures, but FTS and write P95 repeatedly exceeded the benchmark thresholds, reaching 2.2–3.2× baseline. |
| SQLite | `C=2` or `C=4`, `commit=5, pause=30ms` | — | Each setting produced 3 online write failures (HTTP 500, `SQLITE_BUSY`) across 3 runs. `revise` P95 reached 2.7–7.5 s, with a maximum request latency of 10.35 s. |
| SQLite | `C=1, commit=5, pause=30ms, items=20` | 149.9 s, slower than with `items=10` | Online `running` P95 reached 2.28–2.87× baseline. |
| Embedded seekDB | `C=2, RPS=2, commit=20, pause=10ms` | 50.5 s median versus 158.8 s in a serial run | No query or write failures and 100% vector integrity over 3 runs. `running` P95 ratios were 2.60–2.89× for Atomic FTS, 1.78–2.22× for `create`, and 1.43–2.88× for `revise`. |
| Embedded seekDB | `C=2, RPS=2` or `C=4, RPS=4`, both with `pause=0ms` | No meaningful improvement over the paced `C=2` run | Higher online `running` P95 than with `pause=10ms` at `C=2`. |
| OceanBase | `C=2, RPS=2, commit=20, pause=10ms` | 49.9 s median versus 160.7 s in a serial run | Median `running` P95 ratios were 1.71× for Atomic FTS (1.52–2.73×), 1.62× for Topic FTS (1.39–3.31×), 1.64× for `create`, and 1.44× for `revise`. Post-ready ANN timeouts are described below. |
| OceanBase | `C=2, RPS=2, pause=0ms` | 84.6 s, slower than with `pause=10ms` | Online `running` P95 more than doubled compared with the paired `pause=10ms` run. |
| OceanBase | `C=4, RPS=4, pause=0ms` | Little improvement over the paced `C=2` run | Write tail latency roughly doubled compared with the paced `C=2` run. |

- **Batched non-locking verification** took a median of 1.44 s on seekDB and 1.18 s on OceanBase for 512 Atomic
  records. Topic verification took about 0.50 s on both native backends. On a separate SQLite dataset with 2,520
  Atomic records and 50 Topics, verification used 55 Atomic SQL statements (about 2.9–4.4 s) and 35 Topic SQL statements
  (about 0.6 s).
- **Crash recovery with the real model** passed on all three backends. After a `SIGKILL` following the first committed
  5-vector slice, restart preserved those vectors, made 0 model recomputations for the committed items, and reached
  `ready`.
- **OceanBase post-ready timeouts** affected concurrent approximate nearest-neighbor (ANN) queries under
  `REPEATABLE READ`. The queries encountered internal `-5627` (`OB_SCHEMA_EAGAIN`) schema-cache retries around
  automatic HNSW index rebuilds and ended at the 10 s query timeout (`4012`). Baseline runs without rebuilds
  overlapping the queries recorded 0 failures in 363 queries. The timing shows an association, not proof that the
  rebuild alone caused the timeouts.

#### Default selection derived from measurements

The cross-backend default of `concurrency=1` and `requests_per_second=1` limits background contention with online
traffic. Higher concurrency caused write failures on SQLite. On seekDB and OceanBase, `C=2, RPS=2` shortened
backfill but still raised online tail latency relative to running without backfill. It is an opt-in setting when the
database and model have headroom and online latency remains within the deployment's budget. The tested `C=4`
combinations offer no compelling gain for the added online impact and are not recommended.

Pace database writes as well as model requests. On SQLite, `commit_max_vectors=5` limits how much work a slice does
under the single-writer lock, while `write_pause_ms=30` gives online writes a chance to acquire it between slices.
On seekDB and OceanBase, `commit_max_vectors=20` amortizes transaction overhead, and `write_pause_ms=10` leaves time
for online work between commits. The nonzero pauses protect online P95 better than uninterrupted writeback in the
tested configurations. Pauses occur outside the transaction, and a Topic still commits atomically.

Keep scan paging and model request limits independent of online `embedding_batch_size`. A `batch_size=20` scan page
limits the number of heads read at once. Within each model request, `request_max_items=10` bounds the input count and
`request_max_tokens=8192` bounds the estimated token count. Setting the item count at the provider ceiling did not
improve SQLite performance, so the ceiling is not a throughput target. If the provider accepts fewer than 10 items per request, operators must
lower `request_max_items` explicitly. The declared per-batch token limit caps the automatic `request_max_tokens`
value. Configuration rejects an explicit token limit above that bound.

Implementation acceptance must measure and report median/P95 model latency by input length, vectors written per second,
rate-limit/retry counts, impact on online query latency, and final verification duration and resource cost.

### Vector backfill status endpoint

Add an optional object field, `vector_backfill`, to `/v1/capabilities`, keyed by Artifact family name. The built-in
Server in this RFC returns entries for both `atomic-memory` and `topic-memory`; an absent field means the Runtime does
not provide this observation, not that embeddings are `absent`. Each entry has two required fields:

| Field | Type and meaning |
| --- | --- |
| `status` | String enum: `absent`, `running`, `verifying`, `failed`, or `ready`; meanings are defined in the guide-level observability section |
| `last_error_code` | Nullable string; the endpoint returns a redacted error category only when `failed`, and `null` in all other states |

Example of the relevant response portion:

```json
{
  "vector_backfill": {
    "atomic-memory": {
      "status": "running",
      "last_error_code": null
    },
    "topic-memory": {
      "status": "ready",
      "last_error_code": null
    }
  }
}
```

Reuse the live in-memory refresh pattern of `Capabilities.extraction`, without querying the database or calling a
model; update `openapi/powercontext.yaml` and generated models during implementation. Publish persisted state changes
to memory only after successful commit, mapping database `completed` to public `ready`. Initially report stages and
failure reasons without promising a completion percentage or remaining-time estimate.

The existing `search_modes` field derives from Atomic Memory search capabilities and must use the same in-memory
snapshot as `vector_backfill`: before Atomic Memory is `ready`, advertise only the available `auto` and `fts` modes;
after readiness, advertise its supported vector modes as well. Topic Memory readiness must not advertise Atomic
Memory vectors prematurely. Internal `index.capabilities` remains enabled for normal writes.

### Logs and metrics

Follow the [observability guide](../development/observability.md), emitting startup, completion, retry, and `failed`
alert logs via `log_safely` without content, model inputs, vectors, credentials, or sensitive paths; register any new
structured fields in both locales.

## 7. Acceptance criteria

| Area | Required verification |
| --- | --- |
| Startup admission and guidance | Managed DB without a registered profile configured with embeddings rejects `server run` and prompts `db-migrate apply`; model switch or disable rejects with `embedding_profile_mismatch` |
| Scenario one (initial enable) | `db-migrate apply` creates vector schema, writes `pc_server_storage_profile`, and transitions existing valid Topic `pc_topic_memory_retrieval_shape` to `hybrid` (0 model calls); interrupted enablement recovers by regenerating a plan and resuming through the backend's existing recovery workflow (verifying historical checksums); Server auto-backfills on start while serving FTS and vectorized new writes, then flips to vector recall in memory |
| Scenario two (upgrade new family) | `db-migrate apply` reuses existing profile for the new family; existing complete families restore `ready` (skipping backfill scan if `completed`, or verifying with 0 model calls if no row exists) while the new family auto-backfills |
| Existing complete / empty DB fast path | Upgrading an empty DB or a DB whose vectors are already complete writes `completed` after passing Section 5 completeness verification and becomes `ready` with 0 model calls; invalid vectors (such as zero vectors failing unit normalization) are rejected |
| Anomaly detection | Mismatched `profile_fingerprint`, invalid dimensions, Topic history missing a retrieval-shape declaration, or missing content/chunks fail migration and startup validation rather than triggering backfill |
| Normal writes and concurrent writeback | Model failures never publish vectorless revisions; both lock orders prevent revision mixing; forgotten/retired records are never re-indexed for recall; deleted heads do not block remaining batch items; Topic chunk changes discard stale results without re-chunking |
| Verification and restart recovery | Completeness check always runs from `pc_artifact_heads`; crashes before/after commit, out-of-order completion, and post-failure restarts resume from contiguous cursor without skipping failed batches |
| Recall and worker consistency | Zero state-table queries on main-process recall; public automatic recall uses FTS while unready, and explicit vector/hybrid queries return HTTP 503; query embedding cache cannot bypass readiness; each worker invocation obtains a fresh readiness snapshot while already-started invocations retain their original snapshot |
| Background processing configuration | Cover every row in the Section 5 background processing table: test Atomic Memory `auto` and `fts` continuing with FTS under both fallback settings, and `vector` and `hybrid` with FTS fallback allowed and disallowed; deferral occurs before extraction model calls without spending model request budget or advancing Sources, resumes on a later invocation once ready, and applies equally to synchronous processing; both Topic historical candidate search paths use FTS while new content still publishes with complete vectors |
| Capability reporting and alerting | `/v1/capabilities` returns both families' `vector_backfill` states from memory without database or model calls; only `failed` returns an error category, and a missing field is not treated as `absent`; Atomic Memory `search_modes` matches the same snapshot and is not enabled prematurely by Topic readiness; failures emit redacted alert logs |
| Backends | Verified separately on file-backed SQLite (`sqlite-vec`), real embedded seekDB, and real OceanBase for DDL, transactions, lock waiting, mappings, and rollbacks |

Acceptance reports must clearly distinguish mocked models, real models, and real database runs.

# Drawbacks

- Background backfill shares model quota and database resources with live writes and queries, potentially causing
  contention; completeness verification scans the target family and may re-scan on interruption recovery or when
  missing items are found. The impact of SQLite write locks and verification read transactions on live requests must
  be measured.
- If a backfill batch is interrupted by a process crash after the model responds but before database commit, that
  batch is recomputed on restart, potentially incurring duplicate model billing.

# Related documents

- [RFC 1771: Unified database migrations](1771-unified-database-migrations.md): managed schema verification, backups, and upgrades.
- [RFC 1809: Atomic Memory](1809-atomic-memory.md): revisions, lifecycle, and normal revision handling.
- [RFC 1417: Topic Memory](1417_topic_memory.md): atomic publication of Topic and chunks per revision.
- [RFC 1803: Artifact search projections](1803-artifact-search-projections.md): separation between authoritative content and derived search projections.
- [RFC 1515: Artifact processing supervisor](1515_artifact_processing_supervisor.md): Server background worker supervision and concurrent write boundaries.

# Unresolved questions

Conservative defaults are set for SQLite, seekDB, and OceanBase. Higher-throughput defaults for dedicated high-capacity
deployments and the interaction between OceanBase automatic HNSW index rebuilds and concurrent vector reads under a
consistent snapshot remain areas for operational validation.

# Future possibilities

- Task coordination and readiness propagation for multi-Server deployments can be designed in a separate future
  proposal.
- Switching or disabling `EmbeddingProfile` belongs to vector lifecycle maintenance and its storage transitions and
  recovery workflows are outside this proposal.
- Other independent future directions include manual pause/resume controls, asynchronous normal-write embeddings,
  third-party plugins, and per-Scope readiness.
