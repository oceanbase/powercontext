---
title: "RFC 3102: Structured user profiles"
description: "Add directly readable attributes to Profile, with built-in fields, incremental updates from conversations, and direct writes from business systems."
---

- Proposal Name: `structured_profile_labels`
- Start Date: 2026-12-07
- RFC PR: [oceanbase/powercontext#3102](https://github.com/oceanbase/powercontext/pull/3102)
- Tracking Issue: [oceanbase/powercontext#3101](https://github.com/oceanbase/powercontext/issues/3101)

# Summary

This RFC proposes adding a flat `attributes` object to the existing Profile. Applications can read attributes
such as contact channel and budget directly and inspect the evidence when needed. A deployment can use the
built-in fields as soon as it enables the feature or configure its own fields once for the whole business.
Normal generation uses one model request to update the Markdown and the attributes that changed. The server
merges the results into one complete Profile. Business systems can write known values directly without a model call.

# Motivation

A customer tells sales, “Please text me. My budget is 300,000 yuan.” Later, the customer tells support,
“Weekends work for home visits.” A support agent wants a summary, the notification system only needs
`contact_channel`, and the dispatch system only needs `visit_availability`. If each system extracts fields
from the same text independently, the values can diverge. When the customer changes only the budget, the
Profile should retain the contact preference and its evidence.

# Guide-level explanation

## 1. Enable attributes once

Set `profile.attributes: true` at deployment time to use the built-in fields. Existing model and background
scheduling settings continue to apply. If your application needs specific keys, replace the built-in set
with a field map like this one.

```yaml
profile:
  attributes:
    contact_channel:
      description: "The customer's stated usual contact channel. A one-time exception leaves the long-term preference unchanged."
      type: enum
      values: [sms, phone, email]
    budget:
      description: "The customer's stated budget for buying a car, in yuan"
      type: integer
    visit_availability: "Times the customer explicitly says are convenient for home visits"
```

A description alone defines a string attribute. Specify a type for numbers, booleans, or a fixed set of
choices. New user Scopes in the same deployment share this configuration. Applications can skip per-customer
template creation, version selection, and separate identity confirmation.

## 2. Capture conversations as usual and read the Profile

Use the existing subject dual-write endpoint. Supply a stable user identifier and identify the speaker.

```http
POST /v1/scopes/S_SALES/subject-sources
Content-Type: application/json

{"subject_key":"U1","content":{"speaker":"U1","text":"I usually prefer texts. My car budget is 300,000 yuan."}}
```

Suppose the response returns `S_U1` as the `subject_scope_id`. Another customer, `U2`, has a separate Scope.
When support submits “Weekends work for home visits” in `S_SUPPORT` with the same key `U1`, the dual write
still targets `S_U1`. Each write copies only the content submitted in that request. Applications can also
write directly to a configured personal Scope through the regular `/sources` endpoint.

Wait for background processing or call `POST /v1/profile/flush` with `{"scope_id":"S_U1"}` to process one window.
A Source write does not guarantee an immediate Profile update. Once both messages have been processed and the result published, call
`GET /v1/scopes/S_U1/artifacts/profile/profile` and read these fields from the response's `content` object.

```json
{
  "content": "The customer prefers texts, has a car budget of 300,000 yuan, and is available for home visits on weekends.",
  "attributes": {
    "contact_channel": "sms",
    "budget": 300000,
    "visit_availability": "weekends"
  }
}
```

In this example, `response` is the HTTP response.

```python
profile = response.json()["content"]
channel = profile["attributes"].get("contact_channel")
```

Unknown values are `null`, so the application can ask the customer. Expanding the contact channel shows only
the supporting statement from the sales conversation. Both ordinary reads and evidence inspection work
without model calls.

## 3. Update only what changed

The customer later says, “Change my budget to 400,000 yuan.” The model only needs to submit the new budget
and its evidence. The server preserves the SMS preference and home visit availability. A business system that
also knows the customer's occupation and membership level can submit those fields directly.

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json

{"set":{"occupation":"engineer","membership_level":"vip"}}
```

These two keys need no prior registration in the model extraction configuration. After publication, reading
the same `attributes` object returns both `budget=400000` and `membership_level="vip"`. To withdraw the
occupation, submit `{"remove":["occupation"]}`. The caller can omit source IDs, event sequence numbers,
and Profile revisions. Direct writes leave the conversation summary unchanged.

# Reference-level explanation

## Configuration and scope

- Deployments that leave the feature disabled retain the text-only workflow. The value `true` selects the
  built-in string fields `name`, `occupation`, `location`, `language`, `interests`, and `communication_preference`.
  A nonempty field map defines the complete set for the business.
- When enabled, the server records the `subject_key` for a new subject Scope and selects the deployment defaults
  in the existing creation transaction. These settings take effect before the first generation.
  `subject-sources` continues to check write access to both Scopes and permission to create a new binding.
  If the submitted subject key differs from the key recorded for the target, the server returns 409 and
  writes neither copy. Existing routing, parent-child relationships, and access boundaries stay intact.
  User data remains isolated when Scopes share field definitions.
- Group chats, ordinary Scopes, and historical Scopes with unclear attribution retain their existing mode.
  For an existing personal Scope, the optional `attributes` field on
  `PUT /v1/scopes/{scope_id}/profile-policy` enables attributes.
  Use `true` for deployment settings (built-in fields if unconfigured), a field map for a complete override,
  or `false` to disable the feature.
  Existing policy administration permissions, `expected_version`, generation settings, and review mode apply.
  Omitting the field preserves the current selection. Reuse the unique subject key for an existing route.
  Separate mixed material first when multiple keys share a Scope. Applications writing ordinary Sources directly
  need no route. If a later dual write first binds that Scope, record the subject key in the same transaction.
  The application must select a personal Scope whose records clearly belong to one person.
  The system cannot distinguish individuals from an old summary alone.
- Field keys are stable ASCII identifiers. A description alone is shorthand for `type: string`. Supported types
  are `string`, `integer`, `number`, `boolean`, and `enum`. Enums use the declared string values. Integers must
  fall within the JSON safe integer range, and all numbers must be finite. Numeric fields reject strings and
  booleans. By default, extraction uses only explicit statements. Business inferences require a rule in the
  field description.

## Incremental updates from conversations

Reuse the Profile Supervisor schedule, explicit `flush`, Scope cursor and inference budget. Background scheduling
still needs to be enabled separately. Structured generation uses `profile.generate_structured`, with examples
separate from the text-only `profile.generate` prompt. The model receives only the definitions it can update, the previous
conversation summary, eligible analysis attributes and authorized new evidence from the current window.
Generation and Dream exclude all business-owned keys from writable fields, including withdrawn keys.
The server assigns short evidence IDs. If `E3` identifies “Change my budget to 400,000 yuan,” a normal request
could return the following result.

```json
{
  "content": "The customer prefers texts, has a car budget of 400,000 yuan, and is available for home visits on weekends.",
  "attribute_updates": {"budget": 400000},
  "remove": [],
  "evidence": {"budget": ["E3"]}
}
```

| Input | Merge rule |
| --- | --- |
| `content` | Return complete Markdown when changed. Use `null` to keep the previous summary or an empty string to clear it |
| `attribute_updates` | Submit only changed analysis keys. Set an unresolved conflict to `null` and retain evidence of the conflict |
| `remove` | Clear an analysis value explicitly withdrawn in the conversation and preserve evidence of the withdrawal |
| `evidence` | Each changed key cites a nonempty list of evidence IDs from this request. The server resolves them to original Source references in this Scope |
| Omitted keys | Preserve value, origin, evidence and time. New fields without support start at `null` |

The model can omit a value that still applies. An explicit correction can supersede a previous value.
A new contradiction must be addressed. When reassessment requires earlier text, use only original material
selected within the budget. If support is insufficient, the affected field can be marked unknown with the new
evidence while independent, supported changes proceed. An old summary alone cannot establish a new value.

The server checks keys, types, enum values, disjoint operations, evidence scope and permissions. An undefined
model key, unauthorized change or fabricated reference fails the attempt and leaves the window available for retry.
The server merges changes into the last complete Profile. Changes to attributes or evidence alone create a revision.
An identical result advances only the cursor. A change to generation time alone creates no revision.
Existing [inference budgets](2127_inference_budget_contract.md) and direct reference limits apply. Only shorten
the contiguous window for budget reasons before dispatch. Never silently truncate fields or evidence.

## Direct writes of known values

`PATCH /v1/scopes/{scope_id}/profile/attributes` is the only new write route. It applies to personal Scopes with
structured profiles enabled. Other modes return 409. Existing permissions for creating or updating a Profile apply.
Either `set` or `remove` may be omitted. At least one must be nonempty and the two
must be disjoint. Validate configured keys against their definitions. Additional business keys accept non-null
scalar values within the same limits. Use `remove` for withdrawals. Invalid input returns 422 and insufficient
permission returns 403. Both fail without partial changes.

- The first `set` gives the business system control of that key, including a key previously extracted by the
  model. Only this command can subsequently update or withdraw it. Withdrawal requires business ownership.
  After withdrawal, a configured key reads as
  `null` and an extra key disappears from the map. The server remembers ownership so the model cannot refill it.
- Read the latest Profile, merge the specified keys, record the actor and evidence, and commit a complete revision
  in one transaction. The first transfer of ownership records a change in origin even when the value stays the same.
  Unchanged values and ownership create no duplicate revision.
  The first assignment can create a structured Profile with an empty summary. Return the current revision and
  `ETag`. Updates to the same key apply in commit order. Callers may send `If-Match` to guard against overwriting
  later changes. A failed condition returns 412. Without a condition the server cannot detect upstream reordering.
  The request body may include an `idempotency_key`. For the same Scope and caller, check permission, then
  look up the receipt before checking version conditions. An identical request returns the original result.
  A different request with the same key returns 409.
- Use an internal `lineage_only` Source to persist the receipt atomically with the adopting revision.
  A keyed request with no changes records a receipt against the existing revision. A direct write takes effect
  immediately without a model review proposal, model call, scheduling request or advance of the normal cursor.
  It preserves queued conversation processing.
- Analysis uses conversational material. Generation, Dream (including ordinary Tag revision), prompt examples and
  automatic context assembly exclude external values and receipts. The same information may appear independently
  in a conversation. Markdown summarizes conversations. Applications make decisions from `attributes`.
  Show both separately with their origins. Taking control of a key can leave an older summary at odds with its
  business value.

## Reading, publishing and restoring a Profile

Keep `family=profile, artifact_id=profile`. The `powercontext.profile.v2` body contains `content`, `attributes`,
`attribute_details` keyed by field and server-generated metadata. Only v2 allows an absent summary, represented
by an empty string. Details include `origin` (`model`, `manual` or `external`), `updated_at` and `sources`.
The server stores original references, available fragment locations and content digests without copying text
into each field. The SDK and UI expose details for the selected revision on demand. Recheck Source permissions
and digests before showing the original. Report unverifiable evidence as unavailable.
Historical reads preserve the saved data. Context still omits Profile by default. Explicit selection includes
only the available conversation summary.

- Normal generation retains `automatic` and `review_required`. The latter creates one Candidate showing the
  summary, attribute differences and evidence. Reviewers can edit analysis within the admitted evidence.
  Approval publishes the whole result and advances the cursor. A business rejection consumes the window.
- A competing publication, including a manual replacement, restoration, Dream revision or direct write,
  invalidates the pending normal proposal. Clear the pending pointer in the same transaction and preserve
  history and the cursor. Check for effective configuration changes before further processing or approval.
  Stale approval returns 409. The next `flush` can retry the same conversation against the latest revision.
  Recheck the revision, configuration, permissions and cursor at commit to protect concurrent changes.
- Manual replacement still requires `If-Match`. A text-only legacy request cannot overwrite v2.
  With a Profile and no new conversations, `Dream.revise_profile` can propose a complete revision from selected
  historical evidence. It requires review and leaves the normal cursor intact. Generic edits and reviews cannot
  overwrite business-owned keys. Restoration appends a complete historical snapshot. Reject restoration if it
  would change external values or ownership. Correct external values through `PATCH`.

## Configuration changes and compatibility

The server records a digest of the effective definitions and a fingerprint per analysis key. Changing deployment
settings does not rewrite saved revisions in bulk. At the next generation, keep unchanged fields, drop retired
analysis keys from the new snapshot and reassess changed definitions. Use `null` when evidence is insufficient.
Discard previous prose tied to invalid definitions. Business-owned keys stay under business control.
Configuration cannot silently change their type or ownership. Reads describe the published revision.
New settings alone do not imply that a recomputation has taken place. Disabling structured generation preserves
history. Text-only writes cannot erase structured content.

Published `powercontext.profile.v1` revisions remain readable. Continue from the existing cursor when enabling
attributes. Old prose cannot directly serve as field evidence. If conversations were consumed without ever
producing a Profile, the first `flush` may explicitly supply optional `initial_sources`.
Accept only already consumed, authorized Source references within the current Scope and budget, and only when
there is no published Profile or pending proposal. Apply the usual policy to the first generation and leave the
normal cursor unchanged after a decision. Never replay processed or rejected material without explicit selection.

Reuse `pc_artifacts`, existing lineage and Candidate storage. Add only a nullable `attribute_config` column to
`pc_profile_policies` for the personal Scope selection, optional override and known subject key.
Use cumulative migration `000`, keeping both migration chains and archive recovery in sync. The existing size
limit applies to the complete revision including attributes. Support both formats in OpenAPI, the SDK, Dashboard
and historical reads. Upgrade readers and writers before activation and reject incompatible older writers.
The design adds no label tables, separate configuration Artifacts or per-attribute versions.

## Acceptance scenarios

1. Unselected Scopes retain text behavior. Built-in fields need no additional setup. Two users sharing one
   configuration see only their own material.
2. Ingest the same user through sales and support. Inspect distinct original passages for each field.
   A target subject mismatch prevents both writes.
3. When only budget changes, omit the other keys in model output and preserve original evidence and dates.
   Cover unknown values, conflicts, withdrawals, evidence-only changes and unchanged output.
4. Wrong types, fabricated references and unauthorized updates cannot cause partial commits or advance the cursor.
   Losing access to the original blocks evidence expansion.
5. Cover initial assignment without a Profile, transfer with an unchanged value, safe retries, correction and
   withdrawal. Verify zero model requests and no extra scheduling. Later generation and revision cannot refill
   the withdrawn value.
6. During review, perform a concurrent manual replacement or direct write. The stale proposal cannot publish.
   Retrying processes the same conversation and preserves the concurrent attribute changes.
7. Exercise first generation after prior consumption, configuration changes, old-client write protection,
   historical restoration and readback after upgrade and restart.
8. Check attribution, values and evidence against annotated real conversations. Measure tokens, retries and
   latency separately for single-field updates and full output.

# Drawbacks

Incremental output can miss a needed change. An outdated preference can persist until corrected or withdrawn.
External values do not automatically rewrite conversation summaries. Without a version condition, the last
commit wins when concurrent integrations update the same key.

# Rationale and alternatives

A flat map gives applications direct access by key. Server-side merging avoids repeated model output for
unchanged evidence. Complete snapshots give review, reads and recovery one common revision.
An Artifact per field would increase coordination costs. A second model pass over the summary would repeat
work and could lose qualifications from the original conversation.

# Prior art

Follow the Scope, scheduling and revision boundaries of [Profile](1485_profile_artifact.md).
Reuse [Candidate review](0050_artifact_candidate_review_inbox.md) and [Dream revision](1510-artifact-dreaming.md).
[Tags](1467_artifact_tags.md) retain their existing role in Artifact discovery.

# Unresolved questions

Before release, representative workloads should determine default limits on field counts and evidence size.
Evaluate how reliably different models handle omissions, withdrawals and conflicts.

# Future possibilities

[PR #3257](https://github.com/oceanbase/powercontext/pull/3257) discusses cross-subject search separately.
Mapping attributes to indexes requires a separate agreement. Shared configuration versioning, upstream event
ordering, external values as inference inputs and automatic expiration can be evaluated independently as needed.
