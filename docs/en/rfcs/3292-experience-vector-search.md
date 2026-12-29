---
title: "RFC 3292: Experience vector and hybrid search"
description: "Add vector and hybrid search to Experience. Users can search for similar problems or solutions and include full-text matches in the ranking."
---

- Proposal Name: `experience_vector_search`
- Start Date: 2026-12-07
- RFC PR: [oceanbase/powercontext#3292](https://github.com/oceanbase/powercontext/pull/3292)

# Summary

This RFC proposes adding vector and hybrid search to Experience so users can find relevant records even when
their queries use different terms. Users may remember only the problem or only the solution, so each Experience
stores separate vectors for the two.
Direct search (Search) and context preparation (Prepare) each use one query vector to match the problem and solution
separately. Both matches can contribute to the score.

For backward compatibility, Search still uses text alone when callers omit `mode`. Once vectors are ready,
Prepare automatically uses hybrid retrieval with the same three rankings as Search in `hybrid` mode.
A managed Server follows
[RFC 3196](https://github.com/oceanbase/powercontext/pull/3196) to fill gaps in existing records in the background.
Users can still search by text and write new Experiences during backfill.

# Motivation

Suppose an Experience records that a bulk import exhausted a connection pool and that limiting concurrent jobs solved it.
Someone might search for “requests stuck waiting for the database” or “how to run tasks in batches.” Both queries could
benefit from this record even if they share few terms with it.

Encoding the problem and solution separately lets either part match. Full-text search still finds exact terms such as
error codes. Whether two vectors find more relevant results than one vector for the whole record needs evaluation on
both kinds of query.

An upgrade must also handle existing records. Waiting for all historical vectors before startup ties downtime to data
volume and model throughput. Resuming text search and normal writes first moves that computation outside the downtime window.

# Guide-level explanation

## Finding an Experience

A Scope limits which records a search can see. This request looks for the connection pool problem in one Scope and
returns at most five Experiences.

```http
POST /v1/scopes/{scope_id}/artifacts/experience/search
Content-Type: application/json

{"query": "requests stuck waiting for the database", "mode": "hybrid", "limit": 5}
```

Search considers only the current approved, `active` version of each Experience in that Scope. With access control
enabled, callers need `scope.read`. Omitting `mode` is equivalent to selecting `text`, even when vectors are ready.
This preserves the ranking rules and meaning of `min_score` for existing callers and avoids new query embedding calls.
To use vectors, explicitly select `vector` or `hybrid`. The `vector` mode searches problems (`trigger_vector`) and
solutions (`resolution_vector`) separately. The `hybrid` mode adds the text ranking.

If all you know is the symptom, you can rank by the problem alone. This Search request gives the solution zero
weight, so only the problem contributes to the score even when both match.

```json
{
  "query": "requests stuck waiting for the database",
  "mode": "vector",
  "fusion": {"method": "rrf", "params": {"weights": {"resolution_vector": 0}}}
}
```

Prepare uses deployment-level fusion weights for both Experience and Topic Memory.

## When vector retrieval is available

On a managed Server, call `GET /v1/capabilities?include_vector_backfill=true` and check `vector_backfill.experience.status` in the response.
All Scopes in a database share this status. If Scope A is complete but Scope B still lacks one vector, Prepare uses
text for both until verification succeeds. Both then switch to hybrid recall automatically. Queries stay within
the authorized Scope. Other Artifact families have their own readiness states.

| Experience status | Explicit `vector` or `hybrid` request | Experience recall in Prepare |
| --- | --- | --- |
| `absent`, no embedding model configured | HTTP 422, `artifact_search_not_supported` | Text |
| `running`, `verifying` or `failed` | HTTP 503, `vector_not_ready` | Text |
| `ready`, verification passed | Requested mode | Automatic hybrid |

Vector retrieval requires a matching model and index configuration and unit-length vectors. Explicit requests surface errors.

Until Experience vectors are ready, Prepare uses only text for Experience and skips query embedding for it.
Once they are ready, searches within the same Prepare call can share a query vector.
For example, suppose Atomic Memory has already embedded “requests stuck waiting for the database”.
If Experience uses the same embedding profile, it uses that vector to search both problems and solutions
without calling the model again.

When Prepare needs to generate a query vector, it falls back to text if the model is temporarily unavailable,
the call times out or the shared wait budget runs out. Invalid model output and storage failures still surface as errors.

# Reference-level explanation

## From one Experience to two vectors

An embedding model converts a piece of text into a vector. For each Experience, the model processes the two inputs
below separately. Join the fields of each input in order with newlines, skipping absent optional fields.

| Vector | Question it answers | Input fields in order |
| --- | --- | --- |
| `trigger` | What happened? | `failure.signature.recall_cue`, `failure.signature.symptom`, `situation` |
| `resolution` | What worked and with what outcome? | `lesson`, `action`, `outcome` |

Without a failure record (`failure`), `trigger` uses only `situation`. Both vectors are still generated. They share an
embedding configuration (`EmbeddingProfile`) that specifies the model, dimension, distance metric, and normalization.
The identifier `experience.vector.trigger-resolution.v1` versions the field selection and order so the system can tell
whether it can reuse stored vectors.

## How Search and Prepare use the two vectors

Search and Prepare use one query vector to search problems and solutions separately. Hybrid retrieval adds the text
ranking. For example, in `vector` mode with rankings `[A, C]` and `[B, C]`, C ranks second in both and wins under
the default equal weights. Taking only the top match from each channel for `limit=1` would discard C before fusion.

- **Search** takes up to `min(100, max(32, 4 × limit))` candidates per channel in `vector` and `hybrid` modes.
  With `limit=1`, each channel can contribute up to 32 candidates. With `limit=200`, a single matching channel
  can yield at most 100 results. If channels match different Experiences, the combined results can exceed 100.
- **Prepare** uses a candidate budget of 8 per Scope, giving each channel up to 32 candidates. It keeps up to 8
  after fusion in each Scope and up to 8 across Scopes, then includes at most 2 Experiences in context by default.

The text channel takes the highest-ranked candidates that pass lexical admission. Each vector channel retrieves
its nearest neighbors, then applies the similarity threshold. Only admitted candidates enter fusion. Each
`(artifact_id, revision)` appears once within a Scope.

## Similarity and final score

**Similarity determines eligibility for the vector ranking.** For unit vectors, cosine similarity is `1 - L2² / 2`,
clamped to `[-1, 1]`. For example, Euclidean distances (L2) of `0.4` to the problem and `1.2` to the solution give
similarities of `0.92` and `0.28`. Only the problem qualifies at the default threshold of `0.3`.
A similarity equal to the threshold also qualifies. Text search evaluates matching terms independently.

Search callers can set `admission.min_semantic_similarity` in the request. Prepare does not accept this parameter.
Its first round also defaults to `0.3`. If the recall sufficiency gate expands the search, each expansion uses
the deployment's threshold for that round. The defaults are `0.15` for the first expansion and `0.10` for the second.
In the example above, the solution's similarity of `0.28` would pass the first expansion's default threshold.

**How Search and Prepare score results.** Both follow [RFC 1858](1858-artifact-search.md). Experience supplies
each channel’s admitted ranking and weight. The Artifact framework selects and runs the fusion algorithm for both
paths. The current default is reciprocal rank fusion (RRF).
Search in `vector` mode weights both rankings equally by default. In both hybrid
Search and hybrid Prepare, text receives `recall_fts_weight` and the two vector rankings split `recall_vector_weight`
equally. The default ratio is `2:1:1`.

For an Experience `x`, `rank_c(x)` is its one-based rank in channel `c`, `w_c` is the channel weight, and `K` is
the rank constant (default `60`). The numerator counts only channels that matched `x`. The denominator is the score
for first place in every enabled channel, including channels that returned no matches.

```text
raw(x)   = Σ w_c / (K + rank_c(x))    over channels matching x
upper    = Σ w_c / (K + 1)            over all enabled channels
score(x) = raw(x) / upper
```

For example, in default hybrid retrieval, an Experience that matches only the problem channel and ranks first
scores `(1/61) / (4/61) = 0.25`. Ranking first in both vector channels with no text match scores `(2/61) / (4/61) = 0.5`.

Explicit `rrf` in Search replaces the deployment weights. Channels omitted from `fusion.params.weights` get weight `1`.
A match only in a zero-weight channel cannot enter the results. Search applies `min_score` to scores normalized
to `[0, 1]`, then returns up to `limit` results.

**How Prepare decides whether to search again.** The optional recall sufficiency gate uses the same rule for
Experience and Atomic Memory. It considers each Scope separately. If the first Experience in that Scope's ranking
has an admitted vector match with positive weight, the gate uses the cosine similarities of the admitted vector
matches in that Scope. Each Experience's `relevance` is the highest cosine similarity among admitted vector matches
with positive weight. Matching both channels can raise the RRF score, but the similarities never add up.
Text-only hits supply no semantic evidence.

## How vectors track changes to an Experience

The original record (Artifact) holds the content, versions, and evidence. The full-text index and vectors can be
regenerated from those records. We call this derived search data a **projection**. Each Experience has a current
version (head), identified by its `revision` number. Only active current versions participate in search.

The unique key in `pc_experience_embeddings` is `(scope_id, artifact_id, channel)`. The `channel` is either `trigger` or
`resolution`. Each row stores its revision, input text hash, vector, and a fingerprint derived from the model configuration
and input rule version. The fingerprint detects configuration changes. The table holds vectors only for active current
revisions. An edit replaces both rows. A merge removes the input Experiences' vectors in the same transaction.
Undoing the merge publishes vectors for the restored revisions.

| Database | How it finds nearby vectors |
| --- | --- |
| SQLite | Database triggers maintain the `pc_experience_vec` helper table. sqlite-vec performs exact L2 search. |
| OceanBase and embedded seekDB | Native `VECTOR` columns and HNSW indexes provide approximate L2 search. |

Following [RFC 1803](1803-artifact-search-projections.md), OceanBase and seekDB select nearest neighbors from the
vector table alone, filtering by Scope, channel, and model profile. Removing inactive vectors at write time keeps
them from displacing eligible candidates. After fusion, search loads the exact revisions of the selected results in a batch.

SQLite orders every vector ranking by ascending L2 distance, breaking all ties by ascending Experience ID,
including ties entirely within the candidate pool. Each channel requests one extra neighbor to detect a tie
across the cutoff. If the boundary distances tie, SQLite computes exact distances for all vectors in that
channel and Scope, applies the same ordering, then takes the top candidates.

With a model configured, approval, direct writes, cross-Scope publication, merges, and restores generate both vectors
before opening the publication transaction. If generation fails, the previous version remains in place. The transaction
rechecks the write conditions and commits the new version, current version pointer, full-text index, and both vectors
together. Any write failure rolls back the transaction. Search selects candidates and reads their exact revisions in
one database snapshot so a match on old vectors cannot return new content.

Portable archive restoration imports the original records first, then rebuilds search data using the target deployment's
model configuration. Only then can it mark the restored projections ready. Restoration cannot defer this work to startup
or skip its own checks by relying on later backfill.

Normal writes and archive restores batch inputs according to `inference.embedding_batch_size` and any configured
token limits. When the problem and solution texts fit in one batch, a single request can produce both vectors.
With a batch size of `1`, each request carries one text. For an oversized input, PowerContext embeds the pieces
separately and combines their vectors into one for that channel. Splitting and retries can increase the request count.

Usage is recorded by Scope under `experience_indexing` for document vectors and `experience_recall` for query vectors.
Reusing a query vector incurs no new call.

## Online backfill for existing Experiences

**Starting backfill.** When a managed database first enables embeddings or an upgrade adds Experience vectors to an
existing vector deployment, stop writers and run `db-migrate` to prepare tables, indexes and model configuration.
Migration makes no model calls. If no Experience backfill record exists, a single managed Server checks active current
revisions at startup. A complete, verified index is available immediately. Missing vectors trigger background work.
The service accepts requests without waiting for the model to process the backlog.

**Filling a gap.** The worker scans by Scope and Experience ID. It skips a pair when both vectors match the current
revision, inputs and model configuration. If either is missing, the worker computes both. A conflicting revision,
input or profile, or corrupt data, raises an error.

Backfill and normal writes share `inference.embedding_batch_size` and any configured token limits per input and per batch.
Operators can configure concurrent requests, requests per second and vectors per transaction separately for backfill.
The worker holds no database transaction while waiting for the model.

**Backfilling long inputs.** Backfill, normal writes and archive restores follow the same rule. If the problem
or solution exceeds a configured token limit, PowerContext splits the text and embeds each piece. It computes
a weighted average of the vectors using each piece's estimated token count as its weight, then L2-normalizes
the result. Each channel still stores one vector. This exception to the rejection rule in
[RFC 2127](2127_inference_budget_contract.md) applies only to Experience documents. Query text stays intact.

**Protecting concurrent writes.** Suppose computation starts for revision 3 and a user publishes revision 4 before
the model responds. The worker locks the current record in the write transaction, rechecks its revision, governance
state and inputs, and discards the result for revision 3. Revision 4 already has vectors from publication.

**Committing a pair.** As with a single Topic, the worker keeps each Experience intact when grouping writes into
transactions. Even with `commit_max_vectors=1`, both vectors and the progress cursor commit in one transaction.
The model may still receive two separate requests.

**Enabling retrieval.** After the scan, the worker verifies all active Experiences and their vectors. Once completion
commits, the Server updates its in-memory readiness state. Subsequent Prepare calls can use hybrid recall. Search and
Prepare need no per-request completeness scan and never trigger document backfill.

**Recovery.** The `experience` row in `pc_vector_backfill_state` records progress. Restarting resumes from committed
progress. For `failed`, resolve the cause indicated by `last_error_code` and restart the Server. Switching models and
concurrent backfill by multiple Servers are outside this workflow. Once backfill is marked complete, later damage to
the index does not trigger a new backfill.

**Unmanaged databases.** There is no online backfill worker. With embeddings enabled, the runtime validates
Experience alongside Atomic Memory at startup. Each active Experience must have both vectors for its current
revision and embedding profile. Missing or incompatible vectors in any Scope, or vectors for inactive revisions,
block startup. This keeps readiness at the database level without a per-Scope cache or per-query scans.

Earlier versions did not generate Experience vectors even when embeddings were enabled. If the database holds
any such active Experiences, the upgraded CLI fails its startup check before export begins. Use a
[portable archive](../docs/operate/portable-archive.md) to recover such a database or to enable vector search
for a text-only database.

1. Use the source version's CLI and original configuration to export the Scopes you need with `powercontext archive export`.
2. Use the upgraded CLI to run `powercontext archive restore` into a new database with embeddings enabled.
   Restore automatically generates the Experience vectors.

# Drawbacks

- Two vectors consume more index space. Synchronous embedding adds latency to writes and archive restores, and a
  model outage can block these operations.
- Two vector matches can outrank a stronger match in one channel. A generic solution such as “limit concurrency”
  can boost an unrelated Experience. Evaluating the weights and similarity threshold requires real queries.
- Backfill shares model and database resources with live requests. Final verification visits every active Experience.
  A gap in one Scope delays enablement for the database.

# Rationale and alternatives

- **Text only or one vector for the whole record.** Text is inexpensive and suits exact terms. One vector saves index
  space, but a long problem description can overshadow a short remedy. Two vectors let each query match the relevant text.
- **Rank only by the closer vector.** This avoids rewarding a match in both channels but discards the other rank.
  Sharing three rankings makes it easier to reproduce Prepare's retrieval order with default hybrid Search.
  Search callers can also adjust each channel's weight independently.
- **Search a partially populated vector index.** This would return results earlier, but scan order would determine which
  Experiences could match. Using text until verification completes keeps all active records eligible.

# Prior art

[RFC 0051](0051_experience_skill_artifact_families.md) defines Experience content and admission.
[RFC 1858](1858-artifact-search.md) defines the unified search API.

In [RFC 1560](1560_recall_sufficiency_gate.md), Experience supports only full-text search, so the recall sufficiency
gate skips it when evaluating semantic relevance. This proposal applies Atomic Memory's per-Scope relevance rules
to Experience vector matches.

[RFC 1771](1771-unified-database-migrations.md) covers database migrations and
[RFC 3196](https://github.com/oceanbase/powercontext/pull/3196) covers online backfill. This design reuses their
progress tracking, rate limits and recovery rules and defines how to publish and search a pair of Experience vectors.

# Unresolved questions

- Do two vectors improve recall, and is `0.3` the right similarity threshold? Compare text, one vector and two vectors
  on problem and solution queries with the same corpus, model and result limit. Measure recall, irrelevant matches,
  latency and cost. Fixed vectors only test retrieval rules.

# Future possibilities

Evaluation may suggest changing the input fields or adding reranking. Asynchronous embedding of new writes would
require a separate design for consistency between publication and retrieval.
