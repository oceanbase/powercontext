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

For a general Profile, set `profile.attributes: true` at deployment time to read built-in fields such as
`occupation` and `communication_preference`. Existing model and background scheduling settings continue to apply.
An existing personal Scope can opt in through its Profile policy.

The application below also needs a numeric budget and a fixed choice of contact channels. It replaces the
built-in set with a field map. All subsequent examples use these three fields.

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
choices. Personal Scopes created by dual writes in the same deployment share this configuration. Applications can skip per-customer
template creation, version selection, and separate identity confirmation.

## 2. Collect sales and support conversations for one person

Assume a configured generation model and automatic publication. The examples use `S_SALES` and `S_SUPPORT`
for existing business Scopes and short aliases for server-generated IDs. Response excerpts show the fields
needed at each step.

Sales submits the first message through the existing subject dual-write endpoint.

```http
POST /v1/scopes/S_SALES/subject-sources
Content-Type: application/json

{"subject_key":"U1","content":{"speaker":"U1","text":"I usually prefer texts. My car budget is 300,000 yuan."}}
```

Take `subject_scope_id` from the `201` response. Use this ID to generate and read the personal Profile.

```json
{
  "subject_key": "U1",
  "subject_type": "user",
  "subject_scope_id": "S_U1",
  "sources": [
    {"scope_id": "S_SALES", "source_id": "S1", "position": 1},
    {"scope_id": "S_U1", "source_id": "S1", "position": 1}
  ]
}
```

Support submits the second message in a different business Scope.

```http
POST /v1/scopes/S_SUPPORT/subject-sources
Content-Type: application/json

{"subject_key":"U1","content":{"speaker":"U1","text":"Weekends work for home visits."}}
```

In the same binding store, `U1` still resolves to `S_U1`. A request from `U2` to call by phone goes to a
different personal Scope. If customer IDs are unique only within each merchant, supply a stable key such as
`merchant_a:U1`. The lookup excludes the business Scope and its parent.

| Write | Business Scope | Personal Scope | Position in personal Scope |
| --- | --- | --- | --- |
| `U1` SMS and budget `S1` | `S_SALES` | `S_U1` | 1 |
| `U1` home visit availability `S2` | `S_SUPPORT` | `S_U1` | 2 |
| `U2` phone | `S_SALES` | `S_U2` | 1 |

Applications with an existing personal Scope can also write directly to its `/sources` endpoint. This saves one
copy. A dual write covers only the current request. The application still identifies speakers and separates
material belonging to different people.

## 3. Generate once and read attributes directly

Wait for scheduled processing if enabled, or process one window explicitly. Assume both messages for the
first customer are unprocessed and fit in one window.

```http
POST /v1/profile/flush
Content-Type: application/json

{"scope_id":"S_U1"}
```

```json
{
  "status": "updated",
  "previous_cursor": 0,
  "current_cursor": 2,
  "high_watermark": 2,
  "processed_source_count": 2,
  "artifact": {"family": "profile", "artifact_id": "profile", "revision": 1},
  "candidate_id": null
}
```

Here `2` is the processed journal position and `1` is the published Profile revision. Fetch the body using
the existing read endpoint.

```http
GET /v1/scopes/S_U1/artifacts/profile/profile
```

```json
{
  "scope_id": "S_U1",
  "family": "profile",
  "artifact_id": "profile",
  "revision": 1,
  "content": {
    "schema": "powercontext.profile.v2",
    "content": "The customer prefers texts, has a car budget of 300,000 yuan, and is available for home visits on weekends.",
    "attributes": {
      "contact_channel": "sms",
      "budget": 300000,
      "visit_availability": "weekends"
    }
  }
}
```

The outer `content` holds the Profile object. The inner `content` holds Markdown. Here `response` is a
successful HTTP read.

```python
profile = response.json()["content"]
channel = profile.get("attributes", {}).get("contact_channel")
```

This code also works for text-only history. If a key is absent or its value is `null`, the application can ask
the customer. Test explicitly for a missing value to preserve the meaning of `false` and `0`. Reading the
Profile and inspecting evidence require no model call.

Applications that only consume model-extracted attributes can stop here.

## 4. Update the budget and supply known business attributes

The customer tells sales, “Change my budget to 400,000 yuan.” Submit this message `S3` using the same `U1`
and complete the next generation. Revision 2 changes `budget` to `400000`. The SMS preference and home visit
availability still point to `S1` and `S2` respectively.

The business system also knows the occupation and membership level. Submit only keys it will maintain.
The first `set` takes control of a key even if the model extracted the same value. Sending back the whole map
would prevent the model from updating those fields. Use review or manual editing for a one-time correction.

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json

{"set":{"occupation":"engineer","membership_level":"vip"}}
```

Neither key needs prior registration. The request publishes revision 3 directly and returns `200` with
`ETag: "revision:3"`. The following excerpt shows the result.

```json
{
  "revision": 3,
  "content": {
    "attributes": {
      "contact_channel": "sms",
      "budget": 400000,
      "visit_availability": "weekends",
      "occupation": "engineer",
      "membership_level": "vip"
    }
  }
}
```

To withdraw the occupation, send `{"remove":["occupation"]}` to the same endpoint.
Revision 4 keeps the membership level and the three analysis fields. Occupation falls outside the configured
field set, so it disappears from `attributes`. Withdrawal keeps the key under business control.
No event sequence number, source ID or revision number is required.

# Reference-level explanation

## Interfaces and versions

Paths below are relative to `/v1`. Only `PATCH` adds a route. Field configuration, structured generation and
v2 responses are proposed extensions. See [Generate and review Scope profiles](../docs/workflows/use-profiles.md)
for existing text-only behavior.

| Operation | Input and access | Success |
| --- | --- | --- |
| `POST /scopes/{scope_id}/subject-sources` | Business Scope. Require `subject_key` and `content`, write access to both Scopes and `server.admin` for a new binding | 201 with the personal Scope ID and two Sources |
| `GET /scopes/{scope_id}/profile-policy` | Personal Scope, `scope.read` | 200 with the policy and its `version`. A missing policy returns 404 |
| `PUT /scopes/{scope_id}/profile-policy` | Personal Scope, `scope.admin` | 200 with the updated policy |
| `POST /profile/flush` | Require `scope_id` and `scope.contribute`. An existing Profile also requires `artifact.write` | 200. Check `status` before reading a new revision |
| `GET /scopes/{scope_id}/artifacts/profile/profile` | `artifact.read`. Append `/revisions/{revision}` for history | 200 with an `ArtifactRevision`. Reading the current Profile before first publication returns 404 |
| `GET /scopes/{scope_id}/sources/{source_type}/{source_id}` | Same Scope, `scope.read` | 200 with the original evidence |
| `PATCH /scopes/{scope_id}/profile/attributes` | Require `scope.contribute` for creation or `artifact.write` for an existing Profile. Returning a Profile requires read access | 200 with the corresponding `ArtifactRevision` and `ETag` |

`subject_key` is the stable user identifier provided by the application. Both Scopes store the same JSON
`content` value. The application chose `speaker` and `text` for this example. `subject_type` defaults to and only accepts `user`. `source_type` defaults to and only accepts `content`.
On first use, `subject_scope_id` can name an existing personal Scope distinct from the business Scope.
Otherwise the server looks up or creates a Scope and reuses any existing route. Save the returned ID.
Repeating the same conversation request can create another Source pair.

## Field definitions and overrides

### Deployment configuration

`profile.attributes` is the logical path in the configuration example. The proposed Server setting
`POWERCONTEXT_SERVER_RUNTIME_PROFILE_ATTRIBUTES` accepts `true`, `false` or a JSON field map.
The default `false` retains text behavior. Select `true` for the built-in string fields
`name`, `occupation`, `location`, `language`, `interests` and `communication_preference`.
A nonempty field map replaces the built-in set. Deployment settings do not automatically rewrite historical Scopes.

| Field | Required | Constraints and examples |
| --- | --- | --- |
| Object key | Yes | Stable ASCII identifier such as `budget`. A rename defines a different field |
| `description` | Yes | Nonempty string describing meaning, units and extraction criteria. Use explicit statements by default. Specify a rule for business inferences |
| `type` | Optional | Defaults to `string`. A bare description is equivalent to specifying only `description` |
| `values` | Required only for `enum` | Nonempty array of distinct strings matched exactly. Omit for other types |

| Type | Accepted JSON value | Example |
| --- | --- | --- |
| `string` | Nonempty string | `"weekends"` |
| `integer` | Integer between `-(2^53-1)` and `2^53-1` inclusive | `300000` |
| `number` | Finite number | `4.5` |
| `boolean` | Boolean | `false` |
| `enum` | One of the declared strings | `"sms"` |

No implicit conversion applies. Both `"300000"` and `true` are invalid for an integer budget.
Arrays and nested objects cannot be attribute values. Invalid deployment definitions fail startup validation.
Invalid policy definitions return 422. Both identify the offending key.

### Existing personal Scopes

When creating a subject Scope, the server records the known subject key and whether to follow deployment
settings in the dual-write transaction. Targeting an existing Scope leaves its policy intact.
For an existing personal Scope, read the policy first. Assume `S_EXISTING` has policy version 5 and should
retain human review.

```http
PUT /v1/scopes/S_EXISTING/profile-policy
Content-Type: application/json

{
  "generation_enabled": true,
  "activation_mode": "review_required",
  "expected_version": 5,
  "attributes": true
}
```

| Request field | Required | Rule |
| --- | --- | --- |
| `generation_enabled` | Yes | Controls normal generation. It neither starts background scheduling nor restricts authorized direct assignments |
| `activation_mode` | No | Defaults to `automatic`. Explicitly pass `review_required` to retain review |
| `expected_version` | Yes | Send `0` for a new policy or the latest `version` for an existing one. Generation may also change the policy version |
| `attributes` | No | Omit to retain the selection. Use `true` for deployment fields (built-ins without a map), a map for a complete override, or `false` to disable. Reject `null` |

The policy response includes the stored `attributes` selection alongside existing fields. The example returns
`version=6` on success. A policy created automatically by a dual write already has a version and cannot be
overwritten using `expected_version=0`. This version guards policy changes only. Use the Profile's `ETag` for conditional
writes and the Candidate's own version for review.

Reuse a unique subject route when enabling attributes. If several subject keys point to the same Scope,
return 409 without modifying the policy. Separate the material by user first. Applications using ordinary Sources need no route. Record the subject key
on first dual-write binding and reject both writes with 409 on a subsequent mismatch. Keep group chats and historical
data of uncertain attribution in text mode.

## Generation results and progress

One `flush` processes one window. `previous_cursor` and `current_cursor` are the journal positions before
and after processing. `high_watermark` bounds this run. `processed_source_count` counts eligible inputs.
Skipping internal receipts or other ineligible rows can make this count smaller than the cursor advance.

| `status` | What the caller should do |
| --- | --- |
| `updated` | Read the published result at `artifact.revision` |
| `noop` | No new revision. Identical conclusions may advance the cursor, and an initial attempt may still leave no Profile |
| `review_pending` | Inspect the proposal using `candidate_id`. The published Profile and normal cursor stay unchanged |
| `disabled` | Check generation settings and mode before sending another request |
| `conflict` | This attempt did not commit. Read current progress before deciding whether to retry |

After normal automatic publication, if `current_cursor` is below `high_watermark`, the remaining material
can be processed. Avoid polling a pending or disabled window with repeated generation calls.
A `conflict` processing result is distinct from HTTP 409 for conflicting request conditions.

## Incremental updates from conversations

Reuse the Profile Supervisor schedule, explicit `flush`, Scope cursor and inference budget. Background scheduling
still needs to be enabled separately. Structured generation uses `profile.generate_structured`, with examples
separate from the text-only `profile.generate` prompt. The model receives only the definitions it can update, the previous
conversation summary, eligible analysis attributes and authorized new evidence from the current window.
Generation and Dream exclude all business-owned keys from writable fields, including withdrawn keys.
The server assigns short evidence IDs. If `E3` identifies the budget correction in `S3`, the model need only
update the budget and the summary.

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

All four fields are required. If nothing changes, return `{"content":null,"attribute_updates":{},"remove":[],"evidence":{}}`.
The keys of `attribute_updates` and `remove` must be disjoint. The keys of `evidence` must equal their union.
For evidence-only changes, repeat the current value in `attribute_updates` and supply the new references.

An explicit correction supersedes the previous value. For an unresolved contradiction, return `null` for the
key and cite the current evidence. The server also keeps valid opposing evidence from the preceding revision.
When earlier text must be checked, use only original material selected within budget. An old summary alone
cannot establish a new value. Omit the key if there is simply no new information.

The server checks keys, types, enum values, disjoint operations, evidence scope and permissions. An undefined
model key, unauthorized change or fabricated reference fails the attempt and leaves the window available for retry.
The server merges changes into the last complete Profile. Changes to attributes or evidence alone create a revision.
An identical result advances only the cursor. A change to generation time alone creates no revision.
Existing [inference budgets](2127_inference_budget_contract.md) and direct reference limits apply. Only shorten
the contiguous window for budget reasons before dispatch. Never silently truncate fields or evidence.

## Direct writes from business systems

`PATCH /v1/scopes/{scope_id}/profile/attributes` accepts a JSON object for a personal Scope with structured
profiles enabled. An application can create the first Profile before any conversation. Send only changed keys.
The `scope_id` in the path alone identifies the person. Use the `subject_scope_id` saved for that user.
If a caller can write to both personal Scopes, the server cannot detect a mistaken choice between them.

| Parameter | Location and type | Behavior |
| --- | --- | --- |
| `set` | Body, object | Omit for no assignments. Validate defined keys against the field map. Extra keys accept the nonempty scalars above. Reject `null` as a deletion |
| `remove` | Body, string array | Omit for no withdrawals. Keys must be unique and already under business control |
| `idempotency_key` | Body, optional nonempty string | Identifies one operation for this Scope and caller. Use a new key for a new operation |
| `If-Match` | Optional HTTP header | Pass the Profile `ETag` to guard against overwriting changes. Otherwise merge into the latest revision, with commit order deciding same-key writes |

At least one of `set` and `remove` must be nonempty. Their keys must be disjoint. The whole request succeeds
or fails together. The first transfer of ownership publishes even for an equal value because the origin changes.
Unchanged values and ownership return the existing revision, including repeated withdrawals of a business-owned key.
An initial assignment creates revision 1 with an empty summary and `null` for unspecified analysis keys.
Even in `review_required` mode, a direct write takes effect immediately. It creates no Candidate, schedules
no inference, leaves the cursor in place and preserves queued work.

### Retries and conflicts

This example withdraws occupation after revision 3. Both the condition and the idempotency key are optional.

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json
If-Match: "revision:3"

{"remove":["occupation"],"idempotency_key":"U1-withdraw-occupation-1"}
```

| Situation | Result |
| --- | --- |
| First success | 200 with revision 4 and `ETag: "revision:4"` |
| Lost response, exact retry after revision 5 | 200 with revision 4 and its ETag. Revision 5 remains current. Use GET for the latest value |
| Same key used to withdraw membership instead | 409. Use a new key for a different operation |
| New operation still conditioned on revision 3 | 412. Read the Profile again before deciding whether to overwrite |
| New request in a disabled mode or withdrawal of a model-owned key | 409. Check the target and field ownership |
| A string budget or one key in both assignment and withdrawal | 422. Correct the request. No other fields are committed |

Check current access first (403 if denied), then look up the receipt by idempotency key. Compare the normalized
operation and version condition. Check current mode, field definitions and version conditions only for new
operations. Concurrent retries can commit only once. Merge the latest Profile, record the caller, publish
and persist a receipt as an internal `lineage_only` Source in one transaction. A keyed request without changes
links its receipt to the existing revision. Exact retries preserve field evidence. Without an idempotency key,
a retry after an intervening write can overwrite that key again.

Errors retain `error.code`, `error.message` and `error.details`. For example, submitting
`{"set":{"budget":"400000"}}` would produce the proposed 422 response below. Resubmit the value as a JSON integer.

```json
{
  "error": {
    "code": "invalid_request",
    "message": "The request violates the API contract.",
    "details": {
      "errors": [{"loc": ["body", "set", "budget"], "type": "int_type", "msg": "Expected an integer"}]
    }
  }
}
```

## Profile fields and evidence

`GET` and `PATCH` share the same Profile representation and retain `family=profile, artifact_id=profile`.
The outer `sources` lists direct inputs to the entire revision. Inspect the corresponding `attribute_details`
entry for one field.

| Body field | Type and meaning |
| --- | --- |
| `schema` | Fixed at `powercontext.profile.v2`. Text-only history still returns `powercontext.profile.v1` |
| `content` | Conversation summary with `media_type` of `text/markdown`. Only v2 allows an empty string |
| `attributes` | Map of keys to scalars or `null`, covering configured fields and extra business keys that still have values |
| `attribute_details` | Per-key origin, last change time and evidence. Unevaluated keys have no entry |
| `generation` | Server metadata for the revision. Direct assignments use `mode=external_input` without a model or processing window |

For example, `attribute_details.budget` in revision 2 looks like this, with `content_digest` omitted.

```json
{
  "origin": "model",
  "updated_at": "2026-12-08T10:00:00Z",
  "sources": [{"source_type":"content","source_id":"S3"}]
}
```

- `origin` is `model`, `manual` or `external` according to the actual write path. The server records `updated_at`
  in UTC. Unchanged keys keep their original times and evidence. Each entry in `sources` includes `source_type`,
  `source_id`, `content_digest` and an optional `locator`. Short model IDs are local to one request.
  Here `E3` maps to `S3` in `S_U1`.
- Use `GET /v1/scopes/S_U1/sources/content/S3` to inspect the original. Check access, digest and fragment
  location. Report unverifiable evidence as unavailable. External attributes reference the receipt and the field
  key, including withdrawals. Details do not duplicate the original text.
- A configured key without evidence reads as `null` and has no details. Conflicting evidence produces `null`
  with `reason=conflict` and references to both sides. Explicit withdrawal sets a configured key to `null`
  and adds `reason=withdrawn` with evidence of the withdrawal. Withdrawn extra business keys retain details only. Business control persists.
- Direct writes only change attributes. The conversation summary may still mention an older value. Display the
  two separately and use `attributes` for decisions. Generation, Dream (including ordinary Tag revision), prompt
  examples and context assembly exclude external attributes and receipts. The same information can independently
  appear in conversations. Context omits Profile by default and includes only the summary when explicitly selected.

## Review, editing and restoration

With `automatic`, publication is immediate. With `review_required`, one Candidate contains the complete
summary, merged attributes and evidence. Reviewers see changes to the summary and attributes and can
expand evidence by key. Suppose the example budget correction requires review.
Then `flush` returns `review_pending` and a `candidate_id`, the cursor stays at 2 and the published budget
remains `300000`. Call `POST /v1/candidates/get` with `scope_id` and `candidate_id`. If the Candidate's
`version` is 1, send the following approval.

```http
POST /v1/candidates/approve
Content-Type: application/json

{"scope_id":"S_U1","candidate_id":"C1","expected_version":1}
```

- Approval changes the budget to `400000` and advances the cursor to 3. Reviewers may use
  `POST /v1/candidates/revise` to edit analysis within the admitted evidence, then approve the new Candidate
  version. For a business rejection, send the same identity and version with a `reason` to
  `POST /v1/candidates/reject`. Rejection consumes the window and preserves the published Profile.
  Reading requires `scope.read`. Review actions require `scope.review` and existing ownership checks.
- When a manual replacement, restoration, Dream or direct assignment publishes first, invalidate the pending
  proposal, clear its pointer and preserve review history in the same transaction. Check for effective
  configuration changes before further processing or a decision. Stale approval returns 409. System invalidation
  preserves the cursor, allowing the next `flush` to retry the same normal window. Recheck the Profile revision,
  effective configuration, permissions and cursor at commit.
- Manual replacement still requires `If-Match`. Text-only legacy writes cannot overwrite v2. Generic editing,
  review and Dream cannot change business-owned keys. Restoration appends a complete revision. Compare each
  business value, ownership, withdrawal record and last change receipt. Return 409 for any mismatch.
  If an occupation is set to engineer, withdrawn and set to engineer again, the first receipt cannot replace
  the last one. Use `PATCH` for business corrections.

### One-time corrections

Suppose `S3` clearly states 400,000 yuan but the pending proposal says `40000`. Submit `scope_id`,
`candidate_id` and `expected_version` to `POST /v1/candidates/revise` with the following object as
`proposal`. Then approve the revised Candidate version.

```json
{
  "attribute_updates": {"budget": 400000},
  "evidence": {"budget": [{"source_type":"content","source_id":"S3"}]}
}
```

To correct a published Profile, use the same object as `content` in `PUT /v1/scopes/S_U1/artifacts/profile/profile`.
The proposed v2 manual write format accepts optional `attribute_updates`, `remove` and a full summary in
`content`. Omitted parts keep their previous values, including an empty summary. For each changed key, supply
original references in `evidence` from the admitted evidence of that Candidate or Profile. The server records
`origin=manual`. The model can still update the budget when the customer changes it again.

## Configuration changes and historical data

The server records a digest of the effective definitions and a fingerprint for each analysis key. Configuration
changes leave published revisions intact. On the next generation, preserve unchanged keys, remove retired
analysis keys and reassess changed keys, using `null` for insufficient evidence. Do not carry over the old
summary when a field disappears or changes meaning or type. Direct assignments do not recompute analysis.
Business-owned keys retain their values, ownership and sources. A new definition cannot coerce an existing
value. Validate later `set` operations against the current type and continue to allow `remove`.

With an existing v2 Profile, `attributes: false` pauses structured publication and retains the last revision.
The `flush` result is `disabled` and new material stays unconsumed until reactivation. Scopes without a v2
Profile use text mode when disabled. Published v1 history remains readable. Activation preserves the cursor.
Old prose alone cannot serve as attribute evidence.

If historical conversations were already processed without producing a Profile, for example because the text
model always returned `content=null`, select the initial evidence explicitly.

```http
POST /v1/profile/flush
Content-Type: application/json

{
  "scope_id": "S_EXISTING",
  "initial_sources": [{"source_type":"content","source_id":"S_OLD"}]
}
```

`initial_sources` is an optional nonempty list of references, available only when the Scope has no published
Profile or pending proposal. Accept only authorized, previously consumed original material from the same Scope
within budget. Initial generation follows the generation and review policy. Candidate and generation records
store the selected original references without inventing a contiguous window for disjoint inputs.
Neither approval nor rejection moves the normal cursor. Do not replay processed material without explicit selection.
If a direct assignment creates a Profile first, the initial proposal becomes invalid. The application can then
select historical evidence for `Dream.revise_profile` on that Profile. Dream still requires review and leaves
the normal cursor unchanged.

### Storage and upgrades

Reuse `pc_artifacts`, existing lineage and Candidate storage. Add only a nullable `attribute_config` column to
`pc_profile_policies` for the personal Scope selection, optional override and known subject key.
Use cumulative migration `000`, keeping both migration chains and archive recovery in sync. Keep the 256 KiB
limit on Markdown. Set a separate budget for attributes and evidence, rejecting the whole change if exceeded.
Support both formats in OpenAPI, the SDK, Dashboard
and historical reads. Upgrade readers and writers before activation and reject incompatible older writers.
The design adds no label tables, separate configuration Artifacts or per-attribute versions.

## Acceptance scenarios

1. Unselected Scopes retain text behavior. Built-in fields need no additional setup. Two users sharing one
   configuration see only their own material.
2. Ingest the same user through sales and support. Inspect distinct original passages for each field.
   A target subject mismatch prevents both writes. Enabling attributes on a multi-subject Scope fails
   without altering the policy.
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
