---
title: "Scope-owned Source sharing"
description: "An original stays in its Scope. Consumers receive references through one-time sharing or subscriptions and manage their own processing and evidence."
---

- Proposal Name: `scope_owned_source_sharing`
- Start Date: 2026-12-11
- RFC PR: [oceanbase/powercontext#3194](https://github.com/oceanbase/powercontext/pull/3194)
- Tracking Issue: [oceanbase/powercontext#3099](https://github.com/oceanbase/powercontext/issues/3099)

# Summary

**Source sharing extends data reuse in PowerContext.** One Scope stores the original. Other Scopes register references in their own Source journals. The originating Scope retains the original identity and responsibility for purging the body. Each consuming Scope manages its own SourceRef, evidence binding, journal position, processing cursors, and Artifacts.

Use `POST /v1/source-subscriptions` for one originating Scope and one or more consuming Scopes. Supply `source_id` to deliver a reference to that single original synchronously without writing to the subscription table. Omit `source_id` to subscribe from the current journal head. By default, subscribers receive all subsequent originals eligible and marked for distribution. Both paths deliver a reference to the entire Source. References cannot be shared again. Distribution requires no model call or advance selection of Artifact types.

**Sharing permissions govern delivery.** Once delivered, references follow the consuming Scope’s existing permissions for reads and processing. Stopping a subscription or revoking delivery permission preserves delivered references. Purging the original invalidates all references to it.

After a Scope receives a shared reference, new inputs are grouped by originating Scope by default. Atomic Memory, Topic Memory, Profile and Experience share Source window selection. Each family tracks progress for its own origins.

This proposal adds one table, `pc_sources_subscriptions`, and four HTTP operations. It extends the storage and access contracts for Sources, Scopes, and pending candidates. Per-origin cursors reuse `pc_source_cursors.cursor` without adding tables or columns.

# Motivation

One call transcript lets a recipient remember when to receive samples and a sender remember a delivery commitment. An agent execution trace can support both a project retrospective and a personal work review. Consumers reuse the same evidence, generate Artifacts independently, and account for model usage separately.

Applications give Scopes meanings such as person, group, or project. Any Scope can write originals and receive references from multiple Scopes. Many people can subscribe to a group, and one person can subscribe to many groups. Group membership, Scope hierarchy, and names in messages never create subscriptions or confer access automatically.

# Guide-level explanation

## Choose the unit of sharing and the consumer's perspective

The integration chooses the boundaries of a Source. It can capture one message, a complete discussion, or a log excerpt. If a whole day of group chat is stored as one Source, each matching consumer can read the entire day. To distribute by discussion, split the material before capture and keep enough context to understand who is responsible for what. Sharing never splits sentences or rewrites the body.

| Field | Role | When to supply it |
| --- | --- | --- |
| `source_scope_id` | Scope holding the original | Required on every call to the subscription endpoint |
| `source_id` | ID of the original to share once | Omit for an ongoing subscription. Empty strings, whitespace-only strings, and `null` are invalid |
| `targets[].scope_id` | Scope receiving the reference | Required for each target. Each Scope may appear only once per batch |
| `targets[].rule` | Which material to receive | Defaults to `all` on first subscription. Choose `related` to receive only originals related to a specific subject |
| `targets[].expected_revision` | Expected subscription revision for that target | Optional on first subscription. Supply the current revision to change or restart a subscription |
| `targets[].subject_id` | Whose perspective to use for this reference | Required for `related` subscriptions, optional for one-time sharing and `all` subscriptions |
| `targets[].purpose` | A relevance hint for Artifact generation | Optional. It does not control subscription matching, read access, or Artifact types, and cannot guarantee strict filtering of facts by a model |
| `metadata.related_subject_ids` | Subjects identified by the integration for matching the whole original under `related` | Include with the original for subject-based distribution. The list cannot identify speakers |

When capturing an original, `scope_id` identifies the originating Scope. For a one-time delivery or a first subscription with the default rule, the project only needs `{"scope_id":"project-x"}` as its target. Without a `subject_id`, apply each Artifact's own rules without inferring a person's identity from the Scope name. The first delivery fixes the perspective of that reference. Keep `subject_id` and `purpose` unchanged on retry.

## Share a call transcript once

The application stores a call as `content/call-17` in `call-review`. The integration has verified the speakers and retains their application IDs in the transcript.

- Lin (`u17`) says, “I will be at the warehouse on Friday afternoon and can receive the samples.”
- Chen (`u42`) says, “Great, I will arrange delivery for Friday afternoon.”

Call `POST /v1/source-subscriptions` with the original ID.

```json
{
  "source_scope_id": "call-review",
  "source_id": "call-17",
  "targets": [
    {"scope_id": "personal-lin", "subject_id": "u17"},
    {"scope_id": "personal-chen", "subject_id": "u42"}
  ]
}
```

Each person reads the same transcript through their own SourceRef. Lin's memory can record the receipt arrangement and Chen's the delivery commitment. If the transcript only labels the speakers “A” and “B” and they cannot be mapped to application IDs, leave attribution unknown. Purpose, related subjects, and caller or callee roles cannot establish who made a commitment or justify a personal Profile update.

Writing the original and sharing it are separate steps. If delivery to Lin succeeds and delivery to Chen temporarily fails, keep the same `source_scope_id` and `source_id` and retry only Chen’s target. Neither consumer can browse other calls through this reference.

## Subscribe to a four-person group

Zhou, Lin, Chen, and Ye (`u55`) discuss work in `group-G`. The group journal is at 100. The application calls the same `POST /v1/source-subscriptions`, omitting `source_id` and the revision for these first subscriptions. Lin requests only related material. Chen uses the default rule, `all`.

```json
{
  "source_scope_id": "group-G",
  "targets": [
    {"scope_id": "personal-lin", "rule": "related", "subject_id": "u17"},
    {"scope_id": "personal-chen"}
  ]
}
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
| 102 | M2, Ye adds the schedule | `["u55"]` | Skip | Deliver |

`all` receives every subsequent eligible original marked for distribution. `related` also requires `subject_id` to match an element of `related_subject_ids` exactly. Missing or empty arrays and arrays containing a non-string or blank item never match. The integration supplies trusted subject IDs.

After examining 102, both subscriptions have watermark 102. Lin receives one reference and Chen two. Zhou and Ye have no subscription. The group can process its originals directly without subscribing to itself.

Suppose Lin also needs message `M80` at group position 80. Use the same endpoint with `source_scope_id="group-G"`, `source_id="M80"`, and target `{"scope_id":"personal-lin","subject_id":"u17"}`. The first delivery appends a reference to Lin’s journal. The subscription rule, revision, and watermark stay unchanged. The worker checks group position 103 next.

## Processing multiple origins in one Scope

Suppose Lin’s Atomic Memory has processed through position 40. The next scan covers these four records in the journal of `personal-lin`.

| Position in Lin's Scope | Material | Scope supplying the body |
| --- | --- | --- |
| 41 | Group reference `group-G/content/M1` | `group-G` |
| 42 | Call reference `call-review/content/call-17` | `call-review` |
| 43 | Backfilled group reference `group-G/content/M80` | `group-G` |
| 44 | Ordinary note “Go to the book club at 8 pm on Friday” | `personal-lin` |

Each Atomic Memory `flush` commits at most one batch of new material from one origin. M80 arrived through one-time sharing and M1 through subscription. Both belong to the same group and can be processed together. All material written directly to Lin’s Scope counts as one origin. Chen cannot see Lin’s private note.

1. Process group messages 41 and 43 first. Two entries are complete. The contiguous position `current_cursor` is 41 because 42 is still pending.
2. Suppose the model returns invalid output for transcript 42. While it waits for a retry, the worker can process note 44. Three entries are now complete and the contiguous position remains 41.
3. Once the transcript retry succeeds, the contiguous position jumps to 44. Neither the group messages nor the note need to run again. The group subscription’s distribution watermark is unchanged.

Each reference carries its own perspective. Progress may differ on the same journal. Atomic Memory can be at 44 while Topic Memory still processes the call and Profile awaits review of group messages. This review holds only the Profile. Batching separates new material from different groups. Attributing a commitment within one group still requires the conversation and its context.

```mermaid
flowchart LR
  S["POST /v1/source-subscriptions"] --> A["Check delivery permissions per target"]
  A -->|With source_id| D["Locate one original"]
  A -->|Without source_id| T["Save subscription and delivery grant"]
  T --> W["Recheck permissions and scan after watermark"]
  O["Originating Scope writes a Source"] -->|Subsequent originals| W
  O -->|Existing original| D
  W -->|Match| R["Register reference in consuming Scope"]
  D -->|Synchronous delivery| R
  R --> J["Consuming Scope journal"]
  P["Consumer's ordinary material"] --> J
  J --> C["Read with consumer permissions and verify originals"]
  C --> M["Common Source processing<br/>Select one batch per origin"]
  M --> AM["Atomic Memory · update facts"]
  M --> TM["Topic Memory · organize topics"]
  M --> P1["Profile · update or review"]
  M --> E["Experience · filter Task Outcomes"]
  O --> F["Originating Scope can process independently"]
```

## How Artifacts reuse the same material

Sharing preserves the entire original and the origin, timing, and perspective of each reference. Each Artifact family selects facts according to its own rules. For Lin's reference to M1, reasonable results include the following.

| Artifact | What to extract from M1 |
| --- | --- |
| Atomic Memory | Lin fixes login and Chen tests it. Preserve their collaboration and distinct responsibilities |
| Profile | Lin generally prefers text. Never attribute Chen's preference for voice to Lin |
| Topic Memory | Organize development and testing around the login fix, retaining both roles |

Lin has an indexing task in both the inventory and orders project groups. Only the inventory group
reports that the index is ready.

- Atomic Memory records facts from a single origin and automatically updates only memories from that
  same origin. The orders task stays open. The recipient's private material counts as one origin.
- Topic Memory can combine origins. An update must cite at least one item from an origin supporting the
  existing topic. Inventory feedback alone cannot revise an orders-only topic. Within an origin the
  model still needs to identify the specific matter.
- Profile can combine current facts and enduring traits clearly attributed to the same person across
  sources. For example, “Your adapter is at reception” can establish ownership. Omit the temporary
  location. A single assignment does not establish a profession, skill or preference.
  In free-form Profiles covering multiple facts, paraphrases may lose their link to a specific original.
  A late message can still overwrite a newer fact. Use `review_required` when messages can arrive out of order.

In a Scope that has received shared material, an Atomic Memory or Topic Memory revision without direct
evidence can inherit origins from up to four levels of parent revisions in the same family. Skip
automatic updates if the origin remains unclear.

When a topic update cites only undated messages that predate the evidence for the current fact in
their respective origins, preserve the current title and summary. If the proposal retains the title
and the complete original summary and detail, an appended passage can be saved as earlier context
in the detail. For example, an old message naming an index key can supplement a completed indexing
task without reopening it. Compare subsequent deliveries against the revision supporting the newer
fact while that evidence remains available. Skip rewrites, repeated text and additions exceeding
the detail limit. The cursor advances in either case.

A new Artifact family consuming Content reuses the consuming Scope's window reads, reference resolution, evidence checks, and cursor commits. It applies its own policy to eligible material. No changes to the subscription endpoint or repeat delivery per family are required. The family's starting cursor determines where processing of historical inputs begins.

## Scopes used only for storage and distribution

Add `processing_enabled` to `pc_scopes`. Creation defaults to `true`. Updates use `expected_version` and preserve the current value when omitted. Reads and recovery preserve this setting. Scope responses omit the default. HTTP clients must treat an absent field as `true` and an explicit `false` as paused. Global configuration and family policies still apply when enabled.

With `false`, storage, reads, one-time sharing, incoming and outgoing subscriptions, and manual Artifact writes remain available. Startup reconciliation records pending work even for paused Scopes, including after a portable restore. Automatic scheduling, explicit generation, and flush cannot process Sources or advance cursors until reenabled.

The worker checks each Dream before starting an attempt, including Skill, Handoff, and Prompt Dreams. When processing is paused, a Dream that selects Sources directly stays queued without spending an attempt. A Dream that selects only existing Artifacts can still run. Reviewers can approve an existing Candidate if its inputs remain available. A Profile decision that advances the Source cursor must wait for processing to resume.

Serialize processing admission, commits, and switch changes against the Scope version. If disabling wins, discard in-flight output and retain pending work. Committed results remain, and already dispatched model requests may still run. Reenabling resumes from existing cursors and dirty intents without redelivery.

# Reference-level explanation

## Eligible material in the first release

One-time sharing and subscriptions both require a persisted, `active`, generation-eligible ordinary Content original. Use the [public read representation](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/records.py#L932) to check that the body is nonblank text, such as a message, a complete transcript, or a bounded log excerpt.

- Exclude JSON objects, arrays, and their fully serialized text forms, Working Notes, internal lineage, system Work records, confirmed or unverified handoff receipts, dynamically read external material, and references. Never resolve SourceRefs or ArtifactRefs embedded in the body against namesakes in the consuming Scope.
- `POST /v1/scopes/{scope_id}/sources` can create ordinary text for one-time sharing. The server assigns `source_id`. Retain the returned SourceRef because repeated creation does not deduplicate events.
- Use Content capture for stable IDs, subscriptions, or reply links. Retry with the same ID, body, and metadata. Only Source metadata counts. Fields inside the body have no effect. Only a boolean `true` in `publish_to_subscribers` enables automatic distribution. One-time sharing requires no such marker.
- Existing [subject-sources](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/scope/subject_sources.py#L129) writes an ordinary Source in each of two Scopes. Choose dual writes or reference sharing for a given business event. Existing copies remain independent, with no automatic conversion or purge when another copy is cleared.

## Identity, storage, and delivery

[SourceRef](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/sources/models.py#L73) remains `(source_type, source_id, locator?)`. The original identity is `(source_scope_id, source_type, source_id)`. The subscription endpoint fixes `source_type` to `content` and requires no type parameter. The consuming Scope registers the reference as a `content` Source with its own identity, journal position, and evidence binding. Reject self-delivery. Reciprocal subscriptions skip references in both directions.

### Extend `pc_sources`

Retain the [existing table](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/tables.py) primary key and `(scope_id, journal_position)` uniqueness. Add six columns.

| Field | Meaning |
| --- | --- |
| `origin_scope_id`, `origin_source_type`, `origin_source_id` | Complete original identity. All three are null on ordinary records and present on references |
| `origin_key` | Null on ordinary records. References store the SHA-256 of the tuple above as `BINARY(32)` |
| `source_state` | Defaults to `active`. A purged original becomes `purged`. Reference rows stay `active`. Reads recheck the original state |
| `share_frozen` | Defaults to `false`. The first delivery freezes the original. References retain `false` |

In table order, encode each field as a four-byte big-endian byte length followed by its UTF-8 bytes. Hash the concatenation. A reference's `source_id` is `ref:` plus lowercase hexadecimal `origin_key`. Add uniqueness on `(scope_id, origin_key)` for non-null keys and a reverse index on `origin_key` to avoid indexing three maximum-length strings together. Compare the full tuple on a hit. A hash collision or an ordinary Source occupying the reference ID produces `identity_conflict` without overwriting the row.

Originals retain their encoding. A reference `payload` contains only the versioned reference encoding, optional `subject_id` and `purpose`, and the first delivery method (direct or subscription revision). It stores no authorization bindings. Its `pc_source_evidence_bindings` record binds the original material digest, Definition, and declaration. The origin tuple locates the original. Never hash the envelope as the body or rewrite historical evidence using today's definitions.

Commit each target independently. The first delivery freezes the original, registers the reference and evidence, allocates a journal position in the consuming Scope, and sets dirty intent in one transaction. Subscription delivery also updates its watermark atomically. All writes must preserve the frozen body, metadata, and generation eligibility, including in-place receipt upgrades. Identical replays are allowed. Content changes require a new identity. Only purge may clear the original.

Each consuming Scope has at most one reference to an original. When one-time sharing races a subscription, the first successful delivery fixes the perspective. Check current delivery permissions on each retry. An authorized retry with the same `subject_id` and `purpose` reuses the original reference and position, even if the first delivery’s grant has since been revoked. A different context produces `context_conflict`. Neither case advances the consuming Scope’s journal again.

### Add `pc_sources_subscriptions`

Only ongoing subscriptions use this table. Each subscribed Scope pair has one current revision. Retain older revisions for draining and retries. Index by originating Scope for distribution.

| Field | Meaning |
| --- | --- |
| `target_scope_id`, `source_scope_id`, `revision` | Composite primary key. Revisions increase monotonically per Scope pair |
| `rule` | Delivery rule `all` or `related`. The server alone writes `stopped` to record a stop |
| `subject_id`, `purpose` | Subject perspective and optional purpose hint. `related` requires `subject_id` |
| `authority` | With access control enforced, the initiating principal and this revision’s delivery grant. Stop revisions retain only the initiating identity for retries |
| `start_after`, `stop_after` | Origin journal interval `(start_after, stop_after]` with a null end for an open interval |
| `distribution_watermark` | Origin position examined through, initially `start_after` |
| `blocked_position`, `blocked_reason` | Blocked position and reason, indicating terminal revocation when applicable |
| `conflict_count`, `last_conflict_position`, `last_conflict_reason` | Permanent conflict count, last position, and reason |

## Subscription progress

On first subscription, omitted `rule` and `expected_revision` mean `all` and `0`. To change or restart a subscription, set `expected_revision` to the current revision and specify `rule` explicitly. This replaces the target’s entire configuration, so include any `subject_id` and `purpose` to retain. A stop takes only the current revision. Each change locks the originating journal head at position H, checks the revision, and creates the next revision.

| Operation | Boundary and behavior |
| --- | --- |
| Subscribe or resubscribe | Start after H. Skip messages from the stopped period. Specify `source_id` to deliver a historical record |
| Change the rule | End the old revision at H and start the new one after H. Drain the old interval first |
| Stop voluntarily | End the old revision at H and add a `stopped` revision recording the empty interval `(H, H]`. Drain the old interval while authorized. The worker never scans the stop revision |

Compare retries by the same principal for the same Scope pair after applying defaults. If the current revision still represents that change, return its original boundary and retain its grant and watermark. For example, stopping revision 7 makes 8 current. A late initial subscription or update returns `failed/revision_conflict` for that target. Resubscribing requires 8. A stale stop returns HTTP 409 and cannot stop a new subscription. A missing Scope pair returns the same conflict to avoid disclosing the other Scope’s existence.

The worker scans the internal journal in origin order after the watermark, bounded by the revision interval and the current scan ceiling. Public lists hide unavailable material and cannot drive distribution.

| Result | Handling |
| --- | --- |
| New delivery or an identical valid reference | Commit the delivery result and advance the watermark |
| Reference, unmarked, ineligible, purged, or unmatched item | Advance only the watermark |
| Identity or context conflict | Preserve the original row, record a permanent conflict, and advance. GET exposes the conflict summary |
| Missing or corrupt row, digest error, temporary authorization or storage failure | Record the blocked position, keep the watermark, and retry after recovery |
| This revision's grant was revoked or expired | Terminate this revision at the actual watermark without draining. Other valid revisions can proceed |

Delivery, revision changes, and purge lock participating Scope heads in a consistent order, then subscriptions and originals. Recheck interval, watermark, authorization, and original state before commit. Reciprocal subscriptions follow the same lock order. Notifications only accelerate work. Startup and periodic scans resume from durable watermarks. Distribution calls no model, and consumer processing failures never rewind distribution.

## Authorization, departure, and purge

With access control enforced, an application calling `POST /v1/source-subscriptions` needs `scope.admin` and `scope.read` on the originating Scope plus `scope.contribute` on the consuming Scope. Administrative rights alone do not grant content reads. Delivery uses direct role bindings in the built-in authorization store in the same database. Inspecting a subscription requires `scope.read` on the consuming Scope. An administrator of either Scope may stop it. Only an administrator of the originating Scope may purge an original.

- **One-time sharing** checks permissions in the delivery transaction without storing the delivery grant.
- **Ongoing subscriptions** store the initiating principal and [role binding IDs](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/authz/models.py#L258) for delivery only in the subscription revision’s `authority`. For each batch, the worker rechecks that grant and its own permissions to read the origin and contribute to the target. Missing worker permissions block delivery until restored. Delivery and revocation take effect in commit order.
- **After delivery**, anyone with `scope.read` on the consuming Scope can read the full body and metadata through the reference. They need no access to the originating Scope and gain no access to other originals there. Processing, commit, and review follow the consuming Scope’s permissions and still verify the original state and evidence, without rechecking the delivery grant.

The application verifies group membership and can call `stop` for a departing member’s consuming Scope. Revoking a shared role binding affects all subscription revisions that depend on it. Neither `subject_id` nor the distribution marker confers access. Deployments with access control disabled retain the trust boundary of their environment and do not provide per-member revocation. Deployment or authorization mode changes must never silently adopt old subscription grants.

If an application publishes for the group, revoking Lin’s viewer role on the group does not stop the application’s deliveries. To stop pending deliveries to Lin, revoke the publisher’s contribution binding on Lin’s Scope. Revoking the publisher’s group binding can affect every subscriber using it. Previously delivered references still follow the receiving Scope’s read permissions.

Suppose the group journal reaches 110. Lin’s subscription has examined through 101 and delivered M1. Consider each event independently.

| Event | Positions 102 through 110 | M1 already delivered |
| --- | --- | --- |
| Lin leaves and the application calls `stop` | Drain while authorized. No deliveries from 111 onward | Still readable and eligible for processing |
| This revision’s delivery grant is revoked or expires | Stop even while draining | Still readable and eligible for processing. Pending candidates can still be approved |
| Only Lin loses read access to the consuming Scope | Delivery continues | Lin’s reads return 403. Other authorized readers retain access |
| The group administrator runs `purge` on M1 | Distribute other messages as usual | References to M1 in all consuming Scopes become unavailable for reads and processing |

Subscription GET reports the worker's last check. If the watermark has caught up with the origin, the worker detects revocation when new records are waiting for distribution. It then records `blocked_reason=authority_revoked` and sets `blocked_position` to the position after the watermark. If the origin stays idle, the termination reason may remain empty indefinitely. An empty reason does not establish that the grant is valid.

A new grant does not restart a terminated revision. Explicitly resubscribe from the then-current head to receive new messages. Committed Artifacts have independent lifecycles. Purging an original does not automatically delete them.

## HTTP operations

Reuse existing Source writes, Scope management, Source lists, and individual reads. The four operations below are proposed.

| Operation | Behavior |
| --- | --- |
| POST `/v1/source-subscriptions` | With `source_id`, synchronously deliver a reference to one original. Otherwise create, change, or restart each target’s subscription |
| POST `/v1/scopes/{scope_id}/sources/{source_type}/{source_id}/purge` | Idempotently clear an eligible original in this Scope and retain a tombstone |
| GET `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}` | Page through revisions, intervals, watermarks, blockages, termination reasons, and conflict summaries |
| POST `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}/stop` | Stop future automatic reception and return the stop boundary and new revision |

`POST /v1/source-subscriptions` requires `source_scope_id` and `targets` (1 to 100 distinct consuming Scopes). Reject the entire batch with HTTP 422 before writing in any of the following cases.

- The request is malformed, repeats a target, or uses URL query parameters. All parameters must be in the JSON body. Explicit `null` is invalid for `source_id`, `rule`, and `expected_revision`.
- With `source_id`, a target includes `rule` or `expected_revision`.
- For ongoing subscriptions, `related` lacks `subject_id` or a positive `expected_revision` lacks an explicit `rule`.

For one-time delivery, a missing original returns 404. An ineligible original or reference returns 422. Check for a tombstone first and return `failed/source_purged` for every target if the original was purged.

After request validation, HTTP 200 returns `results` in request order with `scope_id` and `status` for each target. Targets commit independently. Check each result even for a single target. Retry the original request if the response is lost.

| `status` | Meaning and response fields |
| --- | --- |
| `delivered` / `existing` | New or reused reference with `source_ref` and `journal_position` in the consuming Scope |
| `subscribed` | A new, changed, or replayed subscription. `subscription` holds the full public revision. The worker distributes subsequent originals asynchronously |
| `failed` | `reason` identifies the target’s failure, such as `revision_conflict` or `access_denied`. Other committed results stand |

Successful stop and purge return 200, including repeated purge. Read responses distinguish `storage_kind=inline|scope_reference`. References also include the originating Scope, original SourceRef, and resolved `reference_state`. Missing read access to the requested Scope returns 403. Authorized reads of a purged original or its reference return 410. Lists hide unavailable items. Processing reads records at the selected journal positions and excludes confirmed unavailable items from model input. With processing enabled, an entirely invalidated window commits progress as an empty window without calling the model. Temporary verification failures return retryable errors.

## Shared Source processing and per-origin cursors

Each family uses one existing `(scope_id, binding_name)` row per consuming Scope. The common layer checks the `(scope_id, origin_key)` index for shared references, selects positions, resolves bodies, preserves pending batches and computes contiguous progress. Each family decides eligibility, budget and when to commit. Private-only Scopes retain their contiguous windows.

For Scopes with shared references, read origin metadata a page at a time in receiving journal order. Use `origin_scope_id` for references and `scope_id` for ordinary records. Resolve bodies only for the selected origin, in increasing receiving position order. After the first batch in Lin’s example, the existing `cursor` contains this JSON.

```json
{
  "sequence": {
    "v": 2,
    "through": 44,
    "pending": {
      "call-review": {"positions": [42]},
      "personal-lin": {"positions": [44]}
    }
  }
}
```

- `through` is the last position scanned. Only unfinished origins remain in `pending`. The contiguous position is one less than the earliest pending position. The total processed count equals `through` minus the number of unfinished entries. Once all gaps close, the cursor returns to `{"sequence":44}`.
- Recheck processing eligibility, inputs and cursor `generation` at commit. Consume only the processed prefix in the family’s commit transaction. Reread durable progress after a conflict or an uncertain commit.
- Preserve the failed batch on invalid output, generation timeout or input budget rejection before dispatch. Later messages from that origin wait behind it. Retryable batches follow family backoff or window reduction rules. Other origins can proceed first. System failures follow existing retry rules.
- A cursor tracks up to 64 unfinished origins and 256 explicit positions. Encoded origin names total at most 16 KiB and the cursor at most 32 KiB. A later backlog from the same origin can use a start position and remaining count. Verify origins page by page on recovery. At capacity, unregistered messages wait in the journal.
- New material may have been processed even when the contiguous position stays unchanged. Atomic Memory reports progress and backlog with `status`, `processed_source_count` and `remaining_work`.

**Scheduling.** For Atomic Memory, Profile and Experience, a scheduled scan can admit a page with several origins. Each worker invocation takes one batch. When registered work remains, the same transaction saves the cursor, acknowledges the invocation and keeps one request pending. Reuse a concurrent request. The cursor records whether a worker has started this page. When a Dream finishes on the same queue, it preserves the continuation without scheduling a page opened only by a manual flush. Dispatch ready work through the existing queue without waiting for another interval or cron run. Respect pause, authorization, worker capacity and Profile review. After the page drains, new work follows the configured schedule. Topic Memory already drains a fixed target under its own budgets.

**Recovery.** For these three families, a failed origin keeps its batch, attempt count, UTC failure time, safe error category and retry deadline inside the cursor. Retry indefinitely with exponential backoff starting near 30 seconds and capped at 30 minutes. When every origin is waiting and no new page can be scanned, keep the request pending without starting a worker. An explicit Atomic Memory or Profile flush or Experience incubation may then retry the earliest deadline once. Ready inputs take priority. Topic Memory keeps its existing retry and explicit recovery rules.

**Diagnosis.** On a process that observes the scheduler, `GET /v1/scopes/{scope_id}/processing-status` and `POST /v1/stats` with `include_processing` show `retry_wait` when only delayed work remains. The earliest pending retry supplies `retry_failures`, `next_check_seconds` and `last_error_code`. An invocation failure takes precedence. Success on another origin does not clear the error. The response omits origin identifiers and model text. An API-only process without a Supervisor reports durable progress, with no executor observation.

| Family | Processing and progress |
| --- | --- |
| Atomic Memory | Each `flush` consumes at most one batch. A write gate `HOLD` consumes the batch without writing memories |
| Topic Memory | A run fixes its journal upper bound and can take multiple batches. Each batch retains its own generation budget. Reaching the last position leaves the run unfinished if earlier gaps remain. Exhausted budgets retain explicit recovery |
| Profile | All origins update one Profile. One scheduled scan can admit several windows. Unchanged output can still consume a batch. A pending review pauses that Profile. Approval or explicit rejection consumes only the reviewed batch. If evidence is purged and the candidate becomes invalid, positions remain pending |
| Experience | The built-in pipeline extracts only `task-outcome` records, which remain ineligible for sharing. Ordinary group messages advance progress without candidates or model calls. Personal Task Outcomes can be interleaved with shared messages |

Skill, Handoff and Prompt do not use this incremental path. Incremental plugins keep their existing window contract. New families can reuse the common layer and must specify their commit and recovery rules.

## Reading context and ordering facts

[GenerationSourceAccess](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/generation_sources.py) and processing paths that read stored records directly follow the same reference resolution rules. Resolution preserves the consumer’s SourceRef, origin identity, original position and times, and consumption perspective. Each family reads the fields in its declared projection. Evidence locators and processing progress use positions in the consuming Scope.

**Delivery order does not determine which fact is newer.** Compare explicit effective or event time first, then original recording time. Without comparable times, use original positions only within the same originating Scope. Across origins, arrival order alone cannot justify replacing a fact. Apply this rule to [Atomic Memory time comparisons](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/artifacts/atomic_memory/extraction.py#L68) as well. If entry 52 in a delivery group says “a colleague will receive it”, backfilling entry 51 “I will sign for it myself” must not override it.

Processors that support context may read at most one explicit predecessor for each eligible new input. An explicit predecessor can serve as evidence for the current item. Incremental plugins receive only eligible Sources in the current window. Previously consumed context is never delivered again as new input.

The application writes a confirmed SourceRef from the same originating Scope into `metadata.context_ref`, for example `{"source_type":"content","source_id":"Q"}`. For a reference, the consumer must already hold a reference to Q at or before the last new item in the batch. The body must remain readable and eligible for processing. Apply the same checks to Q in the same Scope when processing originals.

Count the explicit predecessor against the same window's item, text, and model budgets. Deduplicate by original identity without recursion, automatic sharing, or new journal entries. With no eligible predecessor or insufficient budget, infer no commitment from an isolated “yes”. Retry temporary failures or corruption. Follow existing family rules for progress without a conclusion. A late predecessor never triggers replay of a consumed window.

Atomic Memory, Topic Memory and Profile each consume the receiving journal, prioritizing current messages
and explicit links. When space permits, Atomic Memory labels the evidence IDs of current shared messages
and linked predecessors, even without role information. When several people reply to the same message,
the model should record each speaker's action separately.

To interpret short replies such as “Done”, these three families can look back over the 10 receiving positions
before the first position in the batch. For each origin and subject, select up to four earlier messages in original order.
Skip messages already cited, unavailable messages and bodies over 2,048 characters. This read-only
background takes no new-message slots, cannot be cited independently and never advances the cursor.
Use `context_ref` for messages far apart.

The delivery's `subject_id` identifies the person of interest. Optional `sender_id`, `mention_ids`
and `reply_to_sender_id` help distinguish the speaker, people mentioned and reply recipient.
Read-only background and role hints share the family's input budget, add at most 2,048 estimated
input tokens and shrink or drop out when space is tight.

Suppose a group discusses a Friday deadline, proposes Wednesday development and Thursday testing, then says “Agreed, @Lin.” If only the last message matches `related`, Lin receives only that message. When all three messages are suitable for Lin, capture the decision as one Source and tag Lin on it. For separate messages, deliver the proposal first and link the reply to it with `context_ref`. The worker never browses the group for extra context.

## Commit, review, and concurrent purge

An [Atomic Memory recheck](https://github.com/oceanbase/powercontext/blob/95e8664fcb365a2958b52670d6a3ffa39f304c29/src/powercontext/builtin/artifacts/atomic_memory/one_pass.py#L302) can cite other evidence from the initial window. Before each model call, revalidate every Source the turn will send or reuse, including conversation history and explicit predecessors. If any original has been purged, discard the old conversation and gather evidence again from the persisted pending positions. Hold no locks during model calls.

At commit and review, revalidate every Source actually shown to the model, including uncited material. For each pending candidate version, store these inputs' SourceRefs in the consuming Scope, original identities, and evidence digests separately in the [existing candidate record](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/candidates.py#L366) without copying bodies. Formal citations list only the supporting evidence. Pre-upgrade pending candidates lacking complete input records retain their original review contract. Never fabricate historical inputs.

Suppose the model saw predecessor Q and reply R but the candidate cites only R. Approval must check Q even after a restart. The verification result determines what happens next.

- **Q is purged before the batch is consumed.** Discard the old output and reread valid material at pending positions. If a candidate is pending, as with a `review_required` Profile, invalidate it and clear the pending pointer in one transaction while preserving the cursor and pending work. Do not consume the entire window through ordinary review rejection.
- **Q is purged after the candidate is stored and the batch is consumed.** Reject the candidate at approval using the existing rejection flow and record the reason. Neither rewind the cursor nor automatically redo the consumed window.
- **Temporary verification failure.** Preserve pending status or the original cursor and retry after recovery. Already committed Artifacts remain.

Purge clears only the original body, retaining identity, digest, and body-free Definition and declaration evidence. Reject purge through a reference. If purge commits first, subsequent delivery fails. If delivery commits first, the reference then becomes unavailable. Retried writes cannot resurrect tombstones. Use the reverse index to notify affected Scopes. Notifications cannot replace commit-time checks.

A committed Handoff remains readable. Continuation marks only the affected citations as `unavailable_evidence`. A hint that depends on unavailable evidence returns `empty`.

Evidence capture, [batch verification](https://github.com/oceanbase/powercontext/blob/95e8664fcb365a2958b52670d6a3ffa39f304c29/src/powercontext/builtin/persistence/atomic_memory_evidence.py#L302), and rebuild follow the same resolution rules. A batch may reuse material by complete original identity. Each Artifact revision retains its own SourceRefs in the consuming Scope and its citation order. Read-only verification uses a consistent snapshot or an exclusive maintenance transaction without locking business rows. For a tombstone, report the body as purged and check only the historical binding. Verify all other evidence normally. Missing or corrupt records remain errors.

## Retention, migration, and recovery

The first release clears bodies only through purge, retaining the original identity and tombstone. It provides no operation to physically delete an original, delete a Scope, or remove an individual reference.

Any future physical deletion operation must reject deletion with `source_in_use` while an original or tombstone is still referenced, or while the Scope being deleted owns referenced originals or has associated subscriptions. Cleanup of a consuming Scope must first handle its subscriptions, references, evidence, and processing progress while retaining originals in other Scopes.

Existing `pc_sources` rows have null origin columns and `origin_key`. Existing bodies, SourceRefs, journal positions, and historical evidence remain unchanged. At implementation, follow the [migration guide](../docs/operate/database-migrations.md) and fold changes into unpublished cumulative revision `000`. Update SQL, snapshots, native recovery layouts, and registrations together. Upgrade all read, write, evidence, and recovery paths before enabling sharing. Once references or tombstones exist, neither mix old readers nor downgrade directly. Strict clients can still read enabled Scope responses. Upgrade clients before they encounter paused Scopes with `processing_enabled` set to `false` or Source responses with additional storage fields.

All four families accept existing integer cursors. Upgrade all readers, writers, and archive tools before starting the default per-origin processing. To restore mixed windows, set `RuntimeConfig(source_independent_cursors=False)` on every process. The new runtime finishes registered batches before mixing subsequent material. Older versions cannot read cursors with pending positions. Before a downgrade, verify that all Scopes, including paused ones, have returned to integer cursors. Downgrade restrictions for shared records still apply.

[Recovery bundles](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/portability/bundle.py) must include all dependencies. Restore Scopes, processing settings, originals, and tombstones first. Then restore references, evidence, candidate inputs, original journal positions, heads, processing cursors, and subscription revisions and watermarks. Check cursor positions, origins, and remaining counts against the journal during restore. Reject inconsistent progress. Preserve undrained origin intervals and revalidate subscription grants before resuming delivery. Delivered references follow the restored consuming Scope’s permissions. Never redeliver to allocate new positions. In the first release, reject single-Scope imports or exports with missing dependencies and Scope renames affecting shared identities before writing.

## Implementation acceptance

| Scenario | Required behavior |
| --- | --- |
| Unified subscription endpoint | Reject invalid combinations and duplicate targets before writing. First subscription with both defaults uses `all`. Retry preserves the starting position. Partial failure retains other results. One-time delivery leaves the subscription table and existing subscriptions untouched |
| Call and group | Store one original. Both consumers read the whole body with independent perspectives. Delivery works without `purpose`. Match entire group records by subject. Never automatically distribute unmarked messages or existing dual-write copies |
| Multiple origins | Notes, calls, and interleaved group references share a receiving journal. All four families advance independently and consume new material from one origin per batch. Distribution continues when processing is disabled |
| Per-origin cursors | Verify unchanged behavior for private material alone. Fail a middle position, commit other origins first, and resume only unfinished work after a restart. Cover concurrent commits, reduced batch sizes, capacity limits, purged placeholders, archive restore, and switching back to mixed windows |
| Artifact reuse | Exercise an incremental plugin with ordinary Sources and shared references. Process Q, then R referring to Q, for a total of two items. Ineligible inputs cannot trigger context reads |
| Concurrency and retry | Concurrent one-time and subscription deliveries create one reference. Reciprocal subscriptions never loop. Permanent conflicts do not block later positions |
| Subscription changes | Test a delayed subscription request after stop, stop retry after resubscription, lost notification, and restart. Revocation interrupts draining. A new grant does not restart a terminated revision |
| Delivery and consumer permissions | Deny unauthorized deliveries. Neither delivery path stores grants on references. After revoking the delivery grant, existing references remain usable for reads, processing, commit, and review. An authorized retry reuses the same position. Deny reads after loss of read access to the consuming Scope |
| Context and time | Deduplicate explicit links. Read-only background is not independently citable. Missing context never expands access. Undated older messages from the same origin cannot by themselves overwrite newer facts. Exclude structured Work records |
| Purge and review | Cover purge between model turns, purge during generation, approval attempts after purge of an uncited input and restart, pending candidates with and without a consumed batch, and original identity replay |
| Batch verification | Two revisions cite the same material in different orders. After purging one item, verification and rebuild preserve each revision’s citation order and remaining evidence |
| Recovery and compatibility | Existing data remains readable. Purge retains tombstones and reference identities. Restore evidence, subscription grants, and both kinds of progress. Reject missing dependencies early |
| Real execution | Validate long identities, indexes, and concurrent lock order on supported databases. Use real workers and models for independent generation, restart recovery, and per-consumer usage. Test transcripts with and without confirmed identities. Distinguish retaining collaboration facts from misattributing another person’s preferences |

# Drawbacks

Consumers depend on retention of original records. A single purge affects all references. The originating Scope cannot retract past deliveries from one consumer selectively. Families that use models still make separate calls for each consuming Scope. For short messages, reference and index costs may exceed body storage savings. If each message on a page comes from a different Scope, a family may have to process them one by one, increasing model calls and processing time. For example, 20 groups on one page may require 20 worker invocations for Atomic Memory after one scheduled scan. Throughput depends on available workers and batch latency. Additional pages can still wait for another scan.

With N new entries and S subscriptions, scanning requires up to O(N×S) checks. Direct delivery to K targets costs O(K). Purge notifications scale with the number of references. Compare against storing bodies in each Scope using identical messages and consumers. Cover short messages, long segments, and different consumer counts. Report bytes for bodies, references, evidence, and indexes separately, along with catch-up throughput.

# Rationale and alternatives

Independent retention or deletion requires independent copies. Scanning another Scope directly lacks delivery records in the consuming Scope and stable windows. A global body pool would change Source ownership. Scope journals support both one-time sharing and subscriptions.

# Prior art

[SourceRepository](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/sources.py) already allocates positions and binds evidence per Scope. [SourceCursorRepository](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/cursors.py) saves progress by `(scope_id, binding_name)`. [Backlog discovery](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/runtime/processing_discovery.py) supports existing scheduling. Cross-Scope resolution and subscription distribution require new implementation.

# Unresolved questions

Determine the distribution batch size and context budget from real database and model acceptance, then publish them in the contract.

# Future possibilities

Evaluate individual reference release, automatic historical backfill, multilevel context, and cross-Scope evidence resolution for structured material as needs arise.
