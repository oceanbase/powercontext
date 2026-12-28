---
title: "RFC 3102: Structured labels in Profile"
description: "Keep readable prose, typed labels, and field evidence for one subject in a versioned Profile with direct external updates, dependency-aware freshness, review, and restoration."
---

- Proposal Name: `structured_profile_labels`
- Start Date: 2026-12-07
- RFC PR: [oceanbase/powercontext#3102](https://github.com/oceanbase/powercontext/pull/3102)
- Tracking Issue: [oceanbase/powercontext#3101](https://github.com/oceanbase/powercontext/issues/3101)

# Summary

Extend the existing `family=profile, artifact_id=profile` Artifact with a versioned
`powercontext.profile.v2` body containing Markdown and structured labels. A label has a stable key, a typed value,
an assessment state, and its own evidence references. One generation produces both representations; one Candidate,
when review is required, approves them together; one immutable Profile revision saves them together. Reading a label
opens its particular evidence rather than every Source used by the Profile.

Add a small `profile-schema` Artifact family for reusable label definitions and an explicit, revision-pinned binding
in Profile policy. Reuse existing Source capture, processing cursors, Artifact storage, Dream `revise_profile`,
conditional writes, and review infrastructure. Existing discovery Tags remain unchanged.

For example, a call indicates that a customer intends to buy soon, and a business system supplies the customer's
occupation. The application can inspect the call excerpt for intent and the source record for occupation. Correcting
an occupation that never entered analysis leaves the intent usable. Withdrawing a budget that informed the analysis
requires reassessing the conclusions that depended on it.

This proposal uses `c5c4707169de1e911f73c02439352013e5195242` as its implementation baseline. A subject can start
with structured analysis and add external attributes later. Both share one Profile history.
[Cross-subject search](https://github.com/oceanbase/powercontext/pull/3257) is optional and reviewed separately.

# Motivation

A readable paragraph such as “The customer has high purchase intent and prefers off-road vehicles with gasoline
engines” is useful to a person but insufficient for an application. Applications need to read
`purchase_intent=high`, distinguish missing evidence from low intent, and answer why `energy_preference=gasoline`
was assigned.

Profile already has immutable revisions, whole-Artifact lineage, review, history comparison, and restoration.
The missing contract is structured values and the correspondence between each value and its evidence.
Encoding `energy_preference:gasoline` as an ordinary Artifact Tag does not provide types, a definition revision,
attribute-specific evidence, or content revision semantics.

The intended result is one coherent Profile, with a readable representation and machine-readable attributes.
It must not create a second independently updated profile, copy call transcripts into every label, or require a
second model call merely to extract labels from a newly generated paragraph.

Applications also already hold attributes such as a recorded name, gender, account opening location, or occupation.
Re-inferring these values from a transcript wastes model work and can change the supplied information. These values
need a deterministic assignment path, evidence showing the exact external record, and an explicit correction or
withdrawal path. They may inform analysis when configured, but “externally supplied” does not mean verified truth or
a confidence of 1.0.

# Guide-level explanation

## 1. Configure what to extract

An administrator creates a Schema in a configuration Scope. For example:

| Stable key | Display name | Type and values | Interpretation |
| --- | --- | --- | --- |
| `purchase_intent` | Purchase intent | enum: `high`, `medium`, `low` | Assess an explicit purchase plan, conditions, and timing using the configured business rule |
| `vehicle_preference` | Vehicle preference | enum: `off_road`, `sedan`, `other` | Record explicitly expressed preference, not merely a vehicle mentioned in conversation |
| `energy_preference` | Energy preference | enum: `gasoline`, `hybrid`, `electric` | Distinguish a stated preference from a salesperson's recommendation |
| `budget_yuan` | Budget in yuan | `integer` | The customer record supplies the amount in whole yuan. The administrator enables `use_as_context=true` for analysis |

These are examples of application-owned definitions, not built-in industry classifications.
“High intent” is a rule-based inference, not a measured probability of purchase. A conditional statement such as
“If that price works, I can order soon” retains its condition in the explanation; it does not guarantee conversion.

Each structured Profile describes one fixed subject. The application provides a dedicated Scope, a business key,
a role, and an exact Schema revision. Employee and customer Scopes may use different Schemas. The application
identifies speakers in the evidence because call direction alone cannot establish identity. Keep a shared group
Profile in text mode. To profile one participant, select that person's evidence for a separate Scope.

Several subject Scopes can reference the same Schema without copying its definition. Publishing a new Schema revision
does not silently update those bindings. The application explicitly changes the desired bindings and requests repair
where necessary. Parent-child Scope relationships grant neither configuration inheritance nor evidence access here.

## 2. Supply known attributes directly

An administrator maps `budget_yuan`, `gender` and `occupation` to the same customer record.
The application submits ordered changes. The service validates and saves the supplied values alongside the analysis
labels without model inference. The application does not need to read the Profile or policy before each update.

The Profile can immediately show “Gender: male — externally supplied”. Clicking it shows the authorized source
system, record, field, event version, and recorded time. It does not show a fabricated call excerpt or a model
confidence score. If an external value is wrong, the application submits a new correction event; withdrawal is also
explicit. Only the authorized external-input command can assign these values directly.

Suppose `occupation` has `use_as_context=false` and the model assessed purchase intent as high from calls alone.
After a correction or reconfirmation, the Profile shows the new occupation and provenance. The intent and paragraph
remain usable with their original evidence times. Withdrawing a budget previously supplied to analysis marks
affected conclusions for refresh and keeps their historical evidence available.

Import makes no model call. If there is no Profile, it creates the first revision with the supplied fields and an
“Analysis not yet generated” notice. The application can wait for new calls or request Dream repair with selected
historical evidence. Both forms of analysis incur model cost.

```mermaid
flowchart LR
    X["Authorized external event"] --> V["Check binding, Schema and event order"]
    V --> T["Commit receipt and complete Profile together"]
    T --> E["External fields with exact origin"]
    T --> D{"Did a dependency change?"}
    D -->|No| K["Keep the previous assessment and expiry"]
    D -->|Yes| S["Mark affected results for refresh"]
    S --> G["Later analysis with sufficient evidence"]
```

## 3. Generate a paragraph and labels together

The application captures authorized call transcripts using the existing Source API. The existing Profile scheduling
or flush path processes a bounded window. The generator receives the pinned Schema, a permitted analysis view of the
previous Profile, eligible new evidence, and explicitly allowed external facts. The server retains the complete
snapshot for merging and validation.

```mermaid
flowchart LR
    S["Pinned Schema and subject"] --> G["Joint Profile generation"]
    P["Previous analysis: allowed text, labels, evidence"] --> G
    N["New authorized Source window"] --> G
    G --> V["Type, evidence and snapshot validation"]
    V --> C["One Candidate when review is required"]
    V --> A["Automatic publication when policy permits"]
    C --> A
    A --> R["One Profile revision: Markdown + labels + lineage"]
    R --> E["Click a label to inspect its evidence"]
```

The normal successful generation attempt uses one model request for the paragraph and all analysis-owned labels.
The server combines that result with the accepted external fields; the model cannot rewrite them. Validation and
publication happen on the server. Failed attempts, retries, and a later Dream repair are separate work.

## 4. Inspect a label

The Profile page shows the paragraph and labeled values. Clicking “Energy preference: gasoline” opens only the
evidence associated with that field. For example, it opens the customer's statement in call `call/T005`, lines 12–13.
In this example the statement explicitly expresses a gasoline preference. Merely ruling out electric vehicles would
not establish a preference for gasoline over hybrid vehicles.

The authoritative location is a structured Source locator. A timestamp such as `02:08` is an optional display derived
from upstream ASR metadata mapping those lines to audio offsets. It is not an arbitrary string supplied by the model.
The initial delivery guarantees text-span inspection; it does not add audio playback or a generic time-range locator.

If the Source is inaccessible, removed, or no longer matches the recorded digest, the view reports unavailable or
changed evidence. It never silently substitutes a newer document or fabricates a quote.

## 5. Update and repair

When a new call concerns price but not engine preference, the old engine preference and its original evidence can
remain unchanged. An omitted field does not delete a previous finding, and an unevaluated field is not “low”.

If the extraction rule was wrong and no new call arrives, the application can invoke existing Dream
`revise_profile` on the exact current Profile with selected historical evidence. Dream produces a complete replacement
Candidate; approval publishes a new Profile revision without rewinding the Source cursor.

History compares the paragraph, changed label values, evidence, states, and Schema identity. Restoring an older
revision appends a new revision containing that complete historical business snapshot, provided its external input
state still matches the current state. It never combines an old paragraph with current labels or rolls back an
external event watermark. Restoring obsolete external values requires a new authorized external event.

# Reference-level explanation

## 1. Scope and invariants

The two delivery stages in section 11 together provide the following guarantees.

1. One Profile identity per Scope, unchanged from the existing contract.
2. An opt-in v2 body; unconfigured Scopes retain the existing text-only behavior.
3. An immutable, reusable label Schema and explicit subject-Scope binding.
4. Joint generation, complete-snapshot validation, and per-label evidence inspection.
5. Both automatic and review-required Profile publication, plus Dream repair through the existing operation.
6. Full-snapshot conditional editing, comparison, guarded restoration, and v1 historical reads.
7. Explicitly bounded evidence and model input, with no model call for ordinary reads.
8. Deterministic external-field assignment, correction, withdrawal, and provenance in the same Profile.
9. Determine prose and label freshness from the actual analysis inputs and protect external ownership and ordering.

It MUST NOT add per-label Artifact identities, per-label cursors, a separate label approval system, implicit
cross-Scope Source reads, automatic Schema inheritance, or changes to `Dream.revise_tags`.
No raw transcript is copied into a label. This proposal does not change Atomic Memory or Topic Memory generation.

## 2. Profile Schema as a configuration Artifact

Introduce `family=profile-schema`, with content discriminator `powercontext.profile-schema.v1`.
It uses existing Artifact create, exact-revision read, conditional replacement, and history infrastructure.
Creation and replacement require administrator authority in the owning Scope. Reading requires explicit access to
that configuration Artifact. A Schema has no model generator, Source cursor, or Dream operation in this delivery.

A Schema contains a name, description, and ordered `fields`. It defines business meaning, values, and write rules.
A deployment can configure search for an existing exact Schema revision and digest. Installing, rebuilding, or
retiring an index leaves the Schema, subject bindings, and Profile revisions unchanged. Each field defines the following.

| Field | Contract |
| --- | --- |
| `key` | Stable ASCII identifier matching `[a-z][a-z0-9_]{0,63}`; unique within a Schema |
| `name` | Human-readable display name; renaming it does not change the key |
| `description` | Meaning of the property and its subject |
| `value_type` | `string`, `integer` (signed 64-bit), `number`, `boolean` or `enum` |
| `max_bytes` | Optional positive UTF-8 byte limit for strings. Reject longer values without truncation |
| `enum_values` | For enums only: unique stable string keys and display names |
| `write_mode` | `analysis` by default, or `external`; one writer class per field |
| `extraction_rule` | For analysis fields: declarative business guidance, including conditions and conflicting-evidence handling |
| `allow_inference` | Defaults to false; enabling it permits this declared business inference, not unsupported sensitive-attribute inference |
| `source_types` | Initially only `["content"]`; evidence must be stable captured content, including external-event receipts |
| `external_binding` | Required for external fields: stable binding key resolved in subject-Scope policy |
| `source_field` | Required for external fields: JSON Pointer into the captured event, such as `/record/gender` |
| `use_as_context` | For external fields, defaults to false; explicitly permits using this value in model analysis |
| `valid_for_seconds` | Optional positive validity period measured from the latest supporting evidence's recorded time |

First delivery excludes multi-valued labels, arbitrary JSON Schema execution, expression evaluation, and automatic
discovery of new fields. A proposed new field requires a new Schema revision.

An external field has no model extraction rule and cannot enable inference. Its value is assigned by the authorized
external-input command after the same type/enum validation. First delivery supports leaf paths directly below
`/record/`; no computed mappings, array traversal, or transformations. Each external field maps to exactly one
binding and one path. A path cannot ambiguously populate multiple fields within a binding.

After an external field has received a value or withdrawal, ordinary updates must preserve the field, its
ownership, type, bounds, enum keys, validity rule, source mapping and record identity. An explicit withdrawal
keeps the origin and ordering watermark. Display names may change and compatible fields may be added.
Retiring the binding, disabling structured mode or transferring ownership requires a separate migration.

Types are strict: a boolean is not an integer; numbers must be finite; enum values must match declared keys.
Unknown, conflicted, or withdrawn assessments have a null value rather than an invented enum member.
Empty strings are invalid assessed string values. Display names do not serve as lookup keys.

An `integer` field takes an unquoted decimal JSON integer. Reject strings, booleans, fractions, exponent notation
and out-of-range values. The server, SDK and Dashboard must parse, compare and write signed 64-bit integers
without passing through floating point. The current JSON canonicalizer rejects integer magnitudes above
`2^53 - 1`. For structured Profiles, bind canonicalization to the format version. Write these fields in the
shortest decimal integer form (normalize `-0` to `0`) and keep all other rules unchanged. Apply the same rule
to Prompt demonstrations, Candidates, external events and receipts, snapshots and digests. Verify replays
using the original version. Existing v1 digests remain unchanged.

The limits contract adds configurable `POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_LABELS` (default 32) and
`POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_LABEL_EVIDENCE` (default 128 distinct evidence references per Profile).
Distinctness uses the canonical `(source_type, source_id, source_digest, locator, external_field_path)` tuple within
the subject Scope; `external_field_path` is null for ordinary text evidence. Reusing the same span or external field
for several labels counts once, while different spans or external fields count separately. Relation and inherited
origin do not create another evidence identity.
Both apply to generation, manual writes, review, and Schema binding as appropriate; they are independent of ordinary
Artifact Tag limits. The existing 256 KiB Profile content budget applies to the entire serialized v2 body.
Over-limit writes fail explicitly; readers continue to read valid historical records after a limit is lowered.
Limit defaults must be exercised with representative payloads before implementation release.

## 3. Explicit policy binding and configuration provenance

Extend ProfilePolicy with nullable `structured` configuration. Omitted on an existing policy update means preserve
the current configuration, not clear it. Existing `expected_version` concurrency semantics remain.

Proposed policy update:

```json
{
  "generation_enabled": true,
  "activation_mode": "review_required",
  "expected_version": 3,
  "confirm_single_subject": true,
  "structured": {
    "schema_address": {
      "scope_id": "scp_config",
      "artifact": {
        "family": "profile-schema",
        "artifact_id": "schema_sales",
        "revision": 2
      }
    },
    "subject": {
      "key": "customer-001",
      "role": "customer"
    },
    "external_bindings": {
      "crm_customer": {"source_system": "crm", "record_id": "C123"}
    }
  }
}
```

The binding is an exact `ArtifactAddress`, not a scope-local `ArtifactRef`. The subject key is business context,
not an authenticated Principal or a grant of permission. Initial structured processing requires one explicitly
identified subject per Scope; existing multi-person text profiles remain supported in text-only mode.

### Subject identity and attribution of existing evidence

`subject-sources` routes evidence through the existing `(subject, user, subject_key)` binding.
`structured.subject` identifies the `(key, role)` described by the Profile. Applications that ingest Sources directly
need no routing binding. When the subject target has an active structured policy or a pinned subject, `subject_key` must equal `key`. The routing kind `user` does not determine the business role.
Serialize routing writes and policy changes for the same Scope. A conflict returns HTTP 409 and commits neither copy.

On initial binding or a change of subject before pinning, if a Profile exists or the Source journal is nonempty,
the administrator must explicitly supply `confirm_single_subject=true` in that policy request to confirm that the
existing material applies to this subject. The server uses the current head and journal watermark to decide whether confirmation is required, without scanning history or inferring speakers.
Reject the request without confirmation. A group Profile or material of uncertain attribution cannot be converted
this way. Create a separate Scope and recapture attributable evidence with authorization. Rerouting does not move
history. Earlier prose cannot serve as field evidence. The application supplies speaker context, and the server
does not guarantee speaker identification for individual lines.

The first v2 publication pins `(key, role)` in a server-owned field of `pc_profile_policies.structured_config`
in the same transaction. Even without external inputs, disabling the policy (returning `structured: null`),
restoring v1, deleting the Profile, or changing a route preserves this identity. Subsequent bindings, publications,
and archive restores must validate and preserve it, rejecting conflicting writes. Use a separate Scope for a different
subject. Scopes that have always used plain text retain their existing behavior.

### External records and configuration access

`external_bindings` resolves Schema binding keys to a specific external system and record for that subject. It is
empty when no external fields are configured. It is not a cross-Scope grant or automatic caller/callee mapping.
Binding keys are unique stable identifiers, bounded by the field limit. The first delivery requires subject-Scope
administrator authority to configure bindings and submit external updates; a caller cannot acquire that authority
by putting `source_system` or `origin` in a payload. A configured system name identifies the asserted upstream origin,
not independent verification of that system. Delegated connector credentials and per-field ACLs are outside this RFC.

Binding requires Profile-policy administration in the subject Scope and read access to the selected Schema.
Generation and approval recheck Schema access under their actual identities, including the configured background
principal. Sharing a Schema does not share Sources or Profile data. A Profile reader need not receive the whole
enterprise configuration catalog; the saved label name/value snapshots are part of the authorized Profile.

The server resolves the Schema revision and content digest when binding. Each generation and Candidate freezes the
binding, subject, Schema address/digest, and effective Prompt identity. Record the Prompt definition version,
built-in version and `compiled_digest`. Include the Scope customization revision and the deployment entry ID
and version whenever each applies. Deployment guidance text stays on the server. A change to any relevant binding or effective
Prompt invalidates publication prepared against the old configuration. An unrelated update to another
Schema revision does not invalidate a pinned revision.

For a pending source-window Candidate, changing the relevant policy binding atomically records a rejection with
server-reserved reason `profile_configuration_changed`, clears the pending pointer, and leaves the cursor unchanged.
A changed Prompt selection is handled by the same guarded invalidation path when the next flush or decision detects
it. The next flush may retry that original window under the new configuration, even when no Profile head exists and
no new Source arrives. Candidate history is retained. The policy, pending pointer, and cursor guards must prevent an
old in-flight worker from publishing. This is configuration invalidation, not the ordinary user rejection path;
supplying the reserved reason in a user rejection cannot change cursor semantics.

The Profile records the exact Schema address/digest as configuration provenance, separate from inference
`lineage.sources` and `lineage.artifacts`. Those collections remain Scope-local; do not insert a foreign-Scope
ArtifactRef into them. Configurations must remain readable for authorized historical inspection.
A Schema revision referenced by a live binding or retained structured Profile/Candidate is protected from physical
purge; any future deletion implementation must account for these references.

Explicit `structured: null` disables future structured generation but does not rewrite a v2 head. While a v2 head
remains, automatic text-only generation is blocked with a configuration conflict until an administrator either
rebinds a Schema or explicitly restores a text-only revision. Once external state has been adopted, disabling the
binding or restoring text-only content is rejected. Both disabling and restoring preserve the pinned subject.
Old clients cannot erase labels or reset external ordering state.

## 4. Profile v2 body and label semantics

Preserve `content` as Markdown and existing `generation` metadata. `media_type=text/markdown` describes the readable
content field, not the encoding of the entire Artifact envelope. Add the configuration identity, subject, labels,
and server-owned external-input and analysis-freshness state.

The following is an illustrative business-body fragment; publication supplies the existing generation metadata
and actual digest values:

```json
{
  "schema": "powercontext.profile.v2",
  "media_type": "text/markdown",
  "content": "The customer prefers gasoline engines for the stated charging constraints.",
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {
        "family": "profile-schema",
        "artifact_id": "schema_sales",
        "revision": 2
      }
    },
    "digest": "sha256:<server-resolved-schema-digest>"
  },
  "subject": {"key": "customer-001", "role": "customer"},
  "labels": [
    {
      "key": "energy_preference",
      "name": "Energy preference",
      "value_type": "enum",
      "value": "gasoline",
      "value_name": "Gasoline",
      "state": "asserted",
      "basis": "explicit",
      "origin": {"kind": "model"},
      "explanation": "The customer explicitly prefers gasoline engines and cites inconvenient charging as the reason.",
      "as_of": "2026-12-07T08:00:00Z",
      "valid_until": null,
      "analysis_state": {
        "status": "current",
        "external_context_keys": [],
        "external_context_valid_until": null
      },
      "evidence": [
        {
          "relation": "supports",
          "source_ref": {
            "source_type": "content",
            "source_id": "call/T005",
            "locator": {"kind": "line_range", "start_line": 12, "end_line": 13}
          },
          "source_digest": "sha256:<captured-source-content-digest>",
          "recorded_at": "2026-12-07T08:00:00Z"
        }
      ]
    }
  ],
  "external_inputs": {},
  "analysis_state": {
    "status": "current",
    "external_context_keys": [],
    "external_context_valid_until": null
  }
}
```

The complete label collection has exactly one entry per bound Schema key in Schema order. The server supplies
`name`, `value_type`, and the enum display `value_name` from the pinned Schema; `value_name` is null for non-enum or
null values. These snapshots let an authorized Profile reader render the result without access to the Schema catalog.
The model chooses declared analysis keys and values, not arbitrary new keys, display names, or external values.

- `asserted`: a typed non-null value, a short evidence-based explanation, and at least one supporting reference.
- `unknown`: null value, no claim of a negative result; optional contextual evidence explains the lack of support.
- `conflicted`: null value and evidence describing incompatible observations; do not select a value merely to fill the field.
- `withdrawn`: an external value was explicitly withdrawn; null value with the withdrawal receipt retained as context.
- `basis`: `explicit` for stated facts or supplied external values, `inferred` for a Schema-permitted business
  inference, or null for unknown/conflicted/withdrawn.
- `origin.kind`: `model`, `manual`, or `external_input`; null only for a field never assessed or supplied. The
  server assigns it from the actual write path. It is distinct from the Source format `source_type=content`.
- `relation`: `supports`, `contradicts`, or `context`. An inference may have counterevidence; its explanation states
  the condition and why the configured rule still supports the selected value.

Server-validated Source capture time is the initial `recorded_at` basis. This is observation time in PowerContext,
not a claim about when the call occurred. Original call time can be shown separately from Source metadata.
Future event-time windows need an explicit trusted event-time contract.

`as_of` is the latest recorded time among the evidence actually used to assess the label. Pure carry-forward
preserves it. If a validity period exists, `valid_until` is computed from the latest supporting evidence's recorded
time, not the latest generation time. An analysis label supported by external facts additionally takes the earliest
finite expiry of those supporting facts; its own configured TTL cannot extend an external dependency. Re-reading old
evidence does not renew validity. Expiration is a read-time status;
the stored historical snapshot is not mutated and no periodic model call is needed.
Unknown/conflicted/withdrawn labels do not fabricate a support-derived expiry; an unknown label without evidence has null
`as_of`. For API consumers and UI rendering, the effective state is `expired` when stored state is `asserted` and
`valid_until <= evaluation_time`; otherwise it equals the stored state. The canonical Artifact read remains an
immutable snapshot. Clients evaluate this rule at read/use time and must not include expired values in active-value
filters. The analysis-freshness exclusion described below also applies to analysis fields. Historical inspection may
still display the saved value with its expiry. SDK/UI helpers share these rules.

### Switching Schema revisions

A v1 Profile has no structured assessment. A v2 snapshot always covers the full bound Schema.
Rebinding alone leaves the saved revision intact. While its Schema differs from the active binding, readers
can inspect it as history. Exclude it from current context and from search under both bindings.

The next authorized external update, including a withdrawal, can publish directly under the new Schema.
Check the pinned subject and protected external mappings, then apply the rules below and the patch in one
transaction. If generation or Dream runs first, apply the same rules before building `previous_analysis_view`.
Only eligible results enter that view. No intermediate Profile revision is needed.

- Keep unchanged fields with their original evidence, dates and freshness. Refresh display names from the new
  Schema. Preserve every accepted external value omitted by the patch. New external fields start unknown.
- Initialize new analysis fields and fields with changed rules or types as `unknown` with `not_generated`,
  no evidence and no origin. Removed fields remain in history. Never coerce incompatible values.
- Mark existing prose `needs_refresh` when an analysis field is removed or its rules change, or when a
  dependency changes or expires. A display rename or an added unassessed field alone leaves independent results
  intact. Revoking permission to use a key in analysis invalidates results that depended on it.

For example, add a financing preference and then withdraw `budget_yuan` before the next call. The withdrawal
takes effect immediately, financing preference awaits assessment, and an independent energy preference keeps
its original evidence. The update makes no model call. Later generation or Dream can assess the new field.

### External label provenance and analysis freshness

For an externally supplied label, the same label structure additionally carries a server-owned origin. An example
fragment for a Schema-declared external field is:

```json
{
  "key": "gender",
  "name": "Gender",
  "value_type": "enum",
  "value": "male",
  "value_name": "Male",
  "state": "asserted",
  "basis": "explicit",
  "explanation": "Supplied by the configured customer-record system.",
  "as_of": "2026-12-07T08:00:00Z",
  "valid_until": null,
  "origin": {"kind": "external_input"},
  "evidence": [
    {
      "relation": "supports",
      "source_ref": {"source_type": "content", "source_id": "<server-derived-external-event-id>"},
      "external_origin": {"label_key": "gender", "field_path": "/record/gender"},
      "source_digest": "sha256:<captured-event-content-digest>",
      "recorded_at": "2026-12-07T08:00:00Z"
    }
  ]
}
```

`field_path` points into the immutable captured event's JSON representation. It is separate from SourceLocator;
it does not invent a JSON-pointer locator variant, ASR line, or audio timestamp. For a withdrawal it points to the
corresponding entry in the event's `withdraw` array. A source-detail read retains the event's JSON representation so
an authorized client can resolve the pointer. The UI displays “externally supplied”, the recorded value, asserted
upstream version/time, and server recording time. It never describes this as a model assessment or adds confidence
1.0. External metadata is provenance, not a proof of truth.

The receipt Source stores the event, binding identity, authenticated submitter, effective configuration and
request digest once. Its internal target identifies the exact adopting Profile revision. An authorized reader
follows `source_ref` to that receipt to resolve the record, event and adopting revision in one lookup.

The label's `origin.kind` identifies the writer. Only external evidence adds `external_origin` with the mapped
`label_key` and `field_path`. Check both against the receipt and its adopting snapshot. Two fields in one event
are distinct evidence. An analysis label can cite this same evidence while keeping `origin.kind=model`.

The top-level `external_inputs` maps each binding key to just its last accepted sequence, for example
`{"crm_customer": 3}`. A configured binding with no accepted event starts at zero. Only acceptance of the next event advances the watermark.
All writers preserve untouched fields and their evidence. Replay uses the indexed receipt even for older events.

### Which results need a refresh

The paragraph and each analysis label have their own
`analysis_state` recording the external inputs to that result. The top-level state describes the paragraph.
Read each label using its own state. External labels follow their own assessment and expiry. The server stores
all dependencies and states in one snapshot without separate label revisions or approvals.

| Result | Server-recorded `external_context_keys` |
| --- | --- |
| Paragraph and labels newly assessed by joint generation or Dream | Every external key supplied in that request, including explicit absence hints and dependencies of prior analysis used as input |
| Unchanged label carried forward | Preserve the original dependencies, evidence and times. Rules must be unchanged and all section 5 checks must pass |
| Manually authored or edited result | Conservatively include all external fields in the Schema, even those never assigned. A person can see information withheld from the model |

Record distinct keys and set `external_context_valid_until` to the earliest finite expiry of the active
inputs, or null if none expires. Every new assessment in one joint request shares the same inputs. A model
can rely on a field without citing it.

The server applies these rules to each result's `status`.

1. When external input creates the first Profile, the paragraph and analysis labels are `not_generated` with empty keys and null
   expiry. Analysis labels start as `unknown` without evidence or origin. Importing over v1 retains the old
   prose for history with `needs_refresh`.
2. For an accepted patch, intersect the assigned and withdrawn Schema keys with each `current` result's
   `external_context_keys`. Mark the result `needs_refresh` if they intersect or its dependency has expired.
   A new event confirming the same value changes its receipt and counts as an assignment. An exact replay
   makes no change. Preserve the state and dates of all other results.
3. At dependency expiry the effective state becomes `needs_refresh` even without a new event or revision.
   Imports, replay, restoring an old value, skipping internal Sources, and partial manual edits cannot revive a
   stale result. Only validated complete generation, Dream repair, or an authorized complete manual replacement
   with current evidence can publish a reassessment.
4. SDK, Dashboard, current text projections, and prepared context use the same rule. Check an analysis label's
   freshness before its own assessment and expiry. Omit stale prose from current context and show a refresh notice.
   Independently valid labels remain readable even when the paragraph is stale. Historical reads retain the original
   prose, values, and evidence. Import schedules no model work. Independently eligible processing may still run.

For example, a first call establishes energy preference without external inputs. The next generation uses a budget
to reassess intent and carries energy preference forward unchanged. Withdrawing the budget makes the new paragraph
and intent stale. Energy preference remains valid on the first call's evidence and original timeline.

## 5. Evidence identity, lineage, and disclosure

Each newly selected analysis reference must resolve to an eligible captured Content Source or a validated adopted
external fact supplied in the generation evidence catalog. It includes the existing structured `SourceRef` and the stored Source content digest.
A line-range locator points into the exact captured `content` string. Normalize line endings once at ingestion or
define the adapter's exact text rendering; do not renumber lines differently between generation and display.

The model receives server-assigned evidence IDs and line-numbered text or bounded excerpts. It returns IDs and
selected line ranges. The server validates IDs, bounds, Source digest, the configured subject identity, and any
submitted quote before constructing durable references. Existing arbitrary Source metadata and speaker labels do not
constitute a trusted participant-identity protocol. The application supplies speaker context in its captured content;
this delivery does not claim deterministic verification of which person spoke each line. The server cannot prove
semantic truth by JSON validation; inference quality and speaker attribution remain evaluation and review
responsibilities. A trusted participant-to-line mapping protocol is a separate extension.

Do not invent a Source revision field: current SourceRef has none. Corrected transcripts use a new Source identity
or another explicitly versioned capture contract, not overwrite of the cited text.

Short `quote` strings in the conceptual UI are produced from authorized Source reads, not stored as a second
authoritative transcript in every label. The initial Artifact body stores references and explanations, not duplicated
quotes. Source access must be checked when expanding evidence, even when Profile access succeeds.
Unavailable evidence is shown without returning a cached quote. Profile conclusions are derived content already
covered by Profile access; revoking a Source does not automatically retract those conclusions.

For inherited labels, the server carries the validated reference, digest, and time from the previous exact Profile.
It may attach server-owned `inherited_from`, an exact same-Scope Profile reference identifying the revision where
the direct citation originated. Carry-forward keeps that origin stable rather than creating a new recursive pointer
at every generation. Models cannot create or change origin pointers.

Carry forward only a complete unchanged assessment for the same subject under unchanged field rules. The server
compares value, state, explanation, evidence and relations, and verifies the original dependency keys and
expiry. An independently valid entry may survive stale prose. For an assessment to stay current, each
`external_origin` it cites must still match a permitted, active field and its exact receipt. A withdrawal or
correction takes effect immediately. Preserve the old evidence on the stale assessment for inspection only.
A readable old receipt cannot clear `needs_refresh`. Without the original text a historical citation can
only support carrying forward an unchanged assessment.

To reassess after a dependency changes, use the current fact projection and any required original call text.
If support is insufficient, report an evidence gap or explicitly assess the field as unknown.
Changing a value, assessment state, or extraction rule requires
the historical text used for that reassessment to re-enter the current evidence catalog and direct-input budget.
An old summary or citation alone is not new proof. If the normal window cannot supply evidence required for a
reassessment, leave the published Profile and cursor unchanged and report the evidence gap. Use bounded historical
repair through Dream when a Profile exists; do not claim a reassessment that did not occur.

Whole-Profile direct lineage includes this processing window's selected Sources and the exact previous Profile,
as it does today. Per-label inherited citations are validated against the previous saved snapshot and preserve their
original Source locations; they need not be flattened into the new direct Source list. A novel source reference
cannot be smuggled in by labeling it inherited. On initial citation there is no self-reference in Artifact lineage.
On subsequent revisions the origin is attributable through the previous Profile, without making the Profile itself
an independent observation.

The combined limit remains 32 direct Source and Artifact references. A normal window reserves one slot each
for the previous Profile and the selected Scope custom Prompt revision when present. With both, at most 30
Sources fit. Deployment guidance and the Schema are recorded as configuration and consume no reference slots.
The separate label-evidence limit bounds retained leaf references. Resolve distinct inherited citations once per request, with
batched authorization/read checks and memoized origin reads; never scan the complete revision history.
An invalid/missing required inherited reference blocks new publication or requires an explicit reviewed change to the
affected label. It is not silently dropped. Historical reads may show unavailable evidence without rewriting history.

When existing AI analysis is input, capture its result and original-transcript mapping in the Content Source.
The label must cite the underlying transcript span, with the analysis identified as secondary context.
A transcript and its AI summary do not count as two independent supporting calls.
Generic traversal of arbitrary AI-analysis Artifact families is outside the initial Content-only input contract.

An external-input commit reuses the existing manual-write internal Content Source, with server-owned
`internal.role=lineage_only` and an exact target Profile revision. It stores the original event once and binds it to
the revision that adopts it, in the same transaction. The new command reuses this storage model and transaction invariant, not the unchanged generic writer: that writer
currently captures its Profile write body and marks processing dirty, while this command captures the external event
and suppresses generation scheduling. These Sources remain excluded from ordinary Memory, Profile, and Topic Source windows. Do not change generic internal-Source eligibility or duplicate the event into a second
ordinary Source merely to make it consumable.

For later Profile generation or Dream, the Profile service builds a bounded, read-only `external_facts` projection.
For every projected field it checks the same-Scope Source, current access, stored digest, exact original internal
Source-to-Profile target binding, the adopting Profile's actual field/value, and the event field path. Values must
also match the current accepted external state; an arbitrary internal Source or old withdrawn value is not admissible.
Only fields with `use_as_context=true` and an active external value enter the model input. An expired or withdrawn
field may be represented as an unavailable-field notice, never as a current fact. A required origin that cannot be
validated blocks dependent new analysis rather than being silently replaced or stripped.

The model may cite these server-issued projected fact IDs when an allowed analysis depends on an external attribute.
The server preserves their external origin and exact event reference in the resulting label evidence; it does not
turn them into independent call observations. A dependency cannot justify unsupported demographic inference.
These facts count against evidence and model-input budgets. Only the adopting revision lists the receipt as
a direct Source. Later revisions preserve the field reference through the previous Profile. Follow the receipt's
target to validate the adopting revision without a self-edge or a history scan.

## 6. Generation, no-op detection, and bounded cost

Keep `profile.generate` unchanged for text-only mode. Register a separate `profile.generate_structured` Prompt key
with definition version `powercontext.prompt.profile.generate_structured.v1`. Its typed input includes:

- the resolved Schema and subject, with configuration identity frozen outside model control;
- a server-built `previous_analysis_view`, including allowed retained evidence and assessment times;
- eligible new Sources and a bounded evidence-ID catalog;
- validated, explicitly allowed `external_facts` as read-only context, with their provenance.

Output includes Markdown and exactly one assessment for every analysis-owned field. The server merges unchanged
external fields and ordering state to construct the complete Profile snapshot. A model response attempting to assign
an external field is invalid. The model does not assign revision numbers, hashes,
generation metadata, origins, external watermarks, freshness status, Schema identities, permissions, or timestamps.
The server constructs those fields.
Text-only mode retains the existing output contract.

The server retains the full Profile for validation and merging. `previous_analysis_view` excludes stale results,
external fields, and raw receipts. Include a result only when all of its dependencies remain valid, permitted,
and verifiable. Omit v1 prose without dependency metadata and manual text with excluded dependencies from model
requests. Supply external values only through verified `external_facts`. Dream, Candidate generation, and structured
Prompt demonstrations follow the same rules. A change in context selection invalidates pending work.
`use_as_context` controls this external-fact input path; it is not a global redaction or authorization rule for the
same information independently present in other authorized call Sources. Full provenance remains available through
authorized non-model history and evidence reads.

Preserve the existing Scope/source-window ownership. Publication, an explicit no-change decision, and ordinary
business rejection consume the normal window according to existing semantics. Validation failure leaves the window
unconsumed. Review-required proposals remain pending until decided. Configuration invalidation uses the reserved
non-consuming transition defined above, so it cannot strand a first-generation window. External-input invalidation
uses the corresponding non-consuming transition defined below.

A semantic no-op compares normalized Markdown, Schema identity/digest, subject, and canonical labels including their
values, states, explanations, evidence, origins, meaningful assessment times, external input state, and analysis
freshness. It excludes generation timestamps and
mechanical inherited-origin bookkeeping. Label-only or evidence-only changes create a revision even if Markdown is
unchanged. Purely repeated generation metadata does not create a revision.

A retained label must keep its original citations and validity. New contradictory evidence must be represented in
the assessment, not discarded because the previous paragraph was concise.
Processing remains incremental; it is not an exhaustive recent-N-call recomputation or a statistical count over all
history. The UI must not present a bounded assessment window as complete lifetime coverage.

Reuse Prompt revisioning, compiled-prompt identity, and demonstration validation. Each key retains one typed
input/output contract. Administrators can prepare structured demonstrations before enabling the binding: each example
includes its Schema in the typed input and is validated against that Schema and the structured output shape at save
time. Binding additionally checks compatibility with the pinned Schema. Structured mode selects only the new key;
old custom examples returning only `content` stay with `profile.generate` and are not silently migrated.
Automatic generation, explicit flush and Dream revisions follow the same
[deployment guidance rules](1468_scope_owned_prompt_management.md) for the new key. If the entry omits that key,
it behaves as unbound and can use its built-in instructions or Scope customization.
If the assigned entry is missing, report `system_prompt_entry_missing` before inference and leave the normal
window unconsumed.

The model request normally produces all analysis fields and the paragraph in one pass. Keep the stable rules/Schema prefix ahead of varying
evidence where the provider supports prefix reuse; do not promise a cache hit or a price reduction.
Additional fields and citations increase output tokens.

For normal windows, use the [inference budget](2127_inference_budget_contract.md) for `profile.generate`
and report actual usage.
The window may shrink under the original deadline only if selection or initial dispatch detects an input or
context overflow before any model request goes out. Take a shorter contiguous journal prefix immediately after
the cursor and rebuild its evidence catalog. Keep the full Schema, permitted previous analysis view, required
evidence and external facts.
New Source references, the Candidate window and the eventual cursor cover only the processed prefix. Leave the
rest for later. If a single record still exceeds the budget or required evidence is missing, fail explicitly
without moving the cursor. Once a request has gone out, a budget failure cannot restart generation on a shorter window.

Evidence clicks, JSON reads, comparison, and restoration perform no model inference.
Prepared context omits Profile by default. When explicitly selected, render the paragraph and assessment times
using validity at each preparation. Do not append all labels and citations automatically or rewrite conversation
history already delivered. Omit prose invalidated by dependency changes or expiry and show a refresh notice.
When prose is still valid but analysis labels have themselves expired, list the expired keys and flag the related
claims as historical. Expiry of unrelated external fields leaves the paragraph visible. Rendering neither rewrites
history nor calls a model.

External event capture, typed assignment, source inspection, and revision creation use zero model calls. Supplying
allowed external fields in a later generation does add input tokens; recalculating narrative and inferred labels
still costs model work. Import does not promise free narrative updates, and known attributes are not sent through
a second model extraction step.

## 7. Dream, review, manual changes, and restoration

Extend the operation-specific output contract for `Dream.revise_profile`. The model proposes only prose and
analysis fields. The server merges protected external state to build a complete v2 replacement proposal.
Dream retains its per-run budget and all explicitly selected evidence.
The Profile evidence renderer supplies the same restricted analysis view and allowed external-fact projection; the
current Markdown-only renderer is insufficient, and dumping the complete stored Profile is not permitted. The target is a comparison baseline, not evidence that its own conclusion is correct.
For the structured branch, supply the resolved Schema and extraction instructions from the selected
`profile.generate_structured` Prompt as generation policy, and freeze its identity in the Candidate context.
Dream's fixed trust, evidence, and review invariants retain precedence; the external operation remains
`revise_profile`.

Before reusing a Dream proposal or rejection, recheck the binding, Schema, effective Prompt and active
external-fact projection. Dependency expiry or a change in effective deployment guidance prevents reuse even if
the target revision is unchanged. A system invalidation cannot count as a human rejection yielding `no_change`.

A Candidate retains one identity and review history. The server pins its target revision, Schema, binding, subject,
Prompt identity, admitted evidence catalog, and external dependencies for each proposed result. Normal generation
and Dream recheck head, configuration, evidence digests, dependency validity, and authority in the publication
transaction. Revocation or a configuration or target change cannot partially publish or advance a cursor.
An old proposal cannot be approved against a different revision.

A dependency can expire during review without an external write. The next flush, review edit, or decision checks expiry
before returning a pending result or consuming the window. On expiry, atomically record `profile_external_input_expired`
against the locked Candidate version, clear the normal pending pointer, and retain the cursor. Commit the invalidation
even when a stale edit or decision returns HTTP 409. The original window can run again without a new Source.
A business rejection cannot supply this reserved reason. Expiry of a Dream proposal invalidates only that proposal
and never changes the normal cursor.

Candidate editing may revise the paragraph, label assessments, and evidence selection within the already admitted
catalog. It cannot add a new Source, rewrite external fields or state, or rewrite the frozen origin/configuration
context. Request a new generation
when additional evidence is required. The reviewer sees label differences and supports/contradicts evidence as well
as the Markdown difference. Reviewer changes to analysis values or evidence receive server-assigned
`origin.kind=manual`; unchanged entries preserve their original provenance and dependencies. The server recomputes dependencies over
all external fields for manually edited prose or labels. The original proposal's expiry constraints still apply.
Editing cannot extend the approval deadline.

Manual writes to an existing v2 Profile must supply its entire business body and evidence, with `If-Match`.
A text-only request against a v2 head fails explicitly instead of deleting labels or silently preserving potentially
contradictory labels. Manual replacement uses the same type/reference checks and configuration binding as generation.
The editor treats the paragraph and labels as one reviewable unit; machine checks enforce shape, types and references,
while an arbitrary prose/label semantic contradiction may still require human review or model evaluation.

Generic Profile create/replace, Candidate edits, and Dream cannot create, change, delete, or relabel external values
or their server-owned state. When configured external fields have never been supplied, they are initialized as unknown.
For existing external values, generic editors either omit protected server fields from their writable request or echo
them unchanged for concurrency validation; the server restores the current accepted fields. Manually edited labels
receive `origin.kind=manual`. A complete manual replacement must confirm the observed revision with `If-Match`.
Before clearing `needs_refresh`, the server verifies the evidence and computes dependency keys and expiry
from all external fields at commit. Echoing a stale result or partially editing it leaves it stale.
Even Profile editors must use the dedicated command below for external corrections.

Restoration copies the historical format, prose, labels, Schema identity, subject, evidence, and original dependency
records into a new revision with rollback metadata. Recheck the pinned subject, historical evidence, and configuration
access. Reject subject mismatches and never silently drop inaccessible labels.

Where no external state has been adopted, restoration to a v1 snapshot deliberately creates a new v1 text-only
snapshot, with no borrowed v2 labels.
Restoration to an older v2 Schema is allowed as an explicit historical restore even when policy pins a newer revision.
Neither operation changes the active policy or rewinds Source cursors. The UI explains that a later generation under
the active policy can update the restored result. There is no implicit permanent manual lock.

Once external state exists, restoration requires the historical snapshot's external labels, origins, and input
watermarks to match the current snapshot exactly. Otherwise return a conflict without writing. This also rejects a
v1 restore that would erase external state. Do not rewind accepted event sequences, revive a withdrawn value, or
merge today's external labels into historical prose while claiming an exact restoration. To reinstate an older
external value, submit a new authorized event at the next sequence; retained history remains readable.

Restoring one analysis label is a full-snapshot manual edit that replaces that field and corresponding prose, not a
rollback of the whole historical Profile. No independent label revision counter is introduced. Restoring analysis
under unchanged external state still applies expiry and freshness checks; a historical stale result stays stale.

For repair without new Sources, reuse Dream with a current target and selected historical evidence.
It creates a reviewed proposal and does not advance the normal cursor. It must obey evidence/input limits and cannot
claim an all-history rebuild when only a subset was selected. If no Profile exists, use initial Profile generation;
this RFC does not invent a targetless `revise_profile` operation.

## 8. Deterministic external updates

Propose `POST /v1/scopes/{scope_id}/profile/external-inputs` as a batch command for one bound external record.
It is an authorized direct Profile write, not a generation request or per-label lifecycle. It requires current
subject-Scope administrator authority. It does not create an import Candidate, including when Profile generation
uses `activation_mode=review_required`; that policy continues to govern model-generated proposals. Deployments that
require human approval of external events must approve them upstream until a separate reviewed-import design exists.

Suppose revision 7 includes `budget_yuan=220000` from event 2. With no concurrent publication, event 3
creates revision 8. The budget still points to event 2. The sender tracks only its own events.

```json
{
  "binding_key": "crm_customer",
  "event_id": "crm-C123-3",
  "sequence": 3,
  "record_version": "v8",
  "source_updated_at": "2026-12-07T08:00:00Z",
  "record": {
    "gender": "male",
    "occupation": "engineer"
  },
  "withdraw": []
}
```

`record` contains only selected, Schema-mapped leaf fields; it is not an unrestricted CRM dump. This example assumes
both fields exist with compatible enum/string types. `withdraw` contains stable Schema keys, such as `occupation`.
A field absent from both collections is preserved, including its original evidence and time. A null value is not a
delete instruction. Assigning and withdrawing the same key, supplying unknown/unmapped keys, or submitting an event
with no assignments or withdrawals fails validation. Multiple fields in one event commit together.
`record_version` and `source_updated_at` are optional upstream assertions retained for display; the server assigns
its own recording time. Neither upstream time, an opaque version string, nor a random event ID establishes ordering.

The server resolves `binding_key` against the subject Scope's policy. The binding identifies a single subject,
source system and record. The request cannot override them. Never reassign a binding key to a different stream,
even after all values are withdrawn. The adapter supplies a durable `sequence` per binding, starting at 1 and
advancing by one. Reject gaps because a later patch can omit a field changed only in the missing event.

For a correction that depends on a particular Profile, the caller may supply `expected_revision`
(`0` means no Profile). Routine sync omits it. The caller never has to mirror the policy counter.
Processing a call can advance that counter even when the Profile, binding and Schema stay unchanged.

1. Check current administrative and read permissions, request shape and binding identity. Look up the receipt
   by Scope, binding identity and `event_id` in a reserved, indexed Source namespace. Ordinary Sources cannot
   claim these identities.
2. Resolve replay before checking sequence or revision. Compare the saved digest of the immutable binding
   and canonical event data, excluding `expected_revision`. An exact retry returns `outcome=replayed`
   with the original Source and Profile references, even after a compatible rebind. A changed event conflicts.
3. For a new event, serialize writes to the subject in a transaction. Read the latest head, active binding,
   exact Schema and pending Candidate. Check the optional revision, next sequence, ownership, types and limits.
   Apply the patch to that head or initialize a complete v2 body. For a compatible Schema change, follow section 4.
4. Assign supplied values and preserve omitted fields. On withdrawal set `state=withdrawn`, clear the value and
   support-derived expiry, and retain the withdrawal as context evidence. Advance only that binding's watermark.
   For the paragraph and each analysis label, check dependency expiry and overlap with the patched keys.
5. Before commit, guard event uniqueness, head, binding, Schema, sequence and pending review together. Commit the
   receipt, its exact target, the complete Profile and any review invalidation atomically. The receipt stores
   the submitted fields and upstream claims, effective binding and configuration, authenticated submitter and
   request digest. Exclude credentials. Return `outcome=applied` with the exact Profile and Source references.

If another writer wins, roll back the whole attempt. Recheck for replay first. Without a revision precondition,
the service may retry on the latest head after revalidating the same binding and Schema. Never overwrite a
concurrent assessment with a previously prepared snapshot. A change of subject, binding or Schema during the write,
a failed explicit revision check, a sequence conflict or a conflicting replay returns HTTP 409.
Concurrent duplicates return the one accepted result or a retryable conflict. An unrelated policy counter advance
alone cannot reject a valid event. Existing `If-Match` writes retain HTTP 412.

A new event confirming an equal value creates a revision because the evidence changes. Send changes and
deliberate confirmations only. A periodic poll with no new observation needs no event.

The resulting revision adds `generation.mode=external_input`, with no model-generator identity, Source processing
window, or Dream run. This identifies the snapshot's writer; each label's `origin` still identifies how its own value
was obtained. One external revision may contain historical model analysis, and must show its freshness explicitly.
The command does not advance any Source consumer cursor, trigger `profile.generate`, or request Dream.
A receipt may advance the journal but cannot by itself mark ordinary processing dirty or enqueue a request.
Preserve existing pending work and active claims. Background workers must still verify their claim and the
current head at commit. Receipts remain ineligible for model Source windows.

Check the freshness of published results separately from a pending proposal's target. Even an unrelated sync creates
a new head that cannot inherit approval of an older proposal. For a pending normal window, record invalidation with
server-reserved reason `profile_external_input_changed` in the update transaction, clear the pending pointer, and
retain the cursor and review history. Exact replay leaves pending work untouched. Public rejection cannot use this
reserved reason. The next explicit or independently eligible generation can retry the original window on the new head.
In-flight generation and Dream approval recheck the target and dependencies at commit without scanning all Candidates.

Reanalysis still needs sufficient evidence. A previous assessment and external attributes do not replace the original
calls required to change an inferred conclusion. With no new eligible calls, the application can explicitly request
Dream with bounded historical evidence against the current Profile, including a Profile initialized by external input.
That operation has normal model cost and review requirements. Neither an import nor `needs_refresh` automatically
performs an all-history scan, changes the extraction cursor, or starts a recurring repair loop.

Retained receipts are part of the idempotency contract for the retained Scope history. Purge/recovery must preserve
required event receipts, adopting revisions, and stream state, or refuse the operation; removing only the receipt
must not make an old event admissible again. Standalone deletion/recreation of a Profile with retained external state
is rejected; authorized whole-Scope data deletion is a separate retention operation and cannot retain a reusable
stream with its watermark erased. Authorized evidence reads may report unavailable data, but a missing
required receipt is not a reason to synthesize a replacement Source or reset the sequence.

## 9. API and UI changes

All entries below describe proposed extensions. Implementation changes start in `openapi/powercontext.yaml` and
regenerate HTTP/SDK contracts; JSON examples are not proof that current endpoints already accept them.

| Surface | Change |
| --- | --- |
| `POST /v1/scopes/{scope_id}/artifacts` | Allow `profile-schema`; accept complete v2 Profile write bodies |
| `GET/PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}` | Read/edit Schema revisions and complete Profile bodies using existing conditional writes |
| `GET /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/revisions/{revision}` | Preserve exact historical format, labels, and evidence |
| `GET/PUT /v1/scopes/{scope_id}/profile-policy` | Add `structured` and external-record bindings. The top-level `confirm_single_subject` flag on PUT defaults to false and applies only to that request |
| `POST /v1/scopes/{scope_id}/subject-sources` | Check the routing key for an actively bound or pinned subject target and reject both writes on mismatch |
| `POST /v1/scopes/{scope_id}/profile/external-inputs` | New proposed batch command: capture an external event and assign or withdraw external fields without inference |
| `POST /v1/profile/flush` | Generate the configured snapshot; retry configuration-invalidated windows without new Sources |
| Existing Prompt definition and edit APIs | Add `profile.generate_structured` with an independent typed demonstration contract |
| Existing Dream run submission with `operation=revise_profile` | Propose a complete v2 body when structured processing is configured |
| `/v1/candidates/get,history,revise,approve,reject` | Carry and review a whole structured snapshot and frozen configuration |
| Existing Source read API | Resolve exact captured text or external-event JSON with current access checks; preserve original fields and receipt metadata |
| Dashboard Profile and Review | Show label origins, evidence, unknown/conflict/withdrawal/expiry states, pending analysis, diffs, and guarded restoration |

There is no new per-label CRUD route. A client can read a Profile's `labels` and select a stable key without a model.

Proposed error distinctions are:

| Condition | Result |
| --- | --- |
| Stale Artifact ETag | Existing HTTP 412 conditional-write failure |
| Target, binding, Schema or generation config change, explicit revision mismatch, external sequence conflict, subject mismatch, missing attribution confirmation, expired proposal dependency or conflicting replay | HTTP 409 conflict, no partial publication/cursor change |
| Invalid type/enum, missing field, unknown evidence ID, invalid locator, incompatible write format | HTTP 422 with a field-level reason |
| Required authority revoked | HTTP 403; inaccessible evidence is not echoed in the error |
| Schema/field/evidence size budget exceeded | HTTP 422 identifying the violated limit |
| Explicit flush exceeds the inference budget and cannot shrink the window further | HTTP 422 `inference_budget_exceeded`, cursor unchanged |
| Explicit flush cannot find the assigned deployment entry during Prompt resolution | HTTP 503 `system_prompt_entry_missing`, no model call |
| Historical evidence unavailable on read | Explicit unavailable/changed evidence state; no replacement quote |

A v2 write is explicit through its content-format discriminator. The server distinguishes application business fields
from server-owned `generation`, resolved Schema digest, label origins, external ordering state, analysis freshness,
inherited origin, and validated observation times.
Manual clients submit the writable body plus evidence references; the service reconstructs server-owned fields.
A historical restore reads those fields from the selected stored revision instead of trusting copied client metadata.

The first delivery offers Schema administration and binding through APIs. A Profile page can show the resolved
Schema/version and link to authorized details; a full visual Schema editor and batch binding console are follow-ups.

## 10. Persistence, migration, and compatibility

Use existing immutable `pc_artifacts.content` for Profile v2 and Schema bodies, `pc_artifact_heads` for current heads,
existing lineage tables for direct evidence, and Candidate payloads for review.
This proposal adds no label or search tables. Each immutable revision retains dependencies for the paragraph and labels.

Extend `pc_profile_policies` with a nullable canonical `structured_config` payload containing the exact binding,
subject, external-record bindings, and resolved Schema digest. Existing rows have null and retain their current behavior.
Policy version checks protect the configuration. The owning service validates references; do not hide a foreign-Scope
Schema address in a scope-local lineage row.

| Stored resource | Required change |
| --- | --- |
| Artifact content payloads and family registry | v1/v2 Profile readers, new Schema reader/writer, canonical comparison |
| Candidate payloads/registry | Dual-format readers, full v2 proposal, frozen configuration and evidence catalog |
| `pc_profile_policies` | New nullable `structured_config` column; preserve existing enablement/review choices |
| Existing Source and lineage storage | Atomic external-event receipt and Profile commit; exact internal target binding and indexed event replay lookup; no raw-transcript duplication |
| Existing text projections | Update with the head at publication and exclude stale prose on read, including natural dependency expiry |
| Portable archives and native recovery | Register and validate v2 and Schema formats and configuration dependencies |

Add the policy column through the cumulative unpublished `000` migration in the Server and MySQL chains.
Disabling a binding retains any pinned subject. Archives and recovery must preserve that constraint.
Update SQLite/OceanBase/seekDB layouts, snapshots, fingerprints, domain and recovery registrations together.
Do not modify frozen revisions. Released-version upgrade acceptance must exercise the actual registered source
release and target artifact, not a database merely stamped with the new marker.

New readers accept immutable v1 and v2 history. They do not rewrite historical v1 payloads as v2, infer missing label
evidence from prose, or reset journal positions. Old v1 Candidates remain readable; approval is allowed only while
their original text-only policy/configuration remains compatible. They are not silently upgraded into structured
Candidates. A changed binding uses the recorded, non-consuming configuration-invalidation path and permits fresh
generation from the unconsumed window.

Old binaries are not v2-compatible. The migration/readiness marker must prevent incompatible old writers from
opening upgraded storage; mixed-version writers are unsupported. A binary downgrade requires a pre-upgrade database
restore and an explicit cutover plan. Old strict clients must upgrade for v2 reads/writes; legacy text-only clients
continue to work on text-only Scopes. A client that cannot decode v2 must not silently drop labels when saving.

Portable export must retain exact Profile/Schema identities and all selected configuration dependencies.
A restore with a missing or conflicting Schema dependency fails before writes rather than retargeting the binding
to whatever definition is current. Existing authorization and export selection rules still apply; reading a Profile
does not authorize exporting an entire configuration Scope. External-input recovery must retain the ordering state,
exact origin revisions, and event receipts needed for supported idempotent replay. Missing or conflicting required
receipts fail validation before activation; they cannot be replaced with fresh IDs. No separate external field table
is introduced; database resource, recovery, and payload registrations must still be updated.

Original v1 histories remain available after opt-in. Filling historical structured values is a model-backed operation
with a bounded evidence selection and recorded cost, not a schema migration.

## 11. Implementation slices and acceptance

Deliver and verify two user flows independently. The first supports analysis-only Schemas, generation, evidence,
review, Dream, editing, and restoration. The second adds direct assignment, correction, withdrawal, and dependency
updates. Until external input is supported, reject creation or binding of Schemas with external fields explicitly.
Each stage must pass its own upgrade, read/write, and recovery checks. Neither requires cross-subject search.

| Slice | Main code ownership | Observable acceptance |
| --- | --- | --- |
| Formats and Schema configuration | `builtin/artifacts/profile`, Artifact registry, `builtin/persistence/profile.py`, OpenAPI | Create/read/revise Schema; pin it; preserve old policies and v1 reads |
| Joint generation | Profile service/generator, Prompt definitions/compiler/validation, runtime composition | One successful joint generation; label-only/evidence-only changes are saved; repeat metadata is a no-op |
| Evidence | Source/evidence resolver, Profile validation, inherited citation handling | Click an exact field; validate digest/lines; retain old evidence without growing direct lineage beyond its budget |
| Review and Dream | Profile review, Dream bindings/generation, evidence renderer | One Candidate/decision; stale configuration or revoked evidence cannot publish |
| External input | Profile management/policy, Source direct-write transaction, OpenAPI, freshness rendering | Zero-model assignment, atomic receipt, idempotent ordered corrections/withdrawals, protected external fields |
| Editing and restoration | Profile management, generic persistence rollback, Dashboard revision helpers | Entire snapshot compared/restored; external values and watermarks cannot be rolled back |
| Delivery | Migration resources, archives/recovery, API generation, Dashboard/Profile and review components | Released-data upgrade, restart/readback, UI evidence inspection and complete restore |

Minimum scenarios include:

1. A three-call subject produces one paragraph and three typed labels with different evidence subsets.
2. Employee and customer facts in one transcript are attributed to the explicitly configured subject.
3. A new price discussion retains the prior energy preference and its original evidence/time.
4. Insufficient evidence gives `unknown`, not `low`; conflicting evidence remains visible.
5. A value or its evidence changes while Markdown remains identical: one new revision is saved.
6. An unchanged complete business body changes only generation time: no new revision is saved.
7. A forged Source ID, invalid line range, mismatched digest, or wrong enum fails without cursor advance.
8. Several labels reuse one Source without copying its body; inherited evidence does not exhaust direct-lineage limits.
9. An inherited Source is removed or unreadable: historical inspection reports this, and required new publication is blocked.
10. Schema/Prompt/subject binding or target changes during generation/review: no stale approval or partial commit.
11. A legacy text-only client tries to edit v2: explicit failure, no lost labels.
12. Without external state, restore v2 to a new revision and restore v1 to a new text-only revision; cursors do not rewind.
13. Repair through Dream with no new Source creates a reviewable result while leaving the normal cursor unchanged.
14. Reuse old supporting evidence after expiry: generation time does not refresh its validity.
15. Upgrade a released database with v1 history and pending candidates; restart, read, write v2, export/restore,
    and verify incompatible old writers are rejected.
16. Measure token input/output and model attempts separately from database reads; ordinary label clicks do not call a model.
    When four calls exceed the budget but the first two fit, the proposal cites only those two. The cursor remains
    unchanged during review. Approval moves it to the second call and the next window processes the remaining two.
    If one call still exceeds the budget, create no proposal and leave the cursor in place. A budget failure
    after dispatch must never trigger a retry with a smaller window.
17. Change the Schema while the first Candidate is pending and no Profile exists: invalidate it without advancing
    the cursor, then generate from the same window under the new Schema without requiring a new Source.
18. Configure structured Prompt demonstrations before binding; text-only demonstrations remain independently valid.
    The new key works independently when the deployment entry configures only the old key. If the entire entry
    is missing, explicit flush returns HTTP 503 before inference.
    Change only the effective deployment guidance, keeping the Scope customization revision fixed. The old proposal
    cannot be approved and a new Dream request cannot reuse the old result.
19. A changed assessment cannot cite inherited text that was not supplied for reassessment; selected historical
    evidence counts against the direct-input budget, while pure carry-forward preserves its original references.
20. Context omits Profile by default. Active-value filtering excludes an expired label value. If the paragraph
    remains valid, explicitly selecting Profile in a new preparation flags the expired label. This requires no
    model call and leaves the stored revision and previously delivered text intact.
21. Create the first Profile from external fields: one captured receipt and one complete revision, unknown analysis,
    deterministic notice, and no model call, including when automatic generation is enabled.
22. Click an external field: see the exact authorized event, record, JSON field, upstream version, and recording time;
    no invented transcript locator, confidence of 1.0, or assertion that a model derived the value.
23. Retry an accepted event after a lost response, including after subsequent Profile revisions: return the original
    references, with no duplicate receipt, revision, or model call. Changed payload under the same event is rejected.
24. A reused sequence with a new event ID, an older event, or a sequence gap fails without partial field changes.
25. A patch omits one external field and changes another: preserve the omitted field's exact original provenance.
    Explicit withdrawal retains a receipt, removes its current value, and cannot be undone by model fallback.
26. Unauthorized imports, wrong bindings, unknown paths, null-as-deletion, type mismatches, or forged origin metadata
    fail before writes. An ordinary Source carrying similar metadata does not become an external assignment.
27. Model output, Dream, generic edits, Candidate edits, and incompatible Schema/policy changes cannot alter or erase
    accepted external values, subject bindings, or ordering state.
28. An external update races with normal generation or pending review: atomically invalidate the pending normal
    Candidate without advancing its cursor; stale workers and Dream Candidates cannot publish against the new head.
29. When an import changes a fact used in old prose, the UI and newly prepared context exclude affected stale
    results. A no-op, processing only internal Sources or echoing an obsolete dependency cannot clear the stale flag. Validated fresh
    analysis restores current status. Natural external-fact expiry excludes dependent analysis and the old narrative
    at use time without a new event or model call; an approval after that expiry cannot publish a current result.
30. An external fact projection with an invalid target binding, wrong adopting value, changed digest, missing source,
    or revoked access fails; internal receipts remain ineligible for ordinary Source-window consumption.
31. A historical Profile differs in external value or watermark: restoration fails. A historical v1 restore cannot
    erase adopted external state. A new ordered event can explicitly reinstate an old value.
32. A storage failure rolls back both event receipt and Profile. Real restart/recovery preserves field origins,
    withdrawal and ordering state, and historical event replay without a complete history scan.
33. Neither import nor replay creates analysis work. Pending calls remain eligible for processing and later
    analysis counts projected external facts against its budgets.
    Readiness includes measured lookup/storage cost and verification that stale analysis is absent from current
    text projections and newly prepared context. A field excluded from external model context cannot re-enter
    through the previous complete Profile, raw receipt, Dream target rendering, or Prompt demonstrations.
34. Bind a fresh Scope directly. Existing material requires explicit attribution confirmation and keeps its cursor.
    A conflicting subject route writes neither Source. Direct Source ingestion needs no routing binding.
35. After the first v2 publication, reject a changed subject key or role even without external inputs.
    Disabling, restoring v1, restart, and archive recovery cannot transfer A's evidence, analysis, or cursor to B.
36. After assessing purchase intent from calls alone, correct and reconfirm an occupation excluded from analysis.
    Each new event has its own provenance. Prose and intent retain their validity and times. Exact replay adds no
    revision. No import calls a model.
37. One binding supplies budget and occupation, and analysis receives only budget. Changing occupation alone keeps
    the budget's original basis. Withdrawing budget invalidates dependent new prose and intent. An independent
    energy preference carried forward unchanged remains readable. Newly assessed labels in the joint request
    depend on budget even when they did not cite it directly.
38. Exercise natural dependency expiry during review through flush, review edits, and decisions. Invalidate the
    original proposal without cursor advance. Retry the same window without a new call. Concurrent decisions record
    one invalidation. An unrelated sync cannot permit approval across revisions.
    Even with the same target revision, a new Dream request cannot reuse the expired proposal or return
    `no_change` because of its invalidation.
39. Manually edited prose depends on all external fields. A relevant correction makes it stale. Excluded content
    cannot enter the model through the previous view. A permitted restore preserves dependency keys, expiry and order.
40. Process a call with unchanged output so that only the policy counter advances. Submit the next event without
    `expected_revision`. It succeeds. Race it with a new assessment and verify neither accepted update is lost.
    A stale explicit revision rejects a new event, but cannot prevent replay of an accepted one.
41. Add a financing field and change an assessment rule. Exclude the old Profile from current context.
    Before any new call, withdraw `budget_yuan`. The new
    snapshot records the withdrawal and marks both pending assessments `unknown` and `not_generated`.
    Affected prose needs refresh. Independent fields keep their evidence and times. No model runs.
42. Confirm the same budget in a new event. Only results that depended on it need refresh. A retry changes nothing.
    The receipt alone resolves both fields of a multi-field event to the same adopting revision and distinct paths.
43. Reject out-of-range integers and strings exceeding `max_bytes`, including multibyte boundary cases.
    A rejected patch leaves the Profile, sequence and receipts unchanged.
    Round-trip both endpoints of the signed 64-bit range. Keep `2^53` and `2^53 + 1` distinct across demonstrations,
    review, digests, replay and revision reads. Substituting the second for the first under the same event ID
    must return HTTP 409. Supplying a string for an integer in a new event must return HTTP 422.

Run focused behavior tests and HTTP/Dashboard acceptance, then real SQLite and OceanBase persistence/upgrade paths;
include seekDB for its supported deployment contract. Mock model outputs establish validation behavior, not extraction
quality. A real configured model and labeled call samples must evaluate schema adherence, subject attribution,
per-label evidence correctness, contradictory cases, and joint-generation cost before making accuracy or savings claims.

# Drawbacks

The feature expands Profile contracts across generation, review, manual editing, restoration, and recovery. Merely
adding a JSON field would leave incompatible write paths. Schema access and pinned revisions introduce explicit
configuration dependencies. Retained per-label evidence increases payload size and validation work even when raw
transcripts are shared. One snapshot means a field correction produces a Profile revision, not an independent field
revision. One model call does not guarantee semantic agreement between every sentence and label. External ownership
adds event ordering and freshness state; zero-model imports deliberately defer narrative refresh. A record adapter
must serialize its events, and exact historical restore is restricted after external facts change.

Joint generation shares model inputs. Citations cannot prove that the model ignored a field, so conservative
dependencies may invalidate some results early. An unrelated sync still changes the head and can require retrying
a pending review. Applications with frequent updates should batch changes to a record when possible.

# Rationale and alternatives

- **External values sent only through ordinary Sources:** useful as evidence, but leaves assignment and retention
  to inference and does not establish protected ownership, deterministic updates, or zero-model publication.
- **A separate external-attribute Artifact or mutable field table:** can support a wider entity-data platform, but
  adds another authoritative lifecycle and reconciliation boundary. Keep the first loop in the existing Profile.
- **Ordinary Tags containing key/value strings:** useful for discovery, but cannot replace typed, versioned,
  evidence-bearing Profile content. Do not make Tags another authoritative copy of these values.
- **One Artifact per label:** would permit independent lifecycles, but adds identities, revisions, cross-field
  consistency work, and review overhead that the initial user flow does not need.
- **Extract labels in a second model pass:** duplicates some input and introduces another consistency boundary.
  Joint generation provides one reviewable result; a repair call remains possible when validation fails.
- **Only structured output, rendering all prose deterministically:** provides stronger display consistency but removes
  the requested readable narrative and context. Keep both, validate what can be checked, and review semantic differences.
- **Inline Schema copied to every Scope:** simpler authorization initially, but duplicates enterprise definitions and
  obscures revision identity. A dedicated small configuration Artifact plus explicit binding is more precise.
- **Automatic parent inheritance or follow-latest Schema:** improves centralized rollout convenience but requires
  separate activation, invalidation, and authorization semantics. Exact explicit bindings keep this first loop bounded.
- **Invalidating analysis on every sync** loses independent call assessments during routine imports. Tracking
  inputs available to each result preserves independent assessments and covers dependencies the model did not cite.

# Prior art

- [Profile Artifact](1485_profile_artifact.md) establishes one Profile per Scope and its generation/review lifecycle.
- [Artifact Candidate review inbox](0050_artifact_candidate_review_inbox.md) provides the common decision mechanism.
- [Artifact Tags](1467_artifact_tags.md) defines discovery metadata, distinct from content properties.
- [Scope-owned Prompt management](1468_scope_owned_prompt_management.md) provides versioned operation instructions.
- [Artifact dreaming](1510-artifact-dreaming.md) and [multi-Artifact dreaming](1715_multi_artifact_dreaming.md)
  provide reviewed revision workflows.
- [Source and Artifact REST API](1437_source_artifact_rest_api.md) provides exact reads and evidence navigation.
- [Database migrations](../docs/operate/database-migrations.md) defines the required storage upgrade lifecycle.

These are design references; current availability is determined by the implementation contracts.

# Unresolved questions

The core snapshot, review, evidence, and compatibility choices above are part of this proposal rather than deferred
implementation choices. Before release, measurements must confirm the proposed label/evidence limits and bounded
read costs on representative multi-call Profiles. These measurements may justify different defaults without changing
the explicit limits or allowing silent truncation. Measure proposal retries, dependency record size, and label
retention at different external sync rates.

A standardized ASR line-to-audio-time metadata contract requires a separate decision. Until then the supported
interaction is exact text inspection, with adapter-provided timestamps treated as optional display metadata.

# Future possibilities

Cross-subject filtering can reuse exact revisions, subject identity, and per-field validity, with independently
managed and validated search capabilities. Other extensions include visual Schema administration, managed bulk
binding upgrades, historical regeneration, multi-valued fields, trusted business event-time windows, delegated
external connectors, reviewed imports, ownership migration, and audio navigation. Sharing a single Source across
subject Scopes and generic parent configuration inheritance require separate designs.
