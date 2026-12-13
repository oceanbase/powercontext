---
title: "RFC 3257: Search subjects by structured Profile attributes"
description: "Filter authorized subjects by current labels and return exact Profile revisions. Enable indexes independently without regenerating Profiles."
---

- Proposal Name: `structured_profile_search`
- Start Date: 2026-12-14
- RFC PR: [oceanbase/powercontext#3257](https://github.com/oceanbase/powercontext/pull/3257)
- Tracking Issue: [oceanbase/powercontext#3101](https://github.com/oceanbase/powercontext/issues/3101)

# Summary

The proposed `POST /v1/profile/search` finds subjects by current label values within authorized Scopes.
This design uses the structured Profile values, evidence, and freshness rules proposed in [RFC #3102](https://github.com/oceanbase/powercontext/pull/3102).
This proposal independently defines retrieval, indexing, and operations. Generation, external input, review,
and reading remain available without search.

# Motivation

An application wants customers with high purchase intent, a preference for gasoline vehicles, and a budget of
at least 200,000 yuan. Downloading historical Profiles mixes in obsolete conclusions. Reading current Profiles
individually requires many round trips. Operators should be able to enable search on existing Profiles without
republishing business Schemas or calling a model. The size of another company sharing the definitions should
have no bearing on whether a small selection can be queried.

# Guide-level explanation

Once the operator enables a query shape for the exact Schema and subject role, an administrator can search a
company subtree. Applications without subtree enumeration authority can use `exact` with authorized `scope_ids`.

```json
{
  "selection": {"mode": "subtree", "root_scope_id": "scp_company"},
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {"family": "profile-schema", "artifact_id": "customer", "revision": 2}
    },
    "digest": "sha256:<schema-digest>"
  },
  "subject_role": "customer",
  "where": {"all": [
    {"key": "purchase_intent", "op": "eq", "value": "high"},
    {"key": "energy_preference", "op": "eq", "value": "gasoline"},
    {"key": "budget_yuan", "op": "gte", "value": 200000}
  ]},
  "limit": 50
}
```

Each matching subject Scope contributes one item.

```json
{
  "items": [{
    "scope_id": "scp_customer_001",
    "subject": {"key": "customer-001", "role": "customer"},
    "profile": {
      "address": {
        "scope_id": "scp_customer_001",
        "artifact": {"family": "profile", "artifact_id": "profile", "revision": 8}
      },
      "digest": "sha256:<profile-digest>"
    },
    "label_schema": {
      "address": {
        "scope_id": "scp_config",
        "artifact": {"family": "profile-schema", "artifact_id": "customer", "revision": 2}
      },
      "digest": "sha256:<schema-digest>"
    },
    "matched_labels": [
      {"key": "purchase_intent", "value": "high"},
      {"key": "energy_preference", "value": "gasoline"},
      {"key": "budget_yuan", "value": 220000}
    ]
  }],
  "evaluated_at": "2026-12-08T00:00:00Z",
  "next_cursor": null
}
```

`subject.key` comes from the explicit policy binding. If it is a customer ID, the application resolves the phone
number through its existing business mapping. If the application deliberately uses a phone number as that key, it is
returned under the same authorization. Search never guesses a number from generated prose or speaker direction.
Clicking a matched label reads the returned exact Profile revision and follows that label's evidence. A later head
change must not silently substitute different evidence for the displayed result.

```mermaid
flowchart LR
    P["One immutable Profile revision: prose + labels + evidence"] --> T["Head and current query projection commit together"]
    T --> J["One JSON query row per subject with stable label keys"]
    Q["Authorized Scope selection + typed filters"] --> I["Installed indexes + current-state checks"]
    J --> I
    I --> R["Subject key + exact Profile revision + matched labels"]
    R --> B["Application resolves the business number"]
    R --> E["Read that revision and inspect label evidence"]
```

# Reference-level explanation

## 1. Enable search independently in a deployment

Managed migrations install a versioned physical index manifest specifying backend and version, index ID and version,
keys, JSON paths, scalar types and bounds, comparison rules, equality prefix, optional integer range column, and order.
Queries use bound values. Business text cannot generate SQL. Through deployment configuration an operator with
administrative authority associates an exact Schema address and digest, subject role, and allowed query shapes with
installed plans. This example enables the Scope primary-key plan for the same fields.

```json
{
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {"family": "profile-schema", "artifact_id": "customer", "revision": 2}
    },
    "digest": "sha256:<schema-digest>"
  },
  "subject_role": "customer",
  "fields": ["purchase_intent", "energy_preference", "budget_yuan"],
  "plan": {"id": "scope-primary", "version": 1}
}
```

Business Schemas contain no `query_indexes`. A plan binding grants no data access.
The administrator must be able to read the target Schema. The service checks its exact revision, digest, field
definitions, types, bounds, and actual backend capabilities. Before activation, validate and project every eligible
current revision in affected batches. Any incompatible value prevents readiness for that binding. Never skip a bad
row, truncate, or coerce. Reuse installed plans without DDL, subject policy changes, Profile republication, or model calls.

Each page checks the binding, plan version, and ready generation. If a new value satisfies the business Schema but
exceeds a plan's limits, mark the affected plan unavailable in the publication transaction, allowing the valid write
and preventing further results from that plan. Revocation disables queries and invalidates old cursors before derived
data cleanup. Retain projections needed by other plans. These operations preserve business revisions, evidence, and
Source cursors.

## 2. Authorization and matching

The initial API accepts existing `ScopeSelection` forms `exact` and `subtree`. Deployment-wide `all` is not supported.
`exact` requires `scope.read` for every requested Scope. `subtree` retains the existing `server.observe` requirement
for enumeration. Reading the parent alone does not satisfy it. Under both selection modes, each returned subject
requires current `scope.read` as well as Profile Artifact read and governance checks. Sharing one Artifact alone does
not grant Scope-wide query authority. Reading the pinned Schema requires its own permission. Permission to search or read a
Profile does not grant access to its underlying evidence. Evidence navigation rechecks Source access.

The service expands the actual hierarchy using indexed parent relationships and a bounded number of Scope IDs. A
business `account_id`, a matching title, or a shared Schema is not an authorization boundary. A subject Scope outside
the subtree is excluded even if the application considers it part of that company. The application must explicitly
establish the hierarchy or supply its business-mapped Scope IDs. A parent relationship grants no inherited reads.

Resolve the selection once per page under the current authorization context. Unauthorized explicit Scopes cause an
authorization failure. Inaccessible subtree candidates are excluded before results are released. Do not expose their
IDs, values, counts, or ordering positions in response metadata. Authorization changes and hierarchy changes are
rechecked on subsequent pages. The implementation must exercise the actual access-provider path, not merely filter
on a caller-supplied company ID.

### Predicates, validity, and return identity

The request pins one exact Schema address and digest and one subject role. Predicates use stable field keys, never
translated names. `where.all` is a nonempty conjunction. Initial indexed operators are `eq` for enum, boolean,
integer, and bounded string fields, plus `gte`/`lte` for an integer range. Integers in this query contract are signed
64-bit values. A Schema field used by an installed index is checked against that range at activation and publication. No
string-to-number coercion, boolean-as-integer coercion, silent truncation, or overflow-to-zero is allowed. Bounded
strings use declared UTF-8 byte-length bounds and byte-exact comparison, including case and trailing spaces, without
implicit Unicode normalization. Comparison must agree across supported backends. A collation named `_bin` alone is
not proof of these semantics. Physical definitions must preserve bytes, for example with a validated binary scalar
projection. Reject oversized query values. For writes outside plan limits, apply section 1 and return null safely
from generated columns without truncating or blocking legitimate business writes.
General `number` fields remain valid Profile content but are not indexed by this first query contract. Decimal
precision, multi-valued fields, OR/NOT, substring matching, synonyms, semantic similarity, and arbitrary sorting are
not included. Ordinary Artifact Tag retrieval retains its separate existing semantics.

At one `evaluated_at` per page, evaluate every condition on the same subject, exact Schema, and current Profile revision.
Each matching field must be `asserted`, non-null, and unexpired. Unknown, conflicted, withdrawn, missing, or expired
fields never match. Absence cannot establish a negative assessment.

`analysis_state.status` describes the paragraph. Each analysis field computes its own effective state. Only `current`
matches. Both `needs_refresh` and `not_generated` are excluded. Newly assessed fields in a joint generation share all
external inputs admitted to that assessment. An absent citation cannot establish independence. Changed or expired
inputs invalidate dependent fields. An unchanged, independently valid carried label can match even if the paragraph
is stale. An update only affects results that depend on the field. Manually edited results depend on all external fields.
Search uses each label's recorded status and dependency expiry from the published revision. External fields use their own state and
expiry. Mixed filters apply the appropriate rule per field. Evaluate expiry at read time. Carry and restore never renew it.

## 3. Two bounded execution plans

Proposed defaults require measurement. `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_SCOPES` caps expansion at
1,000 Scopes per page, `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_CANDIDATES` caps inspection at 5,000 candidates
per page, and `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_PAGE_SIZE` caps results at 100 with a request default of 50.
Accept at most eight predicates.

**Prefer Scope lookups for small selections.** Use the admitted primary-key plan for `exact` and for `subtree`
within the expansion limit. Walk the `(parent_scope_id, scope_id)` index and stop at the 1,001st entry.
Batch point reads by `scope_id` primary key, charging one candidate per requested ID before filtering current projections.
Sort and resume by Scope ID within this bounded set. Never scan the table or decode historical Profile BLOBs.
Suppose the requested customer has a budget of 220,000 and another company sharing the Schema has 5,000 customers
with budgets between 200,000 and 220,000. Selecting that customer alone costs one candidate even if global budget
order would put them in position 5,001.

**Constrain broad searches to the business selection first.** Split oversized `exact` requests explicitly. An oversized
`subtree` can use a range plan only if its root exactly matches an installed business partition with complete coverage.
Derive `partition_root_scope_id` from the actual server-verified subtree. All range plans share disjoint roots registered in deployment bindings. Each subject belongs to at most
one partition. Hierarchy changes update membership transactionally or invalidate affected plans in
the same transaction pending rebuild. The partition generation identifies the exact member set. Caller-supplied
company IDs cannot define membership. Partitions confer no access rights.

The composite index starts with partition root, exact Schema, and role, then equality predicates, optional integer
range, and Scope ID. Generated columns safely return null for unrelated types or unbound plans. Fixed array
positions, nonleading columns, and arbitrary JSON expressions cannot establish plan support. Charge each index
batch before state, expiry, and access checks. Never scan globally and discard unrelated organizations by Scope.
Reject shapes without a matching plan. Requests exceeding expansion limits without an applicable partition need batching.

Range plans resume in full index order. Both plans use the last returned item's complete ordering tuple with Scope ID
as the unique tie-breaker. Charge lookahead against the candidate budget. If the budget cannot establish a full page
and another match or the end, fail without partial results or a cursor. SQL LIMIT after residual filtering does not
bound candidate work. Acceptance must exclude unbounded sorting, total counts, and unbounded residual work before
the limit. Measure MVCC versions and physical reads separately. Backend timeouts fail explicitly.

Use one consistent database snapshot per page for projection, head, binding, hierarchy, and governance checks,
or bounded identity rechecks and retries. Ordinary concurrent publication is valid. An identity mismatch within
a consistent view stops search. Check current access again before release. Omit raw evidence, complete Profiles,
and exact totals.

The signed cursor binds the principal/authorization context, normalized filters and selection, resolved selection
digest, exact Schema, subject role, chosen index/order, projection generation, and expiry. Subsequent requests must
supply the same query and pass fresh authorization. An altered query, changed hierarchy/selection, index rebuild,
configuration mismatch, or expired cursor fails rather than silently starting again. Normal Profile publication does
not invalidate every cursor. With live keyset pagination, concurrent value/head changes can move subjects across
page boundaries, causing omissions or repeats across pages. Clients can deduplicate by Scope or restart. This API
does not promise snapshot exports. Every page evaluates expiry at its own current time.

Send `cursor` with the original query on subsequent pages. The selection digest uses the expanded set for small
selections or partition root and membership generation for large ones. Implementation updates
`openapi/powercontext.yaml` and regenerates the HTTP/SDK contracts.

| Condition | Result |
| --- | --- |
| Required authority revoked | HTTP 403. Inaccessible evidence is not echoed in the error |
| Invalid predicate/type/operator or no installed query shape | HTTP 422 `unsupported_filter` or `query_not_indexed`. No scan/model fallback |
| Scope or candidate work budget exceeded | HTTP 422 `query_budget_exceeded`. No successful partial result |
| Projection building, incomplete, inconsistent, or backend index unavailable | HTTP 503 `profile_query_not_ready`. Never an empty match list |
| Changed query/selection/configuration, expired or invalid cursor | HTTP 409 `profile_query_cursor_invalid`. Revoked access remains HTTP 403 |

## 4. Current projection, publication, and recovery

The complete immutable Profile remains in `pc_artifacts`. `pc_profile_query_current` stores at most one row per
search-enabled subject Scope. `pc_profile_query_state` records readiness per deployment and binding.

| Column or logical field | Meaning |
| --- | --- |
| `scope_id` | Primary key. Joins the actual Scope and its current Profile head |
| `profile_revision`, `profile_digest` | Exact published snapshot represented by this row |
| `schema_scope_id`, `schema_artifact_id`, `schema_revision`, `schema_digest` | Exact definition identity. Equal field names in different Schemas are not equivalent |
| `policy_version`, `subject_key`, `subject_role` | Explicit subject binding used to interpret the snapshot |
| `query_index_refs`, `partition_root_scope_id` | Deployment-resolved plan identities and optional business partition root |
| `labels_by_key` | JSON object by stable field key. Each analysis label includes `analysis_status` and `analysis_valid_until` for its own analysis state and earliest finite external dependency expiry |
| `projection_version`, `build_generation` | Projection format and rebuild identity |

Each `labels_by_key` member contains `value_type`, typed `value`, `state`, writer class, observation time, and validity.
For example, `labels_by_key.purchase_intent.value` belongs only to `purchase_intent`. Values are copied from the
validated snapshot, not extracted again from prose. Time comparisons use normalized UTC integer microseconds.
Nullable expiry means no declared expiry, not an unknown parsing result. Evidence bodies, prose, and transcript text
are not duplicated into this row. Profile revision plus label key resolves evidence from authoritative storage.

Only an eligible current v2 head with a matching active subject/Schema binding is searchable. A v1 head, deleted or
ineligible head, or head whose binding has changed has no eligible query row. Pending Candidates are not current
results. Historical revisions remain readable through exact-revision APIs but are never mixed into current search.

Within enabled selections, normal generation, Candidate and Dream approval, manual writes, restore, external input,
rebinding, deletion, and governance changes update or remove the projection in the same transaction as head or
eligibility changes. Write failures roll back the transaction including external receipts. Replay advances no state.
Restoring v1 removes the projection. A restored v2 retains historical times and must pass binding checks again.
Derived data cannot prevent authorized cleanup.

`pc_profile_query_state` stores the projection format, index-manifest digest, rebuild generation, status
(`building`, `ready`, or `failed`), and restart checkpoint. Use an explicit maintenance window to build or rebuild.
Pause affected writers and queries, mark the generation building, install/verify indexes, and walk current eligible
heads in bounded Scope-ID batches. Deterministically rebuild rows from saved snapshots, verify complete coverage and
matching identities, and mark ready before resuming. An exclusive persisted migration/maintenance fence must cover
all service processes and writers. An in-memory flag in one process is insufficient. Interrupted work remains
unavailable until an idempotent rebuild resumes or completes. Query requests do not initiate rebuilds.

The readiness record plus same-transaction publication prevents a partial backfill from looking like a complete
company result. Startup validates the manifest/format and completed coverage. Detected corruption or a mismatched
row fails closed and requires repair. No request-time full collection scan is used to prove coverage. Index upgrades,
restores, and manifest changes repeat this readiness procedure and invalidate old cursors. Whole-database native
recovery either restores a matching complete projection/state or marks it unavailable for rebuild. Portable imports
retain authoritative identities and rebuild the derived current view. They do not trust imported index rows.
Rebuilding indexes performs no model generation, creates no Profile revision, and moves no Source cursor.

Follow [database migrations](../docs/operate/database-migrations.md) to register both derived tables, the parent
lookup index, and installed generated columns and indexes in cumulative Server and MySQL `000` revisions. Synchronize
SQLite, OceanBase, and seekDB layouts, snapshots, fingerprints, and recovery registrations. Leave frozen history
intact. Portable imports revalidate bindings in the target deployment without inheriting source permissions or readiness.

## 5. OceanBase feasibility evidence and its limits

A disposable MySQL-mode OceanBase CE **4.3.5.4** database was exercised on 2026-12-08 with **10,010 synthetic rows**.
The experiment used a key-addressed JSON object and generated scalar columns. Its illustrative business table
used `account_id` as a fixture filter. The experiment did not exercise PowerContext migrations or authorization.
The experiment used these definitions.

```sql
intent_level VARCHAR(16) GENERATED ALWAYS AS (
  JSON_UNQUOTE(JSON_EXTRACT(tags, '$.intent_level.value'))
) VIRTUAL,
budget_yuan BIGINT GENERATED ALWAYS AS (
  CAST(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(tags, '$.budget_yuan.value')), 'null') AS SIGNED)
) VIRTUAL,
energy_preference VARCHAR(16) GENERATED ALWAYS AS (
  JSON_UNQUOTE(JSON_EXTRACT(tags, '$.energy_preference.value'))
) VIRTUAL,
KEY idx_profile_filter (
  account_id, analysis_status, intent_level, energy_preference, budget_yuan
)
```

These are tested table-definition fragments, not production-ready validation or a migration to copy verbatim.
The fixture's `intent_level` field plays the same role as the guide's `purchase_intent` example. Production generated
columns still require the strict type/range checks and Schema-qualified coverage defined above.

| Experiment | Observed result |
| --- | --- |
| Company A + current analysis + high intent + gasoline + budget at least 200,000, with asserted/unexpired intent | Exactly subjects S001 and S002. Unhinted EXPLAIN used `TABLE RANGE SCAN profile_lookup(idx_profile_filter)` |
| Change S001 intent from high to low | Only S002 remained |
| Mark S002 analysis `needs_refresh` | No match for that analysis-dependent query |
| Restore S002 current, then delete its projection row | No match after deletion |
| Use equivalent JSON expressions instead of generated-column predicates | Same result, but this execution used a company primary-key range plus JSON filtering instead of the composite index |
| Run two `CREATE SEARCH INDEX ... WITH PARSER standard` forms and an `INCLUDE_PATHS` form | SQL error 1064 on this 4.3.5.4 server. Native Search Index was not validated |
| Search an array's keys and values separately | Incorrectly matched `intent_level=low` plus another label's `value=high`. An object-correlated `JSON_CONTAINS` predicate correctly excluded it |
| Read a UTF-8 JSON Profile BLOB using a character cast and JSON extraction | Succeeded. A fixed-array-position generated-column index DDL also succeeded, but is not a stable-key query design or an accepted plan |

Only the intent field varied in the fixture's state/expiry cases, using a fixed evaluation time. Update/delete tests
were manual SQL, not automatic PowerContext propagation. This establishes database feasibility, not latency at
production scale, concurrency, all-field expiry correctness, live API behavior, or released feature availability.
The disposable database was removed after testing. Full publication-to-search acceptance remains required below.

OceanBase documents native Search Index in [the v4.6.0 release notes](https://github.com/oceanbase/oceanbase/releases/tag/v4.6.0_CE).
The [CREATE INDEX reference](https://docs.oceanbase.com/oceanbase-database/V4.6.0-create-index-mysql-compatible-mode)
distinguishes Search Index path options from full-text parser options. Newer native Search Index is a possible future
execution backend, not a prerequisite or an automatically enabled fallback. Its actual version, heap-table/layout
constraints, path/type matching, same-object semantics, migration, and execution plans must be separately validated.
The current Profile BLOB is UTF-8 JSON. A derived current projection supports stable label identity, current-head
selection, efficient indexes, authorization, and lifecycle correctness.

The test index starts with `account_id`. It did not verify actual Scope partitioning, batched primary-key reads,
or candidate isolation with a shared Schema.

## 6. Acceptance

Validate queries, upgrades, and recovery through HTTP, the SDK, the actual access provider, and real SQLite,
OceanBase, and supported seekDB versions. The following scenarios are implementation requirements.

1. Search a selected company for high intent, gasoline preference, and an integer budget range. Return only matching
    authorized subjects and exact revisions. The application resolves each returned subject key to its business number.
2. A label array contains `purchase_intent=low` and `satisfaction=high`. A search for high purchase intent excludes it.
    Reordering the array or translating display names does not change stable-key results.
3. Unknown, conflicted, withdrawn, expired, and missing values do not match. Apply state/expiry checks to every filter.
    Mixed external/analysis filters and external-only filters behave correctly while analysis is stale.
4. Schema names/keys coincide across companies but exact Schema identity, subject role, Scope selection, or access
    differs. Exclude cross-company results. Parent read alone cannot enumerate a subtree. Explicit selection and current
    per-Artifact/Source authorization are exercised through the configured access provider.
5. All publication paths update the query projection atomically. Inject a projection failure during normal approval
    and external input. Neither new head nor receipt becomes visible, and the previously published query result remains.
6. Change binding, restore v1/v2, delete, withdraw, expire, or revoke access. Queries cannot return an ineligible current
    value. A previously returned item still resolves its own exact authorized revision, never a replacement head.
7. Unsupported fields/combinations and an unavailable native Search Index fail explicitly, without a BLOB scan, model
    call, or successful empty list. Reject type coercion, numeric overflow, and string truncation. Verify case, trailing
    spaces, and Unicode byte differences. A compatible new Schema can reuse installed index plans without
    DDL or global maintenance. Unrelated Schema types cannot fail writes or match through lossy generated casts.
8. On each supported real backend, installed generated indexes and representative selective queries use the declared
    plan. Measure candidate reads, writes, projection/index size, and latency with ordinary and low-selectivity filters.
    Test authorization and expiry as residual conditions, not only DDL creation on a small fixture.
9. Scope expansion and candidate budgets fail explicitly at their boundaries. Page limits do not hide unbounded
    sorting/counting or uncounted residual filtering. Concurrent head changes do not produce false corruption errors.
    An interrupted rebuild or failed coverage validation keeps the query unavailable, never partially
    complete. Every writer process respects the maintenance fence.
10. Restart/recover/rebuild from exact current heads without a model, new Profile revisions, or Source cursor changes.
    Projection/index generation changes invalidate old cursors. A missing or mismatched current row is detected by
    coverage/integrity validation and cannot be represented as successful complete results.
11. Alter a cursor's filters, Schema, role, selection, or principal. Change the hierarchy or revoke authority between
    pages. Fail or reauthorize as specified. Ordinary Profile updates do not invalidate all cursors. Live page movement
    is documented and every page reevaluates expiry. No snapshot-export guarantee is implied.
12. With 5,000 earlier candidates in another company, a single-subject query charges one candidate. Verify
    partition-first execution, refusal without a suitable partition, hierarchy moves, and boundary lookahead
    and pagination under both plans.
13. Activate, revoke, and reactivate a plan on an existing Schema without changing Profile revisions or model call counts.
    Incompatible stored values prevent readiness. Later out-of-bounds values disable the affected plan. Restart after
    interruption cannot bypass coverage checks.
14. With a stale paragraph and one analysis label depending on an expired fact, independently valid carried labels
    and valid external fields remain separately searchable. Newly assessed labels that admitted that fact in the
    same generation cannot match even without a citation.

# Drawbacks

Transactional projections increase storage and write costs. Broad searches require membership maintenance.
Affected queries are unavailable during rebuild. Live pagination provides no consistent snapshot and low-selectivity
queries can exhaust the candidate budget.

# Rationale and alternatives

Derived rows per label would also preserve one authoritative Profile and could reduce generated-column installations
for new fields. Publication could update many rows. Multiple predicates would require intersections by subject and
revision, deduplication, and bounded intermediate candidates. Start with one row per subject to validate bounded
primary-key reads and a small set of explicit composite indexes. Ordinary Artifact Tags lack types and per-field
validity. Decoding all Profile BLOBs cannot bound collection work.

# Prior art

[Profile Artifacts](1485_profile_artifact.md) define Scope-owned Profiles.
[Artifact Tags](1467_artifact_tags.md) support discovery. Both retain their existing lifecycles.

# Unresolved questions

Before release measure budgets, partition maintenance cost, and supported backend plans on representative workloads.
Unvalidated plans remain disabled.

# Future possibilities

Online rebuild, snapshot export, additional predicates, and native Search Index can be evaluated independently.
