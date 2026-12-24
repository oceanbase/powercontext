---
title: "RFC 0000: Cluster backoff and recovery for shared model dependencies"
description: "Scheduling leases and dependency recovery records share a table with independent leadership and model trial lifecycles. Existing Scope scheduling, budgets and commit rules remain in force."
---

- Proposal Name: `cluster_dependency_backoff`
- Start Date: 2026-12-24
- RFC PR: Pending
- Tracking Issue: [#2128](https://github.com/oceanbase/powercontext/issues/2128)

# Summary

**The Scope scheduler decides when work is due. The cluster only decides whether this model call can proceed.** Core adds a single nullable field, `recovery_state`, to `pc_artifact_processing_leases`. Instances sharing a database use one separate row per failing dependency to combine observations across Scopes and verify recovery with one real call after cooldown. Scheduling leases and dependency recovery records have their own keys, holders, generations and expiry rules. No new table or historical backfill is needed.

# Motivation

Suppose eight Scopes each have one new record and use the same generation model. After the first Scope receives a 503, its background task waits, but the other seven Scopes can still call the model. If the SDK sends three HTTP requests per logical call, one pass produces 24 failed requests. Adding Workers concentrates this traffic into a shorter interval.

[Existing scheduling](3175-distributed-artifact-processing.md) already records failures for each `(binding_name, scope_id)` in `pc_artifact_processing_intents.last_report`. The leader uses `next_attempt_at` to determine when work is due. Failures use exponential backoff starting at 30 seconds with deterministic jitter and a 30-minute ceiling. Domain blocks normally get a check every five minutes. Leadership changes, restarts and additional ordinary requests preserve the basis for the delay.

When a shared service fails, other Scopes, Workers that have already dequeued work and synchronous flush calls also need to know the deployment is temporarily unavailable. Keeping the pause in the scheduling leader's memory would let a leadership change end the cooldown early. Multiple independent scheduling groups can also share one deployment.

# Guide-level explanation

Two Servers share a database and generation deployment G. Embedding deployment E is healthy. All times use the database clock.

| Time | Event | Result |
| --- | --- | --- |
| Seconds 0, 2 and 4 | Atomic Memory in A, Experience in B and Topic Memory in C call G. Each receives a final 503 | The three real failures settle under existing rules. G cools down until second 34 |
| Second 8 | D has work due that needs G | D stays pending with no outbound call and no new failure. Work using only E and reviews requiring no model proceed |
| Second 20 | The scheduling leader changes | The scheduling lease starts a new term. G's deadline stays at second 34 |
| Second 34 | D and F on different Servers are ready to call G | Only one can run the trial. If D succeeds at second 35, F can proceed on a later scheduling pass |
| Second 36 | B's own failure delay ends at second 37 | B still waits until second 37. An exhausted Topic Memory window still requires administrator action |

If D receives another 503 at second 35, the next opportunity for G is at second 95 or later. If no eligible work exists, the cluster waits without sending a synthetic probe. A trial is one logical model call. It can still include multiple HTTP requests under the existing SDK policy.

# Reference-level explanation

## 1. Participating calls

The cluster boundary is a shared Server database. A versioned digest identifies the capability (generation or embedding), provider, normalized endpoint, model deployment and effective account or credential identity. Different artifacts using the same deployment share a key. Different credentials, deployments and capabilities recover separately. Loopback endpoints also distinguish hosts. Derive identity only from trusted configuration. If stable identification is impossible, keep existing behavior and avoid combining unknown services under a single key.

| Entry point | Handling |
| --- | --- |
| Built-in Source processing for Atomic Memory, Topic Memory, Experience and Profile | Check the managed generation or embedding calls actually used. Spawned Workers use their own database connections without routing calls through the leader |
| Synchronous Memory / Profile flush and Experience incubate | Use the same call check as background processing. Return the existing model-unavailable error during a pause without creating an implicit retry task |
| Topic Memory flush | Continue to accept asynchronous requests. Check the dependency at execution. Acceptance cannot clear a pause |
| Reads and retrieval, readiness checks, explicit generation, Dream, plugins and the optional Gateway prefix route | Retain their own execution contracts outside counting and trials in this phase. A fallback to managed ordinary extraction checks its own deployment |

The processor checks authorization, selects the kind of work and determines whether it needs a model. Check generation and embedding separately. Cache hits, empty windows and pending reviews with no outbound call consume no trial. A valid model response counts as a dependency success even when the business decision is to skip a write, request review or reject publication on conflict. Keep dispatch available for the rest of a family or binding, including Dream work on the same binding.

## 2. Two kinds of rows in one table

The schema requires a single change.

```sql
ALTER TABLE pc_artifact_processing_leases ADD COLUMN recovery_state BLOB NULL;
```

Each scheduling group occupies one row. Each dependency that has experienced a fault occupies a separate row. For 100,000 Scopes using the same generation and embedding deployments, those two dependencies add at most two rows. Keep recovery state off the `global` and per-artifact scheduling rows.

| Field | Scheduling lease | Dependency recovery record |
| --- | --- | --- |
| `supervisor_group` | `global` or `artifact:<family>` | `dep:v1:<digest>`, one key per dependency |
| `holder_id` | Scheduling leader identifier | A fresh UUID for each trial. In other phases a random UUID grants no authority |
| `supervisor_generation` | Term of this scheduling group | Independent generation of this dependency, starting at 1 |
| `lease_expires_at` | Existing single-process or distributed lease rules | Earliest trial time during cooldown, token expiry during a trial, otherwise `NULL` |
| `recovery_state` | Always SQL `NULL` | Non-null, versioned UTF-8 JSON bytes |

Encode the SHA-256 digest of the normalized dependency identity using lowercase Base32 without padding. Its 52 characters plus `dep:v1:` total 59, within the existing 64-character key limit. The key excludes Scope, artifact, binding and scheduling group. The same deployment still resolves to the same row after a switch from global to dedicated scheduling.

`recovery_state` stores version `v=1`, the current `phase` and last change time `updated_at`. During observation it also holds the failure class, start time, at most two Scope digests for deduplication and the shared wait deadline. Cooldown, trial and the short period after recovery retain the last delay in `cooldown_seconds`. The table columns are the sole source for holder, generation and lease deadline. Exclude plaintext credentials, raw Scope IDs, inputs, model outputs, cursors and window budgets.

### Independent lifecycles

The persistence layer exposes separate scheduling and recovery operations. They may share database clock and locking primitives. Recovery must never call scheduling election, renewal or revocation methods. Enforce each write condition in the database to guard against concurrent changes after a read.

- **Scheduling** accepts only valid scheduling groups with `recovery_state IS NULL`. Single-process startup, election, renewal, term checks, leadership loss and shutdown revocation target the specific group and retain existing holder and term checks. Scheduling heartbeats cannot renew trials. Leadership changes cannot clear a pause.
- **Recovery** accesses only the exact dependency key with `recovery_state IS NOT NULL`. Core instances using that dependency compete for a trial, including API instances without a Supervisor. Trials have no heartbeat. After process exit, another caller can take over at expiry. Recovery cannot elect a leader, extend a term or revoke scheduling authority.
- **Invalid rows** require checking the key and field together after lookup. On a mismatch, unknown version, corrupt payload or inconsistent phase and deadline, reject the operation for that key and record a diagnostic. Never treat the row as absent, overwrite it, fall back to a scheduling lease or clean it up automatically. Other keys continue operating.

For example, while G's trial holder has a generation 8 token, `global` changes from term 12 to 13. The trial holder may still report G's outcome before expiry. If it loses the Scope's `claim_token`, it cannot publish that Scope's artifact. Conversely, an expired trial token invalidates the late health report. Business commits still require independent claim, evidence and version checks.

## 3. Detection and recovery

Count the final outcome of one logical call. SDK retries, structured corrections, embedding batches and parent-process telemetry add no duplicate observations. Inference adapters preserve confirmed upstream classifications. A generic domain `model_unavailable` or a 503 returned by Core itself is insufficient evidence.

- **Count** explicit upstream service errors (500, 502, 503) or rate-limit 429 responses known to apply to a shared deployment quota. Evaluate the two classes separately. Only a valid `Retry-After` known to apply to the shared dependency can extend cluster cooldown.
- **Exclude** individual user limits, authentication and configuration errors, oversized input, invalid JSON, incorrect vector dimensions, evidence conflicts, local concurrency limits, connection failures, timeouts, interrupted streams, cancellation and database errors. Keep their existing failure handling. Unknown outcomes cannot establish recovery.

In normal operation the first qualifying failure report starts a 60-second observation period. Failures of the same class across **three distinct Scopes** during that period trigger a pause. Repeated failures and different artifacts in one Scope contribute only one identity and cannot extend the period. A different class or an expired period starts a fresh observation with the current failure. Store only digests of the first two Scopes for deduplication. Clear them on pause or confirmed recovery. No per-Scope cooldown records are needed.

### State transitions

| Phase | Admission and transition |
| --- | --- |
| Absent or `healthy` | Admit. The first qualifying failure creates or enters `observing`. Healthy calls create no row |
| `observing` | Continue admitting. At the cross-Scope threshold, clear samples and enter `cooldown` for an initial 30 seconds. Confirmed success restores `healthy` |
| `cooldown` | Defer until the deadline. One eligible operation then changes the row to `trial` in a short transaction and obtains the exclusive trial token |
| `trial` | Defer other calls. Valid success restores `healthy` and normal concurrency. A confirmed shared fault doubles the delay and restarts cooldown. After expiry one new holder can take over |
| Inconclusive trial | Return to `cooldown`. If nothing was sent, set the deadline to the current time for immediate competition. For an unattributable outcome after dispatch, wait 30 seconds without doubling. If the process disappears without reporting, wait for token expiry |

On a confirmed shared failure, take the longer of the cooldown and the remaining shared `Retry-After`, capped at 1,800 seconds. Another confirmed shared failure within 10 seconds of trial success immediately pauses the dependency for twice the previous effective cooldown. After a quiet period, use normal thresholds again. Use common built-in constants without adding deployment settings or a global policy lease.

### Concurrency and late reports

1. The healthy path looks up the primary key and obtains database time. Ordinary calls remember the row identity, generation, observation state and time at admission. Only a success that saw the current observation at admission can clear it. Discard ordinary reports over 60 seconds from admission or from another generation. When concurrent failures saw no row at admission, merge them into the first inserter's generation 1 observation period to avoid counting only the first writer.
2. SQLite acquires a write lock first. MySQL-compatible backends use `FOR UPDATE`. On a concurrent first-insert conflict, reread under lock. Read database UTC time after taking the lock and round deadlines up to the column's precision. Keep the generation and UUID when moving from `healthy` to `observing` and merging samples in that period so concurrent failures count together. Replacing or ending the period, pausing, acquiring, releasing, taking over or settling a trial increments the generation and replaces the UUID. Hold no transaction or row lock during network I/O.
3. The trial lease covers the execution deadline through the call plus 60 seconds for reporting. In the settlement transaction verify the full key, `trial` phase, holder, generation and unexpired deadline. Reject old tokens after takeover and accept a repeated report at most once. Takeover cannot retract an in-flight request. Never replay a call with an indeterminate outcome. The three-Scope threshold cannot limit the initial burst of concurrent calls already admitted.

## 4. Existing Scope scheduling

The leader discovers work at its existing scan interval using `last_report` and `next_attempt_at`. Execution nodes retain the order of request-generation, claim, domain block and authorization checks. For a known required dependency, a read-only check before Worker startup may avoid a launch without taking a trial slot. Recheck shared state at the actual call to cover old messages, reused Workers and synchronous entry points. Add no per-Scope delay, retry counter, queue message or scheduling cache.

| Execution result | Scope handling |
| --- | --- |
| Work yields to a shared pause before dispatch | The internal outcome is `DEFERRED`. After confirming Worker exit, use the original `claim_token` to call `release(report=None)`. Preserve the request, `last_report` and `report_generation`. Do not acknowledge completion, record a failure or domain block, or wake dispatch immediately |
| A dispatched call fails | Settle once through the existing failure path, including the call that triggers a pause. Retain incurred costs |
| An earlier window committed before later work yielded | Preserve the committed cursor and artifacts. Leave the rest pending. A superseded Worker cannot release its successor's claim |
| Dependency recovers | Apply existing rules at the next regular scan. Keep Scope delays and blocks intact, without mass wake-up, budget refill or replay of synchronous requests |

Recording a deferral as `blocked` would impose a five-minute domain recheck delay. Putting the dependency cooldown in `claim_expires_at` would also hold up Dream on the same binding or nodes using a healthy deployment.

### Topic Memory with one attempt left

Two windows each need generation followed by the same embedding deployment E. E has just become eligible for a trial. If both windows charge their last attempt and generate before competing for E, the loser consumes its remaining allowance without reaching E.

1. Retain execution-right and budget checks from [RFC 2018](2018-topic-memory-recovery.md). Move the read-only projection needed to determine model use ahead of `TopicMemoryWorkBudget.begin()`. Keep accounting and blocking for deterministic local rejections. Empty projections still pass the original commit checks.
2. On a real downstream call failure or a pause encountered partway through, retain spent attempts and reservations and settle the attempt under its existing execution rights. When the existing `last_error_code` identifies the affected stage, recheck its current deployment before retrying the same cursor. A pure deferral leaves the budget row, diagnostics and `head_conflict` untouched. Evaluate query and document embedding separately. A switch to full-text search can still require document embeddings for indexing.
3. Before `begin()`, check the first call and any known downstream dependencies still required. Defer if any is cooling down or has an active trial. When trials are needed, take all due slots in one short transaction ordered by dependency key or take none. Only a task holding all required slots may begin spending. Cover preceding work in the lease duration and promptly release unused slots.
4. Revalidate claim and cursor when beginning the attempt and at publication. Check admission before each stage's `reserve()`. Validate existing trial tokens without competing twice. A dependency discovered only after generation or a new pause during processing may still incur earlier costs. Keep those charges and preserve the failed input. A trial token cannot replace the work claim stored in the budget row's `holder_id`.

Topic Memory keeps its limits of three attempts, 512 reserved requests and 64,000,000 token capacity units. Exhaustion, administrator retry receipts and head conflicts retain their semantics. Other artifacts keep their own accounting outside the Topic Memory budget table. Atomic Memory window reduction, Experience candidate commits and Profile review rules remain unchanged.

## 5. Maintenance, cleanup and upgrades

Scheduling mode changes, Atomic Memory maintenance and Topic Memory maintenance can all revoke old scheduling leases in bulk. On the extended layout, every revocation statement must restrict writes to **scheduling keys** with **`recovery_state IS NULL`** and preserve its existing conditions. Include groups from before the switch, even for retired artifacts. Expiry or nullability alone cannot identify the row type.

| Operation | Requirement |
| --- | --- |
| Initialization and startup | Verify the layout and completed Processing bootstrap before creating any recovery row. Readiness must reject startup if the new column is missing. The Processing marker alone cannot establish the layout |
| Existing database upgrade | Register the DDL in cumulative Server revision `000` together with SQLite and MySQL-compatible snapshots, native recovery layouts and all sources and profiles. Existing scheduling rows read `NULL`. Adding the column leaves holders, terms and deadlines intact and requires no business data transfer or backfill |
| Historical migrations and standalone maintenance | Register the exact four-column and five-column layouts. Historical steps run on the old layout without referencing a missing column or changing frozen scripts. Standalone Topic maintenance must recognize `leases_v0` and the extended layout and select the appropriate revocation statement. Reject unknown layouts and reserved-key conflicts before writing |
| Deployment | Follow the [migration guide](../docs/operate/database-migrations.md) to stop writers, back up, plan, apply, verify and start compatible instances together. Older nodes can bypass admission and old maintenance tools can overwrite recovery records. Mixed versions and direct downgrade are unsupported |
| Cleanup | Scan by recovery key prefix in batches. Consider only rows unchanged for more than 24 hours. Delete only `healthy` rows or `observing` rows whose observation periods have ended. Recheck key, phase, generation, holder and time under lock. Expired cooldowns and trials permit competition or takeover only. Keep scheduling rows untouched and table scans off the call path |

If coordination reads fail, defer the managed call and recheck at the existing scheduling cadence. Report failures after dispatch leave the business result intact without replay. Follow the [observability guide](../development/observability.md) to distinguish pauses, trials, recovery and coordination failures by dependency type, reason and wait duration. Keep Scopes and dependency fingerprints out of metric labels. Queue protocols, OpenAPI, public SDK signatures and CLI remain unchanged.

## 6. Acceptance

| Scenario | Observable result |
| --- | --- |
| Column addition, repeated upgrade, leader change, renewal, shutdown, mode switch and both memory maintenance paths | Adding the column preserves all prior scheduling values. Revocation during cooldown and trial leaves recovery rows byte-for-byte unchanged. Recovery and cleanup leave scheduling terms and deadlines intact |
| Mismatched key and field, unknown version, incorrect nulls, recreation after cleanup, late reports | Invalid rows cannot be taken over, overwritten or deleted. Old tokens cannot affect new rows. Other groups and dependencies remain unaffected |
| Eight sequential synchronous Scope flushes, three HTTP requests per final 503 | Nine outbound requests during the outage, no cursor movement. On recovery, retry through another instance, advance each cursor once and verify zero outbound calls on repeat |
| Multiple artifacts in one Scope, intervening success, alternating failure classes, invalid output, different models or accounts | Healthy dependencies stay available. One shared wait hint cannot make a single Scope reach the threshold |
| Concurrent first failures, trial contention, process loss, late reports and leader change during cooldown | One row per dependency, one valid token at a time, successful takeover and no stale success clearing a newer pause. Verify doubling, ceiling and relapse |
| Background queues and synchronous entry points, including lost or duplicate messages and stale claims | Cover memory, database and Redis queues. Avoid repeated Worker startup when a required dependency is known to be paused. Compare request counts, raw reports, generations, cursors and next attempt times across deferral. Waits survive restart and eligible work resumes automatically |
| Two Topic Memory windows each have one attempt left and compete for a known required embedding trial | Only the winner begins generation. The other window retains its attempt, request and token counts. Verify mode changes, administrator retries, repeated receipts and commits without model calls |
| Upgrade from released versions, healthy traffic and concentrated failures | Verify upgrades and repeated checks on all three backends. Measure database round trips, writes, lock waits, idle Worker churn, outbound requests, recovery time and duplicate publications separately |

### Evidence and limits

On the [master baseline](https://github.com/oceanbase/powercontext/commit/018351200f1a13291c3662cd6b0486fb31d8b81c), an ordinary leadership change preserved a cooldown record inserted after adding the column in an isolated SQLite database. Switching from global to dedicated scheduling with the existing migration changed its recovery generation from 7 to 8 and brought the deadline forward. The existing standalone Topic maintenance validator also rejected the five-column layout. Both paths require adaptation.

Separate SQL experiments ran on SQLite and OceanBase CE 4.3.5.6. Adding the column preserved the original values of `global` and `artifact:memory` and both new fields read `NULL`. Restricting revocation to scheduling keys and null payloads preserved cooldown and trial rows and two controls with mismatched keys and fields. Of eight concurrent connections on one host, none obtained a token during cooldown, one succeeded at the deadline and one took over after expiry. Expired, superseded and duplicate success reports had no effect.

A separate admission experiment used two Core instances in one process, SQLite and a controlled HTTP model. For eight Scopes calling `POST /v1/memory/flush` sequentially, outbound model requests during the outage fell from 24 to nine. After 31 seconds, manual retries through the other instance advanced all eight cursors from zero to one. With eight initial calls admitted concurrently, that first batch still sent 24 requests. During cooldown the second batch dropped from 24 to zero. This experiment tested admission independently. The full migration chain, automatic background recovery, multi-host throughput and live model services remain unverified.

# Drawbacks

Sharing the table requires every maintenance path to recognize both row types. Retired deployments that never recover can leave records behind. Each managed logical call adds a database read. Simultaneous failures contend on the same row. Deployments with fewer than three active Scopes may rely entirely on existing scheduling. Endpoint aliases and credential rotation split observations. Restoring concurrency immediately after trial success can overload the upstream again under a large backlog.

# Rationale and alternatives

The lease table already has a unique key, holder, generation and deadline for coordinating a single trial. One nullable field lets instances combine distributed failure evidence and retain cooldown progress. A dedicated table simplifies maintenance isolation but requires another schema to manage. In-process counts miss distributed failures, state attached to a scheduling group depends on leadership or mode changes, and Scope failure reports clear on successful acknowledgement. A separate dependency key lets each kind of state follow its own lifecycle.

# Prior art

[Recovery discussion #3424](https://github.com/oceanbase/powercontext/pull/3424), [distributed processing RFC 3175](3175-distributed-artifact-processing.md), [Topic Memory recovery RFC 2018](2018-topic-memory-recovery.md) and [inference budget RFC 2127](2127_inference_budget_contract.md) cover shared failures, execution rights, window allowances and per-request limits respectively. This proposal covers only shared dependency failures in [#2128](https://github.com/oceanbase/powercontext/issues/2128).

# Unresolved questions

How often do the three-Scope threshold and the 10-second observation period after recovery lead to false pauses, missed incidents or repeated pauses under heavy backlog and low traffic?

# Future possibilities

If sustained congestion follows recovery in measured workloads, consider gradual traffic restoration per dependency. Explicit shared quota mapping, Gateway route failures, oversized inputs and cross-artifact window budgets can be evaluated independently.
