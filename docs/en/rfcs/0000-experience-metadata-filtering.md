---
title: "RFC 0000: Experience revision metadata and equality filters"
description: "Store application-supplied metadata on each Experience revision. Each search channel applies equality filters to scalar metadata values before selecting candidates."
---

- Proposal Name: `experience_metadata_filtering`
- Start Date: 2026-12-29
- RFC PR: [oceanbase/powercontext#0000](https://github.com/oceanbase/powercontext/pull/0000)
- Tracking Issue: [#3341](https://github.com/oceanbase/powercontext/issues/3341)

# Summary

Applications can supply custom `metadata` when creating or revising an Experience to record its project, environment
and outcome. Applications can read back each revision's `metadata`. Direct Experience search supports scalar equality through
`filters.metadata`. Only Experiences that match every condition qualify for ranking.
Other Artifacts, plugins and Prepare keep their existing behavior.

# Motivation

An embodied agent can learn several ways to perform the same task through exploration. Take the instruction
“pick up a bowl.” Last time, the bowl sat alone on a table and the robot lifted it by gripping its sides.
This time, the robot needs the top bowl in a stack, and only the rim is exposed. The instruction is identical,
but the previous grasp is no longer possible.

On the first attempt, the rim slips out of the robot's two-finger gripper. Before trying again, the agent wants
to find past tasks where a robot with a two-finger gripper eventually lifted the top bowl from a stack.
Within those Experiences, it can search for “how to keep the rim from slipping.”

Troubleshooting poses a similar problem. An on-call agent responding to a “database connection pool exhausted”
alert needs a fix that worked for the `backend` project in production. Experience search currently accepts only
empty `filters`. Adding “production” and “successful” to the query can still match “successful in staging, untested
in production.” A client that requests one result and discards this hit misses the production fix ranked second.

The conditions that determine whether an Experience applies vary by application. Applications choose the keys in
`metadata` and record these conditions as strings, booleans or numbers. Search applies equality filters to those
values before selecting the most relevant Experiences from those that meet every condition.

# Guide-level explanation

## Record a successful grasp

In an earlier task, the rim slipped out of the gripper on the first attempt to lift the top bowl from a stack.
The robot adjusted the gripper so the finger pads rested flat against the rim and lifted the top bowl on the next attempt.
`success` records whether the task ultimately succeeded, and `retry_count` records the number of retries.
The application submits this Experience to `POST /v1/scopes/{scope_id}/artifacts` with its own `metadata` alongside `content`.

```json
{
  "family": "experience",
  "content": {
    "situation": "The bowl rim slipped from the gripper as the robot tried to lift the top bowl from a stack.",
    "action": "The robot repositioned the gripper so the finger pads rested flat against the rim.",
    "outcome": "The robot lifted just the top bowl on the next attempt.",
    "lesson": "Check that the pads make full contact with the rim before lifting to keep the bowl from slipping."
  },
  "metadata": {
    "gripper_type": "two_finger",
    "stacked": true,
    "success": true,
    "retry_count": 1
  }
}
```

## Find a way to keep the rim from slipping

The next time a bowl slips, the agent sends a request to `POST /v1/scopes/{scope_id}/artifacts/experience/search`
in the same Scope. It puts the problem in `query` and uses `filters.metadata` to require a two-finger gripper,
stacked bowls and a successful grasp.

```json
{
  "query": "how to keep the bowl rim from slipping",
  "mode": "text",
  "filters": {
    "metadata": {
      "gripper_type": "two_finger",
      "stacked": true,
      "success": true
    }
  },
  "limit": 1
}
```

Suppose another Experience also describes the rim slipping, but the bowl sat alone on a table (`stacked: false`).
Search excludes that Experience before ranking, so it cannot take the only result slot.

If the search returns the Experience above, `results[0].metadata` contains every key and value from that revision,
including `retry_count`, which the query did not filter on. If no qualifying Experience passes the relevance threshold,
`results` is empty.

## Correct the gripper type

Suppose the task record shows that the robot actually used a three-finger gripper. The application reads revision 1
of this Experience. In `metadata`, it changes only `gripper_type` from `two_finger` to `three_finger`.

The application uses `PUT /v1/scopes/{scope_id}/artifacts/experience/{artifact_id}` to submit the full original
content and the complete updated `metadata`. It sends back the exact revision identifier it received when reading revision 1.

If revision 1 is still current, the system saves revision 2. The two-finger query above no longer returns this
Experience, and reading revision 1 still shows `two_finger`. If someone else has already saved a newer revision,
the system rejects the edit to avoid overwriting their changes.

# Reference-level explanation

## 1. Ownership and visibility of `metadata`

Under [RFC 2549](2549-plugin-interfaces.md), plugin Artifacts store their provenance in `pc_artifacts.metadata`,
and built-in Artifacts leave the column empty. Search ignores this column.

This proposal changes that behavior only for Experience. Each revision can store a flat map of application-supplied
key-value pairs directly in `pc_artifacts.metadata`. The map is immutable once committed. Search uses these pairs to
determine eligibility. Applications can use `plugin` and `version` as ordinary keys.
Plugin Artifacts retain their existing provenance. Public interfaces never expose plugin provenance as application `metadata`.

The revision's read and write permissions apply to its `metadata`. Anyone who can read the content can read all
of its `metadata`. These key-value pairs cannot grant access or provide tenant isolation.
The system excludes `metadata` from the content, `content_digest`, indexed text, embedding inputs and Prepare rendering.
Search uses `metadata` only to check eligibility. It does not contribute directly to relevance scores.

## 2. Changes to existing APIs

This proposal extends the existing Experience APIs for creation, revision, reading and search.
HTTP methods and paths stay the same.

| Operation | Current behavior | Proposed change |
| --- | --- | --- |
| Create | The application submits the family and content to create revision 1. | Alongside `content`, the request accepts optional `metadata`. The creation receipt stays unchanged. |
| Revise | The application submits the full content and identifies the revision it edited. After validation, the server saves and returns a new revision. | Alongside `content`, the request accepts optional `metadata`. The response includes the new revision's `metadata`. |
| Read | Current revision details, specific revision details and history pages omit application-defined `metadata`. | Each record returns the corresponding revision's `metadata` at the top level. `POST /v1/experience/get` also returns this field. Ordinary Artifact lists stay unchanged. |
| Search | Experience accepts only empty `filters`. | Applications can specify equality conditions in `filters.metadata`. With or without filters, each hit returns the revision's full `metadata` at the top level, including keys the query did not filter on. |

When a revision has no `metadata`, revision, read and search responses omit the field.

### How creation and revision handle `metadata`

| Request `metadata` | Create | Ordinary edit |
| --- | --- | --- |
| Omitted | Leave unset | Keep the current revision's value |
| Empty object `{}` | Leave unset | Clear all keys |
| Nonempty object | Save the supplied key-value pairs | Replace the entire map, dropping any keys the request omitted |

Changing only `metadata` still requires the full content. A successful edit creates a new revision with the same
content digest (`content_digest`). Rollback restores both content and `metadata` from the specified historical revision,
as described in section 3.

### Write validation

Edits follow the existing [Artifact revision checks](../docs/workflows/artifacts.md). The application sends back
the exact revision identifier it received when reading the Experience. The server returns HTTP 428 if the identifier
is missing and HTTP 412 if it does not match the current revision. In either case, the server leaves the Experience unchanged.

When creating or revising an Experience or its Candidate, the server rejects `metadata` that violates the
[Portable Archive](../docs/operate/portable-archive.md) rules. For example, `{"workspace":"/srv/backend"}` would
prevent export of the entire Scope. The server rejects such writes with HTTP 422 without saving the version or
echoing values from `metadata`. Search skips this archive check.

## 3. Approval, restoration and publication

### Submitting and reviewing Candidates

These changes apply only to Experience content proposals. Tag proposals keep their existing behavior. When submitting
a proposal or revising a Candidate, a nonempty `metadata` object replaces the entire map and `{}` clears all keys.
The table describes what happens when the field is omitted.

| Operation | Change to the existing API | When `metadata` is omitted |
| --- | --- | --- |
| Submit a proposal | `POST /v1/experience/propose` accepts optional `metadata` alongside `proposal`. | Leave it unset for a new Experience. For an edit, inherit it from the specified target revision. |
| Revise a Candidate | `POST /v1/candidates/revise` accepts optional `metadata` alongside `proposal`. | Keep the preceding Candidate version's value. If it was cleared, it stays cleared. |

For automatically generated proposals, the model generates only the content. The same rules apply as when a proposal
omits `metadata`.

Reviewers inspect the Candidate through the existing `POST /v1/candidates/get` endpoint. The response includes the
full `metadata` to be published alongside `proposal` and omits the field when unset. If the target revision has
`metadata` and the Candidate has none, approval clears the field.

On approval, the server checks the Candidate and target versions and publishes the reviewed values.
Conflict or rejection leaves the current Experience unchanged.

### Rollback, merge and cross-Scope publication

Rollback currently requires the historical content to differ from the current content. This proposal also allows
Experience rollback when only `metadata` differs. The server still rejects a redundant rollback when both content
and `metadata` match the current revision.

Rollback keeps `restored_from_revision` and `reason` on the existing revision endpoint. It restores content and
`metadata` from the specified historical revision. Omitting `metadata` restores the historical value.
Any explicit value must match it.

The existing `POST /v1/scopes/{scope_id}/artifacts/experience/merges` endpoint now accepts optional `metadata` alongside
`content`. The merge result uses the supplied value and leaves it unset if omitted. Under [RFC 1859](1859_artifact_merge.md),
restore and undo merge take each restored Experience's content and `metadata` from the same revision.

On cross-Scope publication, the target starts with `metadata` unset to avoid carrying the source environment's
conditions into the target Scope.

## 4. Scalars and matching

Every condition in `filters.metadata` must match. An Experience's `metadata` must contain each specified key
with the same type and value. A nonempty filter excludes Experiences with a missing key or unset `metadata`.
Omitting `filters` or setting either `filters` or `filters.metadata` to `{}` leaves the search unfiltered.

| Item | Rule |
| --- | --- |
| Key | Full match against `[A-Za-z_][A-Za-z0-9_]{0,63}`, case-sensitive. Duplicate keys are invalid. |
| String | At most 512 UTF-8 bytes. The empty string is valid. Byte equality preserves case, trailing spaces and Unicode composition. |
| Number | Finite IEEE 754 binary64, absolute value at most `2^53 − 1`. `1` equals `1.0` and `-0` equals `0`. |
| Boolean | `true`, `1` and `"true"` are distinct. |
| Size | Up to 32 keys per revision and 16 conditions per query. Each of `metadata` and `filters.metadata` is limited to 8 KiB after [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) encoding. |

`filters.metadata` accepts any key that follows these rules. Even if no Experience has ever used `gripper_type`,
`{"filters":{"metadata":{"gripper_type":"two_finger"}}}` is a valid filter. Experiences without that key do not match.
Sending `{"filters":{"gripper_type":"two_finger"}}` returns HTTP 422 because `filters` has no such field.

Values in `metadata` must be scalars for both writes and filters. Explicit `null`, arrays, nested objects, operators
and other violations of these rules return HTTP 422, even for an empty Scope.
Search still requires query text. Numeric ranges and set membership in
[#3341](https://github.com/oceanbase/powercontext/issues/3341) are outside this proposal.

## 5. How search uses `metadata`

Under [RFC 1858](1858-artifact-search.md), Experience defines its own filters. Each search channel applies every
condition in `filters.metadata` before selecting candidates. Excluded records consume neither candidate slots nor ranks.

### Columns required for filtering

`pc_artifacts.metadata` stores the original value for each revision and still allows `NULL`.
Under [RFC 1803](1803-artifact-search-projections.md), OceanBase cannot join business tables during candidate
selection. For full-text search, the existing `pc_artifact_heads` table gains an `experience_metadata_terms` column
that stores equality terms derived from the current revision's `metadata`. When vector search becomes available,
the `pc_experience_embeddings` table proposed in #3292 gains the same column. Each channel can filter directly
on these terms without a separate table.

| Search channel | Table | Change |
| --- | --- | --- |
| Full text | Existing `pc_artifact_heads` | Add a column for the current Experience revision's terms. Other Artifact families use an empty list. |
| Problem and solution vectors | `pc_experience_embeddings` in [vector search proposal #3292](https://github.com/oceanbase/powercontext/pull/3292) | Add the same column when vector search becomes available. The problem and solution rows store identical terms. |

Each key-value pair produces one term. Comparisons follow the type and value rules in section 4. For example,
`stacked: true` matches only the boolean `true`. The `experience_metadata_terms` column uses `NOT NULL` so there is
just one way to represent the absence of terms. When `metadata` is unset or cleared, the column stores an empty list `[]`
and API responses omit the field. These Experiences match no nonempty filter but remain eligible for unfiltered searches.

On upgrade, populate the new columns from the corresponding current revision. Publishing a revision updates content
and terms for every affected channel in one transaction, even when only `metadata` changes. Rebuilding search data
regenerates the terms from the corresponding revision without creating a new one.

### Filtering by search mode

Only active current Experience revisions in the authorized Scope qualify for ranking. Text search can ship independently.
Vector and hybrid search follow the same rules when available. An explicit request for an unsupported combination
returns an error.

- `text` selects full-text candidates only from Experiences that match every condition.
- `vector` selects candidates separately in the problem and solution vector channels.
- `hybrid` applies the same conditions to the text, problem and solution channels. Each channel ranks eligible
  records consecutively starting at 1 before the ranks are fused.

In both `vector` and `hybrid`, both vector channels follow the vector search proposal's readiness checks and use only
vectors matching the active embedding profile. Filtering a fixed set of neighbors can miss the closest eligible Experience.
With a nonempty filter, each vector channel must therefore return the same neighbors as exact search over eligible
records, breaking distance ties by ascending Artifact ID.

Each mode retains its relevance thresholds, `min_score` and final `limit`. Unfiltered searches preserve existing hits,
order and scores. Once ranking is complete, fetch the content and full `metadata` in a separate batch using each
hit's Artifact ID and revision number. Ranking and retrieval must reflect the same point in time.
Missing revisions or inconsistent data must cause an error. Never silently drop a hit or substitute a different revision.

## 6. Compatibility and acceptance

- Existing Experiences with no `metadata` keep the field unset. Clients that submit only content retain the current
  revision's `metadata`. OpenAPI, Python and Desktop support the new fields together. Upgrade strict response decoders
  before enabling writes to `metadata`.
- Each revision is authoritative for its `metadata`. Content and filter results change together on publication.
  Rebuilding an index or restoring an archive preserves each revision's `metadata` and whether it matches a given
  filter. Rankings and scores may change if the target uses a different embedding model.
  If an older archive lacks `metadata`, restoration leaves the field unset. Restoring an identical revision is
  idempotent. Different `metadata` on the same revision must cause a conflict.
- On invalid `metadata` during upgrade or import, identify the affected revision and stop the operation.
- During upgrade or restoration, Candidates created before `metadata` was introduced follow the rules for proposals
  that omit the field in section 3. Explicitly cleared `metadata` stays cleared, with no inheritance from the target.
- SQLite, OceanBase and embedded seekDB must follow the same comparison and search rules. The following cases define
  acceptance.

| Scenario | Expected result |
| --- | --- |
| All 33 Experiences pass each channel's relevance threshold. Before filtering, each channel ranks 32 staging records ahead of the same production record. Filter for production with `limit=1`. | Each available channel ranks the production record first. Hybrid search returns it. |
| An existing Experience has no `metadata` after an upgrade or search rebuild. | Every channel stores `[]` in its search column. The Experience remains eligible for unfiltered search and matches no nonempty filter. |
| Write and query `true`, `1`, `1.0` and `"true"` separately for the same key. | On all three databases, `1` and `1.0` match each other. The boolean `true`, the number `1` and the string `"true"` are distinct. |
| The target has `metadata`. Submit a proposal with `{}`, omit the field on the next Candidate edit, then approve. | The reviewer can see that approval will clear `metadata`. The new revision omits the field and the original revision retains its value. |
| Two revisions of an Experience have different `metadata`. Read the revision history page and ordinary Artifact list, then search without filters. | Each history item returns its revision's `metadata`. The ordinary Artifact list omits the field. A search hit for this Experience includes the current revision's full `metadata`. |
| With identical content, change production to staging and roll back to the first revision. | All three revisions share a content digest. The server rejects edits based on older revisions. Search matches only the current revision. Historical reads preserve each revision's `metadata`. |
| Concurrent revisions, stale approval or failed publication. | Readers never see one revision's content with another revision's `metadata`. A stale approval or failed publication leaves the current revision and its filter results unchanged. |
| A direct write or Candidate submission includes `metadata` that would prevent export. | The write fails. Existing revisions remain exportable. |

# Drawbacks

Changing even one value in `metadata` creates a revision. Maintaining filter information across channels adds storage
and write costs. Finding the nearest eligible neighbors may increase latency in large Scopes.

# Rationale and alternatives

Reusing `pc_artifacts.metadata` preserves existing revision identities, historical reads and archive conflict rules.
A separate table would isolate application `metadata` further but require additional work to keep revision links and
archives consistent. Adding `metadata` to content would change the content digest. Mutable tags cannot reproduce the
`metadata` that applied to each revision.

Only Experience currently needs these scalar equality rules. A shared interface based on one Family's requirements
could constrain other Families' choices of scalar types and comparison rules. Experience therefore defines consistent
validation and comparison rules for writes and queries and decides how conditions combine. When a second Family
needs the same behavior, consider moving shared scalar types and equality checks into Artifact Core.

# Prior art

[RFC 1467](1467_artifact_tags.md) allows filtering Artifacts by tag. Tags can change independently, and the system
keeps no per-revision tag history. In the bowl example, after the gripper type is corrected, revision 1 must still
show `two_finger` and revision 2 must show `three_finger`. Storing `metadata` with each revision preserves both values.

[Mem0 Platform](https://docs.mem0.ai/platform/features/v2-memory-filters) accepts `filters` with key-value pairs
under `metadata` to select memories.
[LangGraph Store](https://docs.langchain.com/oss/python/concepts/memory) stores long-term memories as JSON documents.
It uses `filter` to match document fields. With semantic search enabled, `query` can rank matches by semantic similarity.
This proposal also separates the question from the conditions. The agent uses `query` to ask “how to keep the bowl
rim from slipping” and `filters.metadata` to specify the gripper type, whether the bowls were stacked and the final
outcome of the task.

[Pinecone](https://docs.pinecone.io/guides/search/filter-by-metadata) supports equality on string, numeric and
boolean values in `metadata`, as well as numeric ranges and set membership. In both the bowl and troubleshooting examples,
the application already knows the values to match. This proposal supports only scalar equality and requires every
condition to match.

[Milvus standard filtering](https://milvus.io/docs/filtered-search.md) narrows the search to records that meet
the scalar conditions before running approximate nearest-neighbor search. This proposal applies the same ordering to every
text and vector search channel. In the bowl example with `limit=1`, even the closest match cannot take the single
result slot if it describes a bowl sitting alone, because it fails the `stacked: true` condition.

# Unresolved questions

- How does filtering affect search latency across Scope sizes and filter match rates?
- How does write cost vary with the size of `metadata` and the number of search channels updated on each write?

# Future possibilities

Other Families can decide independently whether to support scalar filtering on `metadata` as their use cases warrant.
