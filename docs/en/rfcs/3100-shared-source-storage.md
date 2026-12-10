---
title: "RFC 3100: Shared Source Storage and Delivery"
description: "Deliver direct and subscription sharing together through shared tables, one write endpoint, and common delivery, reusing existing scope processing."
---

- Proposal Name: `shared_source_storage`
- Start Date: 2026-12-07
- RFC PR: [oceanbase/powercontext#3100](https://github.com/oceanbase/powercontext/pull/3100)
- Tracking Issue: [oceanbase/powercontext#3099](https://github.com/oceanbase/powercontext/issues/3099)

# Summary

A shared Source is independent, immutable evidence whose payload is stored once and delivered to multiple scopes. Direct sharing submits a payload and target scopes together, registering a reference for each target without requiring a stream or subscription. Additional consumers can receive the existing shared ID later.

For continuously arriving group messages, logs, or Agent traces, applications may choose streams and subscriptions to select future delivery targets automatically. Both sharing modes call the same delivery operation. After a reference enters a scope journal, existing scheduling, family workers, and `(scope_id, binding_name)` cursors continue processing.

This release includes shared storage, direct delivery, subscription-driven delivery, and existing-consumption adaptations together. Applications configure streams and subscriptions when needed; they are not a later release. This is a proposed design, with no new capability claimed as implemented or runtime-validated.

## Existing capabilities and additions in this release

| Classification | Capability | Boundary |
| --- | --- | --- |
| Existing, reused | Source writes, journal/head, evidence bindings, and dirty intents | Register references through the existing repository write boundary, retaining position allocation and processing triggers |
| Existing, reused | Processing scheduling, family workers, binding cursors, retries, and startup backlog discovery | Private and shared Sources use one processing progress record, preserving settings, schedules, budgets, and review |
| New in this release | Shared payloads and delivery records | Store one payload and idempotently deliver references to explicitly selected scopes |
| New in this release | Source Stream and Subscription | Organize continuous material, select targets, and retain subscription intervals and distribution watermarks |
| Required adaptation | Source reading, evidence verification, consumption context, purge checks, and recovery | Support references at existing processing boundaries without another generation engine |

Implementation evidence: [Source writes](../../../src/powercontext/builtin/persistence/sources.py), [processing cursors](../../../src/powercontext/builtin/persistence/cursors.py), [startup backlog discovery](../../../src/powercontext/builtin/runtime/processing_discovery.py), and [processing configuration](../../../src/powercontext/builtin/runtime/composition.py). These continuous-processing mechanisms exist in the current repository, but automatic execution depends on deployment configuration. Successful delivery or subscription does not enable generation; disabled Profile processing must not universally advance by no-op.

# Motivation

A transcript, meeting note, or execution report may be shared just once, while group messages and logs may require ongoing sharing. The common requirement is one payload consumed by multiple scopes; continuous delivery is one use case.

## Minimal model

| Concept | Responsibility |
| --- | --- |
| Shared Source | Independent fixed evidence with a shared ID, payload, and idempotent identity; may belong to no stream |
| Delivery record | A scope has received a reference to the Source with pinned optional subject perspective and purpose |
| Source Stream (optional) | Organize incoming Sources in acceptance order |
| Subscription (optional) | Automatically select targets for subsequent stream Sources and retain distribution progress |

A scope is a consumption space: a person, group, operational diagnosis, or task evaluation. Shared Sources require no speakers, membership, or personal identity. Perspective and purpose guide processing without changing the fixed payload.

# Guide-level explanation

## Direct sharing: one submission, multiple consumers

1. Submit a fixed payload, stable event identity, and target scope list, optionally including perspective and purpose per target.
2. Durably save the shared Source, then invoke common delivery for each target.
3. Within one transaction per target, register the pc_sources shared reference, journal position, evidence binding, and existing dirty intent.
4. Return the shared ID and per-target delivery results. Delivery means entering the scope journal, not completing model generation.
5. Existing processing continues according to target configuration. To share with other scopes later, submit only the shared ID and additional targets, without uploading content again.

One-time sharing has no stream position, subscription, or distribution watermark. An empty target list saves content for later delivery. Requests and target counts are bounded; direct delivery runs within the request without an additional durable delivery queue.

## Existing consumption versus shared consumption

Blue denotes existing mechanisms, green additions in this release, and amber required adaptations at existing boundaries. Node text also identifies the category. Both sharing modes converge on common delivery on the right, without separate generation workflows.

```mermaid
flowchart LR
  subgraph BEFORE["Existing flow: write to a specific scope"]
    direction TB
    A0["Application: assemble messages, logs, or traces"] --> A1["EXISTING | Write Source to a scope"]
    A1 --> A2["EXISTING | Save payload and evidence<br/>Allocate journal position, mark dirty intent"]
    A2 --> A3["EXISTING | Schedule processing as configured"]
    A3 --> A4["EXISTING | Read new material from binding cursor<br/>Family generation and review"]
    A4 --> A5["EXISTING | Commit results and progress<br/>Continue new input, discover backlog on restart"]
  end
  subgraph AFTER["Shared flow: implemented together in this release"]
    direction TB
    B0["Application: assemble messages, logs, or traces"] --> B1["NEW | Unified write /v1/shared-sources<br/>Choose targets or stream_id"]
    B1 --> B2["NEW | Store shared payload once<br/>For streams, allocate position in the same transaction"]
    B2 -->|"targets: deliver within request"| B4["NEW | Common delivery function<br/>Register references per scope, deduplicate"]
    B2 -->|"stream_id: background distribution"| B3["NEW | Streams and subscriptions select targets<br/>Durable watermarks resume distribution"]
    B3 --> B4
    B4 --> B5["ADAPT | Existing pc_sources write boundary accepts references"]
    B5 --> B6["EXISTING | Per-scope journal, evidence, and dirty intent"]
    B6 --> B7["EXISTING | Schedule per scope configuration"]
    B7 --> B8["ADAPT | Resolve payload, perspective, and budgeted explicit context<br/>Recheck purge at commit or review"]
    B8 --> B9["EXISTING | Family processing, review, and binding cursors<br/>Original retries and startup recovery"]
  end
  %% Layout only: keep the existing flow left of the shared flow.
  BEFORE ~~~ AFTER
  classDef existing fill:#e8f0fb,stroke:#426b99,color:#142f50
  classDef added fill:#e3f5ed,stroke:#25805b,color:#144a35
  classDef adapted fill:#fff1d7,stroke:#af791c,color:#64450e
  classDef input fill:#f4f5f7,stroke:#818896,color:#343b47
  class A1,A2,A3,A4,A5,B6,B7,B9 existing
  class B1,B2,B3,B4 added
  class B5,B8 adapted
  class A0,B0 input
```

Delivery completes when the reference commits into the target scope journal, without waiting for a model. The reference, evidence, dirty intent, and subscription watermark when applicable commit in one target transaction; diagram nodes represent responsibilities, not separate commits. Each scope then processes from its original binding cursors, with purge checks embedded at existing commit and review boundaries. Callers retry unfinished direct delivery, watermarks recover subscription distribution, and existing mechanisms recover processing after delivery.

## Phone call: share once with caller and callee

A complete transcript reads:

```text
Caller A: Please arrange for the samples to arrive Friday afternoon. That afternoon is the only time I can receive them that day.
Callee B: Yes, I will arrange delivery for Friday afternoon.
Caller A: Agreed, I will receive them Friday afternoon.
```

Submit the transcript once with A and B as target scopes and their respective perspectives. Store one payload and register two references, then let existing processing proceed: A may retain the receiving arrangement and B the delivery commitment. This arrangement is not a lasting preference, and caller/callee do not imply permanent identities.

No stream or subscription is needed. A later review scope receives an additional delivery; A and B's references and processing progress remain unchanged.

## Four-person group: choose ongoing sharing when needed

Group G contains Zhou, Lin, Chen, and Ye. An isolated discussion can also be submitted directly with group G, Lin, and Chen as three targets. Only when ongoing automatic reception is needed does the application configure stream `group-G` and three subscriptions: all material for the group, subject-associated material for Lin and Chen. Zhou has not enabled personal processing, and Ye has no personal subscription.

```text
Zhou: Lin, can you deliver the fix next Tuesday? Chen, can you finish testing on Wednesday?
Lin: I will handle the fix and deliver next Tuesday.
Chen: I will handle testing and finish verification on Wednesday.
Zhou: Good, let us follow that schedule.
```

Submit this complete discussion with trusted subject IDs in its association set. Matching subscriptions invoke the same delivery operation to register three references for group G, Lin, and Chen. The group retains the common schedule, Lin the fix commitment, and Chen the testing commitment. A subsequent item associated only with Chen automatically reaches the group and Chen.

When Lin leaves, stop the subscription. Subsequent material is no longer automatically delivered, while already accepted ranges continue distribution and processing and historical records remain. Stopping a subscription does not prohibit separate explicit delivery; applications still own business consumption relationships.

## Logs and Agent traces

A failure-log package can be delivered once to diagnosis and review scopes; a completed Agent report can be delivered once to task-summary and quality-evaluation scopes. Neither needs a stream.

Use streams and subscriptions only for ongoing log batches or execution segments. Default subscriptions accept all new Sources without subject metadata. Stream positions represent server acceptance order, while event time remains in evidence; late results become new Sources. Material may be an independent message, complete exchange, bounded log batch, or action/result segment. Applications retain original material and explicit relationships; generation reads supplement available prior context under the rules below. Planning a tool call is not successful execution.

## Input segmentation and context completion

**A storage unit is not a semantic boundary.** By default, capture chat messages individually, preserving message ID, speaker, event time, and original reply target. Existing transcripts/reports may be saved whole, and bounded logs in batches. Time/size batching is an ingestion choice, not a guarantee that each Source is independently interpretable. Applications meet byte limits without waiting for an entire discussion or guessing complete dialogue boundaries.

| Responsibility | Owner | Scope in this release |
| --- | --- | --- |
| Capture and segmentation | Integrating application | Preserve original content, stable identity, and explicit reply relationships; submit individual messages or existing segments |
| Storage and delivery | Shared layer | Keep payloads immutable and deliver through targets or subscriptions; no semantic segmentation or automatic widening of delivery |
| Processing windows | Existing families and generation-read adaptation | Reuse journal windows and budgets, following explicit reference chains within traversal and evidence budgets |
| Evidence assessment | Existing generation and input adaptation | Distinguish current material from supporting context; avoid conclusions requiring unavailable context |

### Existing mechanisms verified

[ContentCapture/ContentSource](../../../src/powercontext/builtin/sources/content.py) already retain content and metadata for original message information. [SourceRepository](../../../src/powercontext/builtin/persistence/sources.py) supports scope-bound batch reference reads and exact `(after, through]` windows. [GenerationSourceAccess](../../../src/powercontext/builtin/persistence/generation_sources.py) supports explicit SourceRef reads and generation-eligibility checks. Reuse these primitives, but current paths do not follow reply relationships across windows, and a reply ID in metadata does not trigger completion. Existing ordered windows do not guarantee complete dialogue.

### Budgeted explicit-reference traversal

Fixed shared-Source metadata may contain one optional `context_source_id` pointing to an already stored shared Source. Chat adapters map trusted reply targets to that ID; logs and execution traces may also use it. Without a reliable mapping, retain the original reply ID rather than guessing this field. Validate that the target exists and is not a self-reference on write. The relationship is immutable with the payload and participates in its write fingerprint. Omitting it does not prevent sharing; no additional table or endpoint is introduced.

Generation first selects the original journal window, then follows explicit context_source_id links step by step. Continue when prior material itself has an explicit reference. Each step may read only material already delivered to the target scope, no later than current through, readable and eligible for generation. Never search across scopes, infer implicit relationships, or deliver automatically because of a reference. Prior material may have passed the original cursor but serves only as supporting evidence, without new journal records or independent cursor advancement.

Use a bounded loop, without a graph engine or background waiting tasks. Each chain has a finite traversal limit H, finalized during implementation acceptance. Every reference step counts, even for cached material. The entire window and all supporting context share existing evidence-count, text, and model budgets; individual chains do not receive separate full budgets. Cache content by shared ID and track visited IDs per chain. Different replies sharing prior material require deduplication, not cycle detection; revisiting an ID within the current chain is a cycle. Context already in the current window follows the same rules and retains explicit relationships.

| Stop condition | Handling |
| --- | --- |
| No further explicit reference | End traversal normally; reaching a chain end does not guarantee semantic completeness, so assess what the evidence supports |
| Traversal limit or shared evidence budget reached | Stop the chain and mark insufficient context; do not truncate required context and claim completeness |
| Missing reply mapping, undelivered context, position after through, purged or ineligible material | Stop the chain and mark insufficient context without widening reads or delivery |
| Cycle within the current chain | Stop the chain and mark insufficient context, without repeated reads or indefinite traversal |
| Read timeout, corrupt registered evidence, or dangling reference | Report and retry or await repair under the original family's failure contract; do not treat as a normal chain end or successful progress |

Input adaptation retains available material and the stop reason, distinguishing current input from supporting context. With insufficient context, generate only conclusions independent of missing material; an isolated "Yes" cannot establish a specific commitment. Even reaching the chain end cannot fill an implicit reference such as "the scope we discussed yesterday." Adjacent unrelated replies are not question/answer pairs.

Conclusions dependent on context must bind current material and actually used supporting evidence together, rechecking their digests and purge state at commit/review. Normal completion or no conclusion follows the original family's progress contract without indefinite waiting. Later context availability does not rewind cursors automatically; applications submit a new event version with explicit context for reinterpretation. Integrate with existing input, budget, and evidence paths rather than another generation workflow.

### Consistency with cursors, retries, and purge

Processing cursors follow only the original journal window's after/through and the family's commit rules. They neither take the maximum supporting-context position nor rewind when old evidence is read. Traverse current items in journal order and each chain in explicit-reference order, deduplicating by shared ID under the common budget so identical inputs and budgets have deterministic selection order.

Before each model call, fix its read set: current window, all supporting SourceRefs actually supplied to the model, digests, consumption context, and insufficiency reasons. Recheck the entire supplied evidence set at commit rather than only references the model ultimately cites. Final results bind their actual evidence dependencies; pending Candidates must retain the full input evidence set for decision checks, without another traversal-task table.

Delivery retries change neither references nor cursors. After an uncommitted processing attempt fails, it may reread currently available context and regenerate, but must not combine old model output with a new read set. A pending Candidate retains its original evidence set; invalidate it before reprocessing when dependencies become invalid. Model output is not promised to be byte-identical on retry. Idempotency protects reference identity, committed artifacts, and original progress-commit contracts.

When supporting context is purged, scopes holding its reference already appear in the pc_sources.shared_source_id consumer reverse index. Reuse the same dirty-intent marking rather than recursively finding consumers along every reference chain. Commit-time revalidation remains the correctness boundary; notifications only schedule work. Purging context does not cascade to the current reply: the current Source remains valid with insufficient context. Regenerate according to evidence sufficiency rather than skipping the current window as purged input. Terminal advancement applies only when the current journal item itself is terminal.

For example, Zhou asks Lin at 10:00 whether the fix can arrive Tuesday, unrelated discussion intervenes, and Lin replies "Yes" at 10:08. Save the messages as Q and A, with A's context_source_id pointing to Q. Even if Q was processed in an earlier window, reading A can supplement Q when the scope already received it and it remains available. Otherwise, infer no Tuesday delivery commitment. A related filter may not match Q; referencing Q from A does not make Q visible automatically. Applications explicitly deliver Q within business visibility rules or use an appropriate all subscription.

# Reference-level explanation

## Common delivery and idempotency

Payload identity is `(producer_namespace, external_id, version)` within existing deployment/tenant isolation and excludes stream ID. Identical identity and fixed material return the original shared ID; differing content or fixed metadata returns 409. Applications must choose external IDs that distinguish events from different origins. Corrections use a new version; existing evidence does not switch automatically.

Payload records retain a canonical write fingerprint covering content, fixed metadata, and original stream membership, excluding targets. Deduplicate and sort subject association sets, and normalize omitted perspective and purpose to empty values. This fingerprint checks request replay separately from the existing evidence material digest and never replaces it. Retain it after purge to distinguish identical replay from identity conflicts without keeping content.

Targets are delivery instructions, not part of payload identity or digest. Replaying a save request may carry identical or additional targets; omitting earlier targets does not retract deliveries. If saving succeeds but delivery remains incomplete, retries reuse the payload.

Common delivery is unique on `(scope_id, shared_source_id)`. The first success pins perspective and purpose and obtains a scope SourceRef. Identical-context retries return that record without another journal position. Different context produces terminal `context_conflict`; direct requests report failed with a per-target 409 without overwriting history. Explicit delivery and subscriptions targeting the same scope follow the same rule: reuse matching context or report a conflict. Origin metadata retains the first delivery fact rather than rewriting it to a later subscription revision.

Common delivery creates only successfully delivered references, without pending/failed reference records. Request results or subscription state represent failures, reducing reference state branches.

Distributors and request handlers only select targets. Extend the existing Source repository to accept shared references, allocate journal positions, register evidence, and mark dirty intents within the caller's transaction. The pc_sources reference row is the successful delivery record, committed together with evidence bindings, journal head, and dirty intents. Do not split commits through HTTP callbacks or separate transactions. Delivery invokes no model and never modifies family cursors.

## One-time delivery failures and retries

Payload saving and each target delivery commit separately; multiple targets are not atomic together. If A succeeds and B fails, retain A and report B's error. The application retries B under the original shared ID or retries the entire target list. Responses indicate whether the payload was created and return `delivered`, `existing`, or `failed` per target, with SourceRefs for successes and stable error codes and retry suitability for failures.

HTTP success means the request was handled, not that every target succeeded. After response loss, timeout, or a mid-request process exit, retry the original event identity and target list. Committed deliveries return existing records, and uncommitted ones continue. Direct delivery does not promise background completion of unfinished targets: callers own reliable retries, and unpersisted targets are not represented as accepted asynchronous tasks.

Reject malformed requests, invalid payloads, and raw target-list size/count violations before writes. Within a request, merge duplicate targets with identical scope and normalized context. Different contexts for the same scope reject the entire request with 400 before any payload or target writes. Report target existence, permission, and context errors per target, without creating missing scopes. If delivery succeeded but model processing failed, existing processing retries; do not redeliver.

## Subscription sharing: streams and subscriptions

Configure the streams and subscriptions included in this release when ongoing automatic delivery is needed. A stream stores its fixed producer namespace and head; subscriptions retain targets, optional perspective, purpose, rules, acceptance intervals, and distribution watermarks. Default `all` accepts all material. Optional `related` requires subject_id and exactly matches the Source's `related_subject_ids`; an absent or empty set does not match. Core neither interprets chat relationships nor selects through a model.

Sources created with stream_id through the unified write endpoint carry a stream ID and position, but their business identity remains independent of streams. Initially, each Source belongs to at most one stream, fixed at creation. Replaying in that stream returns its original position. A retry cannot append an existing standalone Source or a Source from another stream: return 409. Deliver historical Sources directly to additional consumers without adding them to streams.

Only one subscription per stream/scope is effective at a time. Source writes and subscription changes establish boundaries through the same stream head. A subscription created at head 100 starts at 101; a change at 120 closes the old range at 120 and applies new rules from 121; stopping at 150 drains the accepted range and excludes 151 onward. Old revisions retain rules and consumption context. Updates require expected_revision; identical current configuration replays without a revision, and stale changes return 409. Stopped IDs do not revive; resubscribe with a new ID from the current head. Subscription IDs cannot rebind to other streams, and repeated stop retains its first boundary. No historical backfill initially.

Subscription workers scan persisted watermarks. Notifications only accelerate work; losing one cannot lose material. For matches, invoke common delivery and commit the watermark in the same target transaction. Non-matches advance only the watermark. An existing matching-context delivery also advances progress. If an existing delivery has different context, preserve its reference, record `context_conflict`, and advance: this Source already reached the scope, but the subscription's different interpretation was not accepted. This terminal conflict must neither count silently as success nor permanently block later material. Subscription GET exposes a cumulative conflict count and the latest conflict position/reason without a per-item failure-task table. Commit the conflict count, latest conflict, and watermark together so retries cannot count twice. Transient failures, corrupt payloads, and missing references retain the position pending repair; repeated attempts do not justify skipping. One failed subscription does not block others. Earlier intervals for a stream/scope precede later revisions or resubscriptions. Model completion never governs distribution watermarks.

## Common delivery outcomes

Both sharing modes use one outcome classification; only the recipient of the outcome differs.

| Outcome | Direct request | Subscription worker |
| --- | --- | --- |
| New reference or existing matching-context reference | delivered or existing, with SourceRef | Advance watermark in the same transaction |
| Existing reference with different context | failed, context_conflict, per-target 409 | Record terminal conflict and advance without changing the reference |
| Purged payload | failed, source_purged, per-target 410; no delivery success | Advance terminal position without a reference |
| Temporary failure or data anomaly | failed with stable reason; retry after timeout to determine outcome | Retain watermark and retry after repair |
| Deleted scope | failed, scope_not_found, per-target 404 | Terminate the original subscription task without recreating the scope |

Terminal context conflicts apply only when a fixed reference already exists, unlike failed delivery without a record. Check purge state before returning an existing-reference result so historical success does not mask current unavailability. Concurrent deliveries lock and recheck identity and payload state transactionally. After a unique-key collision, read the winning record and compare context; a pre-write duplicate check alone is insufficient.

## Delivery progress versus processing progress

| Position or progress | Direct sharing | Subscription sharing |
| --- | --- | --- |
| Scope journal position | Reuse existing ordering for private Sources and shared references | Same |
| `(scope_id, binding_name)` cursor | Reuse existing model-processing progress | Same, not duplicated per subscription |
| Stream position | Not needed | New, tracks stream acceptance order |
| Subscription distribution watermark | Not needed | New, tracks inspection and delivery |

An existing journal may mix direct writes, one-time sharing, and multiple streams. Stream and journal positions are incomparable. After delivery, existing processing intents, startup backlog discovery, and family cursors resume work. Before delivery, applications retry one-time requests and subscription workers recover stream scans.

## Tables and fields

This release adds three tables. Existing `pc_sources` directly records successful delivery. The following is the proposed field contract; implementation must validate SQL types, identifier lengths, and migration resources.

### Existing pc_sources: one consumption entry for ordinary Sources and shared references

| Field | Treatment and meaning |
| --- | --- |
| scope_id | Existing consumer scope |
| source_type, source_id | Existing components of the primary key, identifying SourceRef together with scope_id; shared references use stable server-assigned identities without changing ordinary Source identities |
| payload | Existing: ordinary Sources retain their content encoding; shared Sources store versioned reference encoding containing only pinned subject_id, purpose, first subscription_id/revision, and related delivery metadata, without payload copies |
| journal_position | Existing scope ordering, allocated as before |
| shared_source_id | New nullable column: NULL for ordinary Sources, otherwise references shared payload storage; the sole authoritative shared association, not duplicated inside payload |

Add uniqueness on `(scope_id, shared_source_id)` for non-null shared references. SQLite/MySQL NULL uniqueness semantics allow multiple existing ordinary Sources. Add a reverse shared_source_id index for consumer lookup and purge scheduling. Encoding and column must agree: ordinary encoding requires null and shared encoding requires non-null, validated at every write and restore boundary. Referenced payloads cannot be physically deleted, only purged.

Derive storage_kind from the column and encoding rather than adding another state column. Keep reference material_digest, Definition, and declaration in existing `pc_source_evidence_bindings`, bound to the original SourceRef, rather than duplicating digests in reference payloads. Shared payload storage retains the original material digest for read/commit verification.

### New pc_shared_source_payloads: store payload once

| Field | Meaning |
| --- | --- |
| shared_source_id | Primary shared-payload identity |
| producer_namespace, external_id, version | Jointly unique business idempotency identity |
| payload | Fixed material and metadata, including optional related_subject_ids/context_source_id; cleared on purge |
| material_digest | Original material digest, retained after purge for historical evidence |
| write_fingerprint | Replay fingerprint of fixed write content and stream membership, retained after purge |
| stream_id, stream_position | Both null or both present; fixed stream membership/position when present, jointly unique |
| state | active or purged, not copied to every consumer scope |

### New pc_shared_source_streams: continuous origin

| Field | Meaning |
| --- | --- |
| stream_id | Primary key supplied by the application |
| producer_namespace | Fixed accepted producer namespace |
| head | Latest durable acceptance position, advanced transactionally with payload writes |

### New pc_shared_source_subscriptions: shared-stream subscriptions and distribution progress

This table manages only shared Source stream subscriptions: which scopes receive material under which rules, and distribution progress within the stream. Ordinary Sources written directly to scopes and shared Sources explicitly delivered through targets neither create nor consult this table to determine processing. Subscriptions do not configure Memory/Profile/Topic generation or store their processing cursors.

Once ordinary Sources or shared references enter pc_sources, existing scope journals, scheduling, and `(scope_id, binding_name)` cursors process both. Stopping a shared-stream subscription stops future automatic reception, not the scope's processing of existing material, ordinary Sources, or other origins.

| Field | Meaning |
| --- | --- |
| scope_id, subscription_id, revision | Subscription revision identity; retain historical revisions |
| stream_id | Referenced stream, immutable subscription binding |
| rule, subject_id, purpose | all/related, optional subject, and processing purpose, pinned into first-delivery reference encoding |
| start_after, stop_after | Acceptance interval; null stop_after keeps future reception open |
| distribution_watermark | Stream position checked/delivered by this revision, not a model-processing cursor |
| active_key | Nullable constraint key ensuring at most one effective revision per stream/scope |
| blocked_position, blocked_reason | Nullable current blocking position and stable reason |
| conflict_count, last_conflict_position, last_conflict_reason | Cumulative terminal conflicts and latest summary, committed atomically with watermark |

### Relationships and delivery transaction

A stream contains multiple shared payloads and can have multiple subscribing scopes. Multiple pc_sources rows can reference one shared payload. Within a scope, at most one row references a given shared payload; that row represents Source identity, successful delivery, and journal position together. Subscriptions only select targets, and both sharing modes write the same pc_sources table. Direct sharing requires no stream or subscription records.

For S1 delivered to A and B, payload storage contains one row; pc_sources contains A→S1 and B→S1 with their respective journal positions; existing evidence bindings refer to these two SourceRefs. There is no separate reference table or pair of one-to-one records to maintain.

The delivery transaction locks target/payload state, checks `(scope_id, shared_source_id)`, and compares normalized consumption context. New delivery inserts pc_sources and evidence bindings, advances journal head, and marks existing dirty intents. Subscription delivery also advances its watermark in that transaction. First-delivery origin is historical metadata; a retry from the other entry mode must not conflict merely because the full encoding differs. Compare pinned perspective and purpose for conflicts and retain the original origin metadata. Missing evidence bindings, digest mismatches, or disagreement between encoding and column are data errors, not existing successes; do not allocate another Source to hide them. A SourceRef primary-key collision with an ordinary Source must fail explicitly rather than overwrite the row.

### Existing persistence and recovery verification

[Table definitions](../../../src/powercontext/builtin/persistence/tables.py) already give pc_sources scope_id/source_type/source_id, payload, and journal_position. [SourceRepository](../../../src/powercontext/builtin/persistence/sources.py) already allocates positions, binds evidence, and marks dirty in one transaction, so reuse that boundary. Current encoding supports only native/observation and duplicate checks compare decoded values. This release must add reference encoding and the deduplication rules above; never treat the reference envelope as content for digests or generation.

[Portable bundle implementation](../../../src/powercontext/builtin/portability/bundle.py) already records Sources, journal heads, evidence bindings, and cursors separately. Source records currently carry only payload/journal_position. Extend field inventories, encoding validation, shared-ID mapping, deduplicated payload collection, and restore insertion, synchronizing database snapshots and native recovery layouts. Backfill old Sources' shared_source_id to NULL without changing their payloads or evidence identities; retain existing evidence history shapes. Old readers and bundles are not already compatible with references.

Restore is not redelivery: validate and establish shared-payload identity mappings first, then restore pc_sources, evidence bindings, journal heads, and cursors while preserving package SourceRef/journal-position relationships. Do not invoke ordinary insertion to allocate new positions or trigger subscription distribution. Handle target-data conflicts explicitly under the existing restore contract rather than silently merging or renumbering. The imported shared_source_id column points to the mapped payload; resolve original logical context_source_id values through import mappings rather than rewriting fixed evidence material while retaining its old digest. Validate relationships, digests, positions, and cursors before enabling processing.

Validate shared-payload existence, indexes, and MySQL byte budgets for long identities. Delivery, purge, scope deletion, and generation commit use compatible lock ordering without locks across model calls.

## Interfaces

This release provides eight proposed operations. Generate OpenAPI and clients together during implementation.

| Operation | Path | Behavior |
| --- | --- | --- |
| POST | `/v1/shared-sources` | Sole payload write endpoint: payload with targets for direct delivery, or with stream_id for asynchronous subscription delivery; new 201, replay 200, identity or membership conflict 409 |
| POST | `/v1/shared-sources/{shared_source_id}/deliver` | Deliver to additional targets; 200 with per-target results, no payload upload |
| GET | `/v1/shared-sources/{shared_source_id}` | Application reads shared payload and state |
| POST | `/v1/shared-sources/{shared_source_id}/purge` | Clear payload; 200; retries cannot restore it |
| PUT | `/v1/shared-source-streams/{stream_id}` | Create stream 201, identical replay 200, conflict 409 |
| PUT | `/v1/scopes/{scope_id}/source-subscriptions/{subscription_id}` | Configure or revise subscription; new 201, update/replay 200, conflict 409 |
| GET | `/v1/scopes/{scope_id}/source-subscriptions/{subscription_id}` | Paginate configuration, intervals, watermarks, blocking information, and terminal-conflict summaries |
| POST | `/v1/scopes/{scope_id}/source-subscriptions/{subscription_id}/stop` | Stop future acceptance; 200; retries retain the original boundary |

Unified writes require exactly one of `targets` and `stream_id`; both or neither returns 400 before writes; null is not a valid value. `targets: []` saves content for later delivery. The stream must exist and its configured producer namespace must match the payload's namespace. After validation, payload and stream position commit together. Direct-sharing responses include per-target results. Subscription-sharing responses include shared ID and stream position, confirming durable acceptance rather than delivery to subscribers.

Replaying a payload identity must retain its original stream_id, including null. Switching from direct to subscription sharing, from subscription sharing to targets, or to another stream returns 409, without changing membership or allocating a position. Same-stream replay retains the original position and does not backfill later subscribers. Direct-sharing retries may add targets. To explicitly add consumers to an existing stream Source, use deliver without changing its original write mode.

Both modes call one internal delivery function with the same unique key, context-conflict checks, and Source repository transaction. Consumers retain Source GET/list; processing status remains `GET /v1/scopes/{scope_id}/processing-status`. No new generation, flush, or review endpoints. Existing Source writes, Content capture/batch, and subject-sources preserve their semantics.

Use existing service authentication and target scope contribute/read checks; background subscriptions use an explicit service principal. Applications maintain consumption relationships and material visibility. Pagination defaults to 50 with a maximum of 100. Payloads/requests retain existing byte limits, targets have a finite count limit, and errors contain neither content nor model output. Finalize the targets limit in the implementation contract.

## Reading, purge, and deletion adaptations

Source GET/list resolves references and adds `storage_kind=inline|shared_reference`, shared ID, and `reference_state=active|purged`; missing fields in old responses mean unknown. Derive reference_state from the shared payload rather than storing another state per reference. Batch-resolve shared IDs within windows and follow explicit reference chains within the budgets above. Pass perspective and purpose separately; these differ from references to prior original material. Digest the original material rather than the reference envelope. Evidence retains SourceRef, Definition, and declaration; adapt capture/verify/rebuild resolvers while retaining the v1 history shape.

Purge removes content while retaining identity, digest, and a valid tombstone. Replay cannot restore it. Reject new delivery of purged Sources. Existing reference GET returns 410, ordinary list omits the record, and internal journal scans retain terminal entries. Identical-fingerprint replay of a purged identity returns 200 with its original shared ID and purged state. Direct targets all return failed/source_purged; subscription requests return the original stream position without delivery. Different fingerprints still return 409. Shared-payload GET returns 200 with body-free purged state; deliver returns 200 with per-target failed/source_purged. HTTP success does not imply payload availability or delivery success. New material requires a new event version.

Purge and delivery serialize: delivery committed first subsequently becomes unreadable; purge committed first prevents reference creation. Subscriptions encountering purged Sources advance only their watermarks. Generation commit and Profile flush/decision must recheck payload state. If purge committed first, discard in-flight stale output, invalidate pending Candidates and clear pending state, preserve an audit record without generated content, and reprocess remaining input or advance terminal ranges within existing window boundaries. Existing final artifacts require separate deletion.

These are required shared-format adaptations, not capabilities of old readers. Purge marks affected existing processing intents in the same transaction. When automatic processing is disabled, original explicit flush/decision paths still recheck without bypassing family settings. Purge cost grows with consumers.

Deleting a scope removes its pc_sources rows (including shared references), evidence bindings, artifacts, and progress, plus the scope's subscriptions. Retain shared payloads and other consumers, and serialize target-existence checks between delivery and deletion. Before commit, subscription workers also verify that the original subscription revision still exists; cached work cannot recreate a scope or subscription. Delivery committed first is removed with the scope; deletion committed first rejects delivery. Deletion ends delivery idempotency guarantees for that scope lifecycle. If an application explicitly recreates the same scope ID, it must stop retries of old requests rather than treating recreation as retained historical references. Deleting the last consumer does not automatically purge. Stopping subscriptions affects future automatic reception without retracting history. This release has no per-reference revocation; retain shared tombstones and existing stream records without physical deletion endpoints initially.

## Compatibility boundaries

| Layer | Requirement in this release |
| --- | --- |
| Existing data | Backfill shared_source_id to NULL without changing old payloads, SourceRefs, journal positions, or evidence digests |
| Existing APIs and consumers | Preserve original write semantics; new readers return content consistently for ordinary/shared Sources; validate additive response fields with generated clients and strict response validation |
| Encoding and extensions | Shared references are a new persistence format. Every supported read, generation, verification, rebuild, and plugin-input path must resolve them consistently. Explicitly reject unsupported paths rather than passing envelopes as content |
| Upgrade and rollback | Migrate and deploy compatible readers, workers, and recovery tools before enabling writes. Databases with the new format do not support direct rollback to old programs or promised mixed old/new binary operation |
| Export and recovery | Validate new fields, shared payloads, identity mapping, and evidence together. Reject old export formats unable to retain shared references before exporting rather than producing incomplete packages |

Unchanged old records do not imply old-program compatibility with new records. This release provides no downgrade tool that expands shared references into payload copies. Recover a failed upgrade using matching program and backup versions rather than deleting new columns to restore old semantics.

## Migration and recovery

The three new tables, pc_sources column, and reference-encoding adaptations enter unpublished migration `000` together, synchronizing SQLite/MySQL, snapshots, and recovery layouts before release freeze. Deploy and validate compatible readers and subscription distribution workers together before enabling shared writes. Old programs cannot connect to databases using incompatible reference encoding.

Full database backups preserve payloads, delivery records, and existing processing progress, along with existing streams, subscription revisions, and watermarks. Recovery does not invent uncommitted one-time targets; applications still retry unconfirmed deliveries.

Portable scope packages stop at delivered data, deduplicating payloads and retaining references, evidence, and family progress. They carry no undistributed tasks and activate no subscriptions. Imports allocate independent import namespaces and stable identity mappings for payloads, without creating streams or triggering distribution; retries reuse mappings. Restore package context_source_id relationships through the same identity mapping rather than leaving dangling exporting-system IDs. If the format cannot preserve relationships and valid unavailable states, reject before export instead of silently dropping relationships or automatically exporting undelivered payloads. Configure live subscriptions separately when needed. Reject missing payloads without valid tombstones, preserve purged unreadability, and reject incompatible export formats upfront.

## Impact and cost

This release adds three new tables and adaptations to pc_sources, eight endpoints, a common delivery function, a subscription distribution worker, and shared-reference adaptations, including budgeted explicit-reference traversal. Both sharing modes reuse existing continuous processing; model budgets, schedules, review, and processing retries retain family contracts.

For payload B, actual consumers K, and reference R, principal evidence storage changes from `K×B` to `B+K×R`, excluding indexes, artifacts, and backups. One-time requests perform O(K) target operations and must bound target counts. Writes specifying stream_id do not wait for fan-out, but background processing may require O(N×S) subscription checks. Short material may save no space, and scopes still invoke models independently.

# Validation and rollout

Accept direct sharing, subscription sharing, and their common consumption path together in this release. Enable the design only after all pass.

| Scenario | Required result |
| --- | --- |
| Unified writes | Reject both or neither targets/stream_id; empty targets saves only; missing stream or namespace mismatch writes nothing; replay cannot change membership |
| Sharing without streams | No stream or subscription is created; one submission reaches two scopes, and adding a third consumer does not copy content |
| Partial failure and response loss | Successful targets remain; application retries allocate no duplicate journal positions and complete unfinished targets without claiming background ownership |
| Cross-window replies | Supplement an explicit question processed in an earlier window for a new reply; unrelated intervening messages do not change the relationship, redeliver context, or advance its cursor independently |
| Multi-hop references and stopping | Follow question/clarification/confirmation across windows; stop correctly at chain ends, traversal limits, shared budgets, cycles, and unavailable context; shared context deduplication does not imply a cycle |
| Traversal retries and Candidates | An uncommitted attempt must regenerate after rereading evidence; pending Candidates pin original inputs; purging supporting context invalidates old inputs without deleting the current reply or incorrectly advancing its window |
| Insufficient context and purge | Undelivered, late, purged, or over-budget context supports no specific commitment; read failures still retry, and actually used context participates in evidence and purge checks |
| Duplicate targets and concurrency | Merge matching duplicates and reject conflicting duplicates before all writes; concurrent deliveries create one reference and no duplicate journal position |
| Compatibility | Migration preserves old identities, content, positions, and evidence; mixed ordinary/shared reads and writes, generated clients, plugin inputs, and export/recovery work; reject unsupported old readers/formats clearly |
| Reusing pc_sources | Ordinary rows have NULL shared_source_id; multiple ordinary Sources can coexist per scope but a shared ID has one reference; encoding and column agree, and retries duplicate neither evidence nor journal positions |
| Identity and context | Identical payload identity replays without duplication, different material conflicts, and different perspective/purpose for the same target conflicts |
| Reused continuous processing | Private and shared Sources use original journals and binding cursors; model failure does not redeliver, and existing scheduling/startup recovery continues |
| Settings preserved | Delivery works with automatic processing disabled without forcing generation; Profile settings, schedules, and review remain unchanged |
| Phone and four-person group | Explicit and subscription delivery preserve attribution; bystanders do not automatically gain personal records |
| Logs and Agent traces | Sharing works without subjects for both one-time reports and continuous batches; plans do not become successful execution |
| Subscription sharing | Intervals, changes, stops, crash recovery, and idempotent positions work; replay does not backfill new subscribers |
| Sharing modes overlap | Matching-context references advance watermarks; different context records a terminal conflict, preserves the original reference, and allows later material; transient failure is not skipped |
| Purge and deletion | After purge, identical-fingerprint replay reports purged, different fingerprints still conflict, and no delivery success is reported; concurrent deletion never recreates scopes or affects other consumers |
| Recovery and performance | Backups, portable packages, evidence verification, and valid tombstones work; separately measure one-time delivery and continuous distribution latency, backlog, and total storage |

Cover SQLite and deployed OceanBase/SeekDB. Use real workers for processing recovery and real models for attribution; controlled failures validate only failure paths. Report results for both sharing modes and common paths individually, without substituting existing consumption tests for shared-format validation.

# Rationale and alternatives

Retain a separate pc_shared_source_streams table in this release. Existing pc_source_journal_heads is keyed by scope_id and stores only position. Beyond sequence allocation, startup backlog discovery, scope listing, processing state, and portable bundles treat its rows as scope data. Putting stream IDs into scope_id confuses these paths; generalizing the allocator with resource types changes keys, related queries, migrations/recovery, and requires producer namespace storage. Streams and scopes also have different lifecycles: deleting a consumer must not delete its stream.

| Choice | Change scope | Decision for this release |
| --- | --- | --- |
| Separate stream table | Add stream identity, producer namespace, head, and recovery while retaining the original scope-head contract | Adopt; changes remain concentrated in shared ingestion and subscription boundaries |
| Generalize existing heads | Add resource types and stream configuration; adapt write locking, startup scans, scope listing, status/statistics, processing recovery, and package identities | Decline; one fewer table expands changes to existing core consumption |

Reuse SourceRepository's transactional sequence-allocation and cross-database locking approach, but do not pass stream_id directly to a scope-specific allocator. Merging the reference table removed one-to-one duplication with pc_sources; the stream table holds independent origin state rather than duplicate records.

- Shared payloads and delivery records are the common foundation. Streams supply ordering and target configuration for continuous origins without requiring every Source to join one.
- Bounded per-target commits and caller retries avoid queues and watermarks for occasional sharing. Use subscription sharing for ongoing durable background distribution.
- Direct shared-payload scanning by every consumer would bypass existing scope journals. Common reference delivery reuses processing and evidence chains.

# Prior art

Build on [Source definitions and observations](1400_source_definition_and_observation_model.md), [Source/Artifact REST API](1437_source_artifact_rest_api.md), [unified generation evidence access](1458_artifact_generation_source_access.md), and [scope organization](1345_scope_organization_and_agent_integration.md).

# Unresolved questions

- Finalize finite target counts, metadata limits, package versions, and per-target response fields during implementation.
- Validate shared resolvers, budgeted explicit-reference traversal, consumption perspective, and purge checks across families and real databases.
- Size scanning batches from actual stream workloads; measure one-time delivery and subscription distribution separately.
- Use multi-turn reply samples to finalize finite traversal limit H and validate shared window budgets and evidence-count limits.

# Future possibilities

Independent asynchronous bulk delivery, explicitly authorized backfill, distribution indexes, and external blob storage can follow actual needs.
