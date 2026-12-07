---
title: "RFC 3100: Shared Source Storage and Independent Consumption"
description: "Store immutable chat evidence once while scopes independently consume references to generate memories, profiles, and topic memories."
---

- Proposal Name: `shared_source_storage`
- Start Date: 2026-12-07
- RFC PR: [oceanbase/powercontext#3100](https://github.com/oceanbase/powercontext/pull/3100)
- Tracking Issue: [oceanbase/powercontext#3099](https://github.com/oceanbase/powercontext/issues/3099)

# Summary

Separate evidence payloads from scope-local consumption records. Within an authorized storage domain, store each immutable message, sealed conversation segment, or call version once. Consuming scopes keep lightweight references and retain independent Memory, Profile, and Topic Memory cursors, artifacts, and model usage accounting.

Evidence sharing does not share profiles, generated memories, scope permissions, or processing progress. This change adds RFC documents only; the database, runtime, and OpenAPI remain unchanged.

# Motivation

## User workflows

**Direct chat:** capture a conversation between A and B once, then attach references to their personal scopes. Each profile describes its own subject; processing failure or delay in one scope does not affect the other.

**Group chat:** for a group of 100 members, capture each message or sealed segment once. A group scope may consume it, together with the ten members who enabled personal memory. Membership does not automatically create a reference or start processing. Group summaries are not personal profiles.

**Customer call:** capture C001 v1, including shared tags and metadata, and attach it to two subject scopes. Enterprise identity mapping determines each subject; caller/callee describes this particular call and must not imply employee/customer. Calls are a use case, not a telephone-specific schema.

**Coding agents:** attach a sealed incident discussion to a project scope and participating users' scopes. The project retains incident knowledge while individuals retain their responsibilities and preferences, without sharing all generated Memory.

## Scope

The first release supports explicitly captured text Content Sources: immutable messages and sealed segments. It rejects arbitrary plugin objects, mutable remote URLs, working notes, `lineage_only` sources, and other internal-role sources before writing anything.

Cross-enterprise deduplication, membership management, automatic consumer discovery, shared model outputs, media attachments, unbounded subscriptions, and sentence-level permission filtering are excluded. Independent generation still incurs independent token costs.

# Guide-level explanation

1. A trusted integration captures immutable evidence under its enterprise, conversation, and message identity and receives a `shared_source_id`.
2. It checks historical visibility and attaches a version-pinned reference, with a subject perspective, to each authorized consuming scope.
3. References enter ordinary scope-local Source journals. Existing processors consume their own journal positions.
4. Source reads resolve references in bounded batches. Generation receives validated content, speaker mappings, and the current subject identity.
5. Generated artifacts retain scope-local SourceRefs that resolve to the exact shared evidence version.

```mermaid
flowchart LR
  I[Trusted chat integration] --> S[Shared immutable evidence v1]
  S --> A[Reference in scope A]
  S --> B[Reference in scope B]
  S --> G[Optional group scope reference]
  A --> AP[Independent cursors and artifacts A]
  B --> BP[Independent cursors and artifacts B]
  G --> GP[Independent group cursors and artifacts]
```

“One copy” means one logical primary payload per evidence version, excluding replicas, backups, model requests, and explicit exports. References, indexes, cursors, and artifacts still consume storage.

## Group history

- Capture individual messages or sealed, bounded segments. Do not rewrite the entire growing conversation for each message.
- Joining grants no historical access by default. Explicitly attaching authorized history creates new local journal entries; changing a cursor is not an authorization mechanism.
- Leaving stops future attachments by default. Previously authorized history remains unless explicitly revoked.
- A reference grants the complete evidence unit. Split segments when members have different visibility within them; first-release reads do not filter individual messages inside a referenced segment.
- Late arrivals, historical grants, and corrected versions use new local journal positions. Event timestamps inform interpretation, not cursor ordering.
- Only explicitly selected scopes consume evidence. Enabling 100 personal profiles is a business choice, not a storage default.

# Reference-level explanation

## Existing contracts

The following behavior was verified at `origin/main` commit `c5c4707169de1e911f73c02439352013e5195242`; shared storage is not implemented:

| Code | Existing behavior | Proposed change |
| --- | --- | --- |
| `builtin/scope/subject_sources.py` | Writes a Source separately into business and user scopes | Preserve the existing operation; introduce explicit shared ingestion |
| `builtin/persistence/sources.py` | Stores a payload and journal position per scope; conflicting payloads reject duplicate identities | Add a reference representation and resolve it into compatible Content Sources |
| `builtin/persistence/cursors.py` | Cursors use scope, binding name, and generation CAS | Reuse; no shared-payload cursor |
| `builtin/persistence/generation_sources.py` | Explicit references and journal windows have distinct eligibility handling | Resolve and authorize shared references without merging those semantics |
| `builtin/triggers/source_window.py` | Selects bounded `(after, through]` local journal windows | Preserve; do not scan the shared pool |
| `openapi/powercontext.yaml` | Defines existing Source and subject-sources operations | Add explicit operations and regenerate clients during implementation |

Implementation also affects public Source get/list, evidence readback, Profile/Topic input assembly, export/import, scope deletion, and background workers. A write-only change is insufficient.

## Identity and immutability

The business key is `(storage_domain_id, producer_namespace, external_id, version)`. The server allocates an unguessable `shared_source_id`. A domain is an authenticated tenant boundary, not a parent scope alias. The server verifies it against authentication context; an embedded application supplies its trusted domain and authorization context. A request body cannot select another tenant.

An external ID identifies a message, sealed segment, or call. Version is an immutable identifier, not necessarily a number. A digest verifies integrity and idempotency; it is neither a global deduplication identity nor an access credential. Identical words in different events remain distinct evidence.

The canonical payload includes text, Source schema identity, shared tags, shared metadata, event time, and stable speaker IDs. All participate in its digest. An identical business key and payload replays the original result; a different payload returns `409 shared_source_conflict`, even if only metadata changed. Corrections create a new version with `supersedes`, preserving v1.

A local reference is unique by `(scope_id, shared_source_id)` and has a stable local Content SourceRef. The public `source_type/source_id` shape remains unchanged; a global ID does not replace an existing local Source ID. Perspective contains subject identity, business roles, and speaker mappings; group scopes use an explicit group perspective. Identical retries replay the original reference. A changed perspective conflicts rather than reinterpreting historical evidence. Identity correction requires revocation and an explicitly replaced evidence version, without rewriting old artifacts.

Shared tags and metadata remain on the payload; references contain only bounded local perspective, never duplicated text or complete shared metadata.

## Persistence

The first implementation uses the existing database, avoiding external blob storage and distributed transactions. These are proposed structures, not applied DDL:

| Structure | Contents and constraints |
| --- | --- |
| New `pc_shared_source_domains` | Domain and owning server tenant; scope/domain membership must be verified through trusted tenant authorization, otherwise shared operations fail |
| New `pc_shared_source_payloads` | Shared ID, domain, unique business key, schema, payload, digest, supersession, active/tombstoned/purged state; identity tombstones preserve idempotency |
| New `pc_shared_source_links` | Shared ID, target scope, local SourceRef, perspective, active/revoked state and generation; unique identities and a shared-ID reverse index |
| Existing `pc_sources` | A versioned reference payload containing link identity; journal identity and position remain local |
| Existing journal heads, cursors, processing intents | Reference insertion, head allocation, and dirty intent commit together; preserve CAS |

Resolution verifies matching Source, link, and payload identities. Corruption fails explicitly; it never produces empty evidence. Source definition manifests, encodings, migrations, and backup formats must evolve together; adding an optional JSON field alone does not establish compatibility.

Domain authorization is required implementation work. String prefixes, parent scopes, and self-reported enterprise IDs do not prove access. Provision domains and their grants through existing deployment administration rather than adding another user/role management API.

## Proposed operations and fan-out

Corresponding SDK operations accompany these proposed HTTP contracts. Basic Source read shapes remain compatible; shared-reference lifecycle details use the new management operations.

| Operation | Contract |
| --- | --- |
| `POST /v1/shared-sources` | Capture a business key and complete payload; return shared ID and digest, 201 for creation or 200 for replay |
| `POST /v1/shared-sources/{id}/references` | Attach 1–100 scopes and perspectives; return each stable local SourceRef, 201 if any were created or 200 for complete replay |
| `GET /v1/shared-sources/{id}` | Domain evidence administrators read payload and lifecycle state; consumers read via their own SourceRefs |
| `GET /v1/shared-sources/{id}/references` | Administrators inspect actual fan-out using stable keyset pagination, default 50 and maximum 100 |
| `DELETE /v1/shared-sources/{id}/references/{scope_id}` | Idempotently revoke one reference, 204; retain other scopes and shared text |
| `DELETE /v1/shared-sources/{id}` | Administrators initiate evidence deletion, 202; GET reports durable deletion state |

Capture requires domain write permission. Attachment requires evidence-distribution permission, target-scope write permission, and a historical visibility decision. Ordinary scope access grants neither arbitrary global-ID reads nor redistribution. Unauthorized identities return 404 to avoid existence disclosure. Invalid types, formats, and visibility units return 422; oversized bodies or target sets return 413. Text retains the current Content capture limit; shared metadata and perspective are capped at 16 KiB and 4 KiB respectively. Implementation must also declare a finite total request limit in OpenAPI.

Validate and commit each reference batch atomically. Any unauthorized, cross-domain, or conflicting target rejects the whole batch without journal writes. Lock scopes in stable order and rely on database uniqueness across processes, not process-local locks. Replayed references allocate no new positions; mixed batches allocate positions only for new links. Check authorization and revocation generations inside the transaction.

Capture and attachment are separate recoverable steps. A successful capture with failed attachment leaves an unassociated payload that the caller can retry by business identity. Success does not imply completed fan-out or generation. For more than 100 consumers, the integration submits bounded batches and tracks/retries their results. There is no cross-batch atomicity or generic server fan-out framework in the first release. Management reads expose actual attachments, not estimated completion percentages.

## Reading, processing, and lineage

Resolve one bounded Source page in batches, deduplicating shared IDs before queries. Avoid per-reference queries, full-table scans, and persisted resolved-text copies. Any future cache must isolate domain, evidence version, and revocation generation; cross-request payload caching is not required initially.

Both ordinary reads and generation resolve references. Generation additionally preserves eligibility checks. Family input assembly explicitly separates the current subject from other speakers. Without a speaker mapping, group facts may remain usable but personal attribution must not be invented. Merely reconstructing a Content Source does not prove correct Profile behavior.

Cursors remain keyed by `(scope_id, binding_name)`. Memory, Profile, and Topic Memory succeed, fail, and retry independently. A failed window does not advance its cursor. A legitimately revoked row is a skippable tombstone in a journal window; success advances to the original `through`. Explicit selection of revoked evidence fails the entire request instead of silently omitting it. Storage errors, malformed payloads, and dangling references fail and retry; they are not revocation.

Check reference/domain state before a model call and recheck the same generation at artifact commit, serialized with revocation. If revocation commits first, discard the result. If artifact commit wins, it is an already-generated artifact. Preserve each family's atomic commit or idempotent recovery protocol for outputs, lineage, and cursor CAS; do not assume identical transaction structures across families. Acceptance covers each family individually.

Lineage retains the local SourceRef and resolves to the exact shared ID, version, digest, and perspective. Publishing v2 does not change v1 evidence. Explicit v2 attachments enter local journals, but do not automatically remove old conclusions; existing artifact management determines replacement or regeneration.

## Revocation and deletion

Three distinct actions must remain explicit in user-facing contracts:

1. **Unsubscribe or leave:** stop future attachments; retain authorized history and artifacts.
2. **Revoke a reference:** immediately block subsequent evidence reads, exports, and generation in that scope. Already-generated Memory, Profile, and Topic Memory remain, as do other scopes. Reauthorization does not reactivate the old reference; initially it requires an explicit new evidence version, avoiding implicit cursor replay.
3. **Delete shared evidence:** transactionally tombstone it, block new attachments and reads, then purge the text. Retain body-free identity/digest tombstones and lineage status. This does not delete all derived personal data.

The first release does not promise complete forgetting through evidence deletion. “Delete all data about this person” requires separate scope/artifact deletion before evidence deletion. Backups and previously exported copies follow deployment retention policies; immediate erasure from backups is not promised.

Deleting a scope removes its references and local state, not payloads used elsewhere. Zero-reference payloads are retained until an authorized retention operation deletes them, avoiding races between capture and attachment. Cleanup locks the shared row and rechecks final state, serializing against attachment. A reference count is at most an optimization, never the sole liveness proof. Only successful physical cleanup sets purged; tombstoned cleanup can retry.

## Migration, portability, and rollback

Existing inline Sources and default ingestion remain unchanged. Initially only new explicit shared captures use this representation. Do not scan historical text for inferred deduplication or renumber Source IDs, journal positions, cursors, or artifact references. Any future migration requires verified event identities rather than text hashes.

Deploy readers supporting both encodings before enabling shared writes. Old readers must not connect to a database using the new encoding. Accumulate storage changes in the unpublished Server revision `000`, keeping SQLite/MySQL migrations, snapshots, recovery layouts, and registrations synchronized; freeze it as `vX_Y_Z` at release. Rebuild unpublished `000` databases when the draft changes rather than promising development-database upgrades. Assign release versions and upgrade-support rules during implementation without modifying frozen migrations; use repository migrations on SQLite and supported MySQL-compatible backends.

Portable export must contain the authorized closure: a single-scope package includes only its authorized payloads and references, never other scopes' perspectives or consumer lists. Deduplicate payloads inside the package; export revoked evidence only as tombstones. Import rechecks target-domain and scope authorization and records original-to-local identity mappings. Matching external package IDs must not silently connect another tenant's existing data. Restore all artifact evidence through those mappings; reject an incomplete package atomically. The first release requires this new versioned format; incompatible older formats explicitly reject reference data rather than producing unusable packages.

Disabling new writes is not a reader downgrade. Downgrading existing data requires an offline expansion to inline Sources preserving local identity, journals, cursors, and lineage, followed by readback validation. Until that tool is implemented and verified, downgrading to old readers is unsupported.

## Cost and scale

For payload plus shared metadata size B, K consuming scopes, and reference plus perspective size R, copied evidence costs approximately `K × B`; shared evidence costs `B + K × R`, excluding indexes, backups, and generated artifacts.

For B=100 KiB, K=100, and R=1 KiB, the estimate falls from 10,000 KiB to 200 KiB: approximately 98% less evidence storage. This is arithmetic, not a benchmark. For a 200-byte message, reference/index overhead may exceed text storage. Sealing messages into bounded segments with identical visibility can reduce overhead; never combine across permission boundaries merely to improve compression.

Payload writing is O(B), fan-out O(K), and a consumption window resolves W references and U distinct payloads, where U≤W, through bounded queries. Incremental ingestion does not traverse all historical messages, scopes, or artifacts. Independent generation may still run K times and remains charged to the existing scope/purpose usage dimensions.

# Validation and rollout

This RFC claims no runtime acceptance. Implement persistence, authorization, reads, migration, and portable packages first; then integrate all three processors, perspective propagation, and real workers. Enable shared writes only after the complete workflow passes.

| Scenario | Required evidence |
| --- | --- |
| Direct chat and two-role customer call | One payload and two references; correct subject attribution; independent failure handling |
| 100-member group, ten personal consumers | One unit and eleven references including the group; no implicit processing for the other ninety |
| Join, leave, history grant, mixed visibility | No default pre-join history; no post-leave attachments; new positions for history grants; reject mixed-visibility segments |
| Three processors and restart | Independent progress and retry without loss/duplication through real spawned workers |
| Concurrent retries and batch conflict | One business identity; failed batch creates no links/positions; cross-batch state is recoverable |
| Version and perspective conflicts | Old artifacts retain v1; v2 is explicit; changed perspective cannot overwrite v1 |
| Authorization | No cross-domain access, consumer enumeration, or export bypass |
| Revocation versus generation | Revocation winning commit prevents new artifacts; windows skip tombstones while explicit selection fails; prior artifacts remain |
| Scope deletion and physical purge | Other scopes remain readable; no attachments after tombstone; cleanup resumes after failure |
| Portability and upgrade | Identity, perspective, exact evidence, and cursors survive; unknown encodings reject early; no dangling links |
| Scale matrix | B=0.2/10/100 KiB and K=1/2/10/100/1000; measure total database/index bytes, write/read p95, query counts, and peak memory |

Run an inline control on the same hardware, database version, dataset, batch sizes, and repeat count. Large-payload/many-consumer cases must reduce total database storage; query counts must not grow per individual reference within a window. Document any net increase for tiny messages and recommend evidence granularity accordingly. Set capacity thresholds from measurements, not invented latency guarantees. Validate SQLite and actual deployment backends such as OceanBase/SeekDB; mocks are not backend acceptance. Use real models to verify attribution for Memory, Profile, and Topic Memory, with controlled models reserved for failure/concurrency injection.

# Drawbacks

Three new tables, authorization, resolution, and migration increase complexity. Shared-payload failures affect multiple consumers. Small messages may not save space, and references retain O(K) fan-out. Revocation cannot retract content already sent to a model; independent generation still costs independently.

# Rationale and alternatives

- **Continue copying:** simple and compatible, but retains duplication; keep it as the existing default.
- **One scope for everyone:** mixes permissions, cursors, and profiles, losing independent consumption.
- **Transparent storage compression:** may reduce bytes, but does not define versioned references, authorization, or lifecycle.
- **Global text-hash deduplication:** conflates different events and exposes cross-tenant information; reject it.
- **Shared-stream subscriptions:** could reduce large-group fan-out, but change journal, historical authorization, and evidence lookup contracts. Defer to a separate design.

# Prior art

This builds on the repository's [Source definition and observation model](1400_source_definition_and_observation_model.md), [Source/Artifact REST API](1437_source_artifact_rest_api.md), [generation evidence access](1458_artifact_generation_source_access.md), and [scope organization](1345_scope_organization_and_agent_integration.md). Shared payloads do not collapse the distinction between evidence and artifacts or turn scope organization into an authorization grant. No unverified external product claims underpin this proposal.

# Unresolved questions

- Map deployment tenant/enterprise identities and existing distribution roles to storage domains before implementation enables writes; absent a trusted mapping, reject shared operations.
- Obtain aggregate customer unit-size, active-consumer, and membership-change statistics to recommend message versus sealed-segment granularity.
- Allocate migration/package versions, SDK names, and total HTTP request limits during implementation without weakening the specified idempotency, authorization, or round-trip guarantees.

# Future possibilities

External blob storage, media, durable server-side group fan-out, finer-grained visibility, and complete derived-data forgetting require separate extensions. Sharing extracted model results requires proof of equivalent subject semantics and permissions and is not a default consequence of shared evidence.
