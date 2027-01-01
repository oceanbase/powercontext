---
title: Database migrations
description: Understand migration commands, backup choices, service lifecycle, and current acceptance boundaries.
---

# Database migrations

Unified migration uses Alembic and adds only `pc_schema_revision(version_num)` as its control table. Installing software
and migrating a database are separate operations. Managed schema changes ship as immutable revisions executed explicitly.
The design follows [RFC #1771](https://github.com/oceanbase/powercontext/pull/1771) and
[issue #1756](https://github.com/oceanbase/powercontext/issues/1756).

## Current availability

`powercontext server db-migrate status/plan/apply/verify` default to `--bundle server` and use the configured persistent SQLite, embedded seekDB, or OceanBase MySQL database. Explicit environment files are authoritative; arbitrary bundle paths are not accepted.

The full Server framework uses two normalization checkpoints before its shared migration chain for the PowerContext
1.6.5 target (stored compatibility IDs shown below):

- **1.3.0:** `s1300 → s1400 → s1401 → s1402 → v1_4_1_004 → v1_4_1_005 → v1_4_1_006 → v1_5_0_001 → v1_5_0_002 → v1_5_0_003 → v1_5_0_004 → v1_5_0_005 → v1_5_0_006 → v1_6_0 → v1_6_3 → v1_6_4 → v1_6_5`.
- **1.4.0:** `r1400 → s1400 → s1401 → s1402 → v1_4_1_004 → v1_4_1_005 → v1_4_1_006 → v1_5_0_001 → v1_5_0_002 → v1_5_0_003 → v1_5_0_004 → v1_5_0_005 → v1_5_0_006 → v1_6_0 → v1_6_3 → v1_6_4 → v1_6_5` through a separate frozen source bridge.

Application release numbers and schema revisions are distinct. The 1.4.0 release is not the `s1400` checkpoint:
its existing Candidate schema is current, but its Topic attempt storage still needs the registered bridge.
For the same configuration, both source paths preserve existing references and history and reach the same managed target. Their original
resource checksums remain independently verifiable, including after a later registered revision is appended.
Unmanaged historical databases are admitted by their actual storage requirements and data state, including databases
created by early releases and evolved through several upgrades. SQL formatting, column order, independent tables and
ordinary additional indexes do not require an exact clean-install fingerprint. Missing required structures are created
from the frozen checkpoint definitions. Existing Scope IDs are preserved; Processing initialization and legacy Memory
conversion run only when their data state requires them. The normalized database must pass schema and data validation
before the framework stamps a checkpoint and continues the shared chain. Unknown destructive conversions, conflicting
constraints and incomplete domain state still produce an actionable error instead of silently discarding data.

Independent tables and their rows are preserved during registered upgrades and initialization recovery.
On seekdb and OceanBase, a local table with a foreign key to a managed table is not independent. Adding an
independent table to a recognized 1.3.0 or 1.4.0 source does not schedule historical conversion. This does not authorize
arbitrary layouts: required managed structure, domain state, vector configuration and recovery evidence must still pass
validation. An extra required column must have a usable default; SQL `DEFAULT NULL` cannot satisfy `NOT NULL`, whereas
the string default `'NULL'` remains usable. SQLite accepts non-NULL deterministic expressions and direct
`CURRENT_DATE`, `CURRENT_TIME` and `CURRENT_TIMESTAMP` defaults. Other defaults depending on connection state,
randomness or the current clock are rejected before admission; one successful evaluation cannot establish that
later writes can omit a required column. Extra SQLite generated columns must be nullable: their expressions
depend on row values, so a `NOT NULL` constraint can reject otherwise valid application writes.

On seekDB and OceanBase, registered column additions and modifications explicitly use their declared character set
and collation when those are specified by the migration.
A historical GBK table default therefore cannot silently change the encoding of a new UTF-8 field.
Existing table defaults and independent extension fields are not converted by this step.

`plan` exposes `compatibility_steps` and their checksum without changing the database. The existing `apply` command
performs normalization after maintenance confirmation and backup. SQLite rolls back an unsuccessful normalization.
seekDB and OceanBase record each structural operation's intent and postcondition in the existing external maintenance
journal, so a retry can identify a committed DDL operation without replacing the original backup. Keep the same
conversion definitions when resuming an interrupted normalization. Legacy Memory with configured vector search is
embedded using the Atomic input format; the configured embedding provider must be available during `apply`.

Early OceanBase heap tables require a temporary copy to change primary-key encodings. The conversion copies every
column, verifies keys and row values, switches table names, and then removes the original table. Creation, renaming
and removal all have durable recovery intents; allow space for the temporary copy. Populated custom fields on legacy
Memory rows require an explicit archive mapping rather than being silently discarded during domain conversion.

The compatibility path is shared by SQLite, seekDB and OceanBase. Acceptance starts at each backend's first actual
PowerContext release; seekDB was introduced in 0.1.0. Historical release fixtures belong to tests, not the runtime
storage layer. Installation alone never chooses or modifies a database.

Both sources register Code enabled or disabled on all three backends and a separate profile for unit-normalized L2
vectors. SQLite and OceanBase keep Code in a separate local cache. Embedded seekDB Code uses three registered tables;
maintenance preserves existing graph rows and creates the registered tables for a new Code-enabled database.
Native source and profile registrations must pass the installed-release gate on their actual backends.

Only successful schema, domain, projection, and task validation returns `state=ready`, `readiness_scope=server`, and `server_ready=true`. Publication also requires installed-artifact acceptance on all three backends. An implemented path is not evidence that a release passed acceptance; consult the installation guide and release gate for support status.

On managed storage, the parent Server, the SDK and `db-migrate verify` perform full domain business-table validation.
Built-in spawned background workers skip the domain and runtime projection scans on cold start. They still check the
database layout, schema revision, portable restore receipts and Processing schema readiness. Workers reject a missing Topic
retrieval-shape singleton or a mismatch with the configured shape or embedding profile. SQLite workers also check
local maintenance history.

Stop all writers and drain queued/running 1.3.0 Dream tasks before upgrading: the target cannot execute the old prompt contract. Terminal task payloads and pending Processing counters are preserved; old worker leases are fenced. Registered capability additions retain the old automatic-processing choices instead of replacing ownership with the current configuration.

For the 1.3.0 path, old Candidate tables are retained as `pc_retained_dream_candidate_heads` and `pc_retained_dream_candidate_versions` for migration-copy verification. They and the backup are not live write targets; subsequent business changes are not compared against old snapshots. New historical Artifact provenance fields remain unknown, and existing Source references are preserved. Projection rebuilds and verification scan their tables; budget downtime and capacity for backups and retained copies.

The 1.4.0 path preserves its already-current Candidate heads, versions and payloads without running the 1.3
Candidate conversion. It creates the same two retained tables empty to share the target structure; those empty
tables do not represent fabricated 1.3 history. Its preflight validates the current Processing declaration, Dream
payload identities and pending intents. It preserves compatible current tasks rather than applying the 1.3-only
Dream drain rule, and fences old worker leases during the explicit maintenance window.

Revision `s1401` registers `pc_memory_artifact_archive` in the managed target schema on all three backends. It stores frozen Memory history for offline maintenance and has no public Artifact read path. Fresh databases start with an empty archive; repeat migration preserves its bytes, and runtime admission verifies its registered structure. This revision does not register additional historical source layouts.

Revision `s1402` registers portable restore receipts and preserves microsecond precision for the portable Artifact,
Profile, Topic publication, and tag timestamps on MySQL-compatible backends. These schema changes run through explicit
maintenance for existing managed storage. Runtime startup does not add the receipt table or alter timestamp columns.

Revision `v1_4_1_004` registers `pc_access_owner_recovery` for durable Artifact and Candidate ownership intents. Both installed-release source paths and vector profiles include this table. Existing managed databases require explicit maintenance; fresh databases create the registered empty table. Pending intents retain their original deployment, principal and idempotency identity across Server restarts. Earlier revision resources and checksums remain unchanged. Unregistered database layouts are rejected rather than adopted from a table name alone. This registration does not establish installed-release or external-Provider upgrade acceptance.

Revision `v1_4_1_005` adds nullable `pc_atomic_memory_current.description` metadata for text and vector profiles. Existing managed databases require explicit migration; startup does not alter this column. The additive revision leaves historical Artifact bytes unchanged and existing descriptions null until a new write or explicit projection rebuild copies authoritative metadata.


Revision `v1_5_0_004` registers `pc_artifact_source_locators`, an optional relation keyed by the existing Artifact Revision and Source-edge ordinal. Existing managed databases require explicit migration before Server startup. The migration preserves existing lineage rows, exact identities and historical payloads without rewriting them or backfilling locators. Atomic Memory embeddings remain unchanged; no re-embedding is required. See [Source citation locators](../workflows/sources.md) for locator behavior.

Revision `v1_5_0_005` removes the previous Artifact plugin-framework storage and adds nullable `pc_artifacts.metadata`. The upgrade refuses to proceed while old plugin registrations or data remain. There is currently no supported in-place upgrade path for these databases. Unloading plugins, deleting plugin directories, or exporting archives does not clear the retained framework records, even when no Artifacts were generated. Keep the database on the previous version until a supported migration is available. A separate fresh database can use the new version, but this does not migrate old plugin data; do not manually delete framework records to bypass the check. The immutable revision keeps its original `1.5.0` numbering.

Revision `v1_5_0_006` adds `pc_source_runners` and `pc_source_collect_targets` for Source collection and drops the empty `pc_source_write_plugins`; it rewrites no records. While `pc_source_write_plugins` still holds records (after `source load --kind write`), the upgrade is refused with `unsupported_plugin_data` and the database stays unchanged. The previous version has no operation that removes these registrations, so such a database currently has no supported in-place upgrade path: keep using the previous version or move to a new database, and do not delete the records by hand to bypass the check. The previous Source management service's own SQLite is not migrated. See [Source plugins](../workflows/source-plugins.md).

Revision `v1_4_1_006` registers `pc_source_write_plugins` for persisted Source write plugin declarations.
Revision `v1_5_0_001` adds Artifact plugin registration fields, family schemas, search state and projections,
index coverage and change tracking, and vector-space/index registrations. SQLite also registers portable vector
and FTS auxiliary structures. Both source chains include these additive changes through explicit maintenance;
earlier revision resources and checksums remain unchanged. Native vector tables created from registered spaces
are admitted to later maintenance only after exact layout validation. These registrations do not expand the
accepted source versions or establish installed-release upgrade acceptance.

Revision `v1_5_0_002` adds the Source evidence bindings, exact Atomic Memory evidence snapshots, and evidence schema marker. Its own domain step validates retained Source material and historical evidence for both lexical and vector profiles. Earlier projection validators and their recorded revision checksums remain unchanged; evidence validation is required only from this revision onward. Existing Sources and Memory revisions without accepted declarations stay neutral (`untrusted` / `unknown`); upgrading never backfills trust. Current projection repair and rebuild also require evidence validation.

Revision `v1_5_0_003` registers `pc_atomic_memory_evidence`, the disposable exact-revision evidence projection. It is
derived from retained history, can be discarded and rebuilt, and never becomes the authority for a trust decision.

The runtime bundle stamps `pc_atomic_memory_evidence_schema.schema_version` with `p0005`, its own revision for the same
tables; the Server chain registers that shape as `v1_5_0_002`. Operator messages name both so a runtime deployment and a
managed Server deployment can each apply the revision they own.

An interrupted [portable restore](portable-archive.md) keeps normal startup and workers blocked until its projections
are complete. Retry `powercontext archive restore <bundle> --yes` with the same validated bundle. Only this explicit
recovery path can open an incomplete projection set, after validating the registered layout and the configured vector
profile; it does not start workers. Recovery without a pending restore receipt still performs full readiness checks.

Ordinary Server startup checks readiness without repairing an existing database. Empty local persistent SQLite/seekDB storage initializes through the same revision chain; OceanBase requires an explicit maintenance job first. In-memory SQLite remains transient runtime storage. A changed schema or inconsistent projection requires maintenance, not restart-based repair.

Server identity initialization checks registered tables without issuing DDL on managed storage. Creating the initial
identity value and explicitly rotating a stopped clone's identity retain their existing transactional behavior.

Vector maintenance requires the exact historical embedding profile: profile ID, model, dimension, distance and normalization. For existing Atomic data it preserves historical embeddings and Topic retrieval shape without calling an embedding provider; older Memory conversion regenerates Atomic embeddings as described above. The registered SQLite transition adds and backfills Atomic Memory's vec0 helper and transactional triggers; native backends retain the registered vector columns and HNSW parameters. `pc_server_storage_profile` stores the complete embedding configuration, not another revision or recovery journal. Generic storage readers validate this declaration, and Server startup uses the configured or injected model's actual profile. Missing managed helpers and profile changes are rejected before startup repair or writes.

Empty persistent SQLite/seekDB Server storage with vectors initializes through the selected profile of the same chain. Existing unmanaged storage requires explicit maintenance, state-based normalization and verification of the registered checkpoint requirements. To enable vectors for the first time on a managed database, run `db-migrate` offline with the target configuration to prepare storage. Then start a single Server for [online vector backfill](vector-backfill.md). This procedure cannot replace or disable an existing embedding profile. Enabling embedded Code on an already managed database without its tables requires a separately registered configuration transition; startup and the standalone Code CLI reject it. The catalog retains twelve combinations of the 1.3.0 source, three backends, vectors enabled or disabled, and Code enabled or disabled. Embedded seekDB requires exactly `pylibseekdb==1.4.0.post2`, which includes the recovered-transaction lock fix. Nightly CI and normal publication require all twelve configurations, including both embedded seekDB Code configurations; none are waived. Main workflow dispatch with `upgrade_selection=seekdb-code` runs a diagnostic subset and cannot authorize publication. The 1.4.0 bridge remains registered but is outside CI upgrade acceptance; passing this gate does not certify that path. Code cases build an index with each installed source release, preserve its cache files and embedded graph rows, and query the original fingerprint and symbols after the upgrade. Vector cases preserve nonempty historical Atomic and Topic embeddings, verify semantic reads and new writes through the installed target, reject profile drift, and compare fresh/upgraded storage. SQLite also tests missing-helper rejection and backup restoration. A successful no-vector case does not establish vector support; each configuration needs passing evidence for the actual target artifact before upgrade support can be claimed.

`--bundle artifacts` retains the partial Artifact prototype chain starting at `p0001`; `--bundle topic-memory-recovery` covers only registered Topic recovery layouts. Both report `server_ready=false`. Neither establishes full Server readiness, and their revisions cannot be stamped as full Server revisions.

MySQL-compatible schema reflection supports arithmetic CHECK expressions with binary `+`, `-`, `*`, `/`, `%`,
unary signs, and nested grouping, preserving arithmetic, comparison, and boolean precedence. Unsupported CHECK
operators/functions remain rejected; their errors identify the reflected table, named constraint, and unsupported
construct instead of misreporting balanced parentheses. Parsing an expression does not register a historical layout
or bypass migration/data-integrity checks.

The existing `server processing-migrate` delegates managed databases to `db-migrate --bundle processing`.
Databases without a registered revision retain their domain-only migration command.
Follow [Migrate Artifact processing state](artifact-processing-migration.md).
See [Deploy the Server](deploy-server.md) for service deployment.

`server atomic-memory-migrate` delegates managed databases and recognized complete 1.3.0 Server baselines to
`db-migrate --bundle server`, including its reviewed-plan, backup and recovery requirements. It preserves domain-only
conversion for unmanaged legacy Memory layouts. Decision files for that conversion cannot modify the registered Server
chain. The compatibility command returns the shared Server plan/result for managed storage; an already-ready apply is a
read-only no-op. See [Migrate to Atomic Memory](atomic-memory-migration.md).

## Enterprise schema compatibility after `v1_6_5`

The unpublished `000` revision follows `v1_6_5`. Rehearse on a copy and use a released build containing
the change for production upgrades. The upgrade examples keep the vector, Code and Gateway settings from 1.6.5.
Earlier supported versions first run the frozen prerequisites. In particular, `v1_6_5` adds the Dream
history and access relationship indexes and, when enabled, the vector backfill and Gateway state tables.

| Scenario | Migration behavior |
| --- | --- |
| Existing OceanBase in MySQL mode or embedded seekdb, `native` (default) | Add missing comments. Retain existing indexes and all 32 foreign keys on 24 tables. The database enforces references for all writers, including direct SQL. |
| Existing OceanBase in MySQL mode or embedded seekdb, `logical` | Add missing comments and retain existing indexes. Create 12 lookup indexes before dropping the 32 foreign keys. Managed transactions check references and enforce cascading or restricted deletes. Migration stops on orphaned records. |
| New MySQL-compatible database | Create the configured layout directly. Only `native` creates foreign keys. The default layout has 74 business tables plus `pc_schema_revision`. Vectors add four tables, embedded Code adds three and Gateway session state adds two. Enabling all three gives 84 tables and 728 columns. |
| SQLite | Advance the revision without changing the tables, indexes or native foreign keys. |

**Check local extensions before upgrading.** A seekdb or OceanBase database that works on 1.6.4 or 1.6.5 can fail
`db-migrate plan` in both `native` and `logical` modes. Check for local tables with foreign keys to managed
tables, and for additional columns with `ON UPDATE CURRENT_TIMESTAMP(3)`, generated columns or extra
`FULLTEXT` indexes on managed tables. Nullable columns with these modifiers are also affected.

For these objects, `extension_conflict` identifies the table and the foreign key columns, column or index.
Planning stops before applying DDL. Preserve the data and review the named extension with your DBA on a
copy of the database. Run `plan` again after resolving the conflict. Keep the original maintenance evidence.

**Choose the mode before planning.** On managed seekdb and OceanBase, omit the setting or use
`POWERCONTEXT_SERVER_DATABASE_FOREIGN_KEYS=native` to keep foreign keys. If the deployment prohibits them,
set `POWERCONTEXT_SERVER_DATABASE_FOREIGN_KEYS=logical` in the environment file used with `--env-file`.
Use the same mode for every maintenance command, Server process and SDK client. Unmanaged storage does not
support `logical`. SQLite keeps its existing boolean `foreign_keys` option.

For OceanBase SDK access in `logical` mode, pass an `OceanBaseConfig` with `foreign_keys="logical"` to
`OceanBaseProfile.open()` or `OceanBaseProfile.open_existing()`. For caller-owned engines,
`OceanBaseProfile.attach()` supports only `native` mode.

In `logical` mode, a direct SQL insert can leave a child row without a parent. Restrict direct writes and run
`verify` after imports. Verification reports orphaned rows without deleting them. Parent lookups can add
network round trips, so compare representative writes on a copy before rollout.

Direct upgrades from `v1_6_5` with unchanged storage settings require no business data transfer or backfill.
MySQL-compatible databases receive missing managed table and column comments with the two exceptions below.
Existing descriptions and compatible local extensions stay in place. Existing `DATETIME` and `DATETIME(6)` columns
retain their precision. Separate audit columns may use `DATETIME(3)`. Creating indexes and changing comments may
lock tables or trigger an internal rebuild. Measure duration and temporary space on a copy.

**Comment exceptions for existing vector columns.** The non-null `embedding` columns on
`pc_topic_memory_vector_topics` and `pc_topic_memory_vector_chunks` stay unchanged. Missing comments on these
columns stay absent. The migrator neither copies nor replaces vector tables to add comments and does not recompute
embeddings. It adds missing table comments and comments on the remaining columns as usual. New installations
include comments on every managed table and column.

**To upgrade existing storage**, use `status` and `plan` from the target build to review the source, target and backup
policy. Stop writers on every node, including workers and SDK clients, and disable automatic restarts. Follow
[Backup choices](#backup-choices) to preserve the database and its maintenance evidence. Run `apply` with the latest
plan after writes stop, then run `verify`. Resume writes on the new version only when `state=ready` and `server_ready=true`.
For rollback, restore the pre-upgrade database, configuration and evidence together. Never drop foreign keys by hand,
edit the revision table or run fresh installation SQL over an existing database.

**To switch from `native` to `logical` at the current revision**, stop writers and back up the database,
configuration and evidence. Select `logical` and use the original evidence directory. Check that
`db-migrate plan` lists `logical_references` in `domain_steps` even though the source and target revisions
are the same. Run `apply` and `verify` as above. If you also need to enable vectors for the first time, do that separately
after completing the switch. Startup rejects a layout that differs from the configured mode. The migrator
cannot automatically restore foreign keys. To undo the switch, restore the pre-switch backup, configuration and evidence.

## Migration names and software versions

The target release is **PowerContext 1.6.5**. Schema changes for the next release accumulate
in the shared unpublished revision `000`. A release PR freezes that draft as `v<major>_<minor>_<patch>`;
there is no PR number or step suffix. Execution follows `down_revision`, not name sorting.
Without a schema change, a release keeps the previous database head and adds no revision.

Published three-digit sequence names, PR-based names and legacy aliases remain readable and immutable.
Historical sequence `000` in a name such as `v1_3_0_000` identifies a baseline; it is distinct from the
literal mutable draft ID `000`. The registered revisions are:

| Migration name | Software release | Step | Compatible stored revision | Meaning |
| --- | --- | --- | --- | --- |
| `v1_3_0_000` | 1.3.0 | Baseline | `s1300` | Released 1.3.0 Server storage |
| `v1_4_0_000` | 1.4.0 | Baseline | `r1400` | Released 1.4.0 Server storage |
| `v1_4_1_001` | 1.4.1 | 1 | `s1400` | Complete Server storage transition |
| `v1_4_1_002` | 1.4.1 | 2 | `s1401` | Offline Memory history archive |
| `v1_4_1_003` | 1.4.1 | 3 | `s1402` | Portable restore receipts and timestamp adaptation |
| `v1_4_1_004` | 1.4.1 | 4 | `v1_4_1_004` | Durable external-owner recovery intents |
| `v1_4_1_005` | 1.4.1 | 5 | `v1_4_1_005` | Nullable Atomic Memory description projection |
| `v1_4_1_006` | 1.4.1 | 6 | `v1_4_1_006` | Source write plugin registrations |
| `v1_5_0_001` | 1.5.0 | 1 | `v1_5_0_001` | Artifact plugin storage and search registrations |
| `v1_5_0_002` | 1.5.0 | 2 | `v1_5_0_002` | Retained Source evidence and historical validation |
| `v1_5_0_003` | 1.5.0 | 3 | `v1_5_0_003` | Disposable exact-revision evidence projection |
| `v1_5_0_004` | 1.5.0 | 4 | `v1_5_0_004` | Source citation position locators |
| `v1_5_0_005` | 1.5.0 | 5 | `v1_5_0_005` | Remove previous plugin-framework storage and add nullable Artifact metadata |
| `v1_5_0_006` | 1.5.0 | 6 | `v1_5_0_006` | Source collection runner and target tables; remove the write plugin registry |
| `v1_6_0` | 1.6.0 | — | `v1_6_0` | Independent prepare diagnostics |
| `v1_6_3` | 1.6.3 | — | `v1_6_3` | Indexed pending markers for Processing intents |
| `v1_6_4` | 1.6.4 | — | `v1_6_4` | Processing claims, reports and database queue |
| `v1_6_5` | 1.6.5 | — | `v1_6_5` | Dream and access relationship indexes, optional vector backfill and Gateway state tables |

Revision `v1_6_3` adds `is_requested` and `is_dirty` to `pc_artifact_processing_intents` and indexes each
marker with `binding_name` and `pending_sequence`. The migration derives the markers from the existing
generation counters without changing those counters.

Revision `v1_6_4` adds `claim_token`, `claim_expires_at`, `last_report` and `report_generation` to
`pc_artifact_processing_intents`. Existing rows start with no claim or report and a report generation of zero.
The migration creates an empty `pc_artifact_processing_queue` table and the `ix_pc_processing_queue_put` index.
The Leader queues pending work from the intent rows. No queue backfill is needed.

Revision `v1_6_5` adds three indexes to all managed databases and preserves existing records.

- `ix_pc_dream_operation_list` on `pc_dream_runs` supports paging through Dream runs by operation.
- `ix_pc_access_relationships_subject_resource` and `ix_pc_access_relationships_scope_binding` on
  `pc_access_relationships` support authorization checks and listing bindings by Scope.

With vector storage enabled, the migration also creates `pc_vector_backfill_state` to track historical vector backfill.
With Gateway session state enabled, it creates `pc_gateway_conversations` and its `ix_pc_gateway_expiry` index.
MySQL-compatible backends also create `pc_gateway_epoch_admission` in this configuration.
Disabling Gateway session state leaves existing tables in place.

Existing managed databases require the full offline Server migration even when both vectors and Gateway session state are disabled.
Stop all older Servers, Workers and other writers before migration. Suspend automatic restarts.
Do not mix node versions because older nodes can miss Scope-level revocations.
[Back up the database and its maintenance evidence](#backup-choices), then run
`powercontext server db-migrate` with `plan`, `apply` and `verify` in order. Restart only after verification succeeds.

Both registered source paths reach `v1_6_5` after `v1_6_4`. CI selects the 1.3.0 baseline for upgrade acceptance.

```text
1.3.0: v1_3_0_000 -> v1_4_1_001 -> v1_4_1_002 -> v1_4_1_003 -> v1_4_1_004 -> v1_4_1_005 -> v1_4_1_006 -> v1_5_0_001 -> v1_5_0_002 -> v1_5_0_003 -> v1_5_0_004 -> v1_5_0_005 -> v1_5_0_006 -> v1_6_0 -> v1_6_3 -> v1_6_4 -> v1_6_5
1.4.0: v1_4_0_000 -> v1_4_1_001 -> v1_4_1_002 -> v1_4_1_003 -> v1_4_1_004 -> v1_4_1_005 -> v1_4_1_006 -> v1_5_0_001 -> v1_5_0_002 -> v1_5_0_003 -> v1_5_0_004 -> v1_5_0_005 -> v1_5_0_006 -> v1_6_0 -> v1_6_3 -> v1_6_4 -> v1_6_5
```

`status` and `plan` show `source_migration`, `target_migration` and `pending_migrations`
before the existing machine fields. `apply` and `verify` show `migration`. Each descriptor
contains `name`, `software_version`, `sequence` and the compatible `revision` ID. For example:

```json
{"revision":"v1_5_0_001","name":"v1_5_0_001","software_version":"1.5.0","sequence":1}
```

For the unpublished draft, the descriptor is:

```json
{"revision":"000","name":"000","software_version":null,"sequence":null}
```

After a release PR declares a target version and freezes the draft, `software_version` reports
that release and `sequence` remains `null`. Historical sequence names retain their numeric sequence;
previous PR-based names also remain supported. These descriptors never define execution order.

The software version describes the registered database state, not the currently running binary
or the source of an interrupted maintenance window. A release without storage changes may reuse
the same database revision. Names do not prove upgrade acceptance; the full release gate still applies.

The existing `s1300`, `r1400` and `s1400`–`s1402` IDs remain in version tables, plan IDs,
frozen resources and recovery evidence. Their release-based names are display aliases, not
additional executable revisions or accepted replacement IDs for stamping a database. This keeps
existing plans and original backups usable. Partial prototype bundles keep their own opaque IDs.

### Develop the shared cumulative migration

The first schema-changing PR after a release creates
`src/powercontext/builtin/persistence/migrations/server_resources/versions/000.py` with
`revision = "000"` and `down_revision` pointing to the latest frozen head. The corresponding native
entry is `server_resources/mysql/versions/000.py`. Later PRs edit this same logical migration.
A migration can contain multiple table changes, data transformations and validations; all execute
within stopped-write maintenance, without restarting the service between operations.

SQL alone is not the complete migration contract. Update the main and registered source manifests,
SQLite fingerprints, native recovery layouts and applicable vector/Code profiles together. Register
new domain tasks and their resources under `000`. Keep draft-owned filenames explicit, such as
`schemas/sqlite-000.json`, `schemas/mysql-000.json` or `domain_000.py`, and use complete literal IDs
and paths in Python/JSON registrations. Keep SQL/data literals unchanged; the freeze tool rewrites
identity and registered path strings, not arbitrary text or generated paths. Do not share mutable
draft resources with frozen revisions. Do not add an empty draft to releases without storage changes.

Before merging, update against master and resolve the cumulative script and registration conflicts.
Run `make schema-check` and the affected migration tests. CI compares frozen history with the PR base,
checks the SQLite/native dependency chains, and executes the cumulative SQLite upgrade from registered
sources with and without vectors. Existing selected installed-release acceptance also runs before merge;
PRs currently select SQLite, while full native acceptance remains scheduled/manual and release-gated.
A passing individual branch is insufficient: require checks on the merged result and enforce an
up-to-date branch or merge queue through repository settings. This PR workflow does not configure
GitHub branch protection automatically.

Only upgrades between supported released versions are promised. Databases and plans produced by
unpublished `000` are disposable. Rebuild development databases when `000` changes or is frozen;
do not replay the edited draft on an already-stamped database or stamp `000` as a release. No
compatibility bridge from a development draft to the frozen release is provided.

#### Generate installation SQL from the shared migration

For new tables or column changes, merge the MySQL steps and their recovery layouts into `schemas/mysql-000.json`.
Describe each table and column in `schemas/mysql-comments-000.json`. Keep the source and profile registrations above
in sync. Fresh installations and upgrades use those definitions. DBA audit columns stay local to the deployment,
so there is only one migration to maintain.

```bash
uv run --locked --extra seekdb python scripts/schema_mysql_initialize.py --write
uv run --locked --extra seekdb python scripts/schema_mysql_initialize.py
make schema-check
```

The first command replays migrations and domain tasks from an empty, isolated temporary seekdb and verifies each
step before generating the registered `schemas/mysql-initialize-000.json`. Only `--write` on an unpublished `000` can
replace the artifact. Never edit it by hand. The second command independently replays and compares the file.
`make schema-check` statically compares fresh and upgraded targets in 32 combinations of two source paths
(default and 1.4.0 bridge), both foreign key modes, vectors, embedded Code and Gateway session state.
It checks columns, indexes, comments, table modes and relationships. Real backend upgrades still need separate acceptance.

### Transition existing schema PRs

The cumulative workflow applies when a schema PR updates against master. Legacy sequence and PR-based
revisions already in the master baseline remain immutable. The baseline comparison protects their IDs,
resources and dependencies. The 1.6.0 release has one explicit exception: the unpublished Source collection
revision from [PR #2639](https://github.com/oceanbase/powercontext/pull/2639) is named `v1_5_0_006`.
The baseline validator is unchanged and rejects this rename when compared with a base containing the
former identity. This known CI failure does not authorize SQL or published-history changes.

An unmerged PR that introduces an unpublished revision such as `v1_5_2_pr2674` must:

1. Update against the latest master and identify only changes not already present in its frozen history
   or shared draft. Do not copy SQL from a previous release back into the new draft.
2. Fold those changes into the existing `000`, or create it with `down_revision` pointing to the latest
   frozen head if no draft exists. Reconcile execution order and dependencies with the cumulative changes.
3. Replace the superseded unpublished SQLite/native revision entries and draft-owned resource names;
   update manifests, fingerprints, checkpoints, domain tasks and applicable source/vector/Code registrations
   together. Preserve every frozen revision and its resources.
4. Rebuild development databases and plans created from the unpublished revision. Run `make schema-check`,
   `uv run --locked python scripts/schema_release.py check --base-ref origin/master`, affected migration
   tests and the selected upgrade acceptance on the merged result before merging.

The PR opening date does not exempt new revisions from the gate. An open PR can merge after adoption by
following this conversion; it does not have to merge first. A legacy revision already merged into master
before adoption becomes part of the protected baseline. Published revisions must never be converted to
`000`; any further changes belong in the next cumulative migration. Release PRs freeze the accumulated
`000` through the normal release process.

### Freeze in the release PR

After resolving the release version, run these commands with its actual stable `X.Y.Z`:

```bash
make version-bump VERSION=X.Y.Z
make schema-freeze VERSION=X.Y.Z
make release-check
```

The first command synchronizes release declarations and generated APIs. The second requires those
declarations to agree, validates all source chains, and freezes `000` as `vX_Y_Z`. It renames
000-owned resources and updates literal references in manifests, scripts and profiles. It validates
the complete staged result and unchanged historical revision checksums before writing, then refreshes
the persistence digest. Review the existing compatibility rationale rather than treating this digest
refresh as upgrade acceptance. If no draft exists, freezing is a no-op; existing heads remain unchanged.

The release PR records the software version and schema head in release notes and verifies the exact
publication artifacts using the existing upgrade gate. Both release source checks and wheel acceptance
reject an unfrozen `000`, including releases that skip upgrade acceptance. Freezing does not merge SQL
at publication time: CI already validated the cumulative changes before their PRs merged. After release,
the next schema change starts a new `000` depending on the frozen head. The released scripts and resources
then remain immutable; failures are fixed in the next cumulative migration.

Published revision identities, resources and checksums remain unchanged. The released 1.5.2 database
head is `v1_5_0_005`; Source collection follows it as `v1_5_0_006`. Development databases and recovery
plans using the former PR-based Source collection identity must be rebuilt. There is no runtime alias.
Releases 1.6.0 through 1.6.2 share `v1_6_0`. Release 1.6.3 advances the head to `v1_6_3`, 1.6.4 to `v1_6_4` and 1.6.5 to `v1_6_5`.

## Initialization and maintenance ownership

The following inventory identifies the owners of schema changes and projection repair. "Managed" means that the
database contains `pc_schema_revision`, including an unknown revision. Passing a partial domain check does not admit
that database for Server use. Full profile admission checks the registered Server layout and domain state first.

When reopening initialized storage, Server startup performs one full business-data validation and shares its success
with the built-in Access and runtime initializers in that startup. Each opener still checks the live schema, maintenance
and recovery state; runtime configuration must match the validated configuration. The result is bound to that database
and process and expires after initialization, including failed initialization. A restart or an independent SDK open validates storage again.
Spawned workers retain the lightweight checks described above. Explicit migration and repair verification retain their full checks.

| Entry point or helper | Managed storage | Unmanaged storage |
| --- | --- | --- |
| `SQLiteProfile.open`, `SeekDBProfile.open`, `OceanBaseProfile.open`; `schema.create_tables` | Full profile readiness checks precede use; selected tables must already exist | Retain selected-table creation and domain admission |
| Runtime composition: Skill distribution, tag families, Scope search, revision metadata and Artifact head columns | Skip compatibility DDL and backfills; the registered Server chain owns these objects | Retain the existing compatibility helpers |
| Runtime Atomic Memory authority/current indexes and SQLite FTS helpers | Validate current data; repair through `db-migrate --bundle atomic-projection` after layout admission | Retain domain initialization and offline projection repair |
| Runtime Experience/Skill searchable text and FTS indexes | The registered Server domain step builds and validates projections; startup does not rebuild them | Retain domain initialization and projection recovery |
| Runtime Topic Memory indexes, recovery tables and retrieval shape | Spawned workers check the retrieval-shape singleton. Other runtimes reuse a completed Server check when available or initialize with `validate_only=True`; partial Topic recovery rejects managed storage | Retain domain initialization; registered partial recovery covers only its declared layouts |
| Processing schema and ownership configuration | Validate at startup; change configuration through `db-migrate --bundle processing` | Retain domain bootstrap and `processing-migrate` |
| `ServerIdentityRepository.initialize` | Check the identity table without DDL; identity value creation and explicit rotation are ordinary transactions | Retain concurrent-safe identity table initialization |
| Offline Memory archive | The Server chain registers its structure at `s1401`; runtime admission checks it | Legacy offline Memory conversion owns its archive and conversion receipts |
| `atomic-memory-migrate` and `processing-migrate` | Delegate to the shared Server or registered maintenance plan | Retain their domain-only behavior; recognized historical Server storage must use the full upgrade first |
| Vector objects | The selected Server profile owns schema, helper backfill and exact configuration admission; changing embedding spaces requires a separate transition | A complete released vector layout can be explicitly migrated; standalone unmanaged SDK storage retains domain initialization |
| Embedded seekDB Code objects | The registered Code profile creates and validates the three tables and full-text index; Code startup never repairs missing managed objects | Recognize the complete released Code-enabled layout for explicit migration; retain standalone unmanaged Code bootstrap |
| Separate Code cache on SQLite/OceanBase | Preserve existing cache files; main database follows the shared chain | Code service owns local cache creation and indexing |

These helpers remain available to their owning runtime or maintenance operations; calling a low-level helper directly
does not replace profile admission, a reviewed maintenance plan, or backup and recovery requirements. Future changes to
managed objects belong in the registered revision/domain steps and validators, rather than another startup helper.
Read-only SQLite inspection and dedicated maintenance connections can inspect historical storage without business
initialization; successfully opening an inspection connection does not establish Server readiness.

Code's embedded seekDB store adds `pc_code_generations`, `pc_code_nodes`, `pc_code_edges` and `ix_code_search` to the
deployment database. Other Code deployments use a local SQLite cache. These are derived indexes owned by the Code
service; the frozen extension registers their schema for maintenance and full Server admission. A partial or changed
extension fails validation. Its existence does not permit implicit managed-schema expansion.
Code caches on SQLite/OceanBase do not change the main database layout.

## Processing configuration maintenance

`--bundle processing` registers an offline ownership-configuration operation on a complete, current Server database.
It does not advance `pc_schema_revision` or adopt an older schema. Complete the full Server upgrade first.
Use the deployment's new configuration and a new migration ID for each mode switch:

```bash
powercontext server db-migrate plan --bundle processing --env-file .env \
  --migration-id global-to-dedicated-1 --backup auto
powercontext server db-migrate apply --bundle processing --env-file .env \
  --migration-id global-to-dedicated-1 --backup auto --plan-id PLAN_ID \
  --maintenance-confirmed --yes
powercontext server db-migrate verify --bundle processing --env-file .env \
  --migration-id global-to-dedicated-1
```

The operation uses the same target lock, backup policies, backend connections, and stopped-writer declarations as
schema migration. OceanBase still requires one fixed maintenance host, `--evidence-dir`, and
`--lock-coordination single-host`; recovery requires the exact previous-run acknowledgment when reported.
Local service switching is not part of this operation. Stop all writers and automatic restarts before applying.

All mode-switch phases commit together. Failure before commit rolls back the ownership declaration and lease
invalidation together. Reopen the plan after an interruption and resume with the original configuration, migration ID,
backup policy, and evidence directory; the original maintenance window and recovery point are retained.
Successful retry does not invalidate leases again. Full Server validators run before and after the change.
An already matching configuration is a read-only no-op. Both Processing and Atomic Memory projection maintenance
validate the original migration evidence and recorded revision checksums before accepting work. Atomic Memory
projection maintenance inspects the stored embedding profile and rejects vector storage before creating a plan, backup
or maintenance journal, even when embedding settings are omitted from the command configuration. Processing
configuration maintenance accepts vector storage only with the Embedding settings that created the vectors; a missing
or different profile stops it with `embedding_profile_mismatch` before anything is written.

## Atomic Memory projection maintenance

`--bundle atomic-projection` repairs the current Atomic Memory rows and SQLite FTS helper on a current managed
Server database in the registered no-vector configuration, including Code with a separate cache on SQLite/OceanBase. It preserves the Server revision,
immutable content/history, lifecycle, formal tags, permissions and Source/Processing state.

```bash
powercontext server db-migrate plan --bundle atomic-projection --env-file .env --backup auto
powercontext server db-migrate apply --bundle atomic-projection --env-file .env \
  --backup auto --plan-id PLAN_ID --maintenance-confirmed --yes
powercontext server db-migrate verify --bundle atomic-projection --env-file .env
```

The operation shares Processing maintenance's target lock, backup, stopped-writer declarations and durable recovery
transaction. Plan and verify are read-only. Apply repairs only derived rows and commits after full Server validation;
invalid authority or an unregistered layout is rejected. A ready projection is a read-only no-op. Interruption before
commit rolls back the repair; resume from a new plan with the original artifact, configuration, backup policy and
evidence directory to reuse its recovery point. Finish any incomplete maintenance operation before starting another.
OceanBase requires the same fixed-host coordination and previous-run acknowledgment as other maintenance.

Inspection and repair scan the relevant Atomic history, heads, tags, lineage and current projection. Keyset batches
bound row buffering; this is an offline whole-projection operation. It does not register vector-profile changes or
embedded seekDB Code configurations. The compatibility command `server atomic-memory-rebuild-projection` delegates managed
databases to this bundle and supports `--action plan/apply/verify` with the same confirmation and backup options.

Both maintenance entry points run from the migration bundle and therefore admit evidence against the builtin Source
registry; they do not receive a host's code-supplied `SourceDefinitionRegistry`. The runtime evidence read path
(`AtomicMemory.evidence`) uses the configured registry, so a deployment with custom native Definitions should rebuild
through the Python API with `sources=<configured repository>` when it needs an identical verdict.

## Topic Memory recovery bundle

Select `--bundle topic-memory-recovery` for the versioned `powercontext.topic-memory-recovery.v1` conversion. It recognizes
the pre-recovery budget layout and the attempts-table layout from implementation #1966, preserves consumed allowance,
and retains terminal blocks and accepted receipts. It verifies only its registered Topic objects in an existing Server
database, including shared processing-lease fencing; other business tables remain untouched. Its output still reports `server_ready=false`.

This partial bundle is restricted to unmanaged storage. Any database containing `pc_schema_revision` is rejected before
backup or writes, including an unknown revision. Use `--bundle server` or a registered managed maintenance operation.

Stop all APIs, Workers, schedulers and SDK writers first, and suspend automatic restarts. Review and apply one plan:

```bash
powercontext server db-migrate plan --bundle topic-memory-recovery --env-file deployment.env --backup auto
powercontext server db-migrate apply --bundle topic-memory-recovery --env-file deployment.env --backup auto --plan-id PLAN_ID --yes --maintenance-confirmed
powercontext server db-migrate verify --bundle topic-memory-recovery --env-file deployment.env
```

SQLite uses a whole-database native backup. OceanBase also requires `--evidence-dir` and `--lock-coordination single-host`;
choose a supported backup policy using the declarations below. Keep the recovery point and evidence directory after an
interruption and resume with the original options. SQLite rolls back an incomplete conversion. MySQL-compatible DDL
resumes only a recognized prefix recorded in the external evidence; previous remote-run acknowledgment rules apply.

Current-attempt metadata moves into the budget; only terminal blocks and receipts remain in `pc_topic_memory_work_blocks`.
Existing IDs, acceptance timestamps/generations and costs are preserved. Old attempts lacked trustworthy range provenance:
their original number becomes `legacy_source_through`, while exact `source_through` is null. Cumulative
`budget_source_through` is copied only from the same still-present allowance, otherwise null. No current allowance is
used to reinterpret an older receipt. The old attempts table is removed only after verification; the recovery point
retains its successful/superseded rows. Unknown or inconsistent layouts are rejected before writes. Normal startup
requires the target format; it does not upgrade an existing database. Exact block lookup and accepted-retry replay have
no automatic expiry.

Empty recovery initialization creates blocks before budgets. SQLite commits both tables atomically. Only a frozen empty
block-table prefix without other business state can resume initialization. The known Access bootstrap and independent
Code graph tables may already exist and remain untouched; other business tables or receipts are rejected before writes,
except for the registered pristine SQLite Atomic maintenance output described below.
Missing budget storage is never silently recreated beside retained recovery evidence.

On SQLite, `server atomic-memory-migrate --action apply --maintenance-confirmed` can initialize a fresh database before
normal Server startup. Its registered output contains the exact Atomic current table, FTS5 tables/triggers and Memory
archive, with no Atomic rows or archived evidence. Normal startup can complete this initialization atomically, and
`--bundle topic-memory-recovery` also supports `plan/apply/verify` for this state. The offline path backs up the existing
database before adding Topic tables; it does not treat the maintenance output as an empty database. Missing or altered
objects, unexpected business tables and retained Atomic evidence are rejected before writes. This continuation is
specific to the registered SQLite layout and does not register additional OceanBase or seekDB baselines.

The conversion revokes every old processing lease once by advancing its generation, expiring it in UTC, and assigning
the maintenance-window holder. Repeating an interrupted conversion does not advance that holder again. This follows
the existing processing-maintenance fence transition and requires all workflows sharing those leases to be stopped.
Known attempt owners remain in budgets; unknown finish times stay null. Inspection can finalize stopped work even
when processing remains disabled and no new Supervisor starts. A pre-upgrade Worker cannot regain publication rights.

## Read-only inspection and one confirmation

The `deployment.env` examples below use SQLite. OceanBase commands also require the evidence-directory and fixed-host
coordination options shown in the next section. Inspect the target or preview a plan; these commands never create a missing database, parent
directory, or control table:

```bash
powercontext server db-migrate status --env-file deployment.env
powercontext server db-migrate plan --env-file deployment.env --backup auto
powercontext server db-migrate verify --env-file deployment.env
```

Plans bind target identity, source/target revisions, actual schema, frozen resources, configuration digests, backup policy,
service scope, and migration coordination. Diagnostics do not print configuration or credential values. Expected failures return stable JSON
categories and a nonzero exit status.

Configuration binding includes the target's canonical Processing ownership mode, capabilities and declared automatic
bindings. Changing those declarations requires a new plan; an accepted plan cannot be applied under a different
Processing declaration. Plan binding alone does not validate or migrate historical Processing state; the full Server
bundle separately validates the stored declaration and pending intents through its registered domain steps.

Within the supported acceptance scope, interactive users can invoke `apply` directly. PC-managed backup is the default.
The command displays the plan, backup method, maintenance impact, and stopped-write responsibility, then asks for one
confirmation before execution. It does not ask about each SQL statement:

```bash
powercontext server db-migrate apply --env-file deployment.env --backup auto
```

That confirmation declares all other APIs, Workers, SDK clients, schedules, and automatic restarts stopped. Shared-database
operators also coordinate subsequent node upgrades. PC cannot discover arbitrary external clients. Material plan changes
block execution and require a new review.

Automation explicitly supplies the policy, plan, maintenance declaration, and policy-specific consent. After making a
manual backup and stopping every writer:

```bash
powercontext server db-migrate plan --env-file deployment.env --backup manual
powercontext server db-migrate apply --env-file deployment.env --backup manual \
  --plan-id PLAN_ID --backup-confirmed --maintenance-confirmed --yes
```

`--yes` accepts the plan; it does not declare a manual backup, accept no-backup risk, or confirm all nodes stopped writing.
`--shared-database` binds shared-database responsibilities to the plan and does not enable cross-host SQLite deployment.
When the bundle is already verified and no persistent change is needed, `apply` returns `changed=false` without backup or
service lifecycle actions. Switching the application version remains a separate deployment operation.

## Review and execute MySQL DDL one statement at a time

These options cover full Server migrations to `000` in both foreign key modes, including new installations,
direct upgrades from `v1_6_5` and a switch to `logical` at the current revision.
Earlier supported sources must follow the existing process for frozen prerequisites. SQLite keeps its existing commands.
`plan --export-sql NEW_FILE` writes all actual pending DDL in the current plan to a new file. Each statement ends in a
semicolon, with a blank line between statements. Use the file for review. Never run it as a batch. Choose a writable
path that does not already exist.

When enabling vectors for the first time on an existing full-text database, the migrator also creates vector storage. The runtime backfills historical vectors. This operation does not support `--export-sql`, `--reviewed-sql` or `--external-ddl`. If the DBA must approve each upgrade statement, complete the upgrade with the full-text configuration first and schedule vector enablement separately.

### Append audit columns on a new installation

This Bash example uses the fixed OceanBase maintenance host. For embedded seekdb, use `db=(--env-file seekdb.env)`.
Both procedures below share the same `db` argument array.

```bash
db=(--env-file oceanbase.env --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host)
powercontext server db-migrate plan "${db[@]}" --backup auto --export-sql installation.sql
cp installation.sql reviewed.sql
```

`--reviewed-sql FILE` permits compatible extra columns only on registered business tables being created during
installation or a later upgrade. With unchanged storage settings, the upgrade from `v1_6_5` to `000` creates
no business tables. In `reviewed.sql`,
add a comma after the last item of a new business table and append column definitions before the closing parenthesis. Preserve existing definitions, table
options, statement order and separators. Do not change `pc_schema_revision`. For example, append these four columns
to `pc_scopes`.

```sql
  dba_created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3) COMMENT 'Creation time',
  dba_created_by VARCHAR(64) NULL COMMENT 'Creator',
  dba_updated_at DATETIME(3) NULL COMMENT 'Update time',
  dba_updated_by VARCHAR(64) NULL COMMENT 'Updater'
```

Allowed types are `VARCHAR(n)`, `DATETIME(3)`, `INT` and `BIGINT`. Columns must be nullable or have a usable non-null
default. The example automatically populates only the creation time. The deployment must supply actor identities
and update times. Plan again with the complete file and replace `PLAN_ID` with the new `plan_id`.

```bash
powercontext server db-migrate plan "${db[@]}" --backup auto --reviewed-sql reviewed.sql
powercontext server db-migrate apply "${db[@]}" --backup auto --reviewed-sql reviewed.sql \
  --plan-id PLAN_ID --maintenance-confirmed --yes
powercontext server db-migrate verify "${db[@]}"
```

For an existing database, the DBA adds any audit columns separately before planning the upgrade. Startup checks
still reject incompatible changes to managed types, constraints or timestamp precision.

### Delegate each statement to a DBA

Use `apply --external-ddl NEW_FILE` when the DBA must execute DDL. Keep writers stopped throughout. This mode cannot
be combined with `--manage-service`. The first step below assumes a manual backup of an existing `v1_6_5` database.
Reuse `db` from the previous example and replace `PLAN_ID` with the ID from this plan.

```bash
powercontext server db-migrate plan "${db[@]}" --backup manual --export-sql upgrade.sql
powercontext server db-migrate apply "${db[@]}" --backup manual --backup-confirmed \
  --plan-id PLAN_ID --maintenance-confirmed --yes --external-ddl step-001.sql
```

1. `state=awaiting_ddl` and `server_ready=false` mean maintenance is incomplete. The DBA executes only the authorized statement in `step-001.sql` and waits for the database to finish.
2. Run `plan` again with the same backup and coordination options. You may omit `--export-sql`. Use the latest `plan_id` for the next `apply` and specify a new filename such as `--external-ddl step-002.sql`. For a new installation, retain its backup policy. If you selected `--reviewed-sql`, supply the same file in each round.
3. After the final DDL, run `plan` again, then run `apply` with `--external-ddl` once more so the migrator can verify the result and complete maintenance. A mode switch alone leaves the revision unchanged. Then run `verify`. If execution stops or the layout differs, preserve maintenance evidence and follow the recovery procedure. Never skip steps or switch execution modes.

## Target configuration and external evidence

Select the database using the existing [Server configuration](configuration.md). The maintenance connection does not
initialize business tables from current application metadata. OceanBase must already have a user database in a
MySQL-mode user tenant; these commands do not create a cluster, tenant, or database.

OceanBase maintenance must be able to read the tenant ID, cluster ID, and tenant creation metadata through
`effective_tenant_id()`, `oceanbase.GV$OB_PARAMETERS`, and `oceanbase.DBA_OB_TENANTS`. Unavailable permissions or incomplete
identity return `target_identity_unavailable`; a proxy hostname is not used as a substitute database identity.

A lock wait timeout, deadlock, or SQLite lock conflict during domain migration or validation returns
`storage_lock_contention`. An identifiable failure to establish or maintain a database connection returns
`storage_connection_unavailable`. A denied login or domain operation returns `database_access_denied`. If
`apply` stops on a lock conflict or connection loss, inspect the migration state and recovery evidence before
deciding whether to run it again.

### Embedded seekdb storage format

When replaying historical DDL, new tables and indexes use the engine defaults for physical storage and the default SPACE full-text configuration.
The native migration checks still verify tokenization, index definitions and vector parameters. Embedded seekdb 1.4.0 and 1.4.1 use different
on-disk formats. To move an existing database between them, export it with the matching engine
and restore it into a fresh directory with the target engine. For a new deployment, start with an empty directory.

### Standalone seekdb server

A standalone seekdb server is not a new storage kind. It connects through the existing `oceanbase` kind with a
`mysql+aoceanbase://` URL, and maintenance recognizes it when `ob_compatibility_mode` is missing or empty and
`VERSION()` contains `-OceanBase seekdb-`. Its identity comes from the connected database name and `@@server_uuid`;
`effective_tenant_id()` and the `oceanbase.*` tenant tables are not queried, and neither `pylibseekdb` nor a local
engine path is involved.

The selected database must already exist. PowerContext does not create it and does not enable embedded seekDB Code
storage for this target. As with every OceanBase target, all four commands require explicit `--evidence-dir <path>`
and `--lock-coordination single-host` on one fixed maintenance host, and `powercontext server run` starts only after
the explicit `db-migrate` sequence reports the database ready. A missing or empty database name or server UUID
returns `target_identity_unavailable`; a MySQL server whose version does not carry the seekdb marker returns
`unsupported_target`.

seekdb inspection does not start an engine for a missing path or empty directory. A nonempty directory without a
recognized engine layout returns `unsupported_target`. An unconfigured database name whose old `test` database still
holds PowerContext tables returns `explicit_database_required` instead of selecting either database implicitly; select
the name explicitly and rerun the command. For an existing engine missing the selected database, `status` and `verify`
return `database_missing` with its name and provisioning guidance. `plan` instead returns an `uninitialized` plan bound
to the selected database without creating it; after the operator accepts that plan, `apply` may create the database and
initialize its registered schema. Denied access returns `database_access_denied`.
Writable seekDB maintenance that cannot create its configured database
returns `database_creation_required`, and a permission denial that leaves existence unproven returns
`database_access_denied`; both keep the administrator statement and provisioning guidance in the payload. Opening a
valid existing engine may write native logs and other engine housekeeping files; read-only migration commands do not
perform business DDL or initialize tables.

`--evidence-dir PATH` selects persistent storage outside the target database for maintenance progress and recovery
references. Use the same directory for `status`, `plan`, `apply`, `verify`, and retries. Keep it available after a process,
container, or migration Job exits. Give each database its own directory and restrict access to the migration operator.

| Backend | Evidence directory |
| --- | --- |
| SQLite | Defaults to `<database-file>.pc-migration-state` beside the canonical target file; override with `--evidence-dir` |
| Embedded seekdb | Defaults to `<directory-name>.pc-migration-state` beside the canonical engine directory; override with `--evidence-dir` |
| OceanBase | All four commands require explicit `--evidence-dir` and `--lock-coordination single-host`; every migration Job for the same database uses this durable directory on one fixed maintenance host |

OceanBase uses an OS-backed file lock in `<evidence-dir>/<database-id>`, rather than a database named lock. Pin all
migration Jobs, retries, and inspections to one fixed maintenance host and the same canonical persistent directory.
Keep the hostname stable across replacement containers or Jobs as well; a different hostname conflicts with the durable host binding.
Several business Servers may share the database; migration commands remain on this one host. A shared filesystem,
replicated evidence directory, or identical directory name on another host does not establish supported cross-host
locking. Do not run migration Jobs concurrently on different hosts.

The plan's `coordination` records `mode=single-host`, the host name, and the canonical database-specific directory.
Changing host or directory changes the plan and requires review again. The explicit option selects this deployment
contract; it does not replace stopped-write responsibilities. Interactive `apply` includes it in the existing single
confirmation. Missing evidence returns `evidence_required`; with evidence supplied but no coordination option,
`coordination_required` is returned before contacting OceanBase.

OceanBase coordination works with the configured direct or ODP connection without using physical session IDs,
`PROCESS`, or process-list visibility. A durable run receipt stays outside the database alongside recovery evidence;
no extra control table or special Alembic revision row is added. Acquiring a released local lock does not prove previous
remote execution or background DDL has ended. PC does not automatically verify remote quiescence after interruption.

Keep `<evidence-dir>/coordinator.json`, which binds the maintenance host, its `coordinator.lock`, and the database-specific `migration.lock`,
`active-run.json`, and recovery summaries. Unsupported OS locking returns `migration_lock_unsupported`; contention
returns `migration_locked`. An unresolved previous run, damaged run evidence, or conflicting host binding returns
`recovery_required`; lock-file or maintenance-connection loss returns `migration_lock_lost`. None of these errors
authorizes deleting the coordination files or continuing on another host.

Only a normal return followed by successful primary-connection closure clears `active-run.json`. Execution interruption
or connection-close failure, including Ctrl+C after a known DDL completed, retains it. A read-only plan exposes its token as
`coordination.pending_run_id`, binds it to `plan_id`, and reports `state=recovery_required`. A DBA must first confirm
all execution and background DDL from that run have ended. Then review a new plan and explicitly supply its exact token
to `apply --acknowledge-previous-run TOKEN`. This is a manual declaration, not a PC verification, automatic approval,
schema bypass, or generic run-ID resume. `--yes` and the interactive confirmation never supply this token for you.
Missing or mismatched acknowledgement returns `recovery_required`; an acknowledgement without a pending run returns
`stale_ack`. The option is supported only by OceanBase `apply`; SQLite and seekdb reject it.

For seekdb, configure its path in `seekdb.env` and use the same commands. Before this interactive manual-backup example,
complete your backup and stop every writer:

```bash
powercontext server db-migrate status --env-file seekdb.env
powercontext server db-migrate apply --env-file seekdb.env --backup manual
powercontext server db-migrate verify --env-file seekdb.env
```

For multiple Servers sharing OceanBase, make a manual backup and stop all writers through deployment tooling. Run every
command below on the fixed maintenance host, using its one persistent directory and the same scope when planning and applying:

```bash
powercontext server db-migrate status --env-file oceanbase.env \
  --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
powercontext server db-migrate plan --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
powercontext server db-migrate apply --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host \
  --plan-id PLAN_ID --backup-confirmed --maintenance-confirmed --yes
powercontext server db-migrate verify --env-file oceanbase.env \
  --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
```

Replace `PLAN_ID` with the returned plan ID. Do not move evidence to an empty directory to bypass a recovery error.
Missing or inconsistent evidence for an interrupted migration returns `recovery_required`; selecting manual backup or
accepting no-backup risk does not authorize an unknown schema or an unproven DDL transition.

After an interrupted OceanBase run, keep every writer stopped and retain the same host and directory. Have a DBA confirm
the previous remote execution and background DDL have ended, then inspect and review the recovery plan:

```bash
powercontext server db-migrate plan --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
powercontext server db-migrate apply --env-file oceanbase.env --backup manual \
  --shared-database --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host \
  --plan-id NEW_PLAN_ID --acknowledge-previous-run PENDING_RUN_ID \
  --backup-confirmed --maintenance-confirmed --yes
powercontext server db-migrate verify --env-file oceanbase.env \
  --evidence-dir /var/lib/powercontext/migration-state --lock-coordination single-host
```

Use the latest plan's `plan_id` and `coordination.pending_run_id`. Reconfirm the existing manual backup; do not replace
the original recovery point with a backup of partial state. Normal upgrades still use one confirmation. Recovery requires
the additional explicit DBA declaration; PC never invents it when showing the plan.

## Native SeekDB restart and recovery acceptance

The embedded engine must use `pylibseekdb==1.4.0.post2`. The native transaction recovery fix is supplied by
that dependency. The migration checks retain `SHOW TRIGGERS` and release the last client between operations.
Run the following from the repository root, separately under Python 3.11 and Python 3.14:

```bash
uv sync --locked --extra seekdb
uv run --locked --extra seekdb python scripts/probe_seekdb_migration_lock.py \
  --scenario migration --attempts 12 --timeout 180 --output .powercontext/seekdb-migration
uv run --locked --extra seekdb python scripts/probe_seekdb_migration_lock.py \
  --scenario restart-recovery --restart --attempts 12 --timeout 180 --output .powercontext/seekdb-restart
```

Use a new output directory for each run. The migration scenario selects
`test_mysql_committed_revision_recovers_before_evidence_advance[seekdb]` with its natural client lifecycle. Releasing a
client does not imply that the native process has already exited; a rapid reopen may reuse it. The restart scenario
checks metadata inspection, commit, confirmed last-client shutdown, baseline DDL and preserved content and tags after
reopening. Its test waits for kernel process-exit notification even when invoked without the probe. Each attempt must
report exactly one passing test, with no skip, error or timeout. `--restart` explicitly waits up to 10 seconds for native
exit on each close, then requires distinct process IDs and an exit record before each subsequent open. A timeout fails
the attempt; it does not retry. Evidence includes the Python and binding versions, native binary SHA-256, instance
lifetimes, SQL trace, compressed native logs and live transaction snapshots for slow attempts. The separate extended
observation workflow is diagnostic; its longer deadline does not replace the ordinary acceptance deadline.

Both explicit restart gates run on Linux and observe kernel process-exit notifications before each reopen;
neither uses a fixed startup delay. The tests prefer Python's `os.pidfd_open`, then the optional libc wrapper.
When both are absent, they use the Linux syscall on the locked wheels' 64-bit x86_64 and aarch64 architectures.
Kernel errors and exit timeouts still fail acceptance. For recovery acceptance, first reproduce the stall with an isolated
`1.4.0.post1` environment and `--scenario restart-recovery --keep-failed-storage`.
Stop its engine before freezing the failed `tmp/pc-*/seekdb`
directory. Keep the original immutable. This scenario creates synthetic data in the `powercontext` database, including
the `preserved` content and `Keep` tag expected by the fixture test. A healthy database or a fixture with different
schema or sentinels cannot establish recovery of this defect. Compare the old and fixed engines on separate copies of
the same frozen fault fixture:

```bash
uv run --locked --extra seekdb python scripts/probe_seekdb_migration_lock.py \
  --scenario fixture-recovery --fixture /absolute/path/to/frozen/seekdb \
  --restart --attempts 1 --timeout 75 --output .powercontext/seekdb-fixture
```

The fixture gate opens only a disposable copy, creates and commits the baseline revision, verifies the original data,
reopens to verify it and commit a new write, then reopens once more to read that write. Preserve the fixture and the
old-engine failure evidence locally; CI uploads diagnostic files, not physical databases. Do not infer upgrade support
from these gates: the full installed-release upgrade matrix remains required.

## Backup choices

With all writers stopped, copy the managed database's maintenance evidence directory **before `apply`** and
keep the copy with the database backup. SQLite stores this directory beside the database as
`<database-file>.pc-migration-state` by default. If you use `--evidence-dir`, copy that directory instead.
SQLite's `--backup auto` omits this directory. The upgrade updates the live evidence with new
revision checksums that the previous Server can reject with `checksum_conflict`.

To roll back, stop all writers and restore the database and its matching pre-upgrade evidence to their original
paths. Run `powercontext server db-migrate verify` with the previous Server version and the same evidence
directory. Resume writes only after verification succeeds. The backup excludes writes made after it was taken.

| Policy | Behavior | Options |
| --- | --- | --- |
| PC-managed | Use a supported native method, await completion and checks; warn that large data may need considerable time and free space | `--backup auto` |
| Manually backed up | Record only the declaration without checking files, jobs, time, target, or recoverability | `--backup manual --backup-confirmed`, optionally `--backup-ref BACKUP_ID` |
| No backup | Explicitly accept that failure may make original data unrecoverable | `--backup skip --accept-no-backup` |

Automatic backup reports `completed`, manual reports `user_confirmed`, skip reports `skipped`, and genuinely empty
initialization reports `not_required`. Unsupported, failed, or incomplete auto backup stops before migration writes.
It returns `backup_unsupported` or a backup failure category and never silently skips. Changing policy requires a new plan
confirmation.

The installed-release SQLite acceptance suite restores the generated automatic backup to a separate database.
It compares the complete source schema and row digests, reads historical records with the installed source Server,
then upgrades the restored copy and verifies target reads, retrieval and new writes. Code-enabled cases preserve
their separate immutable caches as well. This exercise is specific to SQLite; it does not verify seekDB or
OceanBase backup restoration. Keep the original recovery point until your own restored deployment is verified.

A separate `BackupProvider` reuses backend settings and maintenance connections. SQLite uses Online Backup API to create
an independent file, including committed WAL, and checks integrity. seekdb and OceanBase executors reuse
`ForkBackupProvider`, preferring native `FORK DATABASE`. The current executor rejects automatic `FORK TABLE`: enabling
it requires tracking same-database backup objects separately and accepting every affected dependency, cross-table
consistency, and restoration path. Until the actual engine and
schema have accepted recovery evidence, an upgrade requiring backup reports `backup_unsupported` for `--backup auto`
before migration writes. Manual backup and explicitly accepted no-backup risk remain available without Fork support.
PC neither declares acceptance on the operator's behalf nor automatically replaces unavailable Fork with physical backup
or another policy.

| Product | First `FORK TABLE` version | First `FORK DATABASE` version |
| --- | --- | --- |
| OceanBase AI Database | V4.6.2 | V4.6.2 |
| seekdb | V1.1.0 | V1.2.0 |

Version eligibility is only the start: capability checks also consider actual product, tenant mode, permissions, objects,
subsequent DDL limits, and restoration. Several table Forks do not automatically constitute one database snapshot. Fork
shares underlying storage and does not protect against disk failure. A simple-table Fork probe does not establish
recovery of this four-table bundle. Full Fork restoration acceptance remains outstanding for OceanBase; an implemented
provider is not a production-upgrade guarantee.

Retain old business tables, Fork recovery points, and SQLite backups during this upgrade. Migration success, normal
startup, and retry do not delete them. A later independent revision removes old tables; explicit maintenance removes
recovery points after checking dependencies, retention windows, and recovery obligations.

In this bundle, SQLite revision `p0003` recreates the tag table and retains its old layout and data in
`pc_retained_p0002_artifact_tags`. seekdb/OceanBase `p0003` changes the CHECK constraint in place without replacing or
deleting the business table, so it does not create the SQLite history copy. Neither path automatically deletes backup
recovery points.

Full Server `db-migrate status`, `plan`, `apply`, and `verify` also inspect the selected evidence directory for
unfinished Processing configuration and Atomic Memory projection maintenance on all three backends. They return
`recovery_required` until the original domain operation completes, even if the schema already matches the target.
Resume that operation with its original configuration and recovery evidence; full migration cannot bypass it.

Local startup probes an existing SQLite/embedded seekDB maintenance lock without creating or changing its file.
An observed active lock blocks new runtimes with `migration_locked`. SQLite SDK and background admission also
check the default adjacent migration evidence directory: unfinished maintenance, changed recorded revision checksums,
and missing required retained tables block startup. A current-layout database without that journal is still accepted
when its schema and domain checks pass; it has no recorded historical retention obligation. If maintenance uses a
custom evidence directory, run explicit verification with that directory before starting services. Remote OceanBase
coordinator locks are not observable from arbitrary service hosts. Deployment orchestration must keep all writers
stopped and prevent restarts throughout maintenance; these checks do not fence existing clients or future maintenance.

## Stopping, starting, and upgrading services

Personal services provide these commands while retaining registration and settings:

```bash
powercontext service stop
powercontext service start
powercontext service restart
```

After a manual `service stop`, `service install` from the new environment can update the stopped registration without
starting the old executable. Pass the existing `--env-file` when configured. The service remains stopped with automatic
activation suppressed until an explicit `service start`; an unverified migration continues to block registration updates.

They manage only the current user's PC-owned local service, not a cluster or other clients. `stop` suppresses automatic
restart during maintenance; `start` restores startup. One `restart` cannot replace stopped-write migration.

For `--bundle server`, `--manage-service` binds the owned local registration and target executable to the reviewed plan.
Use the registered environment file and data directory; a different effective Server configuration is rejected before
stopping the service. Stop incoming traffic and drain work first. Apply suppresses automatic restarts, stops the local
service, takes the migration lock, reinspects, applies the backup policy, migrates and verifies, then switches the launch
definition to the accepted executable. It starts a previously running service and checks readiness; a previously stopped
service stays stopped. Migration failure keeps the old registration stopped and protected against automatic activation.

Database verification and service startup are reported separately. `service_start_failed` with `database_state=ready`
means the schema migration succeeded; fix the startup problem and use `powercontext service start`. If execution stopped
after database verification but before switching the registration, review and apply a new `--manage-service` plan. It can
finish the service transition when the database is already ready, without rerunning completed revisions.

`--manage-service` covers only the accepted local service. It cannot replace `--maintenance-confirmed` for other writers
and shared nodes. The partial Artifact and Topic recovery bundles reject service management when changes are needed;
an already-ready no-op does not touch the service. They cannot establish complete Server readiness or switch a business
service. Controller tests use a simulated native manager with a real SQLite migration. The native lifecycle suite also
exercises the installed CLI with isolated service registrations: it upgrades a stopped frozen SQLite baseline, checks
that it stays stopped until an explicit start, and completes service maintenance for an already-ready running database.
Each operating system requires its own native run. A frozen baseline fixture is distinct from upgrading a database
populated by an installed historical release.

The suite also installs the actual 1.3.0 wheel in a separate environment, starts it through the native manager and
populates a Scope through HTTP. Both running and stopped service cases use the public maintenance command, verify the
backup and retained data, and confirm that registration switches to the target executable while preserving the intended
running state. The CI setup verifies the source wheel's SHA-256 and supplies
`POWERCONTEXT_NATIVE_UPGRADE_SOURCE_PYTHON`; local native runs need the same installed-source interpreter. These cases
cover SQLite service switching. Backend crash recovery and the full installed-release domain suite remain separate
acceptance requirements.

Failure cases cover unavailable backup storage, an actual port conflict when the target service starts, and injected
`ENOSPC` when replacing its registration file. Startup/switch failures retain the stopped service and recovery record
after database verification; an explicit service start completes recovery without another migration apply.

For manual deployment, stop the old service first. After a supported complete migration succeeds, ensure the launch
definition points to the new environment before starting it. For foreground deployment, exit the old process and use the
existing command from the new environment:

```bash
powercontext server run --env-file deployment.env --role all
```

## Shared databases, APIs, and legacy tasks

For multiple Servers sharing one database, run one migration Job per database. Deployment tooling stops traffic and task
production, drains requests and tasks requiring old handlers, stops all writers, and suspends scaling and automatic
restarts. OceanBase replacement migration Jobs stay on the fixed maintenance host and use the same persistent
`--evidence-dir` and `--lock-coordination single-host`; the original recovery reference and active-run evidence must
survive Job replacement. Coordinate subsequent node upgrades; each node passes its schema, task, and capability checks
before traffic returns. A migration lock excludes other migrators, not unknown external clients.

Release authors provide affected objects, execution mode, binary/schema compatibility, API changes, and task formats.
Breaking public API replacements require deprecation, alternatives, and removal plans. Same-package internal entry points
can change together with callers. Retained API adapters can translate requests/responses into one current implementation
without every handler supporting two table layouts.

Legacy tasks require inspection in the read-only plan, after stopped-write locking, after migration, and at parent Server
startup before it launches workers. Unknown formats or unobservable sources must not be reported as an empty queue. Use declared compatible
consumption, idempotent conversion, or bounded draining. Preserve task IDs, idempotency keys, Scope, retries, and domain
receipts. The partial Artifact bundle does not cover these complete business checks. The full Server path checks its
registered 1.3.0 Dream formats and rejects queued/running old tasks before migration; terminal payloads remain intact.
For 1.4.0, it validates current task identities and formats and preserves compatible queued tasks.

## Storage layers and recovery boundaries

Maintenance reuses configuration and uses a dedicated connection for Alembic. Frozen historical SQL does not depend on
current Repositories or application metadata. seekdb holds its canonical engine-directory lock before startup until
engine shutdown. OceanBase verifies the OS lock, host binding, durable run receipt, and maintenance connection before
and after each DDL. On normal completion it closes the primary maintenance connection before clearing its receipt and
releasing the file lock; the engine closes afterward. Execution interruption or connection-close failure retains the receipt, including a connection-close
failure. Later execution requires the exact previous-run token and a DBA's declaration that remote work has ended.
PC does not infer completion from local process exit or lock availability. Replacing the lock file, losing the connection,
or finding an unacknowledged previous run blocks continuation.
Unavailable native file locking is rejected, including runtime fallback to a soft lock; it does not reconnect or silently
weaken coordination and continue. These locks do not stop business writers.

The separate Linux OceanBase engine-recovery test requires
`POWERCONTEXT_TEST_MIGRATION_OCEANBASE_ENGINE_CRASH_ID` with the exact disposable container ID and
`POWERCONTEXT_TEST_MIGRATION_OCEANBASE_URL` with its matching loopback port and dedicated `pc_migration_probe_*` database.
It sends `SIGKILL` to observer after registered DDL, then restarts observer in the same directory and verifies the original
recovery record, required acknowledgement, historical bytes, final revision and repeated apply. It does not restart the
slim image's bootstrap script, which unfolds a snapshot and truncates logs. CI requires one executed test and zero skips.
The test uses frozen historical resources and an operator backup declaration; it does not establish installed-release
acceptance or verified backup restoration.

seekdb/OceanBase DDL may commit implicitly, so one Python transaction cannot make the entire upgrade atomic. Recovery
recognizes only the registered sequence: `p0001` creates the four frozen tables and two indexes; `p0002` adds the two
nullable `MEDIUMBLOB` citation columns; `p0003` removes the tag-family CHECK. Actual schema, data checks, and persisted
maintenance evidence must establish the known completed prefix before continuing. `p0004` adds exact-revision Artifact
handles. Alembic advances the version only
after the revision's postconditions pass. Unknown objects, layouts, or partial transitions block execution instead of
being optimistically stamped.

MySQL schema steps are registered in frozen layout fragments selected by the `mysql_layouts` list in `manifest.json`.
The fragments together must cover exactly the Alembic chain, without duplicate declarations. New revisions append
immutable fragments and declare their files in `revision_resources`; they do not edit previously released fragments.
Optional checkpoints compare the accumulated steps with independently
frozen complete layouts. Reflection, next-revision prefix recovery, and version-table validation use that same registered
chain; adding a revision does not require changing a second version list in the recognizer. These schema registrations
do not replace domain conversions, compatibility checks, or full Server readiness.

New MySQL execution wrappers are also registered in `manifest.json`, using a `mysql_wrappers` object that maps a
revision to its frozen Python resource. List that resource in the revision's `revision_resources` dependencies.
The wrapper declares the same `revision` and `down_revision` as the common chain and calls
`context.config.attributes["execute_revision"](revision)`. Historical execution wrappers cannot be overridden.
The executor validates complete, linear wrapper coverage before opening a maintenance target; missing or divergent
execution history is an invalid bundle rather than a failure discovered after earlier revisions have committed.
Wrapper bytes participate in both the reviewed bundle and the revision's execution checksum.

The reviewed plan binds the registration through the complete bundle checksum. Active maintenance requires the same
bundle for retry. Released revision resources and their recorded checksums remain immutable.
Parameter-free DDL uses statement-scoped driver execution options so CHECK remainder operators and percent-containing
SQL literals reach the backend unchanged.

Repositories run after schema checks. Both full Server source chains register exact per-statement schema transitions and recovery prefixes through `mysql_state_layouts`. Domain steps attach to the shared revision and use its connection, lock, and recovery point; verification precedes version advancement. Read-only live checks are separate from migration-copy validation. Vector configurations still require separate registration.

During `v1_5_0_002`, an interrupted MySQL-compatible upgrade can resume a registered CREATE-table prefix before the
final `p0005` evidence marker is inserted. Full evidence validation starts once that marker exists; a completed
database with missing or incompatible evidence storage still fails admission.

Online readiness reads Atomic Memory authority and projections from the same snapshot without locking business head rows. Offline projection repair retains its locked state comparison and write-side concurrency protection.

The 1.4.0 bridge is assembled from immutable shared resources and its `server_sources/1.4.0` overlay. Source
selection uses the complete unversioned inventory or the original lineage in the main maintenance evidence; it
neither adds another version table nor rewrites a completed backup's source revision. Repeated maintenance and
later registered upgrades retain the same lineage. The canonical target remains the ordinary runtime admission
contract. Historical admission establishes one of these checkpoints from declared structure and data transformations;
it does not require a new source directory for every application release.

Future storage changes append immutable revisions to the same chain. A feature PR that only adds a table, column or
index declares the operation and its backend postcondition. Renames, type conversions, splits and data-format changes
also provide explicit conversion and validation logic. A revision depends on its preceding revision; domain steps
remain attached to that revision. Keep transformations resumable and validate their result before advancing the
version. Ordinary changes without persistent state changes need no migration. Tests must cover an upgraded historical
database as well as the current managed head, including repeated execution and backend-specific interruption recovery.
Appending a revision extends the same user-facing upgrade path; historical admission is not repeated on managed stores.

One version table offers no generic run-ID resume. After interruption, inspect actual schema/data through read-only
commands. Ambiguous state returns `recovery_required`; never blindly stamp or replace the original recovery point with a
partial-state backup. External summaries record execution and backup information before DDL. A retry preserves the
original maintenance window and recovery point. Manual/skip policies can be explicitly reconfirmed when recovery
conditions allow, but they do not bypass structural verification or replace the required progress evidence.

Restoration is separate, explicit, and performed with writes stopped. Restore the database, required files, and matching
program before verification. Application rollback is not database rollback. Manual mode does not claim verified recovery;
skip cannot promise recovery of original data.

## Legacy Scope search startup recovery

The existing Scope discovery startup migration inspects the actual search-column nullability in MySQL-compatible
storage. If an earlier startup stopped after adding nullable columns or backfilling them, the next startup fills any
remaining missing values from the original text and completes `NOT NULL` constraints. Columns already marked
`NOT NULL` do not receive another `MODIFY COLUMN`. Original Scope titles, summaries, external references, and binding
identifiers are preserved. This compatibility repair remains for unmanaged profiles. Managed Server storage uses the
registered migration chain and read-only startup admission; its startup never invokes this repair to upgrade the schema.

### Prepare diagnostic storage

Revision `v1_6_0` adds only `pc_context_prepare_diagnostics` and its Scope/time/status indexes. It does not change existing
records or backfill past prepare calls. The table has no Scope deletion foreign key or cascade. Existing managed
installations must migrate before startup. Capture is always on for the Server; recovery uses the existing
verified-backup workflow and never automatically drops diagnostic records.
