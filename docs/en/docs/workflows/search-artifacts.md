---
title: Search Artifacts
description: Search supported Artifact families within a Scope and interpret retrieval scores.
---

# Search Artifacts

Use the unified search route to find relevant current Artifact heads in one Scope. Each result contains the exact
`family`, `artifact_id`, and `revision`, complete family-specific `content`, and `lineage`. Search does not enumerate
every Artifact or search across Scopes. Use [Manage Artifacts](artifacts.md) for lists and exact historical reads;
use [Prepare context text](prepare-context-text.md) when an Agent needs bounded context instead of complete content.

## Send a search request

The caller needs `scope.read` access. Put the Scope and Family in the path, and the search controls in the body.
Identity, access, and audit context come from server authentication and cannot be supplied in the request body:

```http
POST /v1/scopes/project-a/artifacts/experience/search
Content-Type: application/json

{
  "query": "release rollback",
  "limit": 5,
  "include_scores": true
}
```

Use the Server URL and credentials from your trusted environment. Include `Authorization: Bearer <token>` when
Access is enabled. The response is `{"results": [...]}`; an empty `results` array is a successful search with no
admitted result. Results retain their actual content fields and exact revision lineage.

## Family support

The built-in deployment currently exposes these capabilities through this route:

| Family | Unified search | Modes and default | Searchable content |
| --- | --- | --- | --- |
| `experience` | Supported | `text` by default; `vector` and `hybrid` on SQLite, OceanBase, and seekDB with configured Embedding | Approved, active Experience heads |
| `skill` | Supported | `text`; omitted mode selects text | Approved, active managed Skill heads; external Skill catalogs are excluded |
| `topic-memory` | Supported | `text`, `vector`, `hybrid`; default is hybrid with configured Embedding, otherwise text | Current Topic Memory heads, including title/summary and detail channels |
| `atomic-memory` | Supported | `text`, `vector`, `hybrid`; default is text | Active independent Atomic Memory heads in the readable Scope |
| `memory` | Removed; this route returns `404` | Legacy collections are no longer a registered Artifact Family | See [Use Atomic Memory](atomic-memory.md#legacy-memory-api-compatibility) |
| `profile` | Unsupported | No relevance search through this route | See [Use Profiles](use-profiles.md) |
| `handoff` | Unsupported | No relevance search through this route | See [Memory and Handoff](memory-and-handoff.md) |
| `prompt` | Unsupported | No relevance search through this route | See [Manage Prompts](manage-prompts.md) |

Sources are evidence and Tags are metadata; neither is an Artifact Family for this route. The deployment must have
the selected Family's retrieval index enabled. Experience, Topic and Atomic vector and hybrid modes also require a compatible configured
Embedding model and index Profile. See [Configure vector search](configure-vector-search.md) for deployment settings.

## Common controls and limits

| Field | Type and default | Supported behavior |
| --- | --- | --- |
| `query` | Required non-empty string | Surrounding whitespace is trimmed. Experience, Topic, and Atomic allow at most 8192 characters; Skill allows 2000. |
| `limit` | Integer, default `10` | Experience and Skill: `1`–`200`; Topic: `1`–`20`; Atomic: `1`–`100`. This is a maximum, not a promise to fill the result. |
| `mode` | Optional string | Select one of the Family's supported modes, or omit it to use its default. |
| `filters` | Object, default `{}` | Atomic supports `kind`, `tags`, and `tag_match`; Experience, Skill, and Topic support only `{}`. |
| `admission` | Optional object | Controls whether a retrieved candidate may contribute; fields are described below. |
| `min_score` | Optional finite number in `[0, 1]` | Keeps only results whose normalized retrieval score is at least this value. Omitted means no score threshold. |
| `include_scores` | Boolean, default `false` | Adds retrieval and available channel scores to each result. |
| `fusion` | Optional object | Experience, Topic, and Atomic expose `rrf`; see [Fusion algorithms and parameters](search-fusion.md). |

Omit optional fields to use their defaults. Explicit `null`, unknown fields, numeric strings, and booleans in numeric
fields are rejected. `limit` must be an integer; `include_scores` must be a JSON boolean. Request `rerank` and the
`weighted_score` fusion method are unsupported. Skill rejects `fusion` entirely.

Thresholds are applied after admission and score calculation, before the final limit. The search does not add lower
scoring candidates to fill a result after `min_score` removes hits. Enabling scores changes only response metadata;
it does not change candidate admission, identities, ordering, or thresholds.

## Shared word analysis

Chinese text is segmented into words; Latin words and identifiers remain whole. Unquoted queries omit common English
and Chinese stopwords while retaining negations. Quote a stopword to search for it; quotations do not request phrase matching.

Record formats remain v1. Before upgrading, stop existing Server and Worker processes. The first startup after a
document analyzer upgrade updates searchable text without changing record content, history or vectors.
This startup can take longer as stored data grows.

## Experience and Skill text search

Both Families search one `text` channel. Their admission fields are:

| Field | Default | Range |
| --- | --- | --- |
| `admission.lexical_coverage` | `0.25` | Finite number in `[0, 1]` |
| `admission.lexical_min_matched_terms` | `2` | Integer at least `1` |

Let `n` be the number of distinct analyzed query terms. A query with at most two terms requires one matching term.
Longer queries require at least `max(lexical_min_matched_terms, ceil(lexical_coverage × n))` matching terms. This admission
check precedes scoring and truncation. Unapproved or inactive heads cannot enter the result.

By default, Skill and Experience text search score each hit as `relevance / (1 + relevance)`. Here `relevance` is
the negated SQLite BM25 score or the native MATCH score on OceanBase and seekDB. Scores fall in `[0, 1]`, but the
scales differ across backends. Choose `min_score` using examples from your deployment.

For Experience, explicitly setting `fusion.method` to `rrf` in `text` mode scores hits by their position in the
text ranking. The first hit scores `1`. In this case `min_score` applies to the [normalized RRF score](search-fusion.md).

## Experience vector and hybrid search

Pass `"mode": "vector"` or `"mode": "hybrid"` to the Experience search endpoint with a unit-normalized
[Embedding model](configure-vector-search.md) configured on SQLite, OceanBase, or seekDB. The `text` channel uses
SQLite FTS5 or native FULLTEXT with the lexical admission rules above. Both vector channels use exact sqlite-vec
L2 search on SQLite and approximate VECTOR/HNSW search on OceanBase and seekDB.

Vector mode ranks problems (`trigger_vector`) and solutions (`resolution_vector`) separately using one query vector.
Each channel admits matches with cosine similarity at least `admission.min_semantic_similarity` (default `0.3`,
range `[-1, 1]`). Hybrid mode adds `text`. A match in any positive-weight channel can qualify. Matching multiple
channels adds their [RRF contributions](search-fusion.md) to one result.

In `vector` and `hybrid` modes, each channel contributes up to `min(100, max(32, 4 × limit))` candidates to fusion.
Even with `limit=200`, a single matching channel can return at most 100 results. If channels match different
Experiences, the combined results can exceed 100 after deduplication.

By default, vector mode weights both rankings equally. Hybrid mode assigns `recall_fts_weight` to text and half
of `recall_vector_weight` to each vector ranking. To rank only by the problem, set the solution weight to zero.

```json
{
  "query": "database connection pool exhausted",
  "mode": "vector",
  "fusion": {"method": "rrf", "params": {"weights": {"resolution_vector": 0}}}
}
```

Explicit `fusion` replaces deployment weights. Unspecified weights default to `1` and `rank_constant` defaults to `60`.
Zero-weight channels still run and can appear in `scores.channels` when another channel selects the result.
Only enabled channels can have weights, and their total must be positive. `min_score` applies to the normalized
retrieval score. Explicit vector and hybrid requests surface embedding or storage failures.

Each active Experience stores two vectors in `pc_experience_embeddings`. Each row records the revision, input hash
and a model profile fingerprint that includes the version of the input rules.

- `trigger` represents the problem. It combines `failure.signature.recall_cue`, `failure.signature.symptom`
  and `situation` in order, skipping absent fields.
- `resolution` represents the solution. It combines `lesson`, `action` and `outcome` in order.

During writes, online backfill and archive restore, PC splits an Experience input that exceeds the configured
per-text or per-batch token limit before sending it. If the provider reports a context overflow, PC retries
smaller batches first. It splits a text only if the provider also rejects it on its own.
PC prefers paragraph breaks, then line breaks, then sentence endings. Within each group it chooses the split
that best balances estimated token counts. If no such boundary exists, it splits at the character midpoint.
PC weights each piece by its estimated token count and L2-normalizes the weighted average. Each Experience
still stores two vectors. Splitting can add model calls and reduce the influence of details in a short passage.

Prepare uses the same ranking rules as hybrid search without a `fusion` override. Text, problem and solution
rank independently with a default weight ratio of `2:1:1`. Both vector channels share one query vector.
When both match, both contribute to the score of a single result. Prepare uses deployment weights and
does not accept per-request `fusion` overrides.

Approval, direct writes, publication, merges and restores generate vectors before committing
the current revision, full-text index and vectors in one transaction. When an Experience becomes inactive, the same
transaction removes both vectors. SQLite triggers keep the helper index in sync. OceanBase and seekDB select nearest
neighbors from the vector table alone. Search then loads the selected revisions in a batch. Restarts reuse saved vectors.

### Vector readiness and online backfill

For an existing managed database, stop writers and prepare storage with `db-migrate`. On restart, one Server
[backfills historical vectors online](../operate/vector-backfill.md) while text search and writes remain available.
Check `vector_backfill.experience.status` in `GET /v1/capabilities?include_vector_backfill=true`.
While the status is `running`, `verifying` or
`failed`, explicit vector and hybrid searches return HTTP 503 (`vector_not_ready`). Prepare uses text without
requesting a query vector for Experience. Once the database reaches `ready`, Prepare switches to hybrid automatically.
Prepare falls back to text if the shared wait budget expires, the model is temporarily unavailable, or the query
exceeds a local or provider embedding limit. For an overlong query, the receipt reports `inference_unavailable`.
Explicit `vector` and `hybrid` searches return the error. Search defaults to text regardless of readiness.

Managed databases reject invalid channels, incompatible profiles and schema mismatches. Both final backfill verification
and subsequent managed database checks reject vectors that have no matching active revision. SQLite also checks vector
byte lengths and helper contents. If backfill fails, check `last_error_code`, resolve the cause and restart the Server
to resume from the last committed batch.

Unmanaged databases have no online backfill worker. With embeddings enabled, the runtime checks Atomic Memory and
Experience across the database at startup. Each active Experience must have both vectors for its current revision
and embedding profile. A missing or incompatible vector in any Scope, or a vector for an inactive revision,
blocks startup with `ArtifactSearchUnavailable`.

An existing text-only database can still open with its original configuration. An older database may lack Experience
vectors even if embeddings were already enabled. In that case, the upgraded CLI fails its startup check before export
can begin. To generate vectors for either type of database, follow these steps.

1. Use **the source version's CLI and original configuration** to run `powercontext archive export` for the Scopes
   you need. Skip this step if you already have a suitable archive.
2. Use **the upgraded CLI** to run `powercontext archive restore` on a **new database** with embeddings enabled.
   Restore automatically generates the Experience vectors.

See [Portable archives](../operate/portable-archive.md).

With embeddings configured, writes and archive restores synchronously generate document vectors before publishing
their results. This adds model calls and latency. Document embedding usage is attributed to `experience_indexing`
and query embedding usage to `experience_recall`.

## Topic Memory controls

Topic has four named channels:

| Public mode | Enabled channels |
| --- | --- |
| `text` | `topic_fts`, `detail_fts` |
| `vector` | `topic_vector`, `detail_vector` |
| `hybrid` | All four channels |

Text searches title/summary and detail separately. Vector searches use the deployment's Embedding Profile. Text and
hybrid queries allow at most 64 distinct analyzed terms; vector-only queries use the 8192-character limit.

Topic supports the two lexical admission fields above and `admission.min_semantic_similarity`, a finite number in
`[-1, 1]` with default `0.3`. Each lexical channel applies the matching-term rule independently. Each vector channel
requires `clip(1 - distance² / 2, -1, 1) >= min_semantic_similarity`, using the normalized vectors' L2 distance. A failure
in one channel removes that channel's contribution, while another admitted channel may still retain the topic.

Topic combines admitted rankings with RRF. Omitted `fusion` uses `rrf`, rank constant `60`, and weight `1` per enabled
channel. The normalized RRF score is described in [Fusion algorithms and parameters](search-fusion.md).

```http
POST /v1/scopes/project-a/artifacts/topic-memory/search
Content-Type: application/json

{
  "query": "release rollback",
  "mode": "hybrid",
  "limit": 5,
  "admission": {"lexical_coverage": 0.5},
  "fusion": {
    "method": "rrf",
    "params": {
      "rank_constant": 60,
      "weights": {"topic_fts": 2, "detail_vector": 0.5}
    }
  },
  "include_scores": true
}
```

Parameter combinations are validated even when the Scope contains no topics:

- `text` rejects an explicitly supplied semantic admission field and any vector weight key, including weight `0`.
- `vector` rejects explicitly supplied lexical admission fields and any FTS weight key, including weight `0`.
- A weight key must name an enabled channel. Unknown channels and an enabled set with total weight `0` are rejected.
- Explicit `vector` or `hybrid`, an explicit semantic threshold, or any vector weight key requires vector capability.
  An explicitly supplied value equal to its default still carries this requirement.

With omitted mode, Topic uses hybrid when Embedding is configured and text otherwise. If the default hybrid request
has no explicit vector requirement, a temporarily unavailable or timed-out Embedding call, or a query that is too long
for the Embedding model, may fall back to text, provided the FTS channels have positive total weight. Explicit
vector/hybrid requests and explicit vector requirements never fall back. If both FTS weights are `0`, an Embedding
failure remains a service failure. Invalid vectors, incompatible Profiles, and storage failures do not trigger text
fallback.

## Atomic Memory controls

Atomic search requires `scope.read`. Sharing an individual Artifact permits exact reads and history access,
but does not grant Scope search. The retired `memory` Family is not a search fallback.

Atomic searches active current heads through `text`, `vector`, or `hybrid`. Omitted mode always selects text, including
deployments with Embedding. Vector and hybrid require a matching enabled index Profile and configured Embedding model;
these requests do not fall back to text. Capability and parameter checks run before an empty Scope can return no results.

Atomic uses channel names `text` and `vector`. It applies the lexical admission rule above to text and the same
L2-derived semantic rule as Topic to vectors. The admission defaults are lexical coverage `0.25`, minimum matched
terms `2`, and semantic similarity `0.3`. Explicit semantic admission is invalid in text mode; explicit lexical
admission is invalid in vector mode. Weight keys must belong to enabled channels, even when their weight is `0`.

Scope read is authorized before retrieval. Atomic filters and active-state eligibility apply before candidate
ranking and truncation:

| Field | Accepted values |
| --- | --- |
| `filters.kind` | Nonblank application-defined kind, at most 128 characters |
| `filters.tags` | One to 16 tag labels, each 1–64 characters, with no surrounding whitespace or control characters; duplicates after tag normalization are rejected |
| `filters.tag_match` | `all` or `any`; defaults to `all` when tags are supplied and requires `tags` when explicit |

Tags use the existing NFC and case-folded matching rules. Migrated entry tags belong to the Atomic Artifact target;
search them with `filters.tags`. See [Manage Artifact tags](manage-artifact-tags.md).

```http
POST /v1/scopes/project-a/artifacts/atomic-memory/search
Content-Type: application/json

{
  "query": "release rollback",
  "mode": "hybrid",
  "limit": 10,
  "filters": {"kind": "decision", "tags": ["release"], "tag_match": "all"},
  "fusion": {"method": "rrf", "params": {"rank_constant": 60, "weights": {"text": 2}}},
  "include_scores": true
}
```

Atomic uses normalized RRF even in a single-channel mode. `min_score` filters the fused retrieval score before
deployment-configured reranking and final selection. A configured reranker remains active and can change result order;
it does not rewrite retrieval or raw channel scores. The request cannot enable, disable, or configure reranking.
Results contain full immutable Artifact content and lineage. Read current lifecycle and state version through the
[Atomic Memory interfaces](atomic-memory.md#current-state-and-forgetting).

## Read the scores

With `include_scores: true`, each result includes a `scores` object. This example shows only that field:

```json
{
  "scores": {
    "retrieval": 0.5,
    "channels": {
      "topic_fts": {
        "raw": -0.000004,
        "metric": "sqlite_bm25",
        "higher_is_better": false
      }
    }
  }
}
```

`retrieval` is the normalized score in `[0, 1]` used for `min_score` and ranking before any configured Atomic reranking.
`channels` contains the actual raw
scores of channels that admitted this result:

| Metric | Meaning | Better direction |
| --- | --- | --- |
| `sqlite_bm25` | Signed SQLite FTS BM25 score | Lower; matching scores are negative |
| `oceanbase_match` | OceanBase MATCH relevance | Higher |
| `l2_distance` | Experience, Topic, or Atomic vector L2 distance | Lower |

Skill uses `text`. Experience uses `text`, `trigger_vector` and `resolution_vector` according to the mode.
Atomic uses `text` and/or `vector`. Topic uses the four names above. Missing channels
are omitted, with no fabricated zero. An admitted zero-weight channel can still appear in metadata when another
channel selects the same Artifact. Topic detail raw scores belong to the representative detail chunk selected by that channel.

Raw values are backend and query dependent; they are not a universal similarity scale across queries or backends.
Channel raw values describe FTS relevance or vector distance. Scores belong to this search
response and do not alter persisted Artifact content or lineage. With `include_scores: false`, `scores` is omitted.

## Failures and existing interfaces

An unknown Family returns `404`. A known Family without unified search, an unavailable configured search capability,
or an unsupported parameter returns `422`. Invalid requests report the parameter path; changing the limit or using
an empty Scope does not bypass validation. Explicit vector or hybrid search returns HTTP `503` with
`vector_not_ready` while historical vectors are pending verification or backfill has failed. A timeout or unavailable
model also returns `503` when fallback is disabled. Storage and implementation errors surface as failures.

Unified search preserves the dedicated Atomic and Topic search behavior, Skill Library search, and existing
SDK/internal Experience recall. Legacy Memory collections are removed from public Artifact storage by the offline
migration. The retained `POST /v1/memory/search` route translates requests into Atomic Memory calls and returns Atomic
records; it does not search old collections. The retained routes and rejected operations are described in
[Atomic Memory compatibility](atomic-memory.md#legacy-memory-api-compatibility). In particular,
`POST /v1/topic-memory/search` still chooses the deployment
default and returns summary hits with its legacy score scale of `0`–`100`; it does not expose these advanced controls.
The unified Topic route returns complete Artifact content and uses retrieval scores in `[0, 1]`. See
[Use Topic Memory](topic-memory.md) for the dedicated summary search and exact detail-read workflow.
