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
individually requires many round trips. Operators should be able to enable search on existing structured Profiles
without republishing business Schemas or calling a model. The size of another company sharing the Schema should
have no bearing on whether the query succeeds.

# Guide-level explanation

An application selects a company subtree and filters customers by two analysis labels and an externally supplied
integer budget, `budget_yuan`. Once the operator enables these fields for a specific Schema revision and subject role,
the application can combine supported conditions freely. Applications without subtree enumeration authority can
use `exact` with authorized `scope_ids`.

```json
{
  "selection": {"mode": "subtree", "root_scope_id": "scp_company"},
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {"family": "profile-schema", "artifact_id": "schema_sales", "revision": 2}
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
        "artifact": {"family": "profile-schema", "artifact_id": "schema_sales", "revision": 2}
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
    Q["Authorized Scope selection + typed filters"] --> I["Batch reads by Scope ID + current-state checks"]
    J --> I
    I --> R["Subject key + exact Profile revision + matched labels"]
    R --> B["Application resolves the business number"]
    R --> E["Read that revision and inspect label evidence"]
```

# Reference-level explanation

## 1. Enable search by Schema and subject role

An administrator with access to the target Schema specifies its exact address and digest, the subject role,
and the fields allowed for filtering in deployment configuration. This example supports both a budget-only
query and the three conditions together in the guide.

```json
{
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {"family": "profile-schema", "artifact_id": "schema_sales", "revision": 2}
    },
    "digest": "sha256:<schema-digest>"
  },
  "subject_role": "customer",
  "fields": ["purchase_intent", "energy_preference", "budget_yuan"]
}
```

Each exact Schema and role pair shares one complete current projection and readiness record. On first activation,
validate and project all eligible v2 Profiles as described in section 4, including fields not yet open for filtering.
Text-only v1 Profiles have no structured values. Search never generates labels for them.

The service checks the field list against the Schema. Opening a supported, already projected field for filtering
only changes that list. No query combination registration, index installation, projection rebuild, or subject policy
change is required. Business Schemas contain no `query_indexes`. Search configuration grants no data access.
Revocation stops affected queries and invalidates their cursors before removing unused projections. These
operations preserve business revisions, evidence, and Source cursors.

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

The request pins an exact Schema address and digest and a subject role. Use stable field keys instead of translated
names. Combine one to eight predicates on enabled fields in `where.all`. All must match.

- Enum, boolean, integer, and bounded string fields support `eq`. Match enums by stable key.
- An `integer` is a signed 64-bit value and also supports `gte` and `lte`. Reject overflow, string-to-number coercion,
  and booleans passed as integers.
- A `string` requires a Schema-declared UTF-8 byte limit, `max_bytes`. Reject oversized query values. All backends
  compare exact bytes, preserving case, trailing spaces, and Unicode byte differences. A collation named `_bin`
  alone cannot establish these semantics.

Profiles may contain `number` fields or strings without a declared limit. The initial API excludes these from
filtering along with multiple values, OR/NOT, substrings, synonyms, semantic similarity, and arbitrary ordering.
Ordinary Artifact Tag retrieval retains its existing semantics.

At one `evaluated_at` per page, evaluate every condition on the same subject, exact Schema, and current Profile revision.
Each matching field must be `asserted`, non-null, and unexpired. Unknown, conflicted, withdrawn, missing, or expired
fields never match. Absence cannot establish a negative assessment.

`analysis_state.status` describes the paragraph. Each analysis field computes its own effective state. Only `current`
matches. Both `needs_refresh` and `not_generated` are excluded. Newly assessed fields in a joint generation share all
external inputs admitted to that assessment. An absent citation cannot establish independence. Reassignment, withdrawal, or
expiry of an external field invalidates only dependent results. A new receipt for the same value counts as reassignment.
Exact replay has no effect. An unchanged, independently valid carried label can match even if the paragraph is stale.
Manually edited results depend on all external fields.
Search uses each label's recorded status and dependency expiry from the published revision. External fields use their own state and
expiry. Mixed filters apply the appropriate rule per field. Evaluate expiry at read time. Carry and restore never renew it.

## 3. Bounded queries by Scope

Resolve and authorize the selection on each page, then batch-read current projections by the `scope_id` primary key.
All supported filter combinations share the same accounting and order. Validate these proposed defaults on real workloads.

| Limit | Proposed default | What counts |
| --- | --- | --- |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_SCOPES` | 1,000 | Unique IDs in `exact` or all Scopes in `subtree`, including the root and nodes without Profiles |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_CANDIDATES` | 5,000 | Charge one candidate per ID before each batch lookup, including misses, lookahead and retries. Charge before value, state, expiry and per-item access checks |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_PAGE_SIZE` | 100 | Subjects returned, with a request default of 50 |

Check the list length first for `exact`. For `subtree`, expand level by level using the `(parent_scope_id, scope_id)`
index and stop at the 1,001st Scope. Either selection exceeding the limit returns HTTP 422 without partial results
or a cursor. A smaller result page cannot bypass the expansion limit.

For example, headquarters has two regions, East and South, with 1,500 customers each. The headquarters subtree
and both regional subtrees exceed the default limit. An application with an authorized customer ID mapping can split
each region's customer Scopes into batches of 1,000 and 500 and query each batch with `exact`. Alternatively, query
individual store subtrees within the limit. Include any organizational nodes that also hold target Profiles.
Page each batch independently and combine results by Scope ID. Separate batches have no common snapshot guarantee.

### Reads and optional indexes

Process only selected IDs in ascending Scope ID order. Even if another company sharing the Schema has 5,000 customers
with lower budgets, selecting one customer with a budget of 220,000 yuan costs one candidate. Never scan globally
by budget and discard other companies or decode historical Profile BLOBs.

Managed migrations may install a few composite indexes, such as a generated-column index on
`(scope_id, purchase_intent, energy_preference, budget_yuan)`, to reject mismatches before fetching the complete JSON.
Bind query parameters. Business text cannot generate SQL. Two conditions govern optional index use.

1. Before activation, check stable keys, JSON paths, types, the full legal domain, and comparison rules against the
   exact Schema. Check every enum key, the entire integer range, and string `max_bytes`. Sampling stored values is
   insufficient. If the Schema allows 128 bytes and the index allows 64, exclude that index for this Schema. A later valid
   65-byte value can still be written and queried by primary key. Generated columns must safely return null for
   inapplicable types or values without truncation, coercion, or write failures for other Schemas.
2. Real execution plans must demonstrate bounded lookups confined to selected Scopes with the same candidate charges,
   authorization, validity checks, and result order as primary-key reads. Use the index only if measurements show
   lower read cost. Keep using the primary key when an index is absent or compatibility is unproven.

### Pagination and failures

Resume strictly after the last returned Scope ID. If the budget cannot establish this page and another match or the
end, fail without partial results or a cursor. SQL LIMIT after filtering cannot replace the candidate budget.
Exclude unbounded sorting, total counts, and unmetered residual filtering. Measure MVCC versions and physical reads
separately. Backend timeouts fail explicitly.

Use one consistent database snapshot per page for projection, head, binding, hierarchy, and governance checks,
or bounded identity rechecks and retries. Ordinary concurrent publication is valid. An identity mismatch within
a consistent view stops search. Check current access again before release. Omit raw evidence, complete Profiles,
and exact totals.

The signed cursor binds the principal/authorization context, normalized filters and selection, expanded set digest,
exact Schema, subject role, last returned Scope ID, projection generation, and expiry. Send `cursor` with the original
query and recheck access and membership on each page. Normal Profile publication and optional index changes leave
cursors valid. Each page reevaluates expiry. If a Scope behind the cursor starts matching, restart the query to see it.
Implementation updates `openapi/powercontext.yaml` and regenerates the HTTP/SDK contracts.

| Condition | Result |
| --- | --- |
| Required authority revoked | HTTP 403. Inaccessible evidence is not echoed in the error |
| Field not enabled or invalid predicate, type, or operator | HTTP 422 `unsupported_filter`. No scan or model fallback |
| Scope or candidate work budget exceeded | HTTP 422 `query_budget_exceeded`. No partial results |
| Search disabled for this Schema and role | HTTP 422 `query_not_indexed` |
| Projection building, incomplete, inconsistent, or the required primary or parent index unavailable | HTTP 503 `profile_query_not_ready`. Never an empty match list |
| Changed query, selection set, or projection generation, expired or invalid cursor | HTTP 409 `profile_query_cursor_invalid`. Revoked access remains HTTP 403 |

## 4. Current projection, publication, and recovery

The complete immutable Profile remains in `pc_artifacts`. `pc_profile_query_current` stores at most one row per
search-enabled subject Scope. `pc_profile_query_state` records readiness by exact Schema and subject role within each deployment.

| Column or logical field | Meaning |
| --- | --- |
| `scope_id` | Primary key. Joins the actual Scope and its current Profile head |
| `profile_revision`, `profile_digest` | Exact published snapshot represented by this row |
| `schema_scope_id`, `schema_artifact_id`, `schema_revision`, `schema_digest` | Exact definition identity. Equal field names in different Schemas are not equivalent |
| `subject_key`, `subject_role` | Explicit subject binding used to interpret the snapshot |
| `labels_by_key` | JSON object by stable field key. Each analysis label includes `analysis_status` and `analysis_valid_until` for its own analysis state and earliest finite external dependency expiry |
| `projection_version`, `build_generation` | Projection format and rebuild identity |

Each `labels_by_key` member contains `value_type`, typed `value`, `state`, writer class, observation time, and validity.
For example, `labels_by_key.purchase_intent.value` belongs only to `purchase_intent`. Values are copied from the
validated snapshot, not extracted again from prose. Time comparisons use normalized UTC integer microseconds.
Nullable expiry means no declared expiry, not an unknown parsing result. Evidence bodies, prose, and transcript text
are not duplicated into this row. Profile revision plus label key resolves evidence from authoritative storage.

Only a current published v2 Profile matching the active subject and Schema and passing governance checks has a
searchable projection. Exclude v1, deleted Profiles, pending Candidates, and historical revisions. A policy version
counter increment alone leaves the projection valid.

Rebinding removes a mismatched projection immediately. Neither Schema can find the subject until a matching
revision is published. For example, after adding a financing preference, the external system can withdraw a budget
and publish under the new Schema even before another call. If search is enabled for this revision, an independently
valid energy preference matches immediately. The withdrawn budget, stale analysis depending on it, and the
financing preference marked `unknown` and `not_generated` cannot match. This requires no model call.

Within enabled selections, normal generation, Candidate and Dream approval, manual writes, restore, external input,
rebinding, deletion, and governance changes update or remove the projection in the same transaction as head or
eligibility changes. Write failures roll back the transaction including external receipts. Replay advances no state.
Restoring v1 removes the projection. A restored v2 retains historical times and must pass binding checks again.
Derived data cannot prevent authorized cleanup.

`pc_profile_query_state` records the projection format, rebuild generation, status (`building`, `ready`, or `failed`),
and restart checkpoint. Use a maintenance window when enabling search without a complete projection, changing the
projection format, or repairing data.

1. Pause affected writes and queries across all processes with a durable maintenance fence. Mark the new generation
   `building`.
2. Read eligible current snapshots in bounded Scope ID batches and build rows deterministically. After interruption,
   resume idempotently from the checkpoint.
3. Verify complete coverage and row identities. Mark the generation `ready` and resume service only after checking
   for missing, extra, and mismatched rows. Failure keeps queries unavailable. Requests never start a rebuild.

Validate the format and completed coverage on startup. Stop affected queries on inconsistencies. Never scan the
entire collection per request. A projection rebuild invalidates old cursors. Reusing, replacing, or removing a
compatible optional index preserves the projection generation and requires no projection backfill. Native database recovery
restores matching complete projections and readiness or waits for a rebuild. Portable imports preserve authoritative
identities and rebuild from snapshots using target bindings, ignoring imported index rows. Rebuilds make no model
calls, create no Profile revisions, and advance no Source cursors.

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

The test index starts with `account_id`. It did not verify bounded subtree expansion, batched primary-key reads,
optional indexes starting with `scope_id`, or candidate isolation with a shared Schema.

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
7. Check the allowed fields, predicates, and parameter types. Reject numeric overflow, coercion, and string
    truncation. Verify case, trailing spaces, and Unicode byte differences. Unsupported filters fail explicitly
    without a BLOB scan, model call, or successful empty list.
8. Verify bounded parent index traversal and primary-key batch reads on each real backend. For optional composite
    indexes, compare results, ordering, candidate charges, and execution plans on identical requests. Measure
    physical reads, writes, projection and index size, and latency for ordinary and low-selectivity conditions
    including expiry and authorization filtering.
9. Test `exact` and `subtree` at 1,000 and 1,001 Scopes. Exceeding the limit returns 422 even for a one-item page.
    Split oversized headquarters and regional queries into authorized customer ID batches. Set a lower candidate
    limit separately to verify charges for lookahead and retries.
10. Exercise concurrent publication, interrupted rebuilds, cross-process writer isolation, missing rows, and
    mismatched revisions. Reject incomplete projections until recovery. Restore or rebuild from exact current heads
    without model calls, Profile revisions, or Source cursor changes. Rebuilding invalidates old cursors.
11. Alter the query, Schema, role, selection set, or principal. Move subtree members or revoke authority between
    pages. Fail or reauthorize as specified. Ordinary publication leaves cursors valid. Reevaluate expiry per page.
12. With 5,000 customers in another company ahead in global budget order, a single customer lookup costs one
    candidate. Enable another projected field and freely combine filters without registering combinations or
    rebuilding. Replace a compatible optional index and resume with the existing cursor.
13. The Schema permits 128-byte strings. Stored values all fit 64 bytes. Reject activation of an index limited to
    64 bytes. Write a valid 65-byte value, find it by primary key, and verify other companies sharing the Schema
    can still query.
14. With a stale paragraph and one analysis label depending on an expired fact, independently valid carried labels
    and valid external fields remain separately searchable. Newly assessed labels that admitted that fact in the
    same generation cannot match even without a citation.
15. Increment only the policy version counter and verify the projection remains searchable. Rebind to a Schema
    adding a financing preference. Verify removal of the old projection, then withdraw the budget. The independent
    energy preference still matches on the new revision. The budget, old conclusions depending on it, and the
    unassessed financing preference cannot match.

# Drawbacks

Transactional projections increase storage and write costs. Affected queries are unavailable during projection
rebuilds. Applications must split and combine oversized selections. Live pages and separate batches have no
consistent snapshot guarantee.

# Rationale and alternatives

Derived rows per label would also preserve one authoritative Profile and could reduce generated-column installations
for new fields. Publication could update many rows. Multiple predicates would require intersections by subject and
revision, deduplication, and bounded intermediate candidates. Use one row per subject. Primary-key reads cover every supported
combination within the selection limit. Composite indexes serve only to reduce actual read cost. Preassigning disjoint
organizational roots would prevent both headquarters and a region within it from serving as query roots and would
require membership maintenance on department moves. Ordinary Artifact Tags lack types and per-field
validity. Decoding all Profile BLOBs cannot bound collection work.

# Prior art

[Profile Artifacts](1485_profile_artifact.md) define Scope-owned Profiles.
[Artifact Tags](1467_artifact_tags.md) support discovery. Both retain their existing lifecycles.

# Unresolved questions

Before release, measure limits, primary-key batch read costs on each backend, and which optional composite
indexes merit maintenance on representative workloads.

# Future possibilities

Single requests across large organizational hierarchies, online rebuilds, snapshot exports, additional predicates,
and native Search Index can be evaluated independently.
