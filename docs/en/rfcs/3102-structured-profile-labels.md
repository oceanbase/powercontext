---
title: "RFC 3102: Structured labels in Profile"
description: "Combine analysis and external attributes in one versioned Profile, with field-level evidence and indexed retrieval of authorized subjects by current label values."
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

This RFC specifies proposed behavior, not released functionality. The implementation baseline inspected is
`c5c4707169de1e911f73c02439352013e5195242`. The initial delivery is a complete per-subject loop, including Schema
configuration, joint generation, deterministic external-field updates, label evidence inspection, reviewed repair,
history, restoration, and indexed retrieval of authorized subjects by current label values. Bulk historical
regeneration remains a separate extension; rebuilding a query projection from saved snapshots requires no model.

A Schema declares whether each field is written by analysis or supplied directly by an external system. An authorized
external update atomically captures its input and publishes a complete Profile revision without a model call. The
field remains distinguishable from model inference, and later generation cannot overwrite it. This uses the same
Profile history; it does not introduce another label Artifact or approval queue.

Add a derived current-Profile query projection and a typed search API. The immutable Profile remains authoritative.
Each subject has one current query row, not one authoritative row or Artifact per label. Search returns the exact
Profile revision and subject identity that matched; the application can resolve that identity to a business number.
Installed indexes, authorization, freshness, and expiry constrain which queries are supported.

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

Applications also need to find subjects such as customers with high purchase intent, a gasoline preference, and a
budget of at least 200,000. Reading JSON for one known subject does not provide an indexed search across subjects.
The design must make that search explicit, avoid matching a key from one label with a value from another, and exclude
obsolete analysis. An index in OceanBase alone does not add these service contracts to PowerContext.

# Guide-level explanation

## 1. Configure what to extract

An administrator creates a Schema in a configuration Scope. For example:

| Stable key | Display name | Type and values | Interpretation |
| --- | --- | --- | --- |
| `purchase_intent` | Purchase intent | enum: `high`, `medium`, `low` | Assess an explicit purchase plan, conditions, and timing using the configured business rule |
| `vehicle_preference` | Vehicle preference | enum: `off_road`, `sedan`, `other` | Record explicitly expressed preference, not merely a vehicle mentioned in conversation |
| `energy_preference` | Energy preference | enum: `gasoline`, `hybrid`, `electric` | Distinguish a stated preference from a salesperson's recommendation |

These are examples of application-owned definitions, not built-in industry classifications.
“High intent” is a rule-based inference, not a measured probability of purchase. A conditional statement such as
“If that price works, I can order soon” retains its condition in the explanation; it does not guarantee conversion.

Each subject Scope explicitly binds one exact Schema revision and identifies the subject to analyze.
An employee Scope and a customer Scope can bind different Schemas. Caller/callee direction does not establish
employee/customer identity; the application supplies subject and speaker mapping with the evidence.

Several subject Scopes can reference the same Schema without copying its definition. Publishing a new Schema revision
does not silently update those bindings. The application explicitly changes the desired bindings and requests repair
where necessary. Parent-child Scope relationships grant neither configuration inheritance nor evidence access here.

## 2. Supply known attributes directly

For example, an administrator declares `gender` and `occupation` as externally written fields and maps them to a
specific customer-record binding. The application submits an ordered external event through the proposed external
input API. The service validates the declared fields, records the event, and saves the supplied values in the same
Profile as the analysis labels. No model interprets or rewrites these values.

The Profile can immediately show “Gender: male — externally supplied”. Clicking it shows the authorized source
system, record, field, event version, and recorded time. It does not show a fabricated call excerpt or a model
confidence score. If an external value is wrong, the application submits a new correction event; withdrawal is also
explicit. Simply adding a flag to an ordinary Source does not grant this write authority.

An external update does not silently regenerate the paragraph. Existing analysis is marked as awaiting refresh;
the current external fields remain usable. The application may later request normal generation when new eligible
Sources exist, or Dream repair against the saved Profile without new calls. That analysis uses model tokens.
If no Profile existed, the external event creates one with the supplied fields and a deterministic “Analysis not yet
generated” notice. It does not require a preliminary model call.

```mermaid
flowchart LR
    X["Authorized external record event"] --> V["Validate binding, fields, ordering and revision"]
    V --> T["One transaction: captured event + complete Profile revision"]
    T --> E["Current external labels and exact origin"]
    T --> S["Existing analysis awaits refresh; no model call"]
    E --> C["Allowed external facts as read-only context"]
    C --> G["Later generation or Dream repair"]
    G --> P["Updated analysis + unchanged external labels"]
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

## 6. Find subjects by current label values

After a deployment installs the matching index definition and the Schema declares its `query_indexes` binding,
the application can use the proposed `POST /v1/profile/search`. For example, an administrator searches an explicitly selected company subtree with a pinned
customer Schema. That Schema also defines an integer `budget_yuan` field. An ordinary application without subtree
enumeration authority uses an explicit, authorized list of subject Scope IDs instead.

```json
{
  "selection": {"mode": "subtree", "root_scope_id": "scp_company"},
  "label_schema": {
    "address": {
      "scope_id": "scp_config",
      "artifact": {"family": "profile-schema", "artifact_id": "customer", "revision": 2}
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

An example response contains one item per subject Scope:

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
        "artifact": {"family": "profile-schema", "artifact_id": "customer", "revision": 2}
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
    T --> J["One JSON query row per subject; stable label keys"]
    Q["Authorized Scope selection + typed filters"] --> I["Installed indexes + current-state checks"]
    J --> I
    I --> R["Subject key + exact Profile revision + matched labels"]
    R --> B["Application resolves the business number"]
    R --> E["Read that revision and inspect label evidence"]
```

This query, its database projection, and projection rebuilds make no model calls. The extra costs are database storage,
index maintenance, and reads. Not every dynamic field automatically has a physical index: unsupported query shapes
fail explicitly. A partial or unavailable index is not reported as an empty customer list.

# Reference-level explanation

## 1. Scope and invariants

The initial implementation MUST provide:

1. One Profile identity per Scope, unchanged from the existing contract.
2. An opt-in v2 body; unconfigured Scopes retain the existing text-only behavior.
3. An immutable, reusable label Schema and explicit subject-Scope binding.
4. Joint generation, complete-snapshot validation, and per-label evidence inspection.
5. Both automatic and review-required Profile publication, plus Dream repair through the existing operation.
6. Full-snapshot conditional editing, comparison, guarded restoration, and v1 historical reads.
7. Explicitly bounded evidence and model input, with no model call for ordinary reads.
8. Deterministic external-field assignment, correction, withdrawal, and provenance in the same Profile.
9. Explicit analysis freshness after external changes, and no model overwrite of externally owned fields.
10. Indexed, authorized retrieval of current structured Profiles, with exact revision identity and bounded query work.
11. Transactional current-query projection maintenance and deterministic, model-free rebuilds.

It MUST NOT add per-label Artifact identities, per-label cursors, a separate label approval system, implicit
cross-Scope Source reads, automatic Schema inheritance, or changes to `Dream.revise_tags`.
No raw transcript is copied into a label. This proposal does not change Atomic Memory or Topic Memory generation.

## 2. Profile Schema as a configuration Artifact

Introduce `family=profile-schema`, with content discriminator `powercontext.profile-schema.v1`.
It uses existing Artifact create, exact-revision read, conditional replacement, and history infrastructure.
Creation and replacement require administrator authority in the owning Scope. Reading requires explicit access to
that configuration Artifact. A Schema has no model generator, Source cursor, or Dream operation in this delivery.

A Schema contains a name, description, and ordered `fields`. It also accepts optional `query_indexes`, defaulting to
an empty list, with at most eight installed index references such as `{"id":"purchase-filter","version":1}`. These
opt the Schema into declared query shapes and their type/length/range constraints. Schema creation and subject binding
validate compatibility with those installed definitions; they never create physical indexes. An empty list permits
structured Profile storage and reads but not the new indexed search. Compatible new Schemas reuse installed physical
indexes without DDL, a whole-deployment rebuild, or automatic changes to other subjects' bindings. Each field defines:

| Field | Contract |
| --- | --- |
| `key` | Stable ASCII identifier matching `[a-z][a-z0-9_]{0,63}`; unique within a Schema |
| `name` | Human-readable display name; renaming it does not change the key |
| `description` | Meaning of the property and its subject |
| `value_type` | `string`, `integer`, `number`, `boolean`, or `enum`; no arbitrary nested schemas or executable code |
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

Once external state has been adopted, ordinary Schema or policy updates cannot remove or change its field ownership,
value type, enum keys, source mapping, subject, or bound system/record identity. They also cannot disable structured
mode. Display-name changes and compatible additions remain possible. Explicit withdrawal preserves provenance and
the ordering watermark; it does not unlock a silent ownership migration. Changing ownership or retiring such a
binding requires a separately designed migration, not clearing the state in a routine update.

Types are strict: a boolean is not an integer; numbers must be finite; enum values must match declared keys.
Unknown, conflicted, or withdrawn assessments have a null value rather than an invented enum member.
Empty strings are invalid assessed string values. Display names do not serve as lookup keys.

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
binding, subject, Schema address/digest, and selected Prompt revision/digest. A change to any relevant binding or
Prompt selection invalidates publication prepared against the old configuration. An unrelated update to another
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
binding or restoring text-only content is rejected as specified above and below. An old client cannot erase labels
or reset external ordering state.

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
    "external_context_digest": "sha256:<empty-external-state-digest>",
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

A v1 Profile is “not structured”, not a fully assessed set of empty labels. Omission in v2 output is a validation
error. Changing the bound Schema requires explicit reassessment of added or changed fields; removed fields remain in
history. Adopted external fields have the stricter binding protections above. Incompatible old values are not coerced
into the new type. A schema switch cannot reuse old conclusions as
if they were newly verified under different rules.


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
  "origin": {
    "kind": "external_input",
    "binding_key": "crm_customer",
    "source_system": "crm",
    "record_id": "C123",
    "event_id": "crm-C123-42",
    "sequence": 42,
    "record_version": "v8",
    "field_path": "/record/gender",
    "adopted_in": {"family": "profile", "artifact_id": "profile", "revision": 8}
  },
  "evidence": [
    {
      "relation": "supports",
      "source_ref": {"source_type": "content", "source_id": "<server-derived-external-event-id>"},
      "external_origin": {
        "binding_key": "crm_customer",
        "label_key": "gender",
        "field_path": "/record/gender",
        "adopted_in": {"family": "profile", "artifact_id": "profile", "revision": 8}
      },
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

Evidence for an external field also carries server-owned `external_origin` containing `binding_key`, `label_key`,
`field_path`, and `adopted_in`. This same evidence structure lets a model-derived analysis label cite an external fact
without changing its own `origin.kind=model`. The server resolves upstream system/event details from that exact
adopting snapshot and receipt. For a directly assigned label, its label origin and evidence origin must agree.
The external field path participates in evidence identity; a receipt containing several fields does not make their
field locations interchangeable. Ordinary transcript evidence has no `external_origin`.

`external_inputs` retains each configured binding's last accepted `sequence`, `event_id`, request digest, captured
Source reference, and exact adopting Profile reference. This is bounded server-owned ordering and replay state in
the current Profile, not a separate mutable label table. Unmodified fields retain their own original event and
`adopted_in` even when another field changes. Every Profile writer must preserve this state.

`analysis_state.status` is `not_generated`, `current`, or `needs_refresh`.
`analysis_state.external_context_digest` identifies the external snapshot used for the last complete analysis;
it is null before any analysis. The server computes it from all external values, states, origins, and current input
watermarks, rather than trusting a model assertion. Every accepted new external event conservatively invalidates
existing analysis, including a provenance-only update; exact event replay does not. A new Profile initializes all
analysis fields to `unknown`, with null origins and no evidence, and uses the deterministic notice described above.
An existing Profile with prior analysis preserves old Markdown and analysis labels as historical results and sets
`needs_refresh`; one with no analysis remains `not_generated`. A v1 head upgraded by external input retains its
paragraph only as historical analysis and initializes analysis labels as unknown, without inventing their evidence.
The import does not create replacement analysis or claim that the old prose agrees with the new facts.

Dashboard shows current external fields and an analysis-pending notice, with previous analysis explicitly historical.
`analysis_state.external_context_valid_until` is the earliest finite expiry among the external facts admitted to the
last complete analysis, or null when none expires. This conservatively bounds the whole narrative because the first
delivery has no reliable sentence-level dependency map. At use time, a stored `current` analysis whose external
context has expired is effectively `needs_refresh`, without mutating the revision or scheduling a model call.

The shared effective-state calculation is explicit: an analysis field returns `needs_refresh` or `not_generated`
when the Profile has that effective status; otherwise apply its stored state and expiry rule. External fields retain their own
stored state and expiry regardless of analysis freshness. Canonical Artifact reads expose `analysis_state` without
rewriting immutable labels; SDK/UI current-value helpers use this calculation. Current-value consumers exclude
analysis labels while effective analysis status is not `current`. Prepared context omits the stale
paragraph and stale analysis labels and emits a deterministic refresh notice. It must not pass contradictory old
prose to a downstream model as current. Explicit historical reads still return the immutable snapshot.
Only a validated complete analysis against the current external snapshot may mark analysis current: normal generation,
Dream repair, or an authorized complete manual analysis replacement acknowledging the current external digest.
Skipping an internal-only Source window cannot clear the flag. Import itself never schedules a model call solely to
clear freshness; already eligible independent work may still run.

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

Inherited citations without their original text in the current input may support only pure carry-forward of an
unchanged assessment under unchanged field rules. For external dependencies, carry-forward also validates every
`external_origin` against the currently accepted, permitted, unwithdrawn, and unexpired external field. A readable
old receipt alone cannot justify carrying an obsolete external dependency forward or clearing `needs_refresh`.
Changed dependencies require new assessment with the current fact projection and any original call text needed;
insufficient support yields an explicit unknown assessment or evidence gap, not an unchanged asserted conclusion.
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

This preserves the current combined direct-evidence budget of 32 Source/Artifact references. The separate configured
label-evidence limit bounds retained leaf references. Resolve distinct inherited citations once per request, with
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
Such facts consume the evidence-catalog and model-input budgets. In later revisions their lineage runs through the
previous Profile and original adopting Profile; do not append internal Sources bound to older revisions as new direct
Sources or create self-edges. The initial adopting revision has the event as direct evidence; `adopted_in` is origin
metadata, not a self-referencing lineage edge. Validation uses exact origin reads, not a complete history scan.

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

The service retains the complete Profile for validation and merging, but never serializes it wholesale into the model
request. `previous_analysis_view` excludes external fields and raw receipts; external values enter only through the
validated `external_facts` selection. If any supplied external field is excluded by `use_as_context`, omit previous
Markdown rather than attempting unreliable sentence-level redaction. Also omit previous analysis entries and evidence
that depend on excluded external fields. Dream, Candidate generation, and structured Prompt demonstrations use the
same input projection. A context-selection change invalidates pending work through the configuration guard.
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
old custom examples returning only `content` stay with `profile.generate` and are not silently migrated. The new key
has working built-in instructions, so opt-in does not require a custom Prompt. No dual-mode demonstration protocol
or general Prompt-template framework is introduced.

The model request normally produces all analysis fields and the paragraph in one pass. Keep the stable rules/Schema prefix ahead of varying
evidence where the provider supports prefix reuse; do not promise a cache hit or a price reduction.
Additional fields and citations increase output tokens. Apply existing generation budgets, report actual usage,
and fail an over-budget request explicitly rather than silently omit attributes or evidence.
Evidence clicks, JSON reads, comparison, and restoration perform no model inference.
Prepared context continues to render Profile Markdown by default; it does not automatically append every label and
all supporting evidence to downstream prompts. For v2 it adds the saved snapshot's assessment-time range and, when
applicable, a deterministic warning listing expired label keys: the paragraph is historical and those conclusions
must not be treated as current. The stricter freshness rule above omits stale analysis altogether after external
changes. Neither rendering rewrites Markdown, changes the revision, or invokes a model.

External event capture, typed assignment, source inspection, and revision creation use zero model calls. Supplying
allowed external fields in a later generation does add input tokens; recalculating narrative and inferred labels
still costs model work. Import does not promise free narrative updates, and known attributes are not sent through
a second model extraction step.

## 7. Dream, review, manual changes, and restoration

Extend `Dream.revise_profile` to understand the full v2 business body and produce a complete v2 replacement proposal.
The Profile evidence renderer supplies the same restricted analysis view and allowed external-fact projection; the
current Markdown-only renderer is insufficient, and dumping the complete stored Profile is not permitted. The target is a comparison baseline, not evidence that its own conclusion is correct.
For the structured branch, supply the resolved Schema and extraction instructions from the selected
`profile.generate_structured` Prompt as generation policy, and freeze its identity in the Candidate context.
Dream's fixed trust, evidence, and review invariants retain precedence; the external operation remains
`revise_profile`. This makes an explicit repair apply the intended extraction policy without adding a new operation.

Candidates retain one identity and review history. Their server-owned context freezes the target revision,
Schema/binding/subject, Prompt identity, current external-state digest, and exact available evidence catalog.
Before publication, normal generation and Dream approval recheck the current head, relevant configuration,
evidence digests, external fact validity at commit time, and current authority in the same guarded commit path. Revocation or a changed baseline cannot
produce a partially committed Profile or an advanced cursor.
Configuration-invalidated source-window Candidates follow the non-consuming transition above. Invalidating a Dream
Candidate never changes the normal Source cursor. A stale target with unchanged configuration remains an explicit
conflict requiring a fresh proposal; it cannot be approved against a different revision.

Candidate editing may revise the paragraph, label assessments, and evidence selection within the already admitted
catalog. It cannot add a new Source, rewrite external fields or state, or rewrite the frozen origin/configuration
context. Request a new generation
when additional evidence is required. The reviewer sees label differences and supports/contradicts evidence as well
as the Markdown difference. Reviewer changes to analysis values or evidence receive server-assigned
`origin.kind=manual`; unchanged entries preserve their validated original origin.

Manual writes to an existing v2 Profile must supply its entire business body and evidence, with `If-Match`.
A text-only request against a v2 head fails explicitly instead of deleting labels or silently preserving potentially
contradictory labels. Manual replacement uses the same type/reference checks and configuration binding as generation.
The editor treats the paragraph and labels as one reviewable unit; machine checks enforce shape, types and references,
while an arbitrary prose/label semantic contradiction may still require human review or model evaluation.

Generic Profile create/replace, Candidate edits, and Dream cannot create, change, delete, or relabel external values
or their server-owned state. When configured external fields have never been supplied, they are initialized as unknown.
For existing external values, generic editors either omit protected server fields from their writable request or echo
them unchanged for concurrency validation; the server restores the current accepted fields. Manual analysis changes
receive `origin.kind=manual`; a complete manual replacement must acknowledge the current external digest to resolve
`needs_refresh`. Partial manual changes do not claim that stale analysis is current. An external correction must use
the dedicated command below, even if the caller can otherwise edit a Profile.

Restoration copies the historical format, paragraph, labels, Schema identity, subject, and evidence; it records new
server-owned rollback metadata and appends a new revision. Retained historical evidence and configuration access are
revalidated. A restoration conflict never silently drops inaccessible labels.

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

Example request, assuming this binding has already accepted sequence 41 and Profile revision 7:

```json
{
  "binding_key": "crm_customer",
  "event_id": "crm-C123-42",
  "sequence": 42,
  "record_version": "v8",
  "source_updated_at": "2026-12-07T08:00:00Z",
  "expected_revision": 7,
  "expected_policy_version": 3,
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

The policy resolves the immutable binding identity: Scope, subject, binding key, source system, and record ID.
Requests cannot override these values. Once an event is accepted, the binding key and identity cannot be reused for
another stream, including after every field is withdrawn. The first event has `sequence=1`; subsequent events must
use exactly the last accepted sequence plus one. A gap or older sequence is a conflict. This deliberately requires
the integration adapter to serialize a record's patch events; accepting sequence 42 before a missing patch 41 would
lose the fields changed only by 41. The adapter supplies a durable per-binding sequence when upstream versions are
opaque or non-contiguous. The server does not invent a reorder queue or infer event ordering from timestamps.

The command executes this guarded flow:

1. Check current administration and required read permissions; validate the request shape and stable binding identity.
2. Derive an event Source identity from the Scope, binding identity, and `event_id`, using a reserved server-owned
   identity namespace. An ordinary Source capture cannot impersonate such an event. Perform an indexed exact lookup
   for a prior receipt before enforcing the request's current-head precondition.
3. If a receipt exists, compare its canonical request digest. Identical replay returns that receipt's original Source
   reference and exact Profile revision with `outcome=replayed`; it does not apply the patch again or return today's
   head as the old result. Different content under the same event ID is a conflict. The digest includes the immutable
   binding and all event data but excludes retry preconditions `expected_revision` and `expected_policy_version`.
   The receipt retains its original effective Schema and policy versions. Authorized replay remains possible after
   compatible configuration changes; changing retry preconditions cannot rewrite an accepted event.
4. For a new event, require `expected_revision` to equal the current Profile revision (`0` for no Profile) and
   `expected_policy_version` to equal current policy. Validate the pinned Schema, exact next sequence, fields, values,
   limits, and external ownership. Resolve the current complete Profile or initialize the complete v2 body.
5. In the same transaction, recheck event uniqueness, policy/head/sequence, and the normal pending-Candidate guard;
   capture the external event and authenticated submitter identity, build the complete next Profile, and append its
   revision and direct lineage. The captured immutable event retains the original submitted fields, upstream
   assertions, resolved binding, and request digest; never credentials. The internal Source target binds this event
   to the exact adopting revision. The receipt must not become visible before that revision commits.
6. Preserve omitted external fields and all ordering state. Assign supplied fields deterministically; for an explicit
   withdrawal set `state=withdrawn`, clear the value and support-derived validity, and retain the withdrawal receipt
   as contextual evidence. Do not substitute a prior value or ask the model to fill the field. Update the stream
   watermark and analysis freshness, and return `outcome=applied` with the exact Profile and Source references.

Any failure rolls back both the receipt and Profile write. Concurrent duplicate requests return the one accepted
result or a retryable conflict; they cannot produce two revisions. Same-sequence different-event requests conflict.
A new event creates a revision even if supplied values repeat, because its external provenance and ordering changed.
Exact replay creates no revision. Expected revision/policy mismatches on this command are HTTP 409; the existing
`If-Match` Profile write path retains its own HTTP 412 semantics.

The resulting revision adds `generation.mode=external_input`, with no model-generator identity, Source processing
window, or Dream run. This identifies the snapshot's writer; each label's `origin` still identifies how its own value
was obtained. One external revision may contain historical model analysis, and must show its freshness explicitly.
The command does not advance any Source consumer cursor, trigger `profile.generate`, or request Dream. A generic
manual-write helper that marks generation dirty must not accidentally schedule analysis for this path. Internal
receipt records may advance the journal, but remain ineligible for model Source windows.

If a normal source-window Candidate is pending, the same external-update transaction records rejection with the
server-reserved reason `profile_external_input_changed`, clears its pending pointer, and leaves its cursor unchanged.
Public rejection cannot opt into these cursor semantics by supplying the reserved reason. The next explicit or
otherwise eligible normal generation may retry the original window against the new head. In-flight generation must
recheck the Profile head and external state before committing. Dream approval also rechecks its frozen target and
external state; stale Dream Candidates cannot publish. No whole-Candidate collection scan is required.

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

## 9. Indexed retrieval by structured Profile values

### Authoritative snapshot and derived current view

The complete immutable Profile remains in `pc_artifacts`. Add `pc_profile_query_current`, with at most one row per
subject Scope, and a small `pc_profile_query_state` readiness record per deployment. Neither resource creates a label
lifecycle or a second source of truth. The current row contains:

| Column or logical field | Meaning |
| --- | --- |
| `scope_id` | Primary key; joins the actual Scope and its current Profile head |
| `profile_revision`, `profile_digest` | Exact published snapshot represented by this row |
| `schema_scope_id`, `schema_artifact_id`, `schema_revision`, `schema_digest` | Exact definition identity; equal field names in different Schemas are not equivalent |
| `policy_version`, `subject_key`, `subject_role` | Explicit subject binding used to interpret the snapshot |
| `query_index_refs` | Server-resolved installed index IDs/versions from the pinned Schema; permits row-local generated expressions to guard index eligibility without reading another table |
| `analysis_status`, `analysis_valid_until` | Analysis freshness and the earliest external-context expiry that bounds analysis |
| `labels_by_key` | Database-queryable JSON object keyed by stable Schema field keys |
| `projection_version`, `build_generation` | Projection format and rebuild identity |

Each `labels_by_key` member contains `value_type`, typed `value`, `state`, writer class, observation time, and validity.
For example, `labels_by_key.purchase_intent.value` belongs only to `purchase_intent`. Values are copied from the
validated snapshot, not extracted again from prose. Time comparisons use normalized UTC integer microseconds;
nullable expiry means no declared expiry, not an unknown parsing result. Evidence bodies, prose, and transcript text
are not duplicated into this row. Profile revision plus label key resolves evidence from authoritative storage.

Only an eligible current v2 head with a matching active subject/Schema binding is searchable. A v1 head, deleted or
ineligible head, or head whose binding has changed has no eligible query row. Pending Candidates are not current
results. Historical revisions remain readable through exact-revision APIs but are never mixed into current search.

### Scope selection and authorization

The initial API accepts existing `ScopeSelection` forms `exact` and `subtree`; deployment-wide `all` is not supported.
`exact` requires `scope.read` for every requested Scope. `subtree` retains the existing `server.observe` requirement
for enumeration; reading the parent alone does not satisfy it. Under both selection modes, each returned subject
requires current `scope.read` as well as Profile Artifact read and governance checks. Sharing one Artifact alone does
not grant Scope-wide query authority. Reading the pinned Schema requires its own permission. Permission to search or read a
Profile does not grant access to its underlying evidence; evidence navigation rechecks Source access.

The service expands the actual hierarchy using indexed parent relationships and a bounded number of Scope IDs. A
business `account_id`, a matching title, or a shared Schema is not an authorization boundary. A subject Scope outside
the subtree is excluded even if the application considers it part of that company. The application must explicitly
establish the hierarchy or supply its business-mapped Scope IDs. A parent relationship grants no inherited reads.

Resolve the selection once per page under the current authorization context. Unauthorized explicit Scopes cause an
authorization failure; inaccessible subtree candidates are excluded before results are released. Do not expose their
IDs, values, counts, or ordering positions in response metadata. Authorization changes and hierarchy changes are
rechecked on subsequent pages. The implementation must exercise the actual access-provider path, not merely filter
on a caller-supplied company ID.

### Predicates, validity, and return identity

The request pins one exact Schema address and digest and one subject role. Predicates use stable field keys, never
translated names. `where.all` is a nonempty conjunction. Initial indexed operators are `eq` for enum, boolean,
integer, and bounded string fields, plus `gte`/`lte` for an integer range. Integers in this query contract are signed
64-bit values; a Schema field used by an installed index must satisfy that range at binding and publication. No
string-to-number coercion, boolean-as-integer coercion, silent truncation, or overflow-to-zero is allowed. Bounded
strings use declared UTF-8 byte-length bounds and byte-exact comparison, including case and trailing spaces, without
implicit Unicode normalization. Comparison must agree across supported backends; a collation named `_bin` alone is
not proof of these semantics. The physical definition must preserve bytes, for example with a validated binary scalar
projection, and reject oversized values rather than truncate them.
General `number` fields remain valid Profile content but are not indexed by this first query contract. Decimal
precision, multi-valued fields, OR/NOT, substring matching, synonyms, semantic similarity, and arbitrary sorting are
not included. Ordinary Artifact Tag retrieval retains its separate existing semantics.

All predicates refer to the same subject, same current Profile revision, and exact Schema. Each predicate also requires
that field to be `asserted`, non-null, and unexpired at the server's page evaluation time. Unknown, conflicted,
withdrawn, or expired fields do not match; absence is not a negative assessment. If a predicate addresses an
analysis-owned field, the Profile must have current analysis and unexpired external context. A predicate on an
external field uses that field's own validity and can still match while analysis is `needs_refresh`. Mixed queries
apply both rules. Never apply a blanket analysis-current filter to external-only queries.

A physical index can retain an expired scalar. Expiry is checked at read time, without depending on a background job
to clear that index value. Restoring an old value does not renew its observation time or validity. For carried-forward
labels, the original supporting-evidence time still determines expiry. Schema permission, current head identity,
binding, and governance eligibility are checked before releasing a row. Each page reads projection, head, binding,
and governance state in one consistent database snapshot; if a backend cannot provide this, it uses bounded identity
rechecks/retries. A normal concurrent publication is not corruption. Only a mismatch within a consistent view is an
integrity failure; it is never permission to substitute a different revision. Current authorization is also checked
before release through the owning access provider.

Responses identify the exact Profile and Schema revisions/digests, subject key/role, and matched key/value pairs.
They do not include raw evidence or an unbounded whole Profile. No exact total count is computed in this delivery.
`evaluated_at` is the server time used for that page's validity checks, not a promise of a cross-page snapshot.

### Installed index definitions and bounded work

A versioned deployment index manifest defines supported query shapes: stable index ID/version, field keys, scalar
types and bounds, generated JSON paths, comparison rules, equality-prefix fields, optional final range field, and
execution order. It also records the supported backend/version and physical index identity. Creating a Schema or
binding a subject does not execute DDL or automatically make every field searchable. A new field can be stored without
an index; indexed retrieval becomes available only after the operator installs a matching definition through managed
migrations. A Schema's `query_indexes` binds installed definition IDs/versions; the physical manifest contains no tenant
Schema allowlist. Binding/publication validates the constraints of the declared definitions; unsupported existing
values cannot be silently dropped to claim complete coverage. Each search still selects one exact Schema identity,
so reusing physical paths does not merge business semantics. Generated expressions must return null safely for
unrelated types or Schemas not bound to that definition, rather than cast them into matching values. Adding a compatible
Schema binding does not change the physical manifest or force deployment-wide maintenance.

On the tested OceanBase CE 4.3.5.4 instance, JSON scalar generated columns plus a composite B-tree worked. The manifest maps
supported predicates to those generated-column names and equality/range prefixes. Merely adding JSON predicates does
not guarantee the optimizer uses that index. A query on a non-leading field of a composite index is not automatically
supported. Each admitted query shape needs real plan and result acceptance for the configured backend. Runtime query
values are bound parameters; Schema text and caller-provided paths never become SQL identifiers or expressions.

A manifest may cover, for example, exact Schema identity and role followed by purchase intent, energy preference, an
integer budget range, and a Scope-ID tie-breaker. The Scope selection remains a mandatory access filter even when
several companies share that Schema. The executor traverses only declared index ranges and applies residual checks
under a work budget. It must not implement unsupported combinations by scanning all Profile BLOBs or asking a model.
Generated columns must guard JSON types and avoid lossy casts; a Profile's physical label-array position is never an
index key. Each supported backend must prove its own layout and plans; OceanBase results do not establish SQLite or
seekDB acceptance.

Proposed server limits are `POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_SCOPES` (default 1,000 selected Scopes),
`POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_CANDIDATES` (default 5,000 index candidates examined per page), and
`POWERCONTEXT_SERVER_RUNTIME_PROFILE_QUERY_MAX_PAGE_SIZE` (default 100, with request default 50). At most eight
predicates are accepted. Scope expansion stops at the limit plus one and fails explicitly; it does not traverse and
then truncate an unbounded hierarchy. These defaults are starting acceptance budgets, not measured scale promises.
They must be validated with representative authorization and expiry selectivity before release. Larger company
selections require deliberately validated limits or explicit application-managed batches.

Pagination follows the selected manifest's deterministic index order, with Scope ID as a unique tie-breaker; the
opaque cursor records the complete last-emitted ordering tuple. For equality-only filters this can be Scope ID;
for an integer range it includes the integer value. No unbounded sort or total-count scan is allowed to produce a
page. The scan stops after finding the page plus bounded lookahead, reaching the end, or exhausting its work budget.
If the budget expires before a complete page/end decision, return `query_budget_exceeded` without a successful
partial result or cursor. Broad queries may therefore need narrower predicates; a limit of 50 returned rows does not
mean only 50 candidates were read. Count candidates before residual Scope, state/expiry, or authorization filtering:
fetch bounded index-range batches first, then evaluate those residual conditions. A SQL LIMIT after residual filtering
is not a candidate-work limit. Validate that the physical plan does not move unbounded residual work or sorting ahead
of this boundary. This is a logical candidate budget, not a guarantee about MVCC versions or physical disk reads;
measure those costs separately and enforce backend timeouts as explicit errors, not empty results.

The signed cursor binds the principal/authorization context, normalized filters and selection, resolved selection
digest, exact Schema, subject role, chosen index/order, projection generation, and expiry. Subsequent requests must
supply the same query and pass fresh authorization. An altered query, changed hierarchy/selection, index rebuild,
configuration mismatch, or expired cursor fails rather than silently starting again. Normal Profile publication does
not invalidate every cursor. This is live keyset pagination: concurrent value/head changes can move subjects across
page boundaries, causing omissions or repeats across pages. Clients can deduplicate by Scope or restart; this API
does not promise snapshot exports. Every page evaluates expiry at its own current time.

### Publication, deletion, rebuild, and recovery

Every operation changing the current head or its query eligibility updates/removes the query row in the same database
transaction: normal generation, Candidate approval, Dream approval, manual full-snapshot writes, allowed historical
restoration, external-input commands, policy/subject/Schema rebinding, and permitted deletion/governance changes.
A failed projection write rolls back the head change. An external receipt, its complete Profile revision, and its
projection commit together; an idempotent replay advances none of them. The current accepted revision stays usable
while an unapproved Candidate waits. Restoring v1 removes the structured query row; restoring v2 projects the newly
published revision with its preserved historical values/times, subject to the existing external-state guard. A
historical v2 snapshot with a different Schema from the active binding remains exactly readable after an allowed
restore but stays outside current search until an explicit compatible rebinding or regeneration. A Schema with no
`query_indexes` remains available through ordinary reads, without claiming indexed retrieval.

Permission or hierarchy changes do not require rewriting every Profile: the query checks current scope membership and
authorization. Revoked access cannot remain effective because a query row still exists. Removing a subject or its
Profile cannot leave a retrievable orphan. Query rows do not add foreign-key rules that prevent authorized retention
cleanup; deletion and purge paths must remove their derived state transactionally.

`pc_profile_query_state` stores the projection format, index-manifest digest, rebuild generation, status
(`building`, `ready`, or `failed`), and restart checkpoint. Initial build/rebuild uses an explicit maintenance window:
pause affected writers and queries, mark the generation building, install/verify indexes, and walk current eligible
heads in bounded Scope-ID batches. Deterministically rebuild rows from saved snapshots, verify complete coverage and
matching identities, and mark ready before resuming. An exclusive persisted migration/maintenance fence must cover
all service processes and writers; an in-memory flag in one process is insufficient. Interrupted work remains
unavailable until an idempotent rebuild resumes or completes. Query requests do not initiate rebuilds.

The readiness record plus same-transaction publication prevents a partial backfill from looking like a complete
company result. Startup validates the manifest/format and completed coverage; detected corruption or a mismatched
row fails closed and requires repair. No request-time full collection scan is used to prove coverage. Index upgrades,
restores, and manifest changes repeat this readiness procedure and invalidate old cursors. Whole-database native
recovery either restores a matching complete projection/state or marks it unavailable for rebuild. Portable imports
retain authoritative identities and rebuild the derived current view; they do not trust imported index rows.
Rebuilding indexes performs no model generation, creates no Profile revision, and moves no Source cursor.

### OceanBase feasibility evidence and its limits

A disposable MySQL-mode OceanBase CE **4.3.5.4** database was exercised on 2026-12-08 with **10,010 synthetic rows**.
The experiment used a key-addressed JSON object and generated scalar columns. Its illustrative business table was
not a PowerContext migration, and `account_id` in that SQL was a fixture filter, not an authorization implementation.
Representative tested definitions were:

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
| Company A + current analysis + high intent + gasoline + budget at least 200,000, with asserted/unexpired intent | Exactly subjects S001 and S002; unhinted EXPLAIN used `TABLE RANGE SCAN profile_lookup(idx_profile_filter)` |
| Change S001 intent from high to low | Only S002 remained |
| Mark S002 analysis `needs_refresh` | No match for that analysis-dependent query |
| Restore S002 current, then delete its projection row | No match after deletion |
| Use equivalent JSON expressions instead of generated-column predicates | Same result, but this execution used a company primary-key range plus JSON filtering instead of the composite index |
| Run both screenshot-style `CREATE SEARCH INDEX ... WITH PARSER standard` forms and an `INCLUDE_PATHS` form | SQL error 1064 on this 4.3.5.4 server; native Search Index was not validated |
| Search an array's keys and values separately | Incorrectly matched `intent_level=low` plus another label's `value=high`; an object-correlated `JSON_CONTAINS` predicate correctly excluded it |
| Read a UTF-8 JSON Profile BLOB using a character cast and JSON extraction | Succeeded; a fixed-array-position generated-column index DDL also succeeded, but is not a stable-key query design or an accepted plan |

Only the intent field varied in the fixture's state/expiry cases, using a fixed evaluation time. Update/delete tests
were manual SQL, not automatic PowerContext propagation. This establishes database feasibility, not latency at
production scale, concurrency, all-field expiry correctness, live API behavior, or released feature availability.
The disposable database was removed after testing. Full publication-to-search acceptance remains required below.

OceanBase documents native Search Index in [the v4.6.0 release notes](https://github.com/oceanbase/oceanbase/releases/tag/v4.6.0_CE).
The [CREATE INDEX reference](https://docs.oceanbase.com/oceanbase-database/V4.6.0-create-index-mysql-compatible-mode)
distinguishes Search Index path options from full-text parser options. Newer native Search Index is a possible future
execution backend, not a prerequisite or an automatically enabled fallback. Its actual version, heap-table/layout
constraints, path/type matching, same-object semantics, migration, and execution plans must be separately validated.
The current Profile BLOB is UTF-8 JSON rather than inherently unparseable data; the reasons for a derived current
projection are stable label identity, current-head selection, efficient indexes, authorization, and lifecycle correctness.

## 10. API and UI changes

All entries below describe proposed extensions. Implementation changes start in `openapi/powercontext.yaml` and
regenerate HTTP/SDK contracts; JSON examples are not proof that current endpoints already accept them.

| Surface | Change |
| --- | --- |
| `POST /v1/scopes/{scope_id}/artifacts` | Allow `profile-schema`; accept complete v2 Profile write bodies |
| `GET/PUT /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}` | Read/edit Schema revisions and complete Profile bodies using existing conditional writes |
| `GET /v1/scopes/{scope_id}/artifacts/{family}/{artifact_id}/revisions/{revision}` | Preserve exact historical format, labels, and evidence |
| `GET/PUT /v1/scopes/{scope_id}/profile-policy` | Add explicit `structured` and external-record bindings under existing policy version checks |
| `POST /v1/scopes/{scope_id}/profile/external-inputs` | New proposed batch command: capture an external event and assign or withdraw external fields without inference |
| `POST /v1/profile/search` | New proposed typed search over authorized current structured Profiles; exact/subtree selection, indexed AND predicates, live cursor pagination |
| `POST /v1/profile/flush` | Generate the configured snapshot; retry configuration-invalidated windows without new Sources |
| Existing Prompt definition and edit APIs | Add `profile.generate_structured` with an independent typed demonstration contract |
| Existing Dream run submission with `operation=revise_profile` | Propose a complete v2 body when structured processing is configured |
| `/v1/candidates/get,history,revise,approve,reject` | Carry and review a whole structured snapshot and frozen configuration |
| Existing Source read API | Resolve exact captured text or external-event JSON with current access checks; preserve original fields and receipt metadata |
| Dashboard Profile and Review | Show label origins, evidence, unknown/conflict/withdrawal/expiry states, pending analysis, diffs, and guarded restoration |
| Runtime query limits and deployment index manifest | Register scope/candidate/page budgets, supported typed query shapes, physical index identity, and readiness; no request-triggered DDL |

There is no new per-label CRUD route. A client can read a Profile's `labels` and select a stable key without a model.
The separate search command finds subjects using installed indexes and the rules in section 9. It does not reuse
ordinary Tag search or scan all Scope/Profile BLOBs. The initial delivery provides search through APIs; a visual
enterprise segment builder is outside this RFC.

Proposed error distinctions are:

| Condition | Result |
| --- | --- |
| Stale Artifact ETag | Existing HTTP 412 conditional-write failure |
| Changed target, Schema binding, generation configuration, external sequence, or conflicting event replay | HTTP 409 conflict, no partial publication/cursor change |
| Invalid type/enum, missing field, unknown evidence ID, invalid locator, incompatible write format | HTTP 422 with a field-level reason |
| Required authority revoked | HTTP 403; inaccessible evidence is not echoed in the error |
| Schema/field/evidence size budget exceeded | HTTP 422 identifying the violated limit |
| Historical evidence unavailable on read | Explicit unavailable/changed evidence state; no replacement quote |
| Invalid predicate/type/operator or no installed query shape | HTTP 422 `unsupported_filter` or `query_not_indexed`; no scan/model fallback |
| Scope or candidate work budget exceeded | HTTP 422 `query_budget_exceeded`; no successful partial result |
| Projection building, incomplete, inconsistent, or backend index unavailable | HTTP 503 `profile_query_not_ready`; never an empty match list |
| Changed query/selection/configuration, expired or invalid cursor | HTTP 409 `profile_query_cursor_invalid`; revoked access remains HTTP 403 |

A v2 write is explicit through its content-format discriminator. The server distinguishes application business fields
from server-owned `generation`, resolved Schema digest, label origins, external ordering state, analysis freshness,
inherited origin, and validated observation times.
Manual clients submit the writable body plus evidence references; the service reconstructs server-owned fields.
A historical restore reads those fields from the selected stored revision instead of trusting copied client metadata.

The first delivery offers Schema administration and binding through APIs. A Profile page can show the resolved
Schema/version and link to authorized details; a full visual Schema editor and batch binding console are follow-ups.

## 11. Persistence, migration, and compatibility

Use existing immutable `pc_artifacts.content` for Profile v2 and Schema bodies, `pc_artifact_heads` for current heads,
existing lineage tables for direct evidence, and Candidate payloads for review.
No independent label fact table or per-label lifecycle table is required. Two derived resources support search:
`pc_profile_query_current` (one current JSON row per subject) and `pc_profile_query_state` (one deployment readiness
record). They can be rebuilt without changing authoritative history.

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
| `pc_profile_query_current` | New current-head JSON projection table; managed generated columns/indexes cover declared typed query shapes |
| `pc_profile_query_state` | New small readiness/rebuild table; format, manifest digest, generation, status, and checkpoint |
| `pc_scopes` parent lookup index | Register a managed `(parent_scope_id, scope_id)` index for bounded subtree expansion; reconcile equivalent backend indexes in migration |
| Existing text/search projections | Exclude stale analysis as current text and refresh on the same head change; typed label search is a distinct projection |
| Portable archives and native recovery | Register and validate v2 and Schema formats and configuration dependencies |

Apply the column, two tables, parent lookup index, and installed generated-column/index definitions through the
cumulative unpublished `000` migration in both Server and MySQL chains. Index definitions are reviewed deployment
resources, not arbitrary application SQL or DDL on Schema creation.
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
Typed query projection backfill follows section 9 and is deterministic. Recomputing historical business conclusions
is separate model work; installing an index does not regenerate labels or synthesize missing v1 attributes.

## 12. Implementation slices and acceptance

Deliver the opt-in feature only after all initial slices pass:

| Slice | Main code ownership | Observable acceptance |
| --- | --- | --- |
| Formats and Schema configuration | `builtin/artifacts/profile`, Artifact registry, `builtin/persistence/profile.py`, OpenAPI | Create/read/revise Schema; pin it; preserve old policies and v1 reads |
| Joint generation | Profile service/generator, Prompt definitions/compiler/validation, runtime composition | One successful joint generation; label-only/evidence-only changes are saved; repeat metadata is a no-op |
| Evidence | Source/evidence resolver, Profile validation, inherited citation handling | Click an exact field; validate digest/lines; retain old evidence without growing direct lineage beyond its budget |
| Review and Dream | Profile review, Dream bindings/generation, evidence renderer | One Candidate/decision; stale configuration or revoked evidence cannot publish |
| External input | Profile management/policy, Source direct-write transaction, OpenAPI, freshness rendering | Zero-model assignment, atomic receipt, idempotent ordered corrections/withdrawals, protected external fields |
| Editing and restoration | Profile management, generic persistence rollback, Dashboard revision helpers | Entire snapshot compared/restored; external values and watermarks cannot be rolled back |
| Indexed subject retrieval | Profile persistence/query service, Scope selection/authorization, OpenAPI, managed index resources | Same-transaction current projection; typed predicates, freshness/expiry, exact evidence identity, bounded pagination, and complete rebuild |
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
17. Change the Schema while the first Candidate is pending and no Profile exists: invalidate it without advancing
    the cursor, then generate from the same window under the new Schema without requiring a new Source.
18. Configure structured Prompt demonstrations before binding; text-only demonstrations remain independently valid.
19. A changed assessment cannot cite inherited text that was not supplied for reassessment; selected historical
    evidence counts against the direct-input budget, while pure carry-forward preserves its original references.
20. At expiry, active-value filtering excludes the saved value and prepared context warns about its historical
    status without changing the stored revision or calling a model.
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
29. An import changes a fact used in old prose: UI and prepared context exclude old analysis as current; no-op or
    internal-only processing or echoing an obsolete external dependency cannot clear freshness. Validated fresh
    analysis restores current status. Natural external-fact expiry excludes dependent analysis and the old narrative
    at use time without a new event or model call; an approval after that expiry cannot publish a current result.
30. An external fact projection with an invalid target binding, wrong adopting value, changed digest, missing source,
    or revoked access fails; internal receipts remain ineligible for ordinary Source-window consumption.
31. A historical Profile differs in external value or watermark: restoration fails. A historical v1 restore cannot
    erase adopted external state. A new ordered event can explicitly reinstate an old value.
32. A storage failure rolls back both event receipt and Profile. Real restart/recovery preserves field origins,
    withdrawal and ordering state, and historical event replay without a complete history scan.
33. Import replay creates no analysis work; later analysis counts projected external facts against its budgets.
    Readiness includes measured lookup/storage cost and verification that stale analysis is absent from current
    text projections and downstream prepared context. A field excluded from external model context cannot re-enter
    through the previous complete Profile, raw receipt, Dream target rendering, or Prompt demonstrations.

34. Search a selected company for high intent, gasoline preference, and an integer budget range: return only matching
    authorized subjects and exact revisions. The application resolves each returned subject key to its business number.
35. A label array contains `purchase_intent=low` and `satisfaction=high`: searching high purchase intent does not match.
    Reordering the array or translating display names does not change stable-key results.
36. Unknown, conflicted, withdrawn, expired, and missing values do not match. Apply state/expiry checks to every filter;
    mixed external/analysis filters and external-only filters behave correctly while analysis is stale.
37. Schema names/keys coincide across companies but exact Schema identity, subject role, Scope selection, or access
    differs: no cross-company result. Parent read alone cannot enumerate a subtree; explicit selection and current
    per-Artifact/Source authorization are exercised through the configured access provider.
38. All publication paths update the query projection atomically. Inject a projection failure during normal approval
    and external input: neither new head nor receipt becomes visible, and the previously published query result remains.
39. Change binding, restore v1/v2, delete, withdraw, expire, or revoke access: queries cannot return an ineligible current
    value. A previously returned item still resolves its own exact authorized revision, never a replacement head.
40. Unsupported fields/combinations and an unavailable native Search Index fail explicitly, without a BLOB scan, model
    call, or successful empty list. Reject type coercion, numeric overflow, and string truncation; verify case, trailing
    spaces, and Unicode byte differences. A compatible new Schema reuses declared installed index definitions without
    DDL or global maintenance; unrelated Schema types cannot fail writes or match through lossy generated casts.
41. On each supported real backend, installed generated indexes and representative selective queries use the declared
    plan. Measure candidate reads, writes, projection/index size, and latency with ordinary and low-selectivity filters;
    test authorization and expiry as residual conditions, not only DDL creation on a small fixture.
42. Scope expansion and candidate budgets fail explicitly at their boundaries. Page limits do not hide unbounded
    sorting/counting or uncounted residual filtering. Concurrent head changes do not produce false corruption errors.
    An interrupted rebuild or failed coverage validation keeps the query unavailable, never partially
    complete; every writer process respects the maintenance fence.
43. Restart/recover/rebuild from exact current heads without a model, new Profile revisions, or Source cursor changes.
    Projection/index generation changes invalidate old cursors. A missing or mismatched current row is detected by
    coverage/integrity validation and cannot be represented as successful complete results.
44. Alter a cursor's filters, Schema, role, selection, or principal; change the hierarchy or revoke authority between
    pages: fail or reauthorize as specified. Ordinary Profile updates do not invalidate all cursors; live page movement
    is documented and every page reevaluates expiry. No snapshot-export guarantee is implied.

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

Indexed retrieval adds two derived tables, index storage, synchronous publication work, maintenance-window rebuilds,
and operator-managed index coverage. It does not reduce generation tokens; it avoids model calls during filtering.
Arbitrary dynamic fields and arbitrary company sizes are not automatically efficient. Cross-page results are live,
and budgets can reject broad queries. These costs must be measured independently of model cost.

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

- **Decode every Profile BLOB on each search:** can evaluate JSON but has unbounded collection work and mixes historical
  revisions unless carefully filtered. Use a maintained current projection and admitted index shapes.
- **Treat all JSON indexes as interchangeable:** generated-column B-trees and native Search Index have different
  version, layout, and query constraints. Admit only separately validated execution backends.
- **Make one authoritative table row per label:** supports attribute indexing but duplicates lifecycle ownership.
  This design stores one complete Profile snapshot and one derived current JSON row per subject instead.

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
the required explicit-limit and no-silent-truncation semantics. Indexed retrieval additionally needs backend-specific
coverage, access-provider, failure/recovery, and low-selectivity cost validation; the SQL probe is not that acceptance.

A standardized ASR line-to-audio-time metadata contract requires a separate decision. Until then the supported
interaction is exact text inspection, with adapter-provided timestamps treated as optional display metadata.

# Future possibilities

A visual Schema administration/segment console; native Search Index execution after separate acceptance; broader
indexed query shapes and decimal comparison rules; snapshot exports and online projection rebuilds; controlled bulk
binding upgrades; resumable historical regeneration; multi-valued fields; trusted business
event-time windows; delegated external connectors, reviewed external imports, explicit external-ownership migrations;
and audio navigation can extend this loop. Shared single-copy Sources across subject Scopes and
generic parent configuration inheritance remain independent designs. None is required to preserve the correctness of
the initial unified Profile snapshot.
