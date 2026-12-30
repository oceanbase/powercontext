---
title: "RFC 3558: Upgrade the database when the Server starts"
description: "Stop writers, update the package and start the Server. Define which changes can run, how to resume them and when the instance can serve traffic."
---

- Proposal Name: `server_startup_migrations`
- Start Date: 2026-12-28
- RFC PR: [oceanbase/powercontext#3558](https://github.com/oceanbase/powercontext/pull/3558)
- Tracking Issue: [oceanbase/powercontext#3281](https://github.com/oceanbase/powercontext/issues/3281)

# Summary

Move routine upgrades into the Server's startup path. A compatible database opens without contending for a migration lock. When a change is required, the main process acquires exclusive migration access, checks again and completes the outstanding revisions before serving traffic. Operators own recovery copies. This proposal replaces the routine CLI workflow in [RFC 1771](1771-unified-database-migrations.md) and keeps its ordered revisions, frozen resources and backend-specific validation.

# Motivation

Today an operator may have to generate a plan, choose a backup mode, retain local evidence and run a separate apply command even when the package, configuration and data directory are unchanged. A plan can go stale while another instance is upgrading. An unsupported backup mode can prevent a valid upgrade. A lost connection can leave committed DDL ahead of the recorded revision. We want one repeatable entry point and a precise answer to two questions. What has committed? Can the next operation run safely?

## Scope and compatibility

This proposal covers existing Server databases from supported releases. No opt-in flag is required. Installing a package alone does not connect to the database. **The first start of the new main process** can change data, including a start triggered by a supervisor.

| Decision | Routine workflow in RFC 1771 | Proposed workflow |
| --- | --- | --- |
| Who initiates work | An operator generates a plan and confirms a separate job | The main process inspects read-only, then locks and replans if changes are needed |
| How to protect data | Select a backup policy and record evidence through the migration command | The operator prepares and verifies a recovery point before first start |
| How to continue | Choose a recovery path using execution records | Retry startup and reconcile committed revisions with actual state |
| When to admit traffic | Deploy the service after a separate migration | Check database acceptance, instance readiness and individual capabilities separately |

Keep frozen revisions, source identification and data acceptance rules. Package management stays with the installer. This proposal adds no `service upgrade`, general downgrade, rolling upgrade or automatic adoption of arbitrary legacy databases. Releases that require additional business decisions provide dedicated conversion tools and instructions.

# Guide-level explanation

> **Proposed behavior for a future release.** Follow the guide for your installed version until this ships. The first start can change persistent data without prompting. It creates no automatic backup and performs no automatic restore. For rollback, stop writers and make a restorable copy **before** starting the new binary. Installing the old package cannot undo committed changes.

## One managed service

For a personal service installed with uv, keep the original installation channel, extras, interpreter, configuration and data location. Stop on any error.

1. Run `powercontext service stop`. Confirm that all writers have stopped and take any required backup.
2. Update the package through the original channel. Use `uv tool upgrade powercontext` for an unpinned installation targeting the latest release. With a version pin, including one set by the official installer, that command can succeed without changing versions. Rerun the original installer with `--version <target-version>` or specify the target version in the original uv install command.
3. Run `powercontext --version`. Only run `powercontext service start` if the output matches the target version.

The controller checks the service owner, registration and target. It may refresh the installed version in the existing definition. A different interpreter, configuration or database requires an explicit registration change. A second start waits for the same managed attempt or reports that it is running. A foreground deployment instead starts `powercontext server run --env-file /srv/pc/server.env` through its normal supervisor.

## Skipping releases and starting again

Suppose a database is at revision A and the target package contains B followed by C. Install the target package directly. The main process follows the revision chain without starting intermediate releases. Letters denote revisions in this example.

```text
$ powercontext service start
Database upgrade required. No automatic backup.
A -> B  Schema and required data verified. Committed B.
B -> C  Indexes and final checks passed. Committed C.
Database verified. Service ready.

# Next start after a normal stop
$ powercontext service start
Revision C compatible. No migration required.
Service ready.
```

## Shared database

1. Stop **all** old Servers, workers, scheduled writers and automatic restarts. Only the deployment owner can enforce this across hosts. The migration lock does not block ordinary SQL. Rolling upgrades and mixed-version writes are unsupported.
2. Upgrade A and start it. Wait for database acceptance and a successful `powercontext --json ready` on A. With vectors enabled, run `powercontext --json capabilities` against A and wait for both `vector_backfill` entries, `atomic-memory` and `topic-memory`, to report `status` equal to `ready`. A missing result, timeout or released lock cannot authorize another replica.
3. Upgrade B to the same release and start it against the same storage configuration. A conflicting model or dimension stops B without altering shared data. If A exits during migration, keep writers stopped and retry on A or the upgraded B under the recovery rules below.

## Diagnostics and automation

Remove the general `server db-migrate plan` and `apply` commands, including confirmation, backup, plan ID, evidence directory, lock and service management options. An obsolete invocation fails before connecting. Replace that deployment step with the normal startup command. Dedicated migrations for exceptional releases and scope archive operations remain separate. A scope archive is not a database restore point.

Dedicated maintenance commands remain available. Use `powercontext server processing-migrate` to change Processing configuration and `powercontext server atomic-memory-rebuild-projection` to repair Atomic Memory projections. Both commands accept `--action plan`, `--action apply` and `--action verify`. A managed database must already be at the target revision. Stop all writers before applying changes and follow the recovery point and confirmation requirements for that operation. Never run these commands concurrently with startup migration.

Use the original server configuration and address the intended instance. These checks are optional.

| Command | Interpretation |
| --- | --- |
| `powercontext service status --json` | Local manager, logs and last attributable startup event if present. A stopped service exits nonzero |
| `powercontext server db-migrate status` | Read committed and pending revisions. Exit 0 means the query worked. Execution progress is unknown. |
| `powercontext server db-migrate verify` | Check the target database without writing. An incomplete check or unmet target exits nonzero. |
| `powercontext --json ready` | Can this instance receive traffic? |
| `powercontext --json capabilities` | Available features and backfill status for each memory family |

Embedded seekDB holds its directory exclusively. While it runs, inspect the Server logs or use `powercontext service status`. Run database `status` or `verify` only after the engine stops.

The following examples illustrate recovery branches and summarize read-only query results in plain language. Automation must use the JSON fields defined below.

```text
$ powercontext service start
Database upgrade required. No automatic backup.
Committed revision B. Applying C. Service not ready.
[storage_connection_unavailable] Commit result unknown. Keep writers stopped.
$ powercontext server db-migrate status
Last confirmed revision B. Remote progress unknown.

# After the failed attempt exits, retry on one upgraded host.
$ powercontext service start
Migration lock acquired. Rechecking C.
# If C committed before the reply was lost
Revision C verified. No changes required. Service ready.
# If a batch committed but C did not
Resuming after 20,000 of 50,000 rows. Checks passed. Committed C. Service ready.
# If the database still has a conflicting operation
[maintenance_busy] Check powercontext server db-migrate status before retrying.
# If a conflicting index definition cannot be reconciled
[recovery_required] Expected (v, id), found (id, v). No object dropped.
Resolve the conflict before retrying powercontext service start.
```

A terminal wait limit is independent of process lifetime, SQL deadlines and readiness probes. A timed-out managed CLI exits nonzero if readiness is unconfirmed. Check the original process before retrying. A foreground process stops if terminated. If only the port or a component fails after migration, correct that condition and restart. Do not roll back the schema automatically.

## When a wait expires

The controller reports the current phase, confirmed revision, observable progress, elapsed time and next action for this start. Report missing progress as unknown. After the controller exits, check the original instance and database before retrying.

| Observation | Action |
| --- | --- |
| A terminal lost contact during migration | Keep writers stopped. Inspect the original job and logs. A second `service start` can wait for that job. Interrupting its original controller with Ctrl+C can trigger shutdown and cleanup |
| The migration lock was unavailable | Identify the current executor. Never force an unlock or launch another writer |
| A statement timed out, the connection dropped or a commit reply was lost | Keep the outcome unknown. Reconcile through the same entry point after the original process exits |
| The database passed verification but the service port is occupied | Fix the port conflict and restart from the committed revision |

Configure startup and readiness probes separately so the platform does not repeatedly terminate a progressing migration. The number of skipped releases cannot predict total execution time.

# Reference-level explanation

## Responsibilities and call sequence

The following sections distinguish protocol requirements from behavior available in [implementation proposal #3560](https://github.com/oceanbase/powercontext/pull/3560). Function names locate responsibilities and carry no public API guarantee.

| Entry or module | Input, action and result |
| --- | --- |
| Local controller | `service start` and `service restart` check registration and wait for one main process. Foreground `server run` enters that process directly |
| Startup inspection | `_prepare_server_storage` selects the configured runner and inspects read-only. Reuse this attempt's acceptance if compatible or call `upgrade_at_startup` for changes. Background workers exit when migration is pending |
| Storage runner | SQLite rereads under the file lock. The MySQL-mode runner rechecks the target through `run_startup`. The embedded engine owns its directory exclusively. Shared databases use `guarded_startup` |
| Revision execution | Read frozen resources, execute remaining changes and run domain checks. Shared writes call `lock_revision` inside the transaction to check the predecessor. Reread the committed target on completion |
| Service admission | After database acceptance continue service initialization. Publish instance readiness and search capabilities under their respective conditions. Migration never starts other services |

Foreground startup, database diagnostics and vector preparation reject conflicting database targets in the environment and the selected configuration file. Equivalent targets are allowed. Managed services use their registered environment and require absolute paths for persistent SQLite files and embedded seekDB data directories. When opening the runtime, check the actual target and the presence of `pc_schema_revision` again. A different target or a missing revision table stops startup before any SDK initialization. Reuse prior data checks only for the same admitted database, revision and profile within this startup task.

## Database objects and durable state

| Object | Change and lifetime | What it establishes |
| --- | --- | --- |
| `pc_schema_revision.version_num` | Reuse the single revision row and store raw revision IDs. Ignore display aliases in comparisons | Last verified and registered revision. Later DDL may already have taken effect |
| `pc_maintenance_state` | New shared database control table. Prepare on the first required change and retain after the job | A permanent lock target. Row presence alone cannot identify an active migrator |
| `pc_vector_backfill_state` | Reuse the per-family profile fingerprint, state, cursor and verification result for enabled vector tasks | Backfill progress for that family and profile |
| Domain task progress | Reuse the task's own durable cursor or derive completion from stable business predicates | A verifiable batch boundary after interruption. Progress is unknown when evidence is unavailable |

This proposal adds no generic migration journal, progress or backup tables. Lock and progress fields stay out of the revision row. Local observations from a controller cannot replace database acceptance.

### Shared database control table

The table definition is independent of business revisions. Creating it neither advances the business revision nor changes frozen snapshots. SQLite and embedded seekDB do not create this table. The framework executes the following SQL.

```sql
CREATE TABLE pc_maintenance_state (
    singleton INT NOT NULL,
    PRIMARY KEY (singleton)
)
```

Before inspecting or creating the control table, verify trigger visibility on every shared maintenance session, including preflight. An empty `SHOW TRIGGERS` result can hide a trigger from an account without access. Keep checking the actual definition and triggers after the privilege check. Use separate transactions for preparation and acquisition.

1. The preparation transaction inspects any object with this name. Create the table if missing, insert `singleton = 1` if absent and commit. Reread after concurrent creation or insertion conflicts. Accept only the expected column and primary key with no triggers. Preserve the evidence and stop on a view, extra columns, unexpected committed rows or a conflicting definition.
2. The guard transaction locks row 1 and inserts **uncommitted** `singleton = 0`. The guard must see 0. The independent worker must see only committed 1. Always roll back the guard at the end. This removes the temporary row and preserves the permanent one. If 0 persists or another connection can see it, stop and inspect transaction isolation. Never delete it automatically.

Interruption after control table creation leaves the business revision unchanged. Revalidate and repair a missing fixed row on the next required write. Compatible read-only startup and diagnostics never provision the table. Validate it separately from the business snapshot before excluding it by name.

## Local controller and main process

The local service lock protects registration. The database migration lock protects shared changes. The controller never executes migrations. The main process never calls back into service management.

1. Under the local lock check ownership, interpreter and environment, address, configuration, data directory and database identity. For a package-only update preserve autostart policy and compare the definition on disk with the one loaded by the manager. Inspect both after interruption. Never infer interpreter changes from the shell `PATH`.
2. Match progress by service, attempt, process and target. Ignore stale results. The main process reports phase, last update and commit certainty. The controller may stop waiting early only if the manager and main process can finish cleanup independently. Otherwise keep waiting in the foreground.
3. Start the local liveness timer after database acceptance, then check readiness. A responding port cannot identify this attempt. On confirmed failure suppress restart loops, clean up this attempt's process and show where to find logs. Resume normal supervision on readiness.

### Progress and failure reporting

Migration precedes listener startup. While the managed process is migrating, the controller reports a long wait once and continues observing it. A second `service start` waits for the original owner, including when the controller is still launching the process. It must verify the live registration and listener before reporting success.

The local startup event records observations. Only the database establishes migration results.

- The main process reports inspection, lock wait, the revision being applied, confirmed commits, verification, readiness and failure. Events include an attempt, PID, sanitized target and timestamp. Failure records a short error code. The CLI provides the next action.
- The controller accepts events matching the service, process, attempt and target. If events are stale or unavailable, display the last confirmed time and unknown state. Direct users to manager logs and read-only diagnostics for the same database. Never infer commit success from log text.
- Success or failure closes the observation. A new attempt gets a fresh identifier. Waiting again on the same process retains its identifier. Lost observations cannot prevent database recovery. Exclude credentials, connection strings, application content and raw SQL parameters.

Inspect `startup` in `powercontext service status --json`. After an unexpected exit or 120 seconds without a fresh nonterminal event, report `phase=unknown` and clear `applying`. Keep `updated` and `committed_revision` if known. A recorded failure retains `phase=failed` and `error_code`. Do not reuse a stopped process's ready event. Missing or mismatched observations cannot confirm a commit. Use the same target for database diagnostics.

## Startup decision

Only the main process initiates migration. Workers, probes, SDK clients and reload children cannot initiate it. Read the actual target identity, committed revision, critical layout, incomplete restores and persisted configuration using a fresh consistent read. Permission errors never imply an empty database.

```text
service start -> controller -> main process <- server run
                                    |
                           read-only inspection
                     +--------------+-----------------+
                  compatible    change needed      incompatible
                     |          lock & reread      stop with reason
                     |                |
                     |        +-------+----------+
                     |    now current     initialize or resume
                     |        |           verify & commit each
                     |        +-------+----------+
                     |             unlock
                     +----------------+
                                      |
                     +----------------+-----------------+
               initialize service              schedule eligible work
               probe -> admit                  catch up -> enable capability
```

An empty database initializes directly after the second check. For an older database, resolve the chain from the **new** read. If a competing process finished, release the lock and skip the work. Reject unsupported sources, future revisions, ambiguous layouts and incomplete restores. A planned first-time storage preparation still needs exclusion even at the target revision. A normal same-version start never infers consent to reconfigure shared storage.

| State on the locked reread | Action |
| --- | --- |
| Initialization allowed and no business objects, historical markers or interrupted work | Initialize and check business keys, constraints and the single revision record |
| Business objects exist without a revision record | Follow the rules for a recognized source. Interrupted initialization requires a valid intermediate state. Stop if evidence is insufficient |
| An older attempt left `maintenance.json` | Preserve it and inspect the database. An old backup reference cannot establish a restore |
| Legacy SQLite automatic backup still `preparing` with matching source and pending backup | Return `recovery_required`. Keep writers stopped and resolve the backup failure. Only if no newer writes occurred and the old release supports the database, finish its `plan` and `apply` with the original configuration before starting the new release |
| An interrupted table swap lost its source mapping and ownership is ambiguous | Preserve objects and identify the original task and tables to inspect. Never guess the mapping |
| A peer finished while this process waited | Verify the current target, release the lock and skip writes |

A compatible same-version start does not create or alter tables. Shared databases still require the trigger visibility described below. Initialization, migration and takeover require the corresponding write and lock privileges. A permission error, missing revision or table with no rows cannot establish an empty database.

## State transitions and retry boundaries

These phases describe main-process decisions during one attempt. They do not introduce stored revision values or new CLI enum values.

| Phase | On success | On interruption or conflict |
| --- | --- | --- |
| Read-only inspection | Initialize services if compatible or wait for exclusion if changes are needed | Block on an ambiguous target, future revision or incomplete external restore |
| Wait and locked recheck | Replan from current commits. Unlock if complete, otherwise initialize or run the next revision | No business changes without the lock. Recheck on retry |
| Execute and verify | Commit the revision after structure, data and constraint checks pass | Stop dispatch on guard loss. Reread uncertain commits before considering replay |
| Revision committed | Retain the lock for the next revision or confirm final state and unlock | Reconcile the next step from the last confirmed revision |
| Database accepted | Initialize components, check required capabilities and admit the ready instance | Preserve commits on service failure. Repair and restart |
| Operator review required | Keep writers stopped and establish prior operation results, object definitions and data ownership | Block while conflicts remain possible. Restart cannot bypass safety checks |

For example, a waiting instance skips writes if a peer completed the upgrade. After a lost commit reply, a restart may find an advanced revision or only partially applied DDL. In either case the current database determines the next step. Discard the interrupted plan.

## Exclusion and publication

| Storage | Exclusion during a change |
| --- | --- |
| SQLite | Hold the OS lock for the resolved file. Use `BEGIN IMMEDIATE` for writes. Reopen with WAL recovery before inspecting commits. |
| Embedded seekDB | Keep the data directory exclusive. A status query cannot take it away from the running engine. |
| Standalone seekDB | Connect directly and use the shared database protocol below. |
| OceanBase and OceanSeek | Direct and ODP connections to the same tenant and database contend on the same row. Qualify each backend and route separately. |

The following two-connection protocol applies only to shared databases. SQLite and embedded seekDB enforce the same progress and acceptance conditions using their own exclusion mechanisms. Never substitute a host lock for shared database exclusion.

Prepare the control table as described above only for an identified shared database requiring changes. An empty database has no revision row to lock. Serialize initialization under the guard, use stable business keys and register one initial revision after verification. Stop if late conflicting inserts remain possible.

1. Pin guard connection G to one physical session and transaction. Lock row 1 with `SELECT ... FOR UPDATE` from the second inspection through confirmation of the final commit. No transparent reconnect. Releasing or rolling back G releases the lock without undoing W's commits. No owner lease, executor generation or manual unlock is required.
2. Use a separate worker connection W because DDL can implicitly commit. When a revision exists, lock that row in a short transaction to wait out prior conflicting writes. End the transaction before independent DDL. Always check current committed state after waiting. Do not reuse the guard's snapshot.
3. For **each** transactional write, lock the single `pc_schema_revision` row, check the expected predecessor, then lock existing progress and affected data in that order. Recheck the batch boundary or select only incomplete records by stable business predicates. Commit the change, checks and cursor together. On drift roll back and discard the plan. A matching version alone cannot prevent duplicate batches.
4. Accept mandatory structure, data, constraints and synchronous indexes before updating `version_num` conditional on its predecessor. Require exactly one affected row. Commit each revision separately on W. Run all blocking chain checks before publishing the last revision. Recheck the committed result and release G. A revision records database acceptance only. Probe the instance separately.

Guard checks verify the original transaction, connection validity, worker session and temporary row 0 before worker writes and commits. On failure stop dispatch and attempt to roll back the worker transaction. Even on success release exclusion by rolling back the guard. Checks cannot retract SQL already sent or replace the next executor's reconciliation.

## Loss of the guard and partial execution

Bound lock waits separately from the entire guard transaction, idle session, statement, proxy and driver deadlines. Keepalive cannot extend a total transaction limit. Check the original transaction before dispatch and commit. A successful ping alone proves nothing about lock ownership. On loss or uncertainty, stop dispatch, attempt rollback, close W and refuse readiness. A silent disconnect can still leave a request in flight.

If A loses G, B can acquire the guard while A's W is still alive. If A committed validated revision C first, B verifies and reuses C. If A advanced only a cursor, B resumes from that cursor. If B advanced the predecessor first, A's stale transactional write must fail its condition. These rules protect results, but cannot fence arbitrary SQL on an old connection.

For independent DDL, inspect the actual definition, ownership, data and usability. Wait for builds or cleanup. Recheck duplicate errors such as 1060 or 1061. Reissue a missing operation at most once per recovery attempt and only where repeated, concurrent and late execution are known safe. A late create after a later drop can resurrect an object. For such conflicts require isolation of old writers and resolution of outstanding work, or stop with `recovery_required`. Internal task views may help, but permission denial does not prove completion.

### Example handoff from A to B

1. A commits the first batch of v2 and its cursor, then issues an independent index build. The database drops A's guard transaction while the build is still running.
2. B gets the guard, locks and reads v1, and observes v2's committed batch. B ends the short read transaction, waits for the index, validates its definition and locks the progress again. If A committed another valid batch during the wait, B resumes at that newer cursor. B completes the remaining work and publishes v2.
3. Once B advances the cursor or publishes v2, a stale retry from A fails the cursor or v1 check. B completes v3 and the chain checks, commits and unlocks. This requires neither A's local files nor a prior backup.

## Writing a recoverable revision

- Cooperating PRs edit one unpublished `000.py` per backend until release. Freeze its identity, dependencies, SQL, layout snapshots, conversions and pre/postconditions at release. Never reinterpret historical records with a newer ORM. Keep current admission checks separate.
- Removing an admission check requires a replacement invariant and a regression case. Confirm equivalent results for direct and stepwise upgrades.
- Match legal intermediate layouts of the next revision. For two column additions followed by a backfill and two indexes, both columns prove nothing about the backfill. Check the computed flags against source generations, repair only mismatches and validate both indexes. A destructive conversion needs proof of preserved values, precision and safe retry. Reject ambiguous intermediate states.
- Refresh affected objects and dependencies after DDL. Reuse checks only inside the same protected interval without external changes. Discard them on reconnect, drift or lock loss. Keep necessary business checks and independent full verification.

### Completion evidence by operation

Revision authors specify valid intermediate states and verification methods. The table defines evidence for retry eligibility. Each backend still needs qualification. Accept only states consistent with dependency order.

| Change | Evidence of completion | When uncertain |
| --- | --- | --- |
| Create table | Known origin and ownership, matching columns, primary key, foreign keys and constraints, retained data checked | Stop on conflicting definitions. Never clear and recreate the table |
| Add column | Matching type, default and nullability | Check backfill separately. Add a missing column only when safe |
| Create index | Matching table, column order, uniqueness, index type and usable state | Wait for build or cleanup. A duplicate name alone cannot establish success |
| Rename | Source absent, destination definition, data and dependencies match the mapping | If both or neither exist, require an explicitly declared intermediate state |
| Change type | Range, precision, nulls and converted values verified | Stop if conversion might truncate or run twice |
| Drop object | Required copying, preservation and dependency removal are proven complete | Absence alone cannot establish safe removal. Stop destructive work |
| Backfill or copy | Business predicates hold and batch or deduplication records agree with results | Process only missing work. Stop on ambiguous side effects |
| Rebuild or swap | Known source, temporary and target mapping with matching keys, data, references and constraints | Preserve all objects for review when mappings are missing |

### OceanBase committed both columns but the revision did not advance

Consider the [MySQL-mode resources for `v1_6_3`](https://github.com/oceanbase/powercontext/blob/ae0c2418e850b984b5dda388965ab7a5180d15fc/src/powercontext/builtin/persistence/migrations/server_resources/schemas/mysql-v1_6_3.json#L4-L11). Both column additions succeeded independently. The connection dropped during backfill and neither index has passed verification. The frozen backfill predicate below illustrates the recovery rule. Operators do not run it manually.

```sql
UPDATE pc_artifact_processing_intents
   SET is_requested = (requested_generation > handled_generation),
       is_dirty = (dirty_generation > clean_generation)
 WHERE is_requested <> (requested_generation > handled_generation)
    OR is_dirty <> (dirty_generation > clean_generation)
```

**Replay boundary.** The shared runner can resume a matching prefix of reviewed, persistent additions such as `v1_6_3`. Check the next objects for conflicting definitions or out-of-order changes. Recheck data even when repeating a step would leave the same schema. For an unreviewed partial sequence, return `recovery_required` with the revision, next step and identifiable tables. Keep writers stopped, isolate the former writer and inspect outstanding DDL before reconciling the layout. A complete layout still requires data and index verification.

On the next `powercontext service start`, acquire the lock, exclude conflicting writes and check dependencies in order.

| Checkpoint | How to proceed |
| --- | --- |
| Two flags | Compare type, nullability and default before skipping either addition. Default zeros cannot prove backfill completion |
| Backfill | Compare both generation pairs, update mismatches and verify that none remain. Check data even if the indexes exist |
| Two indexes | Check column order and usability independently. Wait for builds. Create only missing indexes proven safe to replay |
| Revision | Once all required results pass, commit once against the predecessor. On a lost reply reread the revision and results |

Return `recovery_required` for conflicting definitions or unresolved conflicting DDL. Never advance on a duplicate-name error alone. Increments and copies also need stable business keys or deduplication records to exclude repeated effects.

### Cost and scope of schema inspection

Use the five statements in the linked revision as a baseline. A full schema scan after every statement scales with both statement count and table count, even though the two column additions, backfill and two indexes affect a single table.

Check the full layout on revision entry. After each DDL refresh the affected objects and dependencies. Reuse verified metadata for the data-only backfill when the same lock still protects it and external changes are excluded. Reinspect on uncertain dependencies, reconnection, executor change, guard loss or drift. Routine compatible starts run admission checks only. Standalone `verify` still performs full acceptance.

For SQLite startup across multiple revisions, the previous post-check can satisfy the next entry check only on the same locked file and connection. Read `PRAGMA data_version` after `BEGIN IMMEDIATE`. An intervening commit by another connection requires fresh checks. A replaced file or connection stops the run. Always check the new revision before committing it. Independent verification never uses this shortcut.

Compare identical source snapshots on the same backend. Count `SHOW CREATE TABLE` calls per revision and track SQLite `sqlite_schema` and `PRAGMA` separately. Report full scans, targeted reads and elapsed time for both uninterrupted and resumed upgrades. Measure standalone verification separately and check that both runs detect the same schema conflicts and invalid data.

## Deferred work

Authors explicitly declare rebuildable, resumable work. Everything else runs synchronously regardless of duration. Complete a deferred prerequisite before a later revision uses it or removes its source. Persist required storage and pending work before acceptance. Normally schedule eligible tasks after commit and unlock, alongside service initialization. An independent task can start earlier only once its inputs are committed and validated and later steps cannot conflict. A compatible restart also resumes pending tasks.

Initially allow [single-Server vector backfill](../docs/operate/vector-backfill.md) for Atomic Memory and Topic Memory on qualified backends. Required full-text indexes remain synchronous. A degraded instance may serve supported requests. Explicit vector or hybrid requests return 503 while unavailable. A required capability keeps the instance unready. Keep a single Server until both families are ready, even when the instance can already serve traffic.

The CLI requests `include_vector_backfill=true` on the capabilities endpoint. HTTP callers omitting this option retain the previous response shape. Each family reports `absent`, `running`, `verifying`, `failed` or `ready` and a nullable `last_error_code`. Missing information means unknown. Database `status` and `verify` cannot certify online catch-up.

To enable embeddings for the first time on an existing managed database, finish any upgrade with the original profile. Stop writers and run `powercontext server prepare-vectors` with the new profile on the same target. It prepares storage and registers pending work. After `state=prepared`, start one Server with that profile to compute historical embeddings.

### Writes during backfill

Qualify SQLite with sqlite-vec, embedded seekDB and OceanBase separately for the first online rollout. Standalone seekDB, OceanSeek and multi-replica deployments can still use validated synchronous paths. Reject an existing model or dimension conflict with `embedding_profile_mismatch`. A missing profile alone does not authorize first-time vector storage preparation.

Suppose a worker reads content revision 7 and a user writes revision 8. The online worker conditions its write on source, content revision and model, discarding the stale result for 7. Never resurrect deleted records or expose results after access is revoked. Catch up with additions and changes and confirm that normal writes cover subsequent changes before publishing the capability. Resume durable work after restart without holding the migration lock during backfill.

## Diagnostic interfaces and failure handling

General `server db-migrate` exposes only `status` and `verify`. Both accept an optional `--env-file` and write JSON to standard output without migrating, creating control tables or starting a service. Specialized maintenance can still use internal planning and execution helpers. General commands drop `--backup`, `--backup-confirmed`, `--backup-ref`, `--accept-no-backup` and `--manage-service`. This proposal adds no migration HTTP API.

### Read-only command output

The command implementation separates inspection from verification. Suppose the target package and the database both use revision `v1_6_3`. This example of `status` shows no pending revisions. Data acceptance and service readiness remain unconfirmed.

```json
{
  "state": "ready",
  "source_revision": "v1_6_3",
  "target_revision": "v1_6_3",
  "source_migration": {"revision": "v1_6_3", "name": "v1_6_3", "software_version": "1.6.3", "sequence": null},
  "target_migration": {"revision": "v1_6_3", "name": "v1_6_3", "software_version": "1.6.3", "sequence": null},
  "pending_migrations": [],
  "execution": "unknown",
  "verification": "not_checked"
}
```

| Command and fields | Type and meaning |
| --- | --- |
| `status.state` | String. The revision chain yields `ready` or `migration_required`. Without a revision record, baseline identification can also yield `uninitialized` or `recovery_required` |
| `source_revision`, `target_revision` | The source is a raw ID string or `null`. The target is an ID string. A recognized historical baseline may lack a committed revision |
| `source_migration`, `target_migration`, `pending_migrations` | Nullable source descriptor, target descriptor and ordered array of pending descriptors. A descriptor contains strings `revision` and `name`, nullable version string `software_version` and nullable integer `sequence` |
| `execution`, `verification` | The current query always returns `unknown` and `not_checked`. Neither establishes executor exit, data integrity or downgrade safety |
| Successful `verify` | `state` is `ready`, `revision` is the verified ID string, `migration` is its descriptor and `readiness_scope` identifies the scope. General Server verification requires `server` |

A successful query exits 0 even with pending work. Verification exits 0 only on acceptance. Both commands exit 1 on a handled operational failure with `state` set to `blocked`, an `error` code and a `message`. Argument parsing failures also exit nonzero and may lack JSON. Stop automation on unknown errors and retain sanitized diagnostics.

### Actions by error

These errors can arise during startup or diagnostics. Service managers and CLI commands can present them differently.

| Code | Next action |
| --- | --- |
| `migration_locked`, `maintenance_busy`, `storage_lock_contention` | Check the original job and wait. Never launch a concurrent writer |
| `storage_connection_unavailable` | Check connectivity and outstanding operations. Reconnect and reread the database before deciding whether to retry |
| `database_access_denied` | Check the authenticated account, direct grants and metadata access on the selected database |
| `configuration_invalid` | Check the environment, configuration file and registered paths before connecting |
| `vector_backfill_requires_single_server` | Keep one Server and check both memory families before starting another replica |
| `migration_lock_lost`, `schema_changed` | Discard the plan. Check the original attempt and outstanding operations before reinspection |
| `migration_lock_unsupported` | Check transactions, isolation and independent sessions. Never substitute a local lock |
| `target_identity_unavailable`, `unknown_baseline`, `incompatible_schema` | Confirm the target, source and definitions. Forbid automatic initialization or forced stamping |
| `recovery_required` | Establish unfinished maintenance, remote DDL outcomes and data ownership. Resolve conflicts before retrying |
| `embedding_profile_mismatch` | Restore the matching configuration. Use the separate vector preparation procedure for first enablement |
| `verification_failed` | Remain unready and inspect the failing objects. Revision alone cannot establish success |

## Privileges and configuration

This proposal adds no migration opt-in, backup credentials or mandatory wait duration. Reuse the service's database target, identity, data directory and vector profile. The following capabilities concern upgrade operations in addition to ordinary runtime access.

| Scenario | Required capabilities |
| --- | --- |
| Read-only diagnostics and compatible startup | Read target identity, revisions, relevant schema and data required for verification. Shared databases require visibility into table definitions and triggers. Missing visibility cannot establish absence |
| Local initialization and migration | SQLite requires locking and write access to the target file and related directories. Embedded seekDB needs exclusive directory access. Diagnostics must never displace the engine |
| Shared initialization and takeover | Two independent transactional sessions on one target with autocommit disabled. Support control table and row preparation, row locking and rollback, plus DDL and data changes required by the revisions |

Shared diagnostics and startup require a direct `TRIGGER` grant for the authenticated account. Check `information_schema.SCHEMA_PRIVILEGES` for the exact target database or `information_schema.USER_PRIVILEGES` for a global grant. Prefer a database grant. Role-only, pattern or individual table grants cannot by themselves demonstrate full visibility. If unproven, stop with `database_access_denied` before preparing the lock. PowerContext never grants privileges.

Verify privileges per backend, connection path and revision. Report the failing phase on access errors without automatically elevating privileges. Only instances with migration permissions can initiate or take over shared upgrades.

## Core and updater contract

[CLI proposal #3373](https://github.com/oceanbase/powercontext/pull/3373) and [updater #3314](https://github.com/oceanbase/powercontext/pull/3314) cover package and service orchestration. The updater checks target package compatibility, stops writers, replaces packages, starts services and waits. Core alone decides, executes and verifies migrations. The updater cannot depend on a separate migration job or private Core backups. Warn before the first database write on every backend without prompting for confirmation.

**Current Ops boundary.** Managed installation and runtime repair still use read-only admission. A supported older layout can return `database_migration_required` and block an automatic start. Keep that check. With writers stopped, use the owning deployment's supported Core startup path to migrate and then repeat admission. This proposal does not enable unattended package replacement for a pending migration.

Automation must correlate the startup attempt, target instance and database. Report the confirmed revision, phase, last known progress, failure reason and allowed next action separately. Report unknown when evidence is missing. Consumers use structured results and exit status. Never parse illustrative terminal text. Query success, database acceptance and service readiness are independent.

| What the updater observes | Permitted action |
| --- | --- |
| Stop failed or the old process can restart automatically | Abort and retain the original package |
| Package replacement failed, the new binary never started and the target is confirmed unchanged | Repair the installation or restore the matching original program and registration |
| Startup attempted, wait expired or outcome unknown | Keep the new program and inspect the original process. Forbid automatic downgrade without positive evidence tied to this attempt and target that no writes occurred |
| Interrupted migration or uncertain commit | Resolve the cause and restart the new version to reconcile with the database |
| Database accepted, instance unready | Diagnose configuration, ports and components. Retain the database and new program |
| Return to the pre-upgrade state required | Stop all related processes, restore the database and companion files from one recovery point, check the matching binary and configuration and validate before admission |

**An unchanged revision, failed `verify` or missing local record cannot establish that no writes occurred.** Both columns in the example may already be committed. An updater promising rollback must prepare and verify its own recovery point before first start. Independent `archive export`, `archive inspect` and `archive restore` still cover selected Scopes. They omit some access bindings, scheduling state and deployment settings.

## Compatibility and rollout order

| Caller or source | Release requirement |
| --- | --- |
| Legacy script calling target `plan` or `apply` | Fail parsing with a nonzero exit and explain the startup replacement before any connection or implicit start |
| Updater spanning Core generations | Check the supported workflow in target release information before stopping services. Upgrade a tool that only understands the legacy workflow first or use the manual workflow |
| Direct upgrade of an older database | Verify supported source, frozen dependencies and actual intermediate state. No original host token is required. Leave unknown sources untouched |
| Older binary encountering a newer revision | Reject incompatible startup and never attempt a downgrade |
| Existing service registration with a new package | Verify the executable and target. Reconcile interrupted registration updates without launching a second instance |

1. **Prepare.** Build upgrade and failure fixtures from historical releases. Verify exclusion, recovery, read-only results and rejection of obsolete commands. Publish the target contract, first-write warning and supported paths.
2. **Integrate.** Adapt updaters, deployment scripts and CI before removing entry points. Exercise first attempts, retries, rollback and unsupported combinations together. Ship installation, upgrade and per-backend recovery guides in both languages.
3. **Switch.** Enable startup migration and remove the general write commands in the same target release to avoid competing executors. Qualify each backend and connection path. Reject unsupported paths before modification and explain why.

## Business PRs, CI and release acceptance

| Stage | Changes and checks |
| --- | --- |
| First persistence change in a cycle | Create each backend's `000.py` from the last frozen head. Declare predecessor, objects, legal intermediate states, dependencies, retry rules and acceptance conditions. Skip empty revisions |
| Later PR in the cycle | Merge into the same draft, preserving previous changes. Update manifests, source registrations, snapshots, fingerprints, native recovery layouts and domain resources |
| Freeze and PRs crossing the release boundary | Follow the release workflow. Update the package version and freeze the revision and resource digests. Exclude unpublished `000` from distributions. Rebase pending PRs onto the new head with only unreleased changes |
| Development databases and released defects | Rebuild development databases when the draft changes. Never stamp them as released. Correct released defects through versioned adapters or subsequent revisions |

The proposed test stages below check actual application outcomes.

| Stage | Cases and faults | Required outcome |
| --- | --- | --- |
| Business PR | Empty and populated databases, repeated revision, interruption at each affected step | Equivalent target objects, data and constraints. No duplicate effects on restart. Reject conflicting definitions |
| Merge checks | Merged result on current master, frozen baseline, sources and draft dependencies | Released resources stay unchanged. Direct and sequential upgrades agree. Negative tests cover required checks |
| Nightly integration | Parallel compatible starts, first creation races, loss of G alone, delayed W, cursor races, index cleanup and proxy failover | Compatible instances proceed without the lock. Stale plans never reverse progress. The former owner stays unready. Block unsafe replay |
| Release candidate | Upgrade from adjacent and older supported releases. Lose commit replies, fail health checks and time out clients | Exercise real APIs for Scopes, exact historical Artifact versions, search and new writes. Check permission isolation, foreign keys, registration and updater behavior |
| Performance and recovery exercises | Run separate upgrades with one million Processing rows and one million historical Memory records. Restart backfill and restore an isolated copy | Report phase times, query counts and write downtime. Test concurrent creates, updates and deletes during backfill and verify historical data and service availability after restore |

Test absent and empty control tables, concurrent first insertions, name collisions with views, conflicting columns, triggers, unexpected committed rows and failed isolation. After each revision commit only the guard can see the temporary row. After guard rollback other sessions see only the permanent row. Test diagnostics on empty, pending, current but unverified and failed targets and on invalid arguments. Assert exit status, field types and absence of writes separately.

Before enabling a backend, use installed packages to interrupt and retry at every legal boundary, including guard transaction expiry and initial revision registration. Compare each recovered result with an uninterrupted upgrade. Exercise applicable cases on SQLite, embedded seekDB, direct standalone seekDB, OceanBase and OceanSeek. Test both OceanBase and OceanSeek directly, through the same and different ODP instances, with default proxy settings and with mixed paths. Qualify ordinary, unique, full-text and vector indexes separately.

# Drawbacks

First startup may require DDL privileges and a long maintenance window. Existing deployment scripts break. Removing automatic backups shifts operational responsibility to the operator. An unknown DDL outcome can still require a DBA.

# Rationale and alternatives

| Option | Benefit | Cost and decision |
| --- | --- | --- |
| Keep a separate `apply` job | Separate migration and runtime privileges | Every deployment needs an extra job. Use the first upgraded instance while writers are stopped. Compatible peers join read-only |
| Add `service upgrade` | Centralize local operations | Cannot cover all pip, uv, container and external supervisors. Keep the original installer and startup entry points |
| Auto-migrate only SQLite | Smaller initial test surface | Commands vary by deployment and shared takeover stays unresolved. Use one entry point with per-backend recovery qualification |
| Keep built-in Fork or file copies | Automatic copies on some deployments | [Issue #3238](https://github.com/oceanbase/powercontext/issues/3238) shows an incomplete Fork with foreign keys. Partial copies cannot establish recoverability. Operators verify recovery points per backend |
| Lock per revision or publish once at chain end | Shorter lock duration or fewer revision writes | The first permits interleaving. The second loses verifiable restart points. Hold the lock across the chain and commit each revision |
| Add an executor generation | Reject stale cooperating transaction writes | Cannot stop independent DDL. Check predecessors and batches, accept verified commits and stop on unsafe uncertainty |

# Prior art

[RFC 1771](1771-unified-database-migrations.md) defines the migration chain. [PR 3287](https://github.com/oceanbase/powercontext/pull/3287) separates vector preparation from historical computation. Its existing offline entry point differs from the startup path proposed here.

# Unresolved questions

- Which manager and platform combinations preserve the attempt and process identity across a controller crash or a managed restart?
- Which engine versions, proxy paths and DDL operations expose enough evidence to exclude late writes and permit safe replay?
- Which supervisors let the job continue after the terminal exits? How should the controller locate the original attempt when process state is unknown?
- Which release information identifies the target Core startup contract to updaters? Until both sides agree, unknown combinations must stay out of automatic package replacement.

# Future possibilities

Consider multi-replica backfill, online full-text rebuilds and additional operator tools separately, after validating their consistency and recovery requirements.
