---
title: "RFC 0000: Experience vector and hybrid search"
description: "Find an Experience by its problem or its solution. Define recall defaults and how to fill missing vectors while the service is running."
---

- Proposal Name: `experience_vector_search`
- Start Date: 2026-12-07
- RFC PR: Pending

# Summary

A user may remember either the problem or how it was solved. This proposal stores a vector for each part of an Experience.
One query vector matches both parts. The closer match determines the Experience's single position in the vector ranking.

The Experience search API defaults to text. When PowerContext prepares context for a model (Prepare), it automatically
combines text and vector retrieval once vectors are ready. A managed Server follows
[RFC 3196](https://github.com/oceanbase/powercontext/pull/3196) to fill gaps in existing records in the background.
Users can still search by text and write new Experiences during backfill.

# Motivation

Suppose an Experience records that a bulk import exhausted a connection pool and that limiting concurrent jobs solved it.
Someone might search for “requests stuck waiting for the database” or “how to run tasks in batches.” Both queries could
benefit from this record even if they share few terms with it.

Encoding the problem and solution separately lets either part match. Full-text search still finds exact terms such as
error codes. Each retrieval method ranks its matches, then the two rankings are combined. Whether two vectors find more
relevant results than one vector for the whole record needs evaluation on both kinds of query.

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
enabled, callers need `scope.read`. Omitting `mode` or setting it to `text` selects full-text search. Use `vector` for
semantic search alone or `hybrid` to combine the two rankings. A match in either ranking can qualify.

## When vector retrieval is available

On a managed Server, check `vector_backfill.experience.status` in `GET /v1/capabilities`.
All Scopes in a database share this status. If Scope A is complete but Scope B still lacks one vector, Prepare uses
text for both until verification succeeds. Both then switch to hybrid recall automatically. Queries stay within
the authorized Scope. Other Artifact families have their own readiness states.

| Experience status | Explicit `vector` or `hybrid` request | Experience recall in Prepare |
| --- | --- | --- |
| `absent`, no embedding model configured | HTTP 422, `artifact_search_not_supported` | Text |
| `running`, `verifying` or `failed` | HTTP 503, `vector_not_ready` | Text |
| `ready`, verification passed | Requested mode | Automatic hybrid |

Vector retrieval requires a matching model and index configuration and unit-length vectors. Explicit requests surface
errors. Prepare skips query embedding for Experience until vectors are ready. It then reuses a compatible query vector
from the same Prepare call when available. If it needs a new vector, temporary model unavailability, a timeout or an
exhausted shared wait budget causes a switch to text. Invalid model output and storage failures still surface as errors.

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

## How two vectors produce one rank

A search generates or reuses a single query vector. Suppose its Euclidean distances (L2) to the two vectors for an
Experience are `0.4` and `1.2`. The smaller distance, `0.4`, determines the rank. Even when both vectors match, the
Experience occupies one position. Callers see a single `vector` channel.

To account for two vectors per Experience, retrieve extra vector rows and group them by record ID and revision
`(artifact_id, revision)` within the Scope. For example, to obtain 32 candidate Experiences, retrieve up to 64 vector
rows and keep the nearest 32 distinct Experiences. These candidates enter scoring. The request's `limit` caps the
number of final results.

## Similarity and final score

**Similarity determines eligibility for the vector ranking.** For unit vectors, cosine similarity is `1 - L2² / 2`,
clamped to `[-1, 1]`. The distance `0.4` above gives `0.92`, above the default threshold
`admission.min_semantic_similarity = 0.3`. Equality also qualifies. Text search evaluates matching terms independently.

**Rank determines the final score.** In `hybrid` mode, reciprocal rank fusion (RRF) weights each Experience's positions
in the text and vector rankings and normalizes the score to `[0, 1]`. With equal weights, an Experience ranked first
by vector search and absent from text results scores `0.5`. Ranking first in both yields `1`. In `vector` mode, RRF
uses one ranking, so first place scores `1`. Apply `min_score` to the final scores, then return up to `limit` results.

The RRF rank constant defaults to `60`. Hybrid requests that omit `fusion` use the deployment's `recall_fts_weight` and
`recall_vector_weight`. With explicit `rrf`, channels omitted from `fusion.params.weights` get weight `1`. A match only
in a zero-weight channel cannot enter the results. See [Fusion algorithms and parameters](../docs/workflows/search-fusion.md).

**How Prepare decides whether to search again.** The optional recall sufficiency gate uses the same rule for
Experience and Atomic Memory. It considers each Scope separately. If the first Experience in that Scope's ranking
has an admitted vector match with positive weight, the gate uses the cosine similarities of the admitted vector
matches in that Scope. For each Experience, `relevance = 1 - d² / 2`, where `d` is the smaller of the two L2 distances.
Text-only hits and zero-weight vector matches supply no semantic evidence. The gate never uses the RRF score as a
measure of similarity.

## How vectors track changes to an Experience

The original record (Artifact) holds the content, versions, and evidence. The full-text index and vectors can be
regenerated from those records. We call this derived search data a **projection**. Each Experience has a current
version (head), identified by its `revision` number. Only active current versions participate in search.

The unique key in `pc_experience_embeddings` is `(scope_id, artifact_id, channel)`. The `channel` is either `trigger` or
`resolution`. Each row stores its revision, input text hash, vector, and a fingerprint derived from the model configuration
and input rule version. The fingerprint detects configuration changes. Updates replace these rows without keeping
vectors for every historical revision.

| Database | How it finds nearby vectors |
| --- | --- |
| SQLite | Database triggers maintain the `pc_experience_vec` helper table. sqlite-vec performs exact L2 search. |
| OceanBase and embedded seekDB | Native `VECTOR` columns and HNSW indexes provide approximate L2 search. |

With a model configured, approval, direct writes, cross-Scope publication, merges, and restores generate both vectors
before opening the publication transaction. If generation fails, the previous version remains in place. The transaction
rechecks the write conditions and commits the new version, current version pointer, full-text index, and both vectors
together. Any write failure rolls back the transaction. Search selects candidates and reads their exact revisions in
one database snapshot so a match on old vectors cannot return new content.

Portable archive restoration imports the original records first, then rebuilds search data using the target deployment's
model configuration. Only then can it mark the restored projections ready. Restoration cannot defer this work to startup
or skip its own checks by relying on later backfill.

Each pair takes two inputs. Normal writes and archive restores use `inference.embedding_batch_size`. Both inputs may
share one model request. A limit of `1` requires two calls. Usage is recorded by Scope under `experience_indexing`
for document vectors and `experience_recall` for query vectors. Reusing a query vector incurs no new call.

## Online backfill for existing Experiences

**Starting backfill.** When a managed database first enables embeddings or an upgrade adds Experience vectors to an
existing vector deployment, stop writers and run `db-migrate` to prepare tables, indexes and model configuration.
Migration makes no model calls. If no Experience backfill record exists, a single managed Server checks active current
revisions at startup. A complete, verified index is available immediately. Missing vectors trigger background work.
The service accepts requests without waiting for the model to process the backlog.

**Filling a gap.** The worker scans by Scope and Experience ID. It skips a pair when both vectors match the current
revision, inputs and model configuration. If either is missing, the worker computes both. A conflicting revision,
input or profile, or corrupt data, raises an error. Backfill uses
separate request and commit limits and holds no database transaction while
waiting for the model.

**Protecting concurrent writes.** Suppose computation starts for revision 3 and a user publishes revision 4 before
the model responds. The worker locks the current record in the write transaction, rechecks its revision, governance
state and inputs, and discards the result for revision 3. Revision 4 already has vectors from publication. When a pair
is still needed, both vectors and the progress cursor commit together, even if the model took two requests.

**Enabling retrieval.** After the scan, the worker verifies all active Experiences and their vectors. Once completion
commits, the Server updates its in-memory readiness state. Subsequent Prepare calls can use hybrid recall. Search and
Prepare need no per-request completeness scan and never trigger document backfill.

**Recovery.** The `experience` row in `pc_vector_backfill_state` records progress. Restarting resumes from committed
progress. For `failed`, resolve the cause indicated by `last_error_code` and restart the Server. Switching models and
concurrent backfill by multiple Servers are outside this workflow. Once backfill is marked complete, later damage to
the index does not trigger a new backfill.

# Drawbacks

- Two vectors consume more index space. Synchronous embedding adds latency to writes and archive restores, and a
  model outage can block these operations.
- Taking the closer match may admit an unrelated problem with a generic solution such as “limit concurrency.”
  Calibrating the threshold requires real queries.
- Backfill shares model and database resources with live requests. Final verification visits every active Experience.
  A gap in one Scope delays enablement for the database.

# Rationale and alternatives

- **Text only or one vector for the whole record.** Text is inexpensive and suits exact terms. One vector saves index
  space, but a long problem description can overshadow a short remedy. Two vectors let each query match the relevant text.
- **Fuse the two vector rankings separately.** Independent weights would allow one Experience to earn two vector
  contributions. Taking the smaller distance keeps public weights tied to lexical and semantic relevance. Matching both
  views earns no extra credit.
- **Search a partially populated vector index.** This would return results earlier, but scan order would determine which
  Experiences could match. Using text until verification completes keeps all active records eligible.

# Prior art

[RFC 0051](0051_experience_skill_artifact_families.md) defines Experience content and admission.
[RFC 1858](1858-artifact-search.md) defines the unified search API.
[RFC 1771](1771-unified-database-migrations.md) covers database migrations and
[RFC 3196](https://github.com/oceanbase/powercontext/pull/3196) covers online backfill. This design reuses their
progress tracking, rate limits and recovery rules and defines how to publish and search a pair of Experience vectors.

# Unresolved questions

- Do two vectors improve recall, and is `0.3` the right similarity threshold? Compare text, one vector and two vectors
  on problem and solution queries with the same corpus, model and result limit. Measure recall, irrelevant matches,
  latency and cost. Fixed vectors only test retrieval rules.
- OceanBase currently checks the active revision with a correlated `EXISTS` before limiting nearest neighbors.
  [RFC 1803](1803-artifact-search-projections.md) proposes filtering entirely within the search index. Query plans and
  recall stability still need verification on the target OceanBase version. Embedded seekDB results cannot establish this.

# Future possibilities

Evaluation may suggest changing the input fields or adding reranking. Asynchronous embedding of new writes would
require a separate design for consistency between publication and retrieval.
