---
title: "Scope-owned Source sharing"
description: "Sources belong to their originating Scope; other Scopes consume references through explicit sharing or subscriptions, reusing Scope journals and processing."
---

- Proposal Name: `scope_owned_source_sharing`
- Start Date: 2026-12-11
- RFC PR: [oceanbase/powercontext#0000](https://github.com/oceanbase/powercontext/pull/0000)
- Tracking Issue: [oceanbase/powercontext#3099](https://github.com/oceanbase/powercontext/issues/3099)

# Summary

A Source always belongs to a Scope. An application uses existing writes to store the body as an ordinary Source in its originating Scope. Sharing registers a reference to that Source in a target Scope. The body, original identity, and responsibility for purging remain with the originating Scope. The target owns its reference, consumption perspective, evidence binding, journal position, processing cursor, and generated Artifacts.

One-time sharing specifies an original Source and target Scopes. For continuous sharing, a target subscribes to subsequent Sources from an originating Scope, distributed in that Scope's journal order. Both modes use one delivery function. Once registered in the target journal, ordinary Sources and references use existing processing together.

This phase implements explicit sharing, Scope subscriptions, reference reads, and lifecycle adaptations together. It adds one subscription table and extends pc_sources, without adding a global body resource, a separate stream identity, or a stream sequence head. This is a proposed design, not a released contract or evidence of runtime acceptance.

# Motivation

Call transcripts, group discussions, log batches, and Agent execution segments may need several consumers. The requirement is to reuse material without changing Source ownership. A Scope is both a material ownership boundary and a consumer processing boundary.

| Object | Identity and responsibility |
| --- | --- |
| Originating Scope | An ordinary Scope that owns original Sources and may generate its own results |
| Original Source | `(source_scope_id, source_type, source_id)`; its body is stored only in the originating Scope |
| Reference Source in a target Scope | Belongs to the target, with its own SourceRef and journal position; references one original Source without copying its body |
| Scope subscription | Rules and a distribution watermark for receiving subsequent eligible Sources from an originating Scope |

SourceRef remains the existing `(source_type, source_id, locator?)`. Cross-Scope addressing explicitly includes scope_id; neither SourceRef nor Source becomes a global object. Parent/child Scope relationships do not automatically share material.

# Guide-level explanation

## Scope roles and processing control

Origin and consumer are roles in a particular sharing relationship, not different Scope types. A Scope can own original Sources while receiving references from others. Relationships are many-to-many: a group G can have many personal subscribers, and a personal A can subscribe to multiple groups and projects. Group, session, and person are business meanings, not automatic sharing or processing rules.

Artifact capabilities are primarily assembled through global configuration. The existing per-Scope Profile policy does not establish a common switch for every family. This phase adds Scope-level processing_enabled, default true. A group or session used only to store and distribute material can set it false. This is an additional restriction, not a way to enable globally unavailable or family-disabled capabilities.

When false, writes, reads, direct sharing, and subscription reception/distribution remain available, but Source-driven Artifact processing is blocked. Automatic scheduling, startup backlog discovery, explicit generation/flush, and corresponding commit boundaries must all check it. Disabled processing is not successful consumption or cursor advancement. Manual Artifact writes and reads of existing Artifacts remain available.

Serialize disabling with processing admission and commits through the Scope version. Already committed results remain. If disabling precedes commit, in-flight generation must not publish results or advance progress; retain recoverable state. Model calls hold no locks, and requests already sent cannot be assumed canceled. Reenabling rediscovers backlog from existing cursors and dirty intents without fabricating references or resetting progress.

Persist processing_enabled in existing pc_scopes and extend Scope creation, update, and read contracts. Updates retain expected_version. When older requests omit the field, creation defaults to true and updates preserve its current value, so an old client's title edit cannot reenable processing. Recovery preserves the field. Sharing workers do not obey this processing switch. There is still only one new subscription table, without a separate processing-policy table.

## One-time sharing: write to the owning Scope, then share

1. Use existing Source creation or Content capture to write to the originating Scope; obtain and retain the SourceRef.
2. Call that Source's share operation with target Scopes and optional subject_id and purpose.
3. Validate the original's eligibility and freeze its evidence material. Commit each target's reference, evidence, journal entry, and dirty intent separately.
4. Return per-target `delivered`, `existing`, or `failed`; successful entries include the target SourceRef.
5. Each target processes according to its existing configuration. Adding a consumer only requires another share call, without uploading the body again.

No subscription is required. Writing the original and sharing are two operations; a successful write is not successful delivery. The caller retries incomplete direct sharing; no durable per-target task table is introduced. Existing HTTP Source creation assigns source_id on the server, so repeated creation POSTs are not event deduplication. Callers must retain the returned SourceRef or use an existing capture path that supports caller-stable identity under that path's contract.

## Phone call: the body belongs to a business Scope

Store transcript `content/call-17` in the existing business Scope `call-review`:

- Caller A: “Deliver the samples on Friday afternoon; that is when I can receive them.”
- Callee B: “Yes, I will arrange delivery for Friday afternoon.”

Share it with personal Scopes A and B. The body remains in call-review. A's reference supports understanding receipt arrangements, while B's supports the delivery commitment. call-review can also generate a call review. A separate Scope per call is unnecessary; caller/callee roles do not imply permanent identities.

If A succeeds and B temporarily fails, retain A and retry B. The body never becomes an unowned resource, and the targets do not obtain other material from the originating Scope.

## Four-person group: subscribe to new Sources in the group Scope

Group Scope `group-G` represents discussions among Zhou, Lin, Chen, and Ye. The application keeps writing ordinary Content Sources to group-G. Lin's and Chen's personal Scopes subscribe using `related` and their trusted subject IDs. group-G processes its own originals without subscribing to itself. Zhou and Ye have no personal subscription and receive no automatic reference.

| group-G journal position | Source | related_subject_ids | Lin | Chen |
| --- | --- | --- | --- | --- |
| 101 | M1: Lin fixes login; Chen tests | Lin, Chen | Deliver | Deliver |
| 102 | M2: Chen adds test results | Chen | Skip | Deliver |

After examining 102, both subscriptions have watermark 102. Lin's target journal receives only one reference, for M1. Its position need not be 101, and model processing need not have completed. Whether group-G and each personal Scope process material is independently determined by existing configuration.

`all` receives every subsequent eligible original Content Source in the originating Scope. `related` matches subject IDs exactly against fixed related_subject_ids metadata, without model inference. Logs and Agent traces can use all. Select an originating Scope with an appropriate business boundary; arbitrary queries and multiple substreams inside one Scope are outside this phase.

## Mixed consumption within one Scope

Suppose one of A's bindings has cursor 40 and selects window `(40, 43]`:

| A's journal position | Source | Body read location |
| --- | --- | --- |
| 41 | Ordinary work note: “I will be at the warehouse Friday afternoon” | A's pc_sources.payload |
| 42 | Reference to call-review/content/call-17 | Original pc_sources.payload in call-review |
| 43 | Ordinary supplement: “Ask a colleague to receive this delivery” | A's pc_sources.payload |

The read adapter returns uniform material, the target SourceRef, origin information, and consumption perspective. The existing family can combine explicit evidence about this delivery; proximity in a window must not turn unrelated material into a conversation. B's reference to the call does not grant access to A's notes or supplement.

When the family's progress-commit conditions are met, this binding advances from 40 to 43. A temporary failure before commit leaves it at 40 for existing recovery; an uncertain commit response requires checking durable state. Reading a body, successful delivery, and distribution-watermark advancement do not themselves advance processing cursors. Bindings and Scopes advance independently; batching, review, and no-conclusion handling follow existing family contracts.

## Flow comparison

```mermaid
flowchart LR
  subgraph BEFORE["Existing: processing within a Scope"]
    direction TB
    A["Write an ordinary Source to a Scope"] --> B["Body, evidence, Scope journal, dirty intent"]
    B --> C["Read a window according to configuration"] --> D["Family generation, review, cursor commit"]
  end
  subgraph AFTER["Sharing: Scope remains the boundary"]
    direction TB
    E["Existing: write an ordinary Source to its Scope"] --> F["Body remains in the originating Scope"]
    F --> G["New: explicit share or Scope subscription"]
    G --> H["Adapt: register target reference, evidence, journal, dirty intent"]
    H --> I["Adapt: read target-owned bodies and referenced originals together"]
    I --> J["Existing: independent generation, review, cursor commit"]
    F --> K["Existing: originating Scope processes under its own configuration"]
  end
  BEFORE ~~~ AFTER
```

# Reference-level explanation

## Existing capabilities and required adaptations

| Category | Capability and inspected basis | Boundary for this phase |
| --- | --- | --- |
| Reuse | [SourceRepository](../../../src/powercontext/builtin/persistence/sources.py) writes by scope_id, allocates journal positions, binds evidence, and marks dirty intent | Add reference registration within the same transaction, without splitting these commits |
| Reuse | [Table definitions](../../../src/powercontext/builtin/persistence/tables.py): pc_sources composite identity and pc_source_journal_heads | The source journal already belongs to a real Scope and supplies distribution order; no synthetic Scope or extra head |
| Reuse | [SourceCursorRepository](../../../src/powercontext/builtin/persistence/cursors.py): `(scope_id, binding_name)` CAS cursor | Ordinary material and references share target processing progress; distribution has a separate watermark |
| Reuse | [Processing backlog discovery](../../../src/powercontext/builtin/runtime/processing_discovery.py) and existing family scheduling | Delivery does not enable generation; disabling Profile is not no-op advancement |
| Adapt | [GenerationSourceAccess](../../../src/powercontext/builtin/persistence/generation_sources.py): SourceRef reads and eligibility | Current reads resolve same-Scope records; add a reference resolver, original-material eligibility, and purge validation |
| New | Scope subscription worker and pc_sources_subscriptions | Scan originating journals and reuse delivery, without owning ordinary Source model processing |
| Adapt | [Recovery bundles](../../../src/powercontext/builtin/portability/bundle.py) | Preserve Scope ownership, dependencies, evidence, journals, and both kinds of progress |

Current encoding supports native/observation, not cross-Scope references. Whether a Source describes external material or contains fixed material depends on its type. This phase shares only ordinary captured Content Sources with durable bodies and generation eligibility. Working Notes, internal lineage, handoff receipts, and dynamically read external Sources are excluded. They can first be captured as ordinary Content Sources through existing capabilities. This supports logs and traces without promising snapshots for arbitrary plugin Sources.

## Identity and reference rules

- Original identity is always `(source_scope_id, source_type, source_id)`. Identical names in different Scopes are different material.
- A target reference is a Source owned by that target, with its own source_type/source_id, evidence binding, and journal position. It is not another copy of the original body.
- A target has at most one reference to an original Source. Direct sharing and subscriptions use the same deduplication key. Identical context returns the existing record; differing subject_id/purpose yields `context_conflict` without overwriting the first context.
- Reject delivery to the originating Scope itself, sharing a reference, and distributing reference rows through subscriptions. Add consumers by sharing the original. Scopes may subscribe to each other, but only their own original material is forwarded, preventing recursive propagation.
- Once delivered, an original remains frozen. The first delivery transaction sets share_frozen; all subsequent write paths must preserve evidence material, metadata, and generation eligibility. Changes require a new Source identity. The existing in-place handoff_receipt upgrade must honor this rule too. Identical replays are allowed; purge is the explicit exception.
- Consumption perspective belongs to the reference and does not change the original body. The originating Scope does not maintain a second model-processing cursor for its consumers.

Target source_id is `ref:` followed by the hexadecimal origin_key, with source_type retaining the original content type. This naming rule applies only to new references, never to existing identities. A collision with an ordinary Source or another origin is an explicit conflict, not an overwrite. Deduplication and hash-collision checks compare the complete origin tuple. The resolver returns a consumption view with target identity and separate origin identity/evidence; it must not substitute the original source_id for the target source_id.

## Storage: one new table, bodies remain in pc_sources

### pc_sources: extend the existing table

| Field | Status | Meaning |
| --- | --- | --- |
| scope_id, source_type, source_id | Existing primary key | This record's owning Scope and Source identity |
| payload | Existing | Original records retain their encoded body; reference records contain versioned reference encoding, subject_id, purpose, and first-delivery provenance, without the body |
| journal_position | Existing | Position in the record's own Scope |
| origin_scope_id, origin_source_type, origin_source_id | New, nullable | Original Source addressed by a reference; all null or all present; all null identifies an original |
| origin_key | New, nullable BINARY(32) | SHA-256 of canonical origin-tuple encoding, only for indexing/deduplication; the three columns remain the authoritative identity |
| source_state | New, default active | active or purged for originals; reference rows do not duplicate original state, and effective state is resolved from the original |
| share_frozen | New, default false | Original evidence is frozen after its first delivery; false for reference records |

There are six new columns: three origin columns plus origin_key, source_state, and share_frozen. Origin identity is not duplicated in payload; “first-delivery provenance” means direct or the subscription revision identity. A reference row keeps source_state=active; the resolver obtains purge state from the original.

Add uniqueness on `(scope_id, origin_key)` for non-null origin_key and a reverse origin_key index. Retain the original primary key and `(scope_id, journal_position)` uniqueness. Ordinary records have NULL origin_key and do not participate in sharing deduplication. Do not concatenate multiple maximum-length UTF-8 identities into an oversized MySQL index. Canonical encoding uses length-delimited fields; verify the complete tuple on a hit and reject hash collisions explicitly.

Existing pc_source_evidence_bindings stores the target SourceRef's digest, Definition, and declaration. Reference evidence comes from original material with its origin identity bound separately; never hash the reference envelope as the body or rewrite historical evidence. Reads, capture, verify/rebuild, and commits must use consistent resolver semantics.

### pc_sources_subscriptions: new

Each `(target_scope_id, source_scope_id)` pair has one current configuration, with revisions retaining their intervals. No separate subscription_id is needed.

| Field | Meaning |
| --- | --- |
| target_scope_id, source_scope_id, revision | Composite primary key; monotonically increasing revision |
| rule | all or related |
| subject_id, purpose | Fixed consumption context; related requires subject_id |
| start_after, stop_after | Originating Scope journal interval `(start_after, stop_after]`; stop_after may be null |
| distribution_watermark | Originating position examined by this revision, initially start_after |
| blocked_position, blocked_reason | Temporary blockage position and stable reason code |
| conflict_count, last_conflict_position, last_conflict_reason | Terminal context-conflict count and latest summary |

Index by originating Scope for distribution, and query current and undrained revisions by target/origin pair. Creation, revision, stop, and worker commits share one Scope/head and subscription locking discipline. Serialize configuration changes for a pair and prevent two open intervals. Field lengths, composite-key byte budgets, and lock order require real-database acceptance.

```mermaid
flowchart LR
  O["Originating Scope: original pc_sources body"] -->|"Existing journal"| S["New pc_sources_subscriptions"]
  S -->|"Select target and register reference"| R["Target Scope: pc_sources reference"]
  R -->|"Read through origin tuple"| O
  R --> T["Existing target journal / evidence / binding cursor"]
  P["Target Scope: ordinary Source"] --> T
```

## Continuous sharing: the originating Scope journal provides order

At subscription creation, read and lock originating head H and create a revision with `start_after=distribution_watermark=H`. Receive only material after H, without automatic backfill. Share existing originals explicitly when historical material is needed.

The worker fixes an upper bound and scans the originating journal after its revision watermark. Original, active, shareable material matching the rule uses unified delivery. References, other types, ineligible records, purged records, and nonmatches advance the watermark as examined entries. Corrupt/missing originals, digest violations, and temporary storage errors must block and retry without masquerading as nonmatches. Scan internal raw rows/headers, not a public list that omits purged records or resolves every reference.

For a match, commit the target reference, evidence, target journal/dirty intent, and subscription watermark in one database transaction. An existing reference with identical context also advances the watermark. A context conflict retains the first reference, records a terminal conflict, and advances; GET must expose the conflict rather than report another success. Nonmatches commit only the watermark. The worker does not call a model, and target processing failure does not rewind distribution.

Each target transaction locks participating Scope heads in a consistent order before subscription/original rows. Reciprocal subscriptions use that same ordering. Original freezing and target registration are atomic; no model call holds these locks. Origin notifications accelerate work only. Startup and periodic scans recover from durable subscription watermarks without another event queue.

A revision change cuts at current originating head H: the previous revision gets stop_after=H, the new one starts after H, and the older interval drains first. Stop records stop_after=H, drains the old interval, and prevents automatic delivery after H. It neither retracts references nor blocks explicit share or ordinary processing. Resubscription creates a new revision starting at the current head, without replaying the stopped interval. PUT and stop both carry expected_revision (0 for the first PUT). Identify a configuration-change replay by the origin/target pair, expected revision, and canonical request content. Return the existing boundary only while the current revision is still the result of that change, without reading another head or creating another revision; other stale requests return 409. Replaying stop returns only that revision’s stored stop boundary and cannot stop a later resubscription.

Three positions must remain distinct: originating head (written), distribution watermark (examined/delivered), and target binding cursor (processed). Target journals mix multiple origins and ordinary writes; positions are meaningful only within their own Scope.

## Interfaces: reuse writes and reads, add five operations

These are proposed operations; this RFC does not modify OpenAPI or generated clients. Path scope_id is the Scope owning the operation.

| Category | Operation | Behavior |
| --- | --- | --- |
| Existing | POST `/v1/scopes/{scope_id}/sources` and Content capture | Save an ordinary Source in its Scope, preserving current creation and identity contracts |
| Existing, adapted | Scope creation, update, and reads | Add processing_enabled; default preserves existing behavior, false permits storage and sharing only |
| Existing, adapted | GET `/v1/scopes/{scope_id}/sources` and GET `/v1/scopes/{scope_id}/sources/{source_type}/{source_id}` | List/read material in the current Scope, resolving references automatically |
| New | POST `/v1/scopes/{scope_id}/sources/{source_type}/{source_id}/share` | Deliver an original owned by this Scope to targets, returning per-target status and target SourceRefs |
| New | POST `/v1/scopes/{scope_id}/sources/{source_type}/{source_id}/purge` | Clear an original body while retaining identity and evidence tombstones; idempotent |
| New | PUT `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}` | Target Scope creates, revises, or reestablishes a subscription to an originating Scope |
| New | GET `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}` | Paginated revisions, intervals, watermarks, blockage, and terminal conflicts |
| New | POST `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}/stop` | Target Scope stops future automatic reception |

share does not upload a body. For the share path addressing call-review/content/call-17:

```json
{"targets": [{"scope_id": "A", "subject_id": "A", "purpose": "Receipt arrangements"}, {"scope_id": "B", "subject_id": "B", "purpose": "Delivery arrangements"}]}
```

For a subscription owned by Lin's Scope with source_scope_id group-G:

```json
{"expected_revision": 0, "rule": "related", "subject_id": "Lin", "purpose": "Personal tasks"}
```

share returns 200 with per-target results; HTTP success is not delivery success. targets must be nonempty and bounded. A nonexistent original returns 404. Unsupported types, self-sharing, and sharing a reference are rejected explicitly. A purged original produces failed/source_purged target results. Identity/context conflicts are per-target 409 errors. PUT returns 201 for a new relationship, 200 for revision/replay, and 409 for version conflicts. stop and purge return 200 on success. Reading a reference to a tombstone or an original tombstone returns 410; lists omit unavailable bodies, while internal journals retain terminal entries.

Read responses distinguish `storage_kind=inline|scope_reference`; references include origin scope_id and SourceRef, with effective reference_state derived from the original. Processing status, generation, flush, and review reuse existing interfaces. Sharing requires origin read and target contribute access, and subscriptions execute under an explicit service identity. No new authorization system is introduced, and a reference does not expose the originating Scope's listing.

## Idempotency, retry, and model commits

| Situation | Handling |
| --- | --- |
| Same original identity, target, and consumption context | Return the existing reference and target journal position |
| Modification of frozen original material | Reject the write; use a new Source identity |
| Same reference but different context | Direct share fails that target; subscription records a terminal conflict and advances |
| One of several targets fails | Preserve completed targets; caller retries failed targets or the full list |
| Model failure | Recover from existing target cursors, without resharing or changing originating/distribution positions |
| Old output depends on purged material | Revalidate the full input set at commit/review, invalidate old output or candidates, and redo under the family contract |

Direct share does not promise atomicity across targets. Retry by original identity and targets after a lost response; creating another original is not delivery recovery. Committed results and cursors follow existing CAS/recovery contracts, without promising identical model output on retries.

## Segmentation and bounded explicit context traversal

The application captures original material, stable identity, and explicit reply relationships, as individual messages or existing segments. metadata `context_ref` contains a SourceRef within the same originating Scope, not a global shared ID; for example `{"source_type":"content","source_id":"Q"}`. Integrations map identities returned by prior capture/creation and must not guess server-generated source_id from business message IDs. Without a reliable mapping, preserve original reply metadata without inventing a relation. The field does not implicitly import context from another Scope.

When a target consumes reference A, the resolver interprets original A's link to Q in the originating Scope. It may read Q only if the target already holds a reference to Q, that target position is no later than target through, and the original remains readable and eligible. A Scope consuming its own originals applies the same checks to its own original records. Knowing Q exists in the origin is not permission to include it. Missing delivery requires explicit share or an appropriate all subscription, never automatic scope expansion.

Each chain has a finite H-step limit. The window and all auxiliary material share count, text, and model budgets. Cache by complete origin identity and detect cycles using the current chain's visited set. Budget exhaustion, cycles, missing target references, or purged context stop traversal and mark insufficiency; even a chain end does not guarantee semantic completeness. Temporary read failures or corruption still require retry, rather than being treated as normal insufficiency. Produce only supported conclusions, without turning an isolated “yes” into a specific commitment.

Auxiliary context retains target SourceRefs and origin evidence, creates no target journal entries, and neither rewinds nor independently advances cursors. Commit/review revalidates the complete actual model input set. Purging context does not cascade-delete the current reply. Never combine old model output with freshly changed evidence. No-conclusion progress follows the family contract, without indefinite waits or automatic replay of consumed windows.

## Purge, Scope lifecycle, and retention dependencies

The originating Scope controls its originals' lifecycle. purge applies only to an original owned by that Scope. It clears the body but retains original identity, digest, body-free evidence needed for Definition/declaration, and a purged tombstone, making every target reference unreadable. Retried writes cannot resurrect the tombstone. Reject purge on a reference; target operations cannot clear another Scope's original.

Purge, delivery, and generation commits use compatible locking. If purge commits first, reject delivery and discard in-flight old output. If delivery commits first, the reference subsequently becomes unreadable. Reverse lookup identifies referencing targets and marks their existing dirty intents, as well as the originating Scope's. Notification never substitutes for commit-time revalidation. Existing final Artifacts are not automatically deleted; use their existing lifecycle operations.

This phase adds no Scope deletion API. Administrative tools and future deletion entrypoints must enforce retention: an originating Scope/original Source with references in other Scopes cannot be physically deleted and returns source_in_use. Bodies can always be purged, while their owning Scope and original tombstones remain until references are released. Never cascade-delete other consumers, leave dangling references, or allow a recreated same-name original to supply new material to old references.

Consumer deletion through an administrative path removes only its references, evidence, processing progress, and subscriptions, not originating bodies. If it also owns originals referenced elsewhere, the same retention restriction applies. Participating Scopes cannot be physically deleted while subscription relationships remain. Independent reference release and large-scale Scope reclamation require a separate contract. This phase adds neither per-reference revocation, ownership transfer, nor automatic garbage collection. Retention is a cost of sharing references; the last reference disappearing does not automatically delete a body.

## Compatibility, recovery, and rollout

Old pc_sources records receive NULL for the three origin columns and origin_key, source_state=active, and share_frozen=false. Existing payloads, SourceRefs, journal positions, and historical evidence remain unchanged. Upgraded readers must understand reference and purged encodings. Do not mix old readers or directly downgrade after enabling shared writes.

Implementation storage changes belong in unpublished cumulative 000, updating SQL, snapshots, native recovery layouts, and registrations under the [migration guide](../docs/operate/database-migrations.md). This RFC creates no migration. Deploy and validate reference-aware writes, reads, evidence, and recovery before enabling share/subscriptions.

Recovery preserves originating ownership. Restore originating Scopes and originals/tombstones before target references, evidence, original journal positions, heads, binding cursors, and subscription revisions/watermarks. Never call share or ordinary insertion to allocate new positions. Backups also preserve the complete originating journal intervals required by subscriptions and do not invent targets from uncommitted direct requests.

A single-Scope export containing references cannot pretend to be self-contained. This phase accepts complete consistent backups with required originating dependencies, or rejects unsupported export/recovery formats. It never copies a body into the target while pretending it is the original. Scope renaming must consistently map origin addressing, origin_key, subscriptions, and evidence resolution while retaining verifiable historical SourceRef/digest identities. Paths lacking that mapping must reject early; recomputing target source_id is not identity-preserving recovery.

## Acceptance scope

These are requirements for implementation acceptance, not tests already run by this RFC.

| Scenario | Required behavior |
| --- | --- |
| Scope processing policy | Combined global/Scope controls; disable/reenable, in-flight commits, explicit entrypoints, and recovery agree |
| Domain ownership | Body and complete original identity always belong to the originating Scope; targets hold references, and the origin processes independently |
| Phone/four-person group/logs/traces | Direct share and Scope subscriptions use identical delivery; origins do not subscribe to themselves |
| Mixed consumption | Ordinary and multiple-origin references share target binding cursors; reading is not advancement |
| Duplication and cycles | Concurrent direct/subscription delivery creates one reference; references are not redistributed, and reciprocal subscriptions do not amplify |
| Intervals and recovery | Start after H, revision boundaries, stop/drain, resubscribe, lost notification, and process restart |
| Identity and freezing | Reject hash collisions; do not overwrite ordinary Source ID collisions; every mutation path respects freezing |
| Context | Multilevel explicit links, bounded budgets, missing target references, purge races, and no auxiliary cursor movement |
| Lifecycle | No resurrection after purge; final Artifacts have independent retention; reject physical deletion of in-use origins |
| Real databases | Index byte budgets, consistent lock order, concurrent delivery/purge/revision, and long Scope/Source identities |
| Recovery/compatibility | Old ordinary Sources remain unchanged; restore ownership, evidence, and both kinds of progress; reject missing dependencies early |

# Drawbacks

Targets depend on the originating Scope retaining original records; purging a body affects all consumers. Workloads requiring independent copies and retention must explicitly copy material into their own ordinary Sources and accept the storage cost. A reference is not an independently owned copy.

Scanning the originating Scope journal also examines ineligible entries. With N new entries and S subscriptions, worst-case checking is O(N×S); fewer tables alone does not establish better performance. Direct delivery to K targets is O(K), and purge notification scales with references. Measure scanning, lock contention, pagination, and catch-up throughput with real data.

Primary body storage becomes one body plus references rather than multiple bodies. Scopes, indexes, evidence, generated Artifacts, and backups are additional costs. Each consumer still processes independently, so reduced model calls are not guaranteed. Reuse suitable existing business Scopes rather than creating one Scope for every piece of material.

# Rationale and alternatives

- Copy into every Scope: clear ownership, but duplicated bodies and additional purge/provenance rules; appropriate when independent copies are required.
- Scan another Scope at processing time: lacks target reception records, fixed windows, and independent cursors; changes at the origin could change already accepted input. Not adopted.
- Global body object: moves Source identity and lifecycle outside Scope, violating this design's domain boundary.
- Separate streams within the originating Scope: justified only by a concrete need for independently published sequences within one Scope. This phase subscribes at Scope granularity and reuses its real journal.

# Prior art

The design builds on SourceRepository, ContentSource, SourceRef, Scope journals, GenerationSourceAccess, and cursor recovery contracts. They provide same-Scope identity and processing foundations, not already implemented cross-Scope references, subscription distribution, or linked purge behavior.

# Unresolved questions

Behavioral boundaries are fixed above. Implementation acceptance must determine the targets limit, worker scan batch size, traversal H, and shared evidence-budget defaults and publish them in the contract. Real-database lock-order and throughput evidence are required before rollout; untested parameters are not performance guarantees.

# Future possibilities

Validated needs may justify independent copies, explicit reference release, original ownership transfer, finer subscriptions inside a Scope, or historical backfill. All retain the requirement that an original Source belongs to a Scope; none is a prerequisite for this phase.
