---
title: "RFC 3482: Enterprise schema standards and unified database migrations"
description: "Which tables change, how to upgrade existing databases with writes paused, and how fresh installs and later changes share one migration chain while preserving DBA extensions."
---

- Proposal Name: `enterprise_schema_compatibility`
- Start Date: 2026-12-24
- RFC PR: [oceanbase/powercontext#3482](https://github.com/oceanbase/powercontext/pull/3482)

# Summary

This proposal follows [RFC 1771](1771-unified-database-migrations.md). **Managed seekdb and OceanBase databases keep native foreign keys by default.** Deployments that prohibit foreign keys can opt into application checks. Both modes use one migration chain, add missing comments, preserve business timestamp precision and allow compatible audit columns. Maintainers define each business change once. Release checks compare fresh installations and upgrades under the same configuration.

# Motivation

Consider a deployment that prohibits foreign keys and requires comments on every table and column. Business tables must also record who created and last modified each row, and when, with millisecond precision. A DBA can get the SQL through review only to find that the application rejects the database at restart or during the next upgrade. Disabling all checks could let the application run with missing unique constraints, incorrect column precision, or an incomplete migration.

A ban on foreign keys blocks DDL approval. Manually removing constraints breaks startup validation. SQL review, DBA execution and compatible extensions all work with native foreign keys, which protect direct SQL writes as well as application writes. Only deployments that need to remove these constraints should pay for extra application queries.

In an [OceanBase 4.3.5.6 comparison](https://github.com/oceanbase/powercontext/pull/3482#issuecomment-8177274796), median transaction time for creating a Scope with references was 15.20 ms with native foreign keys and 28.91 ms with application checks. Deleting a Scope with one cascading reference took 12.03 ms and 50.29 ms respectively. Each operation had 360 observations per configuration across six execution orders. These measurements cover repository transactions in that workload. They do not predict end-to-end latency.

A worker rebuilding a search index cannot identify the author of a memory. Use Sources, Artifact revisions and access audit events to explain provenance and actions. A deployment adding audit columns defines whose identity they record. Choose the precision of each new timestamp from its ordering, lease or audit requirements.

Suppose a DBA adds four nullable audit columns to `pc_scopes`. When the next release adds a business column, maintainers should write the operation once. The migration must detect name collisions before the upgrade and preserve existing audit values. Deleting a parent Scope must still leave no orphaned child Scopes. The design must meet all three requirements to remain maintainable.

# Guide-level explanation

## 1. What operators need to do

| Scenario | Operator action | Completion criteria |
| --- | --- | --- |
| Managed seekdb or OceanBase database from a released version | Run the standard Server migration once during maintenance. Keep the default `native` mode unless the deployment prohibits foreign keys | Reach the shared revision with the configured constraints, original data and compatible extensions |
| Fresh OceanBase database | Have the DBA review the target release’s table creation SQL and run the initialization job on an empty database | Startup requires initialized business configuration, successful validation, and a recorded revision |
| Fresh embedded seekdb database | Local initialization acquires the lock and uses the same SQL generation process | Users have no historical table creation scripts to run individually |
| SQLite | Run the standard Server migration | Advance from `v1_6_5` to the shared revision without changing SQLite tables, indexes or native constraints |
| Manually modified database | Use the target release to inspect the actual schema in read-only mode and distinguish supported extensions from unknown changes | Allow writes only after determining how to handle every difference |

For managed seekdb and OceanBase, set `POWERCONTEXT_SERVER_DATABASE_FOREIGN_KEYS=logical` in the deployment environment file to use application checks. Omitting the setting selects `native`. Use the same mode for migration, Server processes and SDK clients. SQLite keeps native constraints.

This document describes proposed behavior. See the [database migration guide](../docs/operate/database-migrations.md) for current release support and maintenance requirements. The scope covers managed Server storage, including SDK access to the same database. Support for independent third-party storage, revision chains for partial recovery tools, and arbitrary MySQL instances remains unchanged.

## 2. Which existing tables change

The inventory uses the [PowerContext 1.6.5 migration resources](https://github.com/oceanbase/powercontext/tree/powercontext-v1.6.5/src/powercontext/builtin/persistence/migrations/server_resources) at revision `v1_6_5`. This baseline already includes the Dream history index, both access relationship indexes and, when enabled, the vector backfill and Gateway state tables. Counts come from the final layout returned by `MySQLSchema.required(bundle.head)` and exclude historical tables dropped during migration. The categories below overlap.

| Object | Scope | Common change | Effect on existing data |
| --- | --- | --- | --- |
| Default managed tables | 74 tables and 663 columns, including 2 tables retained for Dream history | Provide meaningful comments for every table and column. Preserve existing nonempty comments | No business data backfill. Retained tables keep their contents and identities |
| Foreign keys | 24 child tables and 32 relationships, with 27 distinct tables across both sides | `native` retains all 32 constraints. Only `logical` adds 12 lookup indexes and drops the constraints. Both preserve existing indexes, 14 cascading deletes, 18 restricted deletes and restrictions on all parent key updates | Check for orphaned records during migration without triggering business deletes or automatically repairing inconsistent data |
| Business timestamps | 10 tables with 17 `DATETIME` columns and 9 tables with 13 `DATETIME(6)` columns | Preserve all existing precision. An optional audit timestamp may use `DATETIME(3)` when milliseconds suffice | No timestamp conversion. Existing sort order, lease boundaries, and archived values stay intact |
| Four audit fields | Of the 74 default tables, 10 already use a subset of `created_by`, `created_at`, `updated_by` and `updated_at` | DBAs check existing column semantics and add extensions to applicable tables only. No bulk addition of four columns | Leave unknown historical values null. Never substitute the upgrade time or current account for historical facts |
| Revision control table | Count `pc_schema_revision(version_num)` separately | Add table and column comments, retain the single-column primary key and revision semantics, and prohibit extra columns and triggers | Only the migration runner advances the revision |
| Optional objects | Vector storage adds 4 tables and 23 columns, including backfill state, and changes the layout of `pc_atomic_memory_current.embedding`. Embedded seekdb Code adds 3 tables and 25 columns. Gateway session state adds 2 tables and 16 columns | Create only enabled objects. All three features together give 83 tables and 727 columns, excluding the revision table | Preserve stored vectors, indexes and Code data. Skip comment changes on the two existing vector columns |

**Direct upgrades from `v1_6_5` with unchanged storage settings require no business data transfer or backfill.** In seekdb tests, restating a `NOT NULL VECTOR` column in place to add a comment returned error `1138`. For existing databases, preserve the definition and comment of `embedding` in both `pc_topic_memory_vector_topics` and `pc_topic_memory_vector_chunks`. Missing comments on these columns stay absent. The migrator neither copies nor replaces the tables to add comments and does not recompute embeddings. Add missing table comments and comments on the remaining columns as usual. New installations include comments on every managed table and column.

The proposal leaves existing table and index names, primary keys, and character sets intact and adds no management tables for enterprise rules. The details below support upgrade review. The implementation must derive the change list from release resources and never hard-code these counts into runtime checks.

<details>
<summary>Show the 32 foreign keys across 24 child tables</summary>

Each row lists child tables and their corresponding parents. When a row lists multiple children, each has the relationships shown. Two references to the same parent count separately when they use different column groups.

| Child table | CASCADE on parent deletion | RESTRICT on parent deletion |
| --- | --- | --- |
| `pc_artifact_handles`, `pc_artifact_heads`, `pc_topic_memory_revision_publications` | — | `pc_artifacts` |
| `pc_artifact_lineage_artifacts` | `pc_artifacts` | `upstream_*` → `pc_artifacts` |
| `pc_artifact_lineage_sources` | `pc_artifacts` | `pc_sources` |
| `pc_artifact_publications` | — | `source_*` → `pc_artifacts`, `target_*` → `pc_artifacts` |
| `pc_artifact_source_locators` | `pc_artifact_lineage_sources` | — |
| `pc_artifact_tags` | `pc_artifact_heads` | — |
| `pc_candidate_heads` | `pc_candidate_versions`, `pc_scopes` | `result_*` → `pc_artifacts` |
| `pc_candidate_versions` | `pc_scopes` | `target_*` → `pc_artifacts` |
| `pc_context_bootstrap_receipts`, `pc_dream_runs`, `pc_recurrence_match`, `pc_recurrence_observation`, `pc_scope_external_references` | `pc_scopes` | — |
| `pc_memory_entry_heads` | — | `pc_memory_entry_versions` |
| `pc_profile_policies` | `pc_scopes` | `pending_candidate_id` → `pc_candidate_heads` |
| `pc_scope_bindings`, `pc_scope_creation_requests`, `pc_scope_settings` | — | `pc_scopes` |
| `pc_scope_context_references` | `pc_scopes` | `referenced_scope_id` → `pc_scopes` |
| `pc_scopes` | — | `parent_scope_id` → `pc_scopes` |
| `pc_topic_memory_active_chunks`, `pc_topic_memory_active_topics` | — | `pc_topic_memory_revision_publications` |

</details>

<details>
<summary>Show the 30 timestamp columns that retain their precision</summary>

| Table | DATETIME(6) |
| --- | --- |
| `pc_artifact_processing_intents` | `claim_expires_at` |
| `pc_artifact_processing_queue` | `put_at` |
| `pc_artifact_tags` | `assigned_at` |
| `pc_artifacts` | `created_at` |
| `pc_context_prepare_diagnostics` | `started_at`, `finished_at` |
| `pc_profile_policies` | `updated_at` |
| `pc_source_collect_targets` | `updated_at`, `last_attempt_at`, `last_success_at` |
| `pc_source_runners` | `registered_at`, `last_seen_at` |
| `pc_topic_memory_revision_publications` | `published_at` |

| Table | DATETIME |
| --- | --- |
| `pc_agent_skill_targets` | `enrollment_expires_at`, `last_seen_at`, `created_at`, `updated_at` |
| `pc_artifact_processing_binding_states` | `last_auto_wave_completed_at`, `last_schedule_checkpoint_at` |
| `pc_artifact_processing_leases` | `lease_expires_at` |
| `pc_context_bootstrap_receipts` | `created_at` |
| `pc_decision_observations` | `created_at` |
| `pc_portable_restore_receipts` | `updated_at` |
| `pc_skill_packages` | `created_at` |
| `pc_skill_publications` | `observed_at`, `updated_at` |
| `pc_topic_memory_work_blocks` | `blocked_at`, `retried_at` |
| `pc_topic_memory_work_budgets` | `started_at`, `finished_at` |

</details>

For example, Topic Memory uses `pc_topic_memory_revision_publications.published_at` for ordering and pagination. Two publication timestamps ending in `.123101` and `.123102` could both end in `.123` at millisecond precision, losing their original order. Deployments that mandate millisecond precision for every timestamp need exceptions for these columns.

## 3. How to upgrade an existing database

Consider multiple nodes sharing an OceanBase database in MySQL mode. Use the target release and the original external evidence directory. Keep the current configuration in `oceanbase.env` for a standard upgrade. To remove native foreign keys, set `POWERCONTEXT_SERVER_DATABASE_FOREIGN_KEYS=logical` before planning. Replace `PLAN_ID` with the value returned by the current plan.

1. Rehearse on a copy. Record row counts per table, DDL execution times, lock waits, temporary space and recovery time. Estimate backup space for the database and maintenance evidence separately from the additional space used by DDL. Maintenance can take a long time even without a business data backfill.
2. Stop the API, background processes, schedulers, SDK clients writing directly to the database, and all other writers. Pause automatic restarts. Designate one maintenance host and run the migration once for the entire shared database.
3. Use `plan` to review the source revision, pending steps, affected tables, preserved extensions, conflicts, and scope of integrity checks. Confirm that you can restore the database backup and its accompanying maintenance evidence before running `apply`.
4. After `verify` succeeds, check for `state=ready`, `readiness_scope=server`, and `server_ready=true`. Start one upgraded instance, read back existing records, and test new writes, retrieval, and deletion constraints before starting the remaining upgraded nodes. Never run old and new writers concurrently.

```bash
powercontext server db-migrate plan --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
powercontext server db-migrate apply --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host \
  --plan-id PLAN_ID --backup-confirmed --maintenance-confirmed --yes
powercontext server db-migrate verify --env-file oceanbase.env \
  --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
```

**Switching at the current revision.** A database already at the target revision with native foreign keys can use the same offline procedure to switch to `logical`. The revision stays unchanged. Complete this operation before enabling vectors for the first time. Restart with the verified mode. Setting the option back to `native` cannot recreate the constraints. To undo the switch, restore the pre-switch backup, configuration and evidence.

Keep compatible extensions in place. A database with missing foreign keys required by its source revision, manually changed timestamp precision, or missing maintenance evidence cannot automatically qualify as upgraded. Use the original backup and change records to restore a registered state. Stop if you cannot establish the source state. Earlier supported releases follow the frozen prerequisite steps before applying the same new revision. If historical steps violate local DDL review rules, obtain approval before executing them. Never use the empty-database initialization script to overwrite an existing database.

For new installations, direct upgrades from `v1_6_5` and switches to `logical` at the current revision, use `plan --export-sql NEW_FILE` to review pending DDL. If the DBA must execute it, use `apply --external-ddl NEW_FILE` to authorize one statement at a time. After each `awaiting_ddl` response, the DBA runs the statement in that file. Wait for it to finish, then plan again and continue with a new file. After the last statement, plan and run `apply` once more to verify the result and complete maintenance. Keep writers stopped throughout. This mode cannot be combined with `--manage-service`. See the [database migration guide](../docs/operate/database-migrations.md).

When enabling vectors for the first time on an existing full-text database, the migrator also creates vector storage. The runtime backfills historical vectors. This operation does not support `--export-sql`, `--reviewed-sql` or `--external-ddl`. If the DBA must approve each upgrade statement, complete the upgrade with the full-text configuration first and schedule vector enablement separately.

### Interruption and rollback

DDL on MySQL-compatible backends may have committed before an interruption. Suppose the process exits after dropping the ninth foreign key in a `logical` migration. Recovery must match the recorded intent, database identity, result of that operation and remaining constraints. After confirming that remote operations have ended, follow the [interruption recovery procedure](../docs/operate/database-migrations.md) to replan and resume on the original maintenance host with the same mode. If someone also dropped the tenth foreign key without a corresponding intent, stop.

Repeating a completed upgrade returns `changed=false`. On failure, keep writes paused and the original recovery point intact. Never edit the revision manually or revert the application binary alone. To roll back, restore the database, configuration, and maintenance evidence from the same point in time, then verify with the matching old release before resuming writes. If the upgraded application has already accepted writes, reconcile changes since the backup first to avoid overwriting new data.

## 4. How many times do maintainers write each table change?

Suppose one release creates `pc_example` and the next adds `status`. The table name is illustrative. The following examples show the MySQL changes for each release.

```sql
CREATE TABLE pc_example (
    id BIGINT NOT NULL COMMENT 'Record ID',
    content TEXT NOT NULL COMMENT 'Record content',
    PRIMARY KEY (id)
) COMMENT='Example records';
```

The DBA may add four columns for this deployment. The deployment owns this SQL and keeps it outside the PowerContext migration repository. Writes that omit these columns must succeed.

```sql
ALTER TABLE pc_example
    ADD COLUMN created_by VARCHAR(64) NULL COMMENT 'Created by',
    ADD COLUMN created_at DATETIME(3) NULL COMMENT 'Creation time',
    ADD COLUMN updated_by VARCHAR(64) NULL COMMENT 'Last modified by',
    ADD COLUMN updated_at DATETIME(3) NULL COMMENT 'Last modification time';
```

For the next release, maintainers register the column addition once for this backend.

```sql
ALTER TABLE pc_example
    ADD COLUMN status INT NOT NULL DEFAULT 0 COMMENT 'Status, 0 means pending';
```

| Starting point | Migration behavior | Result |
| --- | --- | --- |
| Only `id` and `content` exist | Run the registered column addition | Existing rows have `status` set to 0 |
| Four audit columns already hold values | Run the same operation | The table gains `status` and retains all four columns and their values |
| The DBA already added a column named `status` | Report the table, column and reason for the conflict before the first change. Stop even if the types match | The DBA preserves the data, renames the column and reruns `plan` |
| Fresh installation of the second release | Use the generated SQL for the final schema | The table includes `status` from the start. Neither release’s incremental SQL needs to run |

If review rules require all four columns in the initial `CREATE TABLE`, the DBA may append compatible columns to the new table definition during review. The migration runner accepts the statement only if **the sole difference from the registered statement is the addition of permitted columns**. The runner extracts only the new columns, regenerates SQL from the original definition and rejects additional statements or other changes. Any review change requires a new `plan_id`. The runner never executes uploaded SQL directly. Pass the same `--reviewed-sql FILE` to `plan` and `apply` when a fresh installation or later upgrade creates a registered business table. With unchanged storage settings, the upgrade from `v1_6_5` to `000` creates no business tables. The DBA manages extensions to existing tables separately. Other tables keep their extensions without resubmission, and the runner follows the same code path for every organization.

# Reference-level explanation

## 1. Define each change once for both installation paths

**A single migration chain has one logical revision history and one incremental definition per backend for each business change.** SQLite and MySQL-compatible backends retain their own dialect entry points. Both foreign key modes, registered historical sources, vector profiles and Code configurations share the same target revision. Only the selected mode determines whether to include lookup indexes and foreign key removal in the plan.

| Artifact | Maintainer | Purpose |
| --- | --- | --- |
| Business changes and required data tasks | Change author | Register column definitions, comments, data conversions and checks once in the shared `000`. Declare logical relationships alongside changes that introduce references |
| Target schema, recoverable intermediate states and source registrations | Build tools generate or verify these from the revision chain. The author reviews them | The runner identifies revisions, checks results and resumes interrupted operations |
| Initialization SQL and upgrade review checklist | Generated automatically at release or planning time | DBAs review the actual operations. Future changes must derive from the registered definitions, never from these files |
| Local extensions | Deployment operator | Record extensions only in the maintenance plan and evidence for that database. The release version stays the same |

### Contributor workflow

1. Start from the latest frozen revision. The first schema change creates the shared `server_resources/versions/000.py` and `server_resources/mysql/versions/000.py`. Subsequent changes update the same draft using the existing SQL, snapshot, domain task and source registration mechanisms. Paths are relative to `src/powercontext/builtin/persistence/migrations/`.
2. For each configuration, all supported source paths must yield the same target schema. Check SQLite fingerprints, MySQL intermediate states, both foreign key modes, vector and Code layouts and the storage compatibility rationale. Published scripts and dependencies remain unchanged. Relaxing comment parsing alone requires no empty revision if storage stays unchanged.
3. Generate and check installation SQL from the shared `000` before freezing. At release time, run `make version-bump`, `make schema-freeze` and `make release-check` in that order, passing `VERSION=X.Y.Z` to each. The freeze tool renames registered resources and verifies frozen history. Only released versions qualify as upgrade sources.
4. Inspect the actual schema and domain state after a clean install and a real upgrade, then compare the managed portions. Block release if the generated SQL drifts, a new column is missing or a deployment gains a separate revision chain.

### Generating complete table definitions from a single change

On MySQL-compatible backends, the incremental SQL registered for each step is the only hand-written DDL source. Register changes and recovery layouts for each step in `schemas/mysql-000.json` and table and column descriptions in `schemas/mysql-comments-000.json`. The build tool replays frozen history, the shared `000` and domain tasks in a temporary seekdb and extracts the final table definitions from that database. Strip instance state such as the current database name and counters. Keep explicitly specified table options, comments and indexes. Use intermediate validation layouts for comparison only. They lose information needed to reconstruct the SQL. For example, `v1_6_4` declares `TABLE_MODE = 'EXTREME'` for `pc_artifact_processing_queue`, an option that current schema comparison ignores. Check such options separately during generation and live database comparison. Block release if reconstruction fails. Never fill gaps with a second hand-written initialization script.

```bash
uv run --locked --extra seekdb python scripts/schema_mysql_initialize.py --write
uv run --locked --extra seekdb python scripts/schema_mysql_initialize.py
make schema-check
```

The first command generates the shared `schemas/mysql-initialize-000.json` from the `logical` layout. For a `native` installation, the runner omits the 12 additional indexes and includes the registered foreign keys. Only an unpublished `000` can be updated. The second command replays migrations again and compares the generated file. `make schema-check` compares 32 combinations of two source paths (default and 1.4.0 bridge), two foreign key modes, vectors, embedded Code and Gateway session state. It checks managed columns, indexes, table modes, comments and relationships. Live database upgrades and recovery still need separate acceptance.

### Why a new database can skip historical DDL

The [current MySQL runner](https://github.com/oceanbase/powercontext/blob/powercontext-v1.6.5/src/powercontext/builtin/persistence/migrations/mysql.py) applies and verifies each revision in sequence. Some earlier steps create foreign keys that later steps look up by name and drop. A policy that prohibits foreign keys can block the first table creation on an empty database even if the last step would remove them.

The `db-migrate` workflow uses the replayed table definitions and registered relationships to generate the selected layout directly. In `native` mode, it creates parent tables before their children and includes foreign keys. In `logical` mode, it creates the lookup indexes without first creating foreign keys. Both modes include the optional objects for the enabled profiles. Planning fixes deployment-specific values such as vector dimensions. Never concatenate historical SQL, edit constraints with text substitution or rely on ORM auto-creation.

1. Generate an initialization plan only after confirming the target is empty and no maintenance operation remains unfinished. Bind the plan to the database identity, release version, configuration and digest of the actual SQL. Databases with existing business objects follow the usual identification process.
2. Keep the maintenance lock throughout the operation. Automated execution and DBA change tickets use the same plan. Before each automated or external DDL statement, durably record its intent, statement digest and expected before and after states outside the database. Check the live result before authorizing the next statement. The pending revision alone is insufficient for recovery. Resume only from confirmed steps of the same operation. Reject partially initialized databases of unknown origin.
3. After table creation, verify the complete schema and check for unexpected business data. Register a retryable empty-database initialization task on the target revision. Reuse domain logic to write the Processing configuration, initial authorization revision, search projection versions, Topic retrieval shape and applicable vector profile. Check each item for missing or duplicate entries and configuration conflicts. Never assume that intermediate records from older revisions exist.
4. After the last DDL statement, write initial data, verify logical relationships and domain state, and register `pc_schema_revision` in one data transaction. After commit, record checksums and external completion evidence compatible with future upgrades, identifying the empty-database initialization path. After an interruption before commit, recheck the created schema and retry the transaction. If the commit succeeded but evidence is incomplete, match the original intent and revalidate the revision and data before completing the evidence. Never initialize twice or edit the revision manually. Later upgrades use the same incremental chain.

## 2. Foreign key modes and existing comments

### Preserving write and delete behavior in `logical` mode

In `native` mode, the database enforces references and the application skips its additional parent lookups. In `logical` mode, PowerContext enforces the following rules inside managed transactions.

The new revision extracts the 32 relationships from the prior layout for review and freezes each set of child and parent columns, null handling, and update and delete actions. Future changes register new relationships alongside the business changes. Migration checks use this list so that the [current validator](https://github.com/oceanbase/powercontext/blob/powercontext-v1.6.5/src/powercontext/builtin/persistence/migrations/mysql_schema.py) can still check references after physical foreign keys disappear. The relationship definitions ship with the package and require no new database table.

- **Adding or changing a reference.** Every write path, including bulk imports, background jobs and restores, must lock parent keys in a consistent order, verify the full composite key and write the child row in the same transaction. Preserve existing null semantics and CHECK constraints, and prevent mismatched Scope identities. Handle lock conflicts within existing transaction boundaries.
- **Deleting a parent or changing its key.** Lock the parent row in the same way and read the latest references. Determine which rows would cascade and which references would block deletion before processing child rows in dependency order. Roll back the entire operation if any restriction fails. A referenced key cannot change while references exist. Cover concurrent inserts, deletes and retries after failure for self-references and multilevel cascades.
- **Example.** If A references B through `pc_scope_context_references`, deleting A removes its outgoing reference. Deleting B must fail while the reference exists. Concurrent creation of the reference and deletion of B must serialize so that both cannot succeed and leave an orphan. Direct SQL bypassing supported write paths loses database foreign key protection, so restrict write access.
- **Offline checks.** With writes stopped, check that each reference has a matching parent using the full key. Stop on any orphan. Run the check once before and once after migration. Routine startup keeps its existing readiness checks without adding a full table scan for each relationship.

### Migration execution order

1. Preflight all pending changes. Record each constraint’s structural identity and actual name. Check indexes for finding child rows, extension dependencies and available space. Inspect automatically generated foreign key indexes. Where necessary, register and create a regular index for child lookups first. Never infer an index’s role from its name or drop it automatically with the constraint.
2. For a transition to `logical`, add the 12 lookup indexes first. Identify each constraint by its child and parent column groups and actions. Drop constraints one at a time and verify those remaining. Stop if a name is ambiguous. In `native` mode, skip both the additional indexes and constraint removal.
3. Use registered definitions to fill in missing table and column comments. When restating a column definition, preserve its type, precision, character set, collation, default, nullability and other attributes. Compare the schema before and after the change to detect unintended column changes. Skip both non-null `embedding` columns in existing Topic vector tables, preserving their definitions and comments.
4. Verify the target schema, preservation of extensions and domain data before completing maintenance. Advance the revision only for a version upgrade. A mode switch at the same revision still requires evidence for each statement and its expected result. Even when routine validation ignores comment text, recovery must verify that comments were written before marking those steps complete.

## 3. Startup checks and extension boundaries

Startup, `plan`, `apply`, `verify` and interruption recovery share the same schema comparison rules. Normal startup inspects existing databases in read-only mode and never repairs them. A matching revision alone is insufficient. Startup requires all registered foreign keys in `native` mode and the registered lookup indexes with no physical foreign keys in `logical` mode. Keep the full observed schema for recovery and diagnostics. Compare its managed subset with the configured target.

| Object | Allowed differences | Reject |
| --- | --- | --- |
| Managed objects | Ordinary table and column comment text and backend display differences already covered by existing rules | Missing tables or columns, changes to types or precision, incompatible identity collations, changes to primary keys, uniqueness, CHECK constraints, required indexes or registered constraints |
| Extra business columns | Nullable columns or required columns with a verified, usable non-null default | Columns that writes cannot omit, name collisions, generated expressions or unknown modifiers |
| Audit defaults | Compatible constants and `DEFAULT CURRENT_TIMESTAMP(3)` only for additional temporal columns of matching precision | Arbitrary functions, session-dependent expressions and unsupported automatic updates |
| Extra indexes and objects | Independent regular indexes that preserve constraint semantics and independent tables without dependencies | Additional uniqueness requirements, triggers on managed tables, unregistered foreign keys or dependencies blocking migration |
| Control and special objects | Only comment differences on the revision table. Retained tables, vector objects and Code objects follow their registered rules | Applying business table extension rules to bypass dedicated validation |

The parser removes only ordinary `COMMENT` clauses in recognized syntactic positions. Unknown syntax still fails. Release checks require comments on every managed table and column in new databases. Runtime checks let DBAs reword descriptions. The runner detects changes to the live database after planning and requires a new plan if they invalidate the approved operation.

Writes, reads, copies and restores list managed columns explicitly. Fix positional writes before accepting extensions on those paths or keep their dedicated restrictions. The four columns can store values that the deployment supplies. PowerContext cannot automatically identify the end user, and the database account does not establish the business actor. Business APIs and portable archives do not automatically include extension columns. Deployments requiring a complete audit history must manage those records separately.

### Modifying, renaming and rebuilding tables

- **Adding columns or indexes**. Check new names across the entire upgrade path and preserve local columns and regular indexes. An extra column cannot satisfy a pending managed change. Only the original operation’s maintenance evidence can establish that a step committed.
- **Renaming, dropping or changing the type of a column**. Inspect local indexes and other objects that depend on the column. On conflict, stop before the first write and identify affected objects and possible remedies. Never discard, overwrite or take ownership of a local column automatically.
- **Rebuilding or dropping a table**. Preserve compatible local column definitions, comments, values and indexes from the actual schema. Copy rows using an explicit key mapping. Verify row counts, the set of keys and every extension value before switching tables. Retain the original table for recovery. If a lossless mapping is unavailable or a drop would discard extensions, the DBA must move the affected data and resolve conflicts before replanning.

## 4. Delivery and acceptance

The proposal leaves HTTP and SDK business interfaces and primary keys unchanged. It extends maintenance plans to export SQL for review, validate appended columns, track external execution and initialize empty databases. These proposed capabilities require changes to the current CLI.

Implement comment parsing, extension preservation and conflict detection first. Verify application integrity independently on real databases without foreign keys. Run the same concurrency and deletion tests on a control database with foreign keys to expose gaps that database enforcement might mask. Release the unified target revision only after foreign key removal, comment coverage and fresh installation pass acceptance together. Repeat the following checks for subsequent schema changes.

| Scenario | Required evidence |
| --- | --- |
| Fresh install and upgrade from a released version | Compare schemas, initialization invariants and relationship rules on real seekdb and OceanBase in MySQL mode under matching configurations. Cover both foreign key modes, supported sources, vectors on and off and applicable Code settings. Pass existing SQLite upgrade tests |
| Mode switch at the same revision | Change `native` to `logical` offline, interrupt after a constraint drop, resume and verify. Check that the revision stays unchanged, a repeat has no effect, and startup rejects a mismatched configuration. Reject automatic reversal |
| Two successive changes | Create the example table, populate one database with four audit columns and leave another without them, then add the business column. Use the same release resources. Verify all old values, new reads and writes, restart and a later upgrade |
| Conflicts and recovery | Detect name collisions, unknown defaults, foreign keys inconsistent with the configured mode and local index dependencies before writes. Interrupt after DDL commits, during initialization registration and during comment changes. Verify safe recovery or explicit refusal |
| Referential integrity | Cover all 32 relationships, null references, self-references and multilevel cascades. Race child insertion against parent deletion and verify rollback, orphan detection and restricted deletes |
| Historical data | Compare Scopes, Artifact revisions, timestamp precision, pagination, queues and retrieval results before and after upgrade. Read old vectors and preserve original business identities |
| Runtime cost | Compare identical Source-linked memory writes with native foreign keys and application checks on the same backend. Alternate the order, verify orphan rejection in both cases and report SQL counts and median and p95 transaction latency. Test concurrent writes separately |
| Upgrade cost | Measure DDL, relationship checks and domain validation separately at representative sizes. Publish the elapsed time, lock waits and peak space used to estimate the maintenance window |

# Drawbacks

Existing deployments without extensions also need a maintenance window. Deployments choosing `logical` take on application concurrency checks, additional queries and restrictions on direct SQL. The cost of commenting all tables, finding referencing rows and rebuilding tables depends on the backend and data volume. A single upgrade chain still needs testing across supported configurations and extension combinations.

# Rationale and alternatives

- **Require native foreign keys everywhere.** Database enforcement covers every writer, but deployments that prohibit foreign keys need an exception before they can install PowerContext.
- **Remove foreign keys everywhere.** All managed deployments would incur extra queries and lose database protection for direct SQL writes.
- **Copy vector tables to add missing comments**. This provides full comment coverage on existing installations. Rewriting every vector and rebuilding the indexes costs too much for a metadata-only change.
- **Separate migrations per deployment type**. Each new table, data repair and recovery operation would require checking two histories, increasing the chance of omissions.
- **Relax startup checks alone**. Table creation reviews and subsequent upgrades could still fail. Data would lose protection when physical foreign keys disappear.
- **Require the same four columns and millisecond precision everywhere**. Every deployment would inherit local naming conventions, ambiguous historical attribution and reduced time precision.
- **Keep one upgrade chain and generate initialization SQL**. The initial conversion costs more. Afterward, authors describe each business change once. Frozen definitions reproduce generated artifacts, and operators maintain only their local additions.

# Prior art

[RFC 1771](1771-unified-database-migrations.md) defines a single revision chain, maintenance with writes paused and external evidence. This proposal retains those rules, changes empty-database initialization and extends [existing compatibility checks](https://github.com/oceanbase/powercontext/blob/powercontext-v1.6.5/src/powercontext/builtin/persistence/migrations/mysql_schema.py) to cover comments, audit columns and preservation during upgrades.

# Unresolved questions

- Which file format should the existing CLI use to exchange reviewed SQL and DBA execution results so different approval systems can verify the same plan?
- Which backend versions require batching comment changes within the same maintenance window? Tests on real large tables must inform the release strategy.

# Future possibilities

Deployments may need application-supplied audit identities, automatic last-modified timestamps or portable archives containing extension columns. Each requires a separate definition of identity sources, update semantics or archive compatibility. The initial scope excludes arbitrary SQL rewriting, deployment-specific migration branches and online upgrades with mixed versions.
