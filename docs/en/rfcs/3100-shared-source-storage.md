---
title: "RFC 3100: Shared Source Storage and Independent Consumption"
description: "Store complete text segments once and let scopes generate memories through local references; reuse existing journals, cursors, and evidence history in the first release."
---

- Proposal Name: `shared_source_storage`
- Start Date: 2026-12-07
- RFC PR: [oceanbase/powercontext#3100](https://github.com/oceanbase/powercontext/pull/3100)
- Tracking Issue: [oceanbase/powercontext#3099](https://github.com/oceanbase/powercontext/issues/3099)

# Summary

Store a complete, immutable text segment as a neutral shared Source owned by no scope, and create a local Source reference in each consuming scope. Each scope continues along its own journal with existing `(scope_id, binding_name)` cursors, independently generating Memory, Profile, and Topic Memory. Share the payload, not generated results, processing progress, or model costs.

The first release accepts complete segments already prepared by the integrator. It does not manage message relationships inside a segment. A segment contains the questions, answers, and stable speaker identities needed to understand it, within one visibility boundary. PowerContext does not wait for later replies, probe group history, or create separate context links. A single consumer can keep using inline Sources.

This is a design proposal. It changes no runtime code, database, or OpenAPI and claims no completed real acceptance testing.

# Motivation

An incident discussion can matter to both a project and its participants. The project retains the cause and shared decisions; participants retain their own responsibilities. Writing the full payload separately duplicates storage, while sharing one scope mixes subjects, progress, and results.

This proposal shares the payload while keeping consumption independent. Typical uses include direct chats with multiple subjects, project discussions, and call transcripts. The business selects actual consumers: a group of 100 members does not imply 100 personal references.

## Phone call: caller and callee consume independently

In call C001, the integrator maps the stable identities of caller A and callee B. Seal the complete transcript as v1:

```text
Caller A: Please arrange for the samples to arrive Friday afternoon. That afternoon is the only time I can receive them that day.
Callee B: Yes, I will arrange delivery for Friday afternoon.
Caller A: Agreed, I will receive them Friday afternoon.
```

Store one neutral shared Source `S-call` and create one reference in each of A's and B's scopes, two references total. Both references read the complete exchange with different perspectives: A may retain their receiving arrangement, and B their commitment to arrange delivery. B's delivery commitment must not become A's responsibility, nor A's availability on that day a lasting preference. Caller/callee describe roles in this call, not employee/customer status or permanent business identities. No additional call scope is required.

Revoking A's reference stops reading or generation through that reference for A without affecting B. Application purge of `S-call` makes the payload unreadable through both references. Previously generated lawful artifacts follow their separate existing lifecycle.

## Four-person group: shared decisions and personal responsibilities

Group G contains Zhou, Lin, Chen, and Ye. The integrator seals this discussion; Ye does not speak:

```text
Zhou: Lin, can you deliver the fix next Tuesday? Chen, can you finish testing on Wednesday?
Lin: I will handle the fix and deliver next Tuesday.
Chen: I will handle testing and finish verification on Wednesday.
Zhou: Good, let us follow that schedule.
```

Store one neutral shared Source `S-group`. The business enables long-term processing for group G, Lin, and Chen, but not Zhou's personal scope; Ye has no personal consumption association either. Create three references rather than one for each of the four members:

| Consuming scope | Supported output |
| --- | --- |
| Group G | Shared schedule: fix delivery Tuesday, testing complete Wednesday; no personal Profile by default |
| Lin | Their accepted fix responsibility and Tuesday commitment; Chen's remarks provide background |
| Chen | Their accepted testing responsibility and Wednesday commitment, not responsibility for the fix |

These illustrate evidence-supported conclusions, not guaranteed model output. Initiating the schedule does not make Zhou responsible for the fix or testing, and group membership does not cause a personal profile update for Ye. The payload does not belong to group G: deleting that scope removes only its consumption records, and Lin and Chen can still read. Revoking Lin's reference does not affect Chen; application purge of `S-group` makes all references unavailable.

# Guide-level explanation

## First-release scope

| Included | Outside the first release |
| --- | --- |
| Captured, immutable, semantically complete text Content Sources | Live mutable documents, remote URLs, audio/video, arbitrary plugin objects, and Sources with internal special roles |
| One payload and multiple scope-local references | Message-level context tables, reply-graph traversal, and sealing timers |
| Neutral shared payloads; whole-segment references and revocation | Scope ownership, sentence-level filtering or revocation, built-in membership and subscriptions |
| Independent family processing, idempotent retries, evidence readback | Shared model output, global text-hash deduplication, server-side fan-out tasks |
| Required migration, export/import, and recovery | A general dead-letter framework or unified evidence-history v2 redesign |

A complete segment may also be a single message understandable without other messages. An isolated "Yes" should not be submitted as evidence of a specific commitment. When the segment cannot independently support a conclusion, the family retains only limited facts or produces a no-op; it does not invent the missing context.

## Minimal processing flow

1. **Prepare the segment.** The integrator assembles complete questions and answers, speakers, and event times, verifies that the whole segment is visible to the subject, and bounds its size. Segmentation belongs to the integrator; this RFC sets no waiting duration or preceding/following message count.
2. **Store the payload.** Write the complete segment through the shared Source endpoint with a producer namespace, stable event ID, and version, receiving a `shared_source_id`. The payload has no owning scope and does not automatically trigger processing.
3. **Create references.** Make one reference request per actual consumer with a stable `grant_id`, subject perspective, and enabled families. The server checks integration identity, target scope permission, and budget, then writes the link, local Source, journal position, and dirty intent in one transaction.
4. **Process independently.** Each family scans its local window, resolves shared payloads in batches, and assembles input for the current subject. Private and shared records use the same journal; no shared cursor is added.
5. **Commit results.** Recheck reference and payload availability before committing artifacts, evidence bindings, and the cursor atomically under the family's existing protocol. If state changed, discard the old output and reprocess remaining valid records.
6. **Read evidence back.** Artifacts retain local SourceRefs. The common reader resolves them to the complete segment's fixed version. Ordinary consumers read through their own scope references without directly accessing shared-resource endpoints.

```mermaid
flowchart LR
  I[Integrator prepares complete segment] --> S[Neutral shared payload fixed version]
  S --> A[Project scope local reference]
  S --> B[Personal scope local reference]
  A --> AP[Project family cursors and artifacts]
  B --> BP[Personal family cursors and artifacts]
```

Successful payload creation means stored evidence; successful reference creation means arrival in the target journal; successful family commit means that type of processing completed. These are distinct states.

## Perspective and complete segments

The payload holds public content, stable speaker identities, event times, and shared metadata. The reference holds the scope's subject perspective and consumption purpose without copying the payload. Every family must distinguish the current subject from other speakers; restoring text alone does not establish correct personal attribution.

When A tells B "I do not eat spicy food," A's profile can retain that preference. B's memory can retain a consideration when interacting with A, but not B's own preference. A structured assignment is not acceptance, and an Agent plan is not completed tool execution. Ambiguous identity must not produce personal attribution.

A persistent group assistant may process only the group scope. Reading a segment to answer temporarily does not automatically create a long-term Agent reference. The business must explicitly enable an Agent work scope.

The integrator must split content with different visibility boundaries into separate segments. The first release accepts coarser authorization: revocation covers the entire segment, not an individual sentence. Segments may duplicate some background; this is the tradeoff for avoiding message-level dependency management. Late replies or corrections create a new segment version without changing sealed payloads.

## Progress, budgets, and failures

Distribution progress belongs to the integrator; the local journal records what a scope actually received; a family cursor records committed processing positions. Checking 1,000 upstream messages and selecting eight segments for a person requires only those eight references. Upstream sequence numbers and local positions are not comparable.

For example, local position 101 may be a private note, 102 a shared segment, and 103 a private document. Memory may reach 103 while Profile remains at 101. A reference that does not enable a family is a no-op for that family but still advances with a successful window. A processing window is a contiguous local prefix, not a claim that adjacent segments belong to one conversation.

Reuse each family's existing window limits and evidence budget; introduce no shared-specific 4096-token default. Reference creation checks whether the entire segment individually fits every enabled family's budget. If not, return 422 so the integrator can split it into semantically complete segments and resubmit. When the combined window exceeds budget, shorten the contiguous prefix rather than skip records in the middle. Runtime rechecks after configuration changes; deterministic overflow reports the blocking position instead of repeatedly calling the model.

Temporary read or model failures do not advance the cursor and follow worker retries. The same binding cannot pass unfinished records, while other families, scopes, and writes continue. Revoked or purged records are terminal no-ops; an explicit generation request naming them fails. Digest mismatches, dangling references, and decoding failures are errors, not empty payloads or successful processing.

The first release adds no general dead-letter table or endpoint. Permanent failures require repairing underlying data. A shared reference explicitly abandoned by its operator can be revoked to unblock the window and, if needed, recreated under a new grant at a new position. This revokes the reference for all families; it does not skip only one family. Private Source failure handling retains its existing contract.

## Delivery and retries

Within the current deployment data-isolation boundary, payloads use `(producer_namespace, external_id, version)` as their stable business identity, with no scope ID. The integrating application assigns stable producer namespaces to distinguish events from different sources. A namespace identifies events, not ownership or access rights. Deployments with existing tenant isolation retain per-tenant storage and deduplication boundaries; there is no cross-tenant sharing. Replaying the same identity with the same canonical payload returns the original ID; different content returns 409. Identical text from different events must not be merged.

References are idempotent on `(scope_id, shared_source_id, grant_id)`. Retries of one delivery reuse the grant; an uncertain timeout must not produce a new grant. Changing perspective or purpose on the same grant returns 409. Replaying a revoked grant returns its current unavailable state without allocating a new position. For an existing grant, compare the complete reference request and return the existing result before applying new-reference payload availability or current budget checks; otherwise purge, revocation, or configuration changes would break retries.

A scope has at most one active reference to a shared ID. A different grant returns 409 when an active reference exists, even with identical perspective and purpose, and allocates no position. To correct perspective, revoke the old reference and create a new grant, SourceRef, and position without copying the payload. Corrected content uses a new version and shared ID with explicit references; old artifacts retain the old version, with no automatic rewrite or switch to latest. The first release has no supersedes version graph.

The integrator durably retains unfinished deliveries. An outbox transaction can record selection decisions, pending deliveries, and checked progress together, marking deliveries complete after server acknowledgment. Without an outbox, the corresponding distribution progress must not advance before successful receipt. Targets commit separately; there is no cross-scope atomicity.

Payload storage and reference creation are two steps. Failure between them leaves the payload available for retries with the original identity. The first release does not automatically collect zero-reference payloads, avoiding deletion of pending or intentionally retained segments. The integrating application explicitly purges unwanted payloads. Integrators should therefore monitor failed deliveries and unused storage.

# Reference-level explanation

## Storage and evidence contract

Shared payloads and references live in the existing database, using the existing SQLite/MySQL migration and transaction paths. The first release adds two tables:

| Table | Main contents |
| --- | --- |
| `pc_shared_source_payloads` | Shared ID; full business key and unique digest; canonical complete Content payload and digest; accepted Definition name/version, manifest fingerprint, and declaration; active/purged state |
| `pc_shared_source_links` | Consuming scope; shared ID; grant and unique digest; local SourceRef; subject perspective; purpose; pinned payload digest; active/revoked state; active-reference unique key |

The payload table has no owning or administrative scope foreign key; scope relationships exist only in the link table. Existing `pc_sources` rows store a versioned reference encoding, not a materialized payload copy. Every link has a local SourceRef, so no context rows or evidence lists without SourceRefs are needed. Journal heads, cursors, and processing intents are reused.

Each local reference Source corresponds to exactly one link. The reference encoding stores only the link identifier; the link is authoritative for perspective, purpose, and the fixed shared ID, without independently mutable copies in both places. Payload, reference identity, perspective, and purpose are immutable after acceptance; corrections require new identities. Ordinary Source writes cannot overwrite reference encodings. Revocation retains the link, local Source, and evidence binding; physical removal occurs only through deletion of the consuming scope.

Long business keys use fixed-length digests for unique indexes with full identity comparison. Equal digests with different identities return 409 rather than merge. The active-reference key is populated only while active; revocation clears it. Grant identity remains for replay. Add lookup indexes for shared IDs and scopes, and pass the MySQL index byte-budget checks for all indexes.

Store canonical Content Sources. Reference identity and perspective do not rewrite the payload. SourceEvidence retains the existing contract of local SourceRef, canonical Source material digest, Definition, and declaration. Digest computation follows existing rules, including exclusion of the server-owned handoff receipt witness. A reference-envelope digest must not replace the material digest, and perspective must not change canonical material.

New evidence bindings retain these accepted facts when references are accepted. Atomic Memory capture, verify, and rebuild use the same material binding through the common resolver and retain the existing v1 history shape. Do not add `source_evidence` v2 or backfill old histories. Implementation must verify this reuse path, not merely Source GET.

After revocation or purge, historical evidence readback exposes an unavailable, body-free state and checks history against retained identity, digest, and accepted facts. Legal revocation must not become neutral or require rereading purged content. Missing rows or digest mismatches remain errors. An unchanged history shape does not make old runtimes reference-aware; readers still need the new Source encoding.

## Reading, access, and commits

Consumers keep Source get/list and existing `scope.read` checks. Shared responses add `storage_kind=shared_reference`, shared ID, and reference state; inline uses `scope_local`. An absent field in old responses means unknown, not implicitly inline. GET returns 410 for unavailable references, ordinary list omits them, and internal journal scans still see terminal positions.

The reader fetches payloads by shared ID in batches, deduplicates within a window, avoids one query per reference, and adds no persisted payload cache. Generation carries perspective and purpose separately from the payload and preserves each segment's boundary.

Shared Source creation, direct reading, and purge are for trusted integrating applications through the deployment's existing service authentication entry point. Add no owner field, application-registration system, or per-Source ACL. Reference creation is called by a trusted integrating application and also requires target `scope.contribute`. Ordinary consumers read references with existing scope read access; scope permissions or a shared ID alone do not allow direct payload reading, redistribution, or purge. The integrator owns external historical visibility. Neutral means no scope ownership, not public access. Implementation must connect shared operations to the existing trusted service entry point and verify that ordinary scope credentials cannot call them; new routes do not automatically acquire this isolation.

Workers snapshot the fixed link identity, shared ID, and digest, then lock the corresponding rows and recheck state before committing any durable model output. Payloads only transition `active → purged`, and links only `active → revoked`; neither can revive or change perspective in place, so no authorization generation is added. A new grant creates a new link and cannot substitute for the old snapshot link. Reading and committing check the same material, with compatible lock ordering across revocation, purge, and commit. If revocation commits first, discard the whole window's old output and reprocess remaining valid records. If all records are terminal, atomically commit no-op and cursor. Previously committed lawful artifacts remain and are not automatically deleted by subsequent revocation.

Pending Profile Candidates follow the same rule. If flush or decision detects revoked or purged input, prohibit approval, clear pending, and retain an invalidation record without generated content. Advance the original window if all inputs are terminal; otherwise reprocess remaining valid records from the original after position. Recovery must not require manual rejection. This is the minimum consistency handling required by revocation, not a general review framework.

## Interfaces and lifecycle

Payload endpoints live under `/v1/shared-sources`, and consumption references under `/v1/scopes/{scope_id}/shared-source-references`. The table uses full paths and describes the proposed contract; concrete fields will be defined with OpenAPI.

| Operation | Path | Behavior |
| --- | --- | --- |
| POST | `/v1/shared-sources` | Trusted integrating application creates payload; creation returns 201, identical identity and content replay 200, different content 409 |
| GET | `/v1/shared-sources/{shared_source_id}` | Trusted integrating application reads payload or body-free purged state |
| POST | `/v1/scopes/{scope_id}/shared-source-references` | Trusted integrating application with target contribute creates link and journal record; returns local SourceRef with 201; same-grant replay returns 200; a different grant conflicting with an active reference returns 409 |
| POST | `/v1/scopes/{scope_id}/shared-source-references/{shared_source_id}/{grant_id}/revoke` | Target scope contribute permits local-reference revocation; returns state idempotently with 200 |
| POST | `/v1/shared-sources/{shared_source_id}/purge` | Trusted integrating application explicitly purges payload; clears content and sets purged in one transaction, returning completed state with 200 |

Consumers retain existing Source read endpoints. Add no reference enumeration, revoke-access, transfer, or dead-letter endpoint. Without separate context links, revoking the segment's active reference removes this scope's access to that evidence unit; it does not remove text that may be repeated in other segments.

One reference request allocates one target journal position and commits link, local Source, head, and dirty intent atomically. It locks relevant rows in the same order as revocation and purge. Purged payloads cannot receive new references. Existing-grant replay retains the creation endpoint's trusted-application and target-contribute checks, then compares the complete request and returns the original identity and current state without reauthorizing or reviving it. Only a previously unseen grant is subject to payload availability, active-reference conflict, and current budget checks; a new grant for a purged payload returns 410. If reference creation commits before purge, the reference becomes unavailable with purge. If purge commits first, creation fails without allocating a new journal position.

The first release stores only text bounded by the existing Content capture limit. Purge clears one payload row in one database transaction, with no asynchronous tombstone phase. Retain business identity, digest, and accepted Definition facts. Payload-create replay after purge compares against the retained digest and returns the original ID and purged state without restoring content. Purge changes all references' effective availability without updating every link. Generation commits must check payload state, not just the link's stored active state. Repeated purge or revoke returns 200 without restoring content or references.

Stored link state differs from effective availability: payload availability requires both an active link and an active payload; generation also requires purpose eligibility and existing family conditions. A purged payload makes even a stored-active link unavailable. GET, list, creation replay, generation, and export use the same rule and return computed `reference_state=active|revoked|purged`, with purged payloads taking precedence. Purge does not rewrite individual links.

Revocation marks relevant processing intents in the target scope dirty in the same transaction. Purge finds affected consumers through the shared-ID reverse index and marks their relevant intents in the same transaction that clears the payload. Reuse existing scheduling without adding a background fan-out framework. Workers therefore recheck pending Candidates even when no new Source arrives. Purge avoids rewriting all links, but scheduling marks still cost O(K); it is not a constant-cost single-row update. Any failure inside the transaction rolls back all changes.

Stopping a subscription stops new references only. Revocation does not delete the shared payload or previously generated lawful artifacts. Purge is not complete forgetting; derived results still use existing scope and artifact deletion flows.

Deleting a scope removes only its links and local state, not shared payloads. Shared payloads do not prevent scope deletion. Even deleting the last reference retains the payload until the integrating application explicitly purges it. The first release retains body-free tombstones for idempotency and historical verification, with no endpoint for physically deleting shared records. Scope deletion follows its complete deletion flow, removing local artifacts, history bindings, Sources, and links without leaving local artifacts that still need those links. New reference writes serialize with scope deletion: requests after deletion return 404 without creating a scope or reference; a write committed first is removed with the scope. Retention guarantees for revocation and grant replay apply while the consuming scope exists.

## Impact

| Module | Required adaptation |
| --- | --- |
| Source persistence and get/list | Two tables, reference encoding, idempotent writes, batch resolution, unavailable states |
| Journal and triggers | Reuse positions and bindings; no-op disabled or revoked records; do not pass failures |
| Memory/Profile/Topic processing | Subject perspective, segment boundaries, commit-time rechecks, Candidate invalidation recovery |
| Source evidence and Atomic Memory | Bind complete canonical material; common capture/verify/rebuild resolution; retain v1 history |
| Workers and scope deletion | Schedule affected bindings after revoke or purge; scope deletion removes local references only |
| OpenAPI and clients | New endpoints, Source responses, error codes, regenerated code |
| Migrations and portable packages | Both backends, snapshots, recovery registrations, reference and evidence-binding restoration |
| Integrators | Complete segments, subject mapping, consumer selection, historical visibility, durable delivery |

Keep existing `SubjectSourceService` copy semantics, default inline writes, and historical Source identities. Do not deduplicate historical text, change the Gateway model-traffic protocol, or add membership/subscription services.

## Migration, export, and recovery

Accumulate new structures in unpublished Server revision `000`, synchronize SQLite/MySQL, snapshots, and recovery layouts, then freeze at release. Do not modify frozen migrations. Deploy runtimes that read both inline and reference encodings before enabling shared writes. Old processes must not connect to reference-enabled databases.

Multi-scope closure packages deduplicate by shared ID. Single-scope packages contain their own references and evidence bindings, but only currently readable payloads, without exposing other consumers. Revoked or purged records still export as body-free tombstones; export must not omit them merely because ordinary Source list hides unavailable records. Separate exports and imports may duplicate payloads. Package formats must explicitly declare shared-reference support. Reject unsupported old formats before export rather than produce unrestorable packages.

Restore runs through a trusted integrating application, checks target scope permissions, and maps original shared IDs, local SourceRefs, and journal-position relationships to the target. Each independent import uses a new import namespace and new shared IDs while retaining original identity mappings. Retries of the same import reuse that namespace and mapping for idempotency. Restore each shared ID only once within a package, without connecting package IDs to existing target payloads. Neither single-scope nor multi-scope packages require a payload-owning scope. Perspective, purpose, cursors, evidence bindings, and revocation states follow the mapping. Reject the whole package if content is missing without a legitimate tombstone. Do not export generated content from invalidated Candidates. A shared record represented only by tombstones remains body-unavailable in the import target and cannot trigger new generation; this does not change the original database's payload state. If a multi-scope package contains content through a lawful active reference, restore one active payload while keeping other revoked references revoked; included content must not restore their access. Export rechecks availability rather than bypassing revocation through a history-package path.

Disabling new writes does not permit downgrading readers. Existing references need a verified offline expansion tool to become inline Sources. That tool is outside the first release, so this downgrade is unsupported.

# Cost and tradeoffs

Let B be payload plus shared metadata size, K the actual consumer count, and R each reference plus perspective. Independent copies cost approximately `K × B`; sharing costs `B + K × R`, excluding indexes, artifacts, and backups.

With B=100 KiB, K=100, and R=1 KiB, simplified evidence data drops from 10000 KiB to 200 KiB. This is storage arithmetic, not a measured result; a 100 KiB segment may not pass the enabled families' evidence budgets. Short messages or K=1 may save nothing; choose inline or appropriately sized complete segments.

Payload writes are O(B), distribution O(K), and windows batch-read distinct payloads. Models may still run K independent times. Segments may repeat background, unused payloads require explicit application cleanup, and corruption of shared content can affect multiple consumers. These are the costs of the first-release simplification.

# Validation and rollout

Implement storage, reading, access, migration, and package recovery first, then complete family and real-worker acceptance. Enable shared writes only after the complete flow works. This RFC contains no execution results.

| Scenario | Required result |
| --- | --- |
| Complete question/answer shared by project and person | One payload, two references, independent correctly attributed results, no bystander references |
| Single consumer and mixed journal | Inline remains available; shared/private records use one window; family cursors remain independent |
| Duplicate delivery and crashes | Same grant never allocates another position; replay after revoke, purge, or budget changes returns the existing state; conflicting active references under a different grant return 409; unacknowledged delivery recovers |
| Budgets and failures | Reject excessive evidence before reference write; temporary failure does not advance; permanent errors are visible and explicit revocation unblocks |
| Revocation, purge, and in-flight commits | Earlier state change prevents stale output commit; remaining valid records regenerate; all-terminal windows commit no-op |
| Pending Profile | Revoke or purge schedules rechecks without a new Source; invalidated input cannot be approved, leaves no pending blockage, and cannot reuse old generated content |
| Version and perspective correction | New payload versions do not rewrite old conclusions; perspective correction reuses payload at a new position |
| Evidence history | v1 capture/verify/rebuild preserve the same material binding; lawful tombstones remain verifiable after revoke or purge |
| Neutral storage and cleanup | Payloads have no owning scope; deleting the last consumer retains payloads; deletion serializes with new references without orphans; purge reports unavailable even for stored-active links |
| Service entry point | Trusted integrating applications can create, read, purge, and distribute; ordinary scope credentials only access or revoke their own references as authorized |
| Migration and package recovery | Restore mixed active/revoked references and tombstone-only packages without reviving access or dangling references; correct identity, perspective, progress, and history bindings; reject unknown formats early |
| Performance and models | Compare total database space, query count, write/resolve p95, lock time, and memory against inline; verify attribution with real models |

Database coverage includes SQLite and the deployed OceanBase/SeekDB. Test worker recovery with real spawned workers. Controlled models verify failure injection and concurrency, not real attribution. Performance results report payload size, actual K, hardware, database version, batches, and repetitions, with no advance savings or p95 promise.

# Rationale and alternatives

- **Continue copying.** Simple and retained for single consumers and small payloads; larger multi-consumer duplication remains.
- **Share one scope.** Mixes subjects, processing progress, and artifacts, so it cannot replace independent consumption.
- **Individual messages with context relationships.** Finer-grained but adds sealing, dependency revocation, and evidence-history complexity; choose complete segments initially.
- **Share model output.** Different subjects have different semantics and purposes; correctness needs separate justification.
- **Transparent compression or global text deduplication.** Compression does not express reference lifecycle; global text deduplication conflates distinct events with identical wording.

# Prior art

Follow the [Source definition and observation model](1400_source_definition_and_observation_model.md), [Source/Artifact REST API](1437_source_artifact_rest_api.md), [unified generation evidence reading](1458_artifact_generation_source_access.md), and [scope organization model](1345_scope_organization_and_agent_integration.md). Shared storage does not change the distinction between Sources and artifacts.

# Unresolved questions

- Determine recommended segment sizes from actual payload sizes, consumer counts, and repeated-background rates; establish whether net storage savings exist.
- Define OpenAPI total request limits, reference-metadata limits, SDK method names, and portable-package versions during implementation. Keep them bounded and cover the complete write/read/recovery flow.
- Verify existing v1 evidence-resolver adaptation for references and legitimate tombstones, and each family's budget and review behavior. These are acceptance gates before enabling writes.

# Future possibilities

Message-level context, granular revocation, automatic cleanup, server-side subscription fan-out, per-family dead-letter handling, external blob stores, and shared model extraction can be proposed separately when needed. None is a first-release dependency.
