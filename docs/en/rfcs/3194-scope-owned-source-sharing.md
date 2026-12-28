---
title: "Scope-owned Source sharing"
description: "An original stays in its Scope. Consumers receive references through direct sharing or subscriptions and manage their own processing and evidence."
---

- Proposal Name: `scope_owned_source_sharing`
- Start Date: 2026-12-11
- RFC PR: [oceanbase/powercontext#3194](https://github.com/oceanbase/powercontext/pull/3194)
- Tracking Issue: [oceanbase/powercontext#3099](https://github.com/oceanbase/powercontext/issues/3099)

# Summary

**Source sharing extends data reuse in PowerContext.** One Scope stores the original. Other Scopes register their own references and process them alongside their own material. The originating Scope retains the original identity and responsibility for purging the body. Each consuming Scope manages its own SourceRef, evidence binding, journal position, processing cursors, and Artifacts.

Direct sharing selects one original and one or more consuming Scopes. A subscription starts at the current end of the originating Scope's journal and examines subsequent entries in order. Both deliver a reference to the entire Source. References cannot be shared again. Distribution requires no model call or advance selection of Artifact types.

This proposal adds one table, `pc_sources_subscriptions`, and five HTTP operations. It extends the storage and access contracts for Sources, Scopes, and pending candidates.

# Motivation

One call transcript lets a recipient remember when to receive samples and a sender remember a delivery commitment. An agent execution trace can support both a project retrospective and a personal work review. Consumers reuse the same evidence, generate Artifacts independently, and account for model usage separately.

Applications give Scopes meanings such as person, group, or project. Any Scope can write originals and receive references from multiple Scopes. Many people can subscribe to a group, and one person can subscribe to many groups. Group membership, Scope hierarchy, and names in messages never create subscriptions or confer access automatically.

# Guide-level explanation

## Choose the unit of sharing and the consumer's perspective

The integration chooses the boundaries of a Source. It can capture one message, a complete discussion, or a log excerpt. If a whole day of group chat is stored as one Source, each matching consumer can read the entire day. To distribute by discussion, split the material before capture and keep enough context to understand who is responsible for what. Sharing never splits sentences or rewrites the body.

| Field | Role | When to supply it |
| --- | --- | --- |
| `scope_id` | Scope receiving the reference | In each direct share target or in the subscription path |
| `subject_id` | Whose perspective to use for this reference | Required for `related` subscriptions, optional for direct sharing and `all` subscriptions |
| `purpose` | A relevance hint for Artifact generation | Optional. It does not control subscription matching, read access, or Artifact types, and cannot guarantee strict filtering of facts by a model |
| `metadata.related_subject_ids` | Subjects identified by the integration for matching the whole original under `related` | Include with the original for subject-based distribution. The list cannot identify speakers |

When capturing an original, `scope_id` identifies the originating Scope. A project can receive the record with just `{"scope_id":"project-x"}` as the direct share target. Without a `subject_id`, apply each Artifact's own rules without inferring a person's identity from the Scope name. The first delivery fixes the perspective of that reference. Keep `subject_id` and `purpose` unchanged on retry.

## Share a call transcript once

The application stores a call as `content/call-17` in `call-review`. The integration has verified the speakers and retains their application IDs in the transcript.

- Lin (`u17`) says, “I will be at the warehouse on Friday afternoon and can receive the samples.”
- Chen (`u42`) says, “Great, I will arrange delivery for Friday afternoon.”

Call `POST /v1/scopes/call-review/sources/content/call-17/share`.

```json
{
  "targets": [
    {"scope_id": "personal-lin", "subject_id": "u17"},
    {"scope_id": "personal-chen", "subject_id": "u42"}
  ]
}
```

Each person reads the same transcript through their own SourceRef. Lin's memory can record the receipt arrangement and Chen's the delivery commitment. If the transcript only labels the speakers “A” and “B” and they cannot be mapped to application IDs, leave attribution unknown. Purpose, related subjects, and caller or callee roles cannot establish who made a commitment or justify a personal Profile update.

Writing the original and sharing it are separate steps. If delivery to Lin succeeds and delivery to Chen temporarily fails, retry Chen with the original SourceRef. Neither consumer can browse other calls through this reference.

## Subscribe to a four-person group

Zhou, Lin, Chen, and Ye discuss work in `group-G`. The group journal is at 100. The application creates separate subscriptions for Lin and Chen. For Lin it calls `PUT /v1/scopes/personal-lin/source-subscriptions/group-G`.

```json
{"expected_revision": 0, "rule": "related", "subject_id": "u17"}
```

The integration captures discussion M1 through the existing `POST /v1/sources/content` operation and explicitly marks it for automatic distribution.

```json
{
  "scope_id": "group-G",
  "source_id": "M1",
  "content": "Lin (u17) says, I will fix login. I usually prefer text.\nChen (u42) says, I will test the fix. I usually prefer voice.",
  "metadata": {"publish_to_subscribers": true, "related_subject_ids": ["u17", "u42"]}
}
```

| Group position | Material marked for distribution | `related_subject_ids` | Lin | Chen |
| --- | --- | --- | --- | --- |
| 101 | M1, Lin fixes login and Chen tests | `["u17", "u42"]` | Deliver | Deliver |
| 102 | M2, Chen adds test results | `["u42"]` | Skip | Deliver |

`all` receives every subsequent eligible original marked for distribution. `related` also requires `subject_id` to match an element of `related_subject_ids` exactly. Missing or empty arrays and arrays containing a non-string or blank item never match. The integration supplies trusted subject IDs.

After examining 102, both subscriptions have watermark 102. Lin receives one reference and Chen two. Zhou and Ye have no subscription. The group can process its originals directly without subscribing to itself.

## Mix material within a Scope

Suppose one processing binding in `personal-lin` has cursor 40 and selects the window `(40, 43]`.

| Position in Lin's Scope | Material | Scope supplying the body |
| --- | --- | --- |
| 41 | Ordinary note “Go to the book club at 8 pm on Friday” | `personal-lin` |
| 42 | Call reference `call-review/content/call-17` | `call-review` |
| 43 | Group reference `group-G/content/M1` | `group-G` |

Each reference's perspective applies only to the material it identifies. Chen also receives the call and M1 but cannot see Lin's private note. Combine facts only when evidence connects them. The receipt and book club can share a Friday schedule. The adjacent group discussion does not become part of the delivery conversation.

This cursor advances from 40 to 43 only when its Artifact family meets the commit conditions. A temporary failure before commit resumes at 40. Check durable state when the commit outcome is uncertain. Other bindings and Scopes advance independently.

```mermaid
flowchart LR
  O["Originating Scope writes a Source"] --> H["Origin head, written through"]
  H --> W["Subscription watermark, examined through"]
  W -->|Match| R["Register reference in consuming Scope"]
  O -->|Direct share| R
  R --> J["Consuming Scope journal"]
  P["Consumer's ordinary material"] --> J
  J --> C["Per-binding cursors, processed through"]
  O --> F["Originating Scope can process independently"]
```

## How Artifacts reuse the same material

Sharing preserves the entire original and the origin, timing, and perspective of each reference. Each Artifact family selects facts according to its own rules. For Lin's reference to M1, reasonable results include the following.

| Artifact | What to extract from M1 |
| --- | --- |
| Atomic Memory | Lin fixes login and Chen tests it. Preserve their collaboration and distinct responsibilities |
| Profile | Lin generally prefers text. Never attribute Chen's preference for voice to Lin |
| Topic Memory | Organize development and testing around the login fix, retaining both roles |

A new Artifact family consuming Content reuses the consuming Scope's window reads, reference resolution, evidence checks, and cursor commits. It applies its own policy to eligible material. No changes to sharing or subscription APIs or repeat delivery per family are required. The family's starting cursor determines where processing of historical inputs begins.

## Scopes used only for storage and distribution

Add `processing_enabled` to `pc_scopes`. Creation defaults to `true`. Updates use `expected_version` and preserve the current value when omitted. Reads and recovery preserve this setting. Global configuration and family policies still apply when enabled.

With `false`, storage, reads, direct sharing, incoming and outgoing subscriptions, manual Artifact writes, and reads of existing Artifacts remain available. Automatic scheduling, startup backlog discovery, explicit generation, and flush skip or reject Source-driven processing without marking it successful or advancing cursors.

When Dream and Source processing share a queue, the worker checks the request at the front before starting an attempt. While Source processing is paused, a Dream that selects only existing Artifacts can run without advancing the Source cursor. A Dream that selects Sources directly stays queued until processing resumes, without spending an attempt.

Serialize processing admission, commits, and switch changes against the Scope version. If disabling wins, discard in-flight output and retain pending work. Committed results remain, and already dispatched model requests may still run. Reenabling resumes from existing cursors and dirty intents without redelivery.

# Reference-level explanation

## Eligible material in the first release

Direct sharing and subscriptions both require a persisted, `active`, generation-eligible ordinary Content original. Use the [public read representation](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/records.py#L932) to check that the body is nonblank text, such as a message, a complete transcript, or a bounded log excerpt.

- Exclude JSON objects, arrays, and their fully serialized text forms, Working Notes, internal lineage, system Work records, confirmed or unverified handoff receipts, dynamically read external material, and references. Never resolve SourceRefs or ArtifactRefs embedded in the body against namesakes in the consuming Scope.
- `POST /v1/scopes/{scope_id}/sources` can create ordinary text for direct sharing. The server assigns `source_id`. Retain the returned SourceRef because repeated creation does not deduplicate events.
- Use Content capture for stable IDs, subscriptions, or reply links. Retry with the same ID, body, and metadata. Only Source metadata counts. Fields inside the body have no effect. Only a boolean `true` in `publish_to_subscribers` enables automatic distribution. Explicit share requires no such marker.
- Existing [subject-sources](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/scope/subject_sources.py#L129) writes an ordinary Source in each of two Scopes. Choose dual writes or reference sharing for a given business event. Existing copies remain independent, with no automatic conversion or purge when another copy is cleared.

## Identity, storage, and delivery

[SourceRef](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/sources/models.py#L73) remains `(source_type, source_id, locator?)`. The original identity is `(source_scope_id, source_type, source_id)`. The consuming Scope registers the reference as a `content` Source with its own identity, journal position, and evidence binding. Reject self-delivery. Reciprocal subscriptions skip references in both directions.

### Extend `pc_sources`

Retain the [existing table](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/tables.py) primary key and `(scope_id, journal_position)` uniqueness. Add six columns.

| Field | Meaning |
| --- | --- |
| `origin_scope_id`, `origin_source_type`, `origin_source_id` | Complete original identity. All three are null on ordinary records and present on references |
| `origin_key` | Null on ordinary records. References store the SHA-256 of the tuple above as `BINARY(32)` |
| `source_state` | Defaults to `active`. A purged original becomes `purged`. Reference rows stay `active` and reads recheck the original state and authorization |
| `share_frozen` | Defaults to `false`. The first delivery freezes the original. References retain `false` |

In table order, encode each field as a four-byte big-endian byte length followed by its UTF-8 bytes. Hash the concatenation. A reference's `source_id` is `ref:` plus lowercase hexadecimal `origin_key`. Add uniqueness on `(scope_id, origin_key)` for non-null keys and a reverse index on `origin_key` to avoid indexing three maximum-length strings together. Compare the full tuple on a hit. A hash collision or an ordinary Source occupying the reference ID produces `identity_conflict` without overwriting the row.

Originals retain their encoding. A reference `payload` contains only the versioned reference encoding, optional `subject_id` and `purpose`, first delivery method (direct or subscription revision), and authorization basis. Its `pc_source_evidence_bindings` record binds the original material digest, Definition, and declaration. The origin tuple locates the original. Never hash the envelope as the body or rewrite historical evidence using today's definitions.

Commit each target independently. The first delivery freezes the original, registers the reference and evidence, allocates a journal position in the consuming Scope, and sets dirty intent in one transaction. Subscription delivery also updates its watermark atomically. All writes must preserve the frozen body, metadata, and generation eligibility, including in-place receipt upgrades. Identical replays are allowed. Content changes require a new identity. Only purge may clear the original.

Each consuming Scope has at most one reference to an original. When direct sharing races a subscription, the first successful delivery fixes the perspective and authorization. If that authorization is still valid and `subject_id` and `purpose` match, return the existing reference and position in the consuming Scope. Different context produces `context_conflict`. Retries cannot add grants, replace revoked ones, or advance the consumer journal again.

### Add `pc_sources_subscriptions`

Each Scope pair has one current revision. Retain older revisions for draining and retries. Index by originating Scope for distribution.

| Field | Meaning |
| --- | --- |
| `target_scope_id`, `source_scope_id`, `revision` | Composite primary key. Revisions increase monotonically per Scope pair |
| `rule` | Delivery rule `all` or `related`. The server alone writes `stopped` to record a stop |
| `subject_id`, `purpose`, `authority` | Subject perspective, optional purpose hint, and authorization basis. `related` requires `subject_id` |
| `start_after`, `stop_after` | Origin journal interval `(start_after, stop_after]` with a null end for an open interval |
| `distribution_watermark` | Origin position examined through, initially `start_after` |
| `blocked_position`, `blocked_reason` | Blocked position and reason, indicating terminal revocation when applicable |
| `conflict_count`, `last_conflict_position`, `last_conflict_reason` | Permanent conflict count, last position, and reason |

## Subscription progress

Each change locks the originating journal head at position H. PUT and stop check `expected_revision`. The first PUT specifies 0. Each accepted change creates the next revision.

| Operation | Boundary and behavior |
| --- | --- |
| Subscribe or resubscribe | Start after H. Skip messages from the stopped period. Use explicit share for history |
| Change the rule | End the old revision at H and start the new one after H. Drain the old interval first |
| Stop voluntarily | End the old revision at H and add a `stopped` revision recording the empty interval `(H, H]`. Drain the old interval. The worker never scans the stop revision |

Stopping revision 7 makes 8 current. A delayed `PUT(expected_revision=7)` returns 409. Resubscription requires 8. Return the saved boundary only when the same principal repeats the same request and expected revision for the same Scope pair and the current revision still represents that change. A replay never renews authorization. Other stale requests return 409. A retried stop cannot stop a new subscription.

The worker scans the internal journal in origin order after the watermark, bounded by the revision interval and the current scan ceiling. Public lists hide unavailable material and cannot drive distribution.

| Result | Handling |
| --- | --- |
| New delivery or an identical valid reference | Commit the delivery result and advance the watermark |
| Reference, unmarked, ineligible, purged, or unmatched item | Advance only the watermark |
| Identity conflict, context conflict, or invalid grant on an existing reference | Preserve the original row, record a permanent conflict, and advance. GET exposes the conflict summary |
| Missing or corrupt row, digest error, temporary authorization or storage failure | Record the blocked position, keep the watermark, and retry after recovery |
| This revision's grant was revoked or expired | Terminate this revision at the actual watermark without draining. Other valid revisions can proceed |

Delivery, revision changes, and purge lock participating Scope heads in a consistent order, then subscriptions and originals. Recheck interval, watermark, authorization, and original state before commit. Reciprocal subscriptions follow the same lock order. Notifications only accelerate work. Startup and periodic scans resume from durable watermarks. Distribution calls no model, and consumer processing failures never rewind distribution.

## Authorization, departure, and purge

With access control enforced, an application initiating share or PUT needs `scope.admin` and `scope.read` on the originating Scope plus `scope.contribute` on the consuming Scope. Administrative rights alone do not grant content reads. Inspecting a subscription requires `scope.read` on the consuming Scope. An administrator of either Scope may stop it. Only an administrator of the originating Scope may purge an original.

On the first direct delivery and each new subscription revision, the server records the initiating principal and the [role binding IDs](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/authz/models.py#L258) used for authorization as `authority`. A reference delivered by subscription inherits that revision's grant. Each reference retains just the grant from its first delivery. At delivery, the worker checks its service identity's origin read and target contribute permissions as well as the original grant. Reading a reference requires read access to the consuming Scope and a valid original grant. Processing, commit, and review also recheck the original grant. Authorization checks and revocation take effect in commit order. Before accepting a request, reject any authorization method that cannot be reliably revalidated later.

The application maps departure to revocation of the corresponding binding. Consumers requiring independent revocation must use distinct grants. Neither `subject_id` nor the distribution marker confers access. Deployments with access control disabled retain the trust boundary of their environment and do not provide per-member revocation. Deployment or authorization mode changes must never silently adopt old grants.

Suppose the group journal reaches 110. Lin's subscription has examined through 101 and delivered M1.

| Event | Positions 102 through 110 | M1 already delivered |
| --- | --- | --- |
| Lin voluntarily calls stop | Drain while authorized, then stop | Still readable and eligible for processing |
| Departure revokes the original grant, or the grant expires | Stop even while draining | References relying on this grant become immediately unreadable. No further processing or approval of old candidates |
| The group purges only M1 | Distribute other messages as usual | M1 references become unreadable for everyone |

Revocation immediately affects reference reads and processing. Subscription GET reports the worker's last check. If the watermark has caught up with the origin, the worker detects revocation when new records are waiting for distribution. It then records `blocked_reason=authority_revoked` and sets `blocked_position` to the position after the watermark. If the origin stays idle, the termination reason may remain empty indefinitely. An empty reason does not establish that the grant is valid.

After a new grant, explicitly resubscribe from the head at that time. Reauthorization or a share retry cannot revive old references. Committed Artifacts have independent lifecycles. Removal of derived personal data requires separate action.

## HTTP operations

Reuse existing Source writes, Scope management, Source lists, and individual reads. The five operations below are proposed.

| Operation | Behavior |
| --- | --- |
| POST `/v1/scopes/{scope_id}/sources/{source_type}/{source_id}/share` | Deliver references from the originating Scope to the specified `targets` |
| POST `/v1/scopes/{scope_id}/sources/{source_type}/{source_id}/purge` | Idempotently clear an eligible original in this Scope and retain a tombstone |
| PUT `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}` | Create, change, or reestablish a subscription in the consuming Scope |
| GET `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}` | Page through revisions, intervals, watermarks, blockages, termination reasons, and conflict summaries |
| POST `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}/stop` | Stop future automatic reception and return the stop boundary and new revision |

Share requires a nonempty, bounded target list. A missing original returns 404. Check for tombstones first. Repeated purge returns 200 and share reports `failed/source_purged` for every target. Then check eligibility for remaining records, rejecting ineligible originals and references. A valid batch returns 200 with per-target `delivered`, `existing`, or `failed` results. Success includes the target SourceRef and position. Failures identify self-delivery, identity or context conflicts, or invalid authorization. Retry the original identity and same targets after a lost response.

PUT returns 201 on creation, 200 on changes or replays, and 409 on version conflicts. Successful stop and purge return 200. Read responses distinguish `storage_kind=inline|scope_reference`. References also include the originating Scope, original SourceRef, and resolved `reference_state`. Insufficient access returns 403. After authorization, reading a purged original or its reference returns 410. Lists hide unavailable items. Processing reads a contiguous journal window at its original positions before excluding confirmed unavailable items from model input. With processing enabled, an entirely invalidated window commits progress as an empty window without calling the model. Temporary verification failures return retryable errors.

## Reading context and ordering facts

[GenerationSourceAccess](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/generation_sources.py) and processing paths that read stored records directly follow the same reference resolution rules. Resolution preserves the consumer’s SourceRef, origin identity, original position and times, and consumption perspective. Each family reads the fields in its declared projection. Evidence locators and processing progress use positions in the consuming Scope.

**Delivery order does not determine which fact is newer.** Compare explicit effective or event time first, then original recording time. Without comparable times, use original positions only within the same originating Scope. Across origins, arrival order alone cannot justify replacing a fact. Apply this rule to [Atomic Memory time comparisons](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/artifacts/atomic_memory/extraction.py#L68) as well. If entry 52 in a delivery group says “a colleague will receive it”, backfilling entry 51 “I will sign for it myself” must not override it.

Processors that support context may read at most one explicit predecessor for each eligible new input. A predecessor only helps interpret the current item. Incremental plugins receive only eligible Sources in the current window. Previously consumed context is never delivered again as new input.

The application writes a confirmed SourceRef from the same originating Scope into `metadata.context_ref`, for example `{"source_type":"content","source_id":"Q"}`. For a reference, the consumer must already hold a reference to Q at or before the current window ceiling. The grant, body, and processing eligibility must still be valid. Apply the same checks to Q in the same Scope when processing originals.

Count the predecessor against the same window's item, text, and model budgets. Deduplicate by original identity without recursion, automatic sharing, or new journal entries. With no eligible predecessor or insufficient budget, infer no commitment from an isolated “yes”. Retry temporary failures or corruption. Follow existing family rules for progress without a conclusion. A late predecessor never triggers replay of a consumed window.

## Commit, review, and concurrent purge

An [Atomic Memory recheck](https://github.com/oceanbase/powercontext/blob/95e8664fcb365a2958b52670d6a3ffa39f304c29/src/powercontext/builtin/artifacts/atomic_memory/one_pass.py#L302) can cite other evidence from the initial window. Before each model call, revalidate every Source the turn will send or reuse, including conversation history and explicit predecessors. Check for purged originals and for revoked or expired grants recorded at the first delivery of each reference. On confirmed loss of access to any input, discard the old conversation and gather evidence again from the original cursor. Hold no locks during model calls.

At commit and review, revalidate every Source actually shown to the model, including uncited material. For each pending candidate version, store these inputs' SourceRefs in the consuming Scope, original identities, and evidence digests separately in the [existing candidate record](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/candidates.py#L366) without copying bodies. Formal citations list only the supporting evidence. Pre-upgrade pending candidates lacking complete input records retain their original review contract. Never fabricate historical inputs.

Suppose the model saw predecessor Q and reply R but the candidate cites only R. Approval must check Q even after a restart. The verification result determines what happens next.

- **Q is purged or loses authorization before the cursor advances.** Discard the old output and reread valid material from the original cursor. If a candidate is pending, as with a `review_required` Profile, invalidate it and clear the pending pointer in one transaction while preserving the cursor and pending work. Do not consume the entire window through ordinary review rejection.
- **Q is purged or loses authorization after the candidate is stored and the cursor advances.** Reject the candidate at approval using the existing rejection flow and record the reason. Neither rewind the cursor nor automatically redo the consumed window.
- **Temporary verification failure.** Preserve pending status or the original cursor and retry after recovery. Already committed Artifacts remain.

Purge clears only the original body, retaining identity, digest, and body-free Definition and declaration evidence. Reject purge through a reference. If purge commits first, subsequent delivery fails. If delivery commits first, the reference then becomes unavailable. Retried writes cannot resurrect tombstones. Use the reverse index to notify affected Scopes. Notifications cannot replace commit-time checks.

Evidence capture, [batch verification](https://github.com/oceanbase/powercontext/blob/95e8664fcb365a2958b52670d6a3ffa39f304c29/src/powercontext/builtin/persistence/atomic_memory_evidence.py#L302), and rebuild follow the same resolution rules. A batch may reuse material by complete original identity. Each Artifact revision retains its own SourceRefs in the consuming Scope and its citation order. Read-only verification uses a consistent snapshot or an exclusive maintenance transaction without locking business rows. For a tombstone, report the body as purged and check only the historical binding. Verify all other evidence normally. Missing or corrupt records remain errors.

## Retention, migration, and recovery

The first release clears bodies only through purge, retaining the original identity and tombstone. It provides no operation to physically delete an original, delete a Scope, or remove an individual reference.

Any future physical deletion operation must reject deletion with `source_in_use` while an original or tombstone is still referenced, or while the Scope being deleted owns referenced originals or has associated subscriptions. Cleanup of a consuming Scope must first handle its subscriptions, references, evidence, and processing progress while retaining originals in other Scopes.

Existing `pc_sources` rows have null origin columns and `origin_key`. Existing bodies, SourceRefs, journal positions, and historical evidence remain unchanged. At implementation, follow the [migration guide](../docs/operate/database-migrations.md) and fold changes into unpublished cumulative revision `000`. Update SQL, snapshots, native recovery layouts, and registrations together. Upgrade all read, write, evidence, and recovery paths before enabling sharing. Once references or tombstones exist, neither mix old readers nor downgrade directly.

[Recovery bundles](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/portability/bundle.py) must include all dependencies. Restore Scopes, processing settings, originals, and tombstones first. Then restore references, evidence, candidate inputs, original journal positions, heads, processing cursors, and subscription revisions and watermarks. Preserve undrained origin intervals and revalidate authorization before use. Never call share to reallocate positions. In the first release, reject single-Scope imports or exports with missing dependencies and Scope renames affecting shared identities before writing.

## Implementation acceptance

| Scenario | Required behavior |
| --- | --- |
| Call and group | Store one original. Both consumers read the whole body with independent perspectives. Delivery works without `purpose`. Match entire group records by subject. Never automatically distribute unmarked messages or existing dual-write copies |
| Mixed processing | Mix an ordinary note with call and group references in one window. Perspectives do not affect adjacent inputs. Each family commits progress independently. Distribution continues when processing is disabled |
| Artifact reuse | Exercise an incremental plugin with ordinary Sources and shared references. Process Q, then R referring to Q, for a total of two items. Ineligible inputs cannot trigger context reads |
| Concurrency and retry | Concurrent direct and subscription delivery creates one reference. Reciprocal subscriptions never loop. Permanent conflicts do not block later positions |
| Subscription changes | Test delayed PUT after stop, stop retry after resubscription, lost notification, and restart. Revocation interrupts draining. A new grant never revives old references |
| Context and time | Missing context never expands access. Backfilled history never overrides newer facts. Exclude structured Work records |
| Purge and review | Cover revocation between model turns, purge during generation, approval attempts after purge of an uncited input and restart, pending candidates with and without cursor advancement, and original identity replay |
| Batch verification | Two revisions cite the same material in different orders. After purging one item, verification and rebuild preserve each revision’s citation order and remaining evidence |
| Recovery and compatibility | Existing data remains readable. Purge retains tombstones and reference identities. Restore evidence, authorization dependencies, and both kinds of progress. Reject missing dependencies early |
| Real execution | Validate long identities, indexes, and concurrent lock order on supported databases. Use real workers and models for independent generation, restart recovery, and per-consumer usage. Test transcripts with and without confirmed identities. Distinguish retaining collaboration facts from misattributing another person’s preferences |

# Drawbacks

Consumers depend on retention of original records. A single purge affects all references. Families that use models still make separate calls for each consuming Scope. For short messages, reference and index costs may exceed body storage savings.

With N new entries and S subscriptions, scanning requires up to O(N×S) checks. Direct delivery to K targets costs O(K). Purge notifications scale with the number of references. Compare against storing bodies in each Scope using identical messages and consumers. Cover short messages, long segments, and different consumer counts. Report bytes for bodies, references, evidence, and indexes separately, along with catch-up throughput.

# Rationale and alternatives

Independent retention or deletion requires independent copies. Scanning another Scope directly lacks delivery records in the consuming Scope and stable windows. A global body pool would change Source ownership. Scope journals support both direct sharing and subscriptions.

# Prior art

[SourceRepository](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/sources.py) already allocates positions and binds evidence per Scope. [SourceCursorRepository](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/cursors.py) saves progress by `(scope_id, binding_name)`. [Backlog discovery](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/runtime/processing_discovery.py) supports existing scheduling. Cross-Scope resolution and subscription distribution require new implementation.

# Unresolved questions

Determine the share target limit, distribution batch size, and context budget from real database and model acceptance, then publish them in the contract.

# Future possibilities

Evaluate individual reference release, automatic historical backfill, multilevel context, and cross-Scope evidence resolution for structured material as needs arise.
