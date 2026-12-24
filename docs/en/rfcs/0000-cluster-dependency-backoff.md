---
title: "RFC 0000: Cluster backoff and recovery for shared model dependencies"
description: "When a model deployment fails across Scopes, the cluster pauses new calls and tests recovery with one real call. Existing Scope scheduling, budgets and commit rules remain in force."
---

- Proposal Name: `cluster_dependency_backoff`
- Start Date: 2026-12-24
- RFC PR: Pending
- Tracking Issue: [#2128](https://github.com/oceanbase/powercontext/issues/2128)

# Summary

The Scope scheduler decides **which work is due**. The cluster decides **whether a call may reach its target model deployment**. Core instances sharing a database keep one coordination row per dependency that has experienced a failure. Once several Scopes confirm the same kind of failure, participating instances pause new calls to that dependency. After cooldown, one eligible operation tests recovery. Recovery lifts only this restriction. Existing failure delays, domain blocks, reviews and budgets still apply.

# Motivation

Suppose eight Scopes each have one new record and use the same generation model. After the first Scope receives a 503, its background task waits, but the other seven Scopes can still call the model. If the SDK sends three HTTP requests per logical call, one pass produces 24 failed requests. Adding Workers concentrates this traffic into a shorter interval.

[Existing scheduling](3175-distributed-artifact-processing.md) already records the latest failure for each processor and Scope in `pc_artifact_processing_intents.last_report`. The leader calculates the next attempt during discovery. Failures use exponential backoff starting at 30 seconds with deterministic jitter and a 30-minute ceiling. Domain blocks normally get a check every five minutes. Leadership changes, restarts and additional ordinary requests preserve the basis for the delay. Synchronous processing can also call a model directly outside the queue.

The missing decision is whether another Scope that has never failed should send a request to the same service now.

# Guide-level explanation

Two Servers share a database and generation deployment G. Embedding deployment E is healthy. These calls complete in sequence.

| Time | Event | Result |
| --- | --- | --- |
| 0, 2 and 4 seconds | Atomic Memory in A, Experience in B and Topic Memory in C call G. Each receives a final 503 | All three real failures settle under existing rules. At second 4 the cluster pauses G until second 34 |
| Second 8 | D has new work and has yet to call G | D stays pending with no outbound call and no new failure. Tasks using only E and reviews requiring no model proceed |
| Second 34 | D and F on another Server are both eligible | Only one wins the trial for G. If D succeeds first, F can proceed on a later scheduling pass |
| Second 36 | B's background retry is due at second 37 | B still waits until second 37. An exhausted Topic Memory window still requires administrator action |

If the trial receives another 503 at second 35, the next opportunity is at second 95 or later. If no eligible work exists when cooldown ends, the cluster waits without sending a synthetic probe. A trial is one logical model call. It can still include multiple HTTP requests under the existing SDK policy.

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

## 2. Recognizing a shared failure

Count the final outcome of one logical call. SDK retries, structured corrections, embedding batches and parent-process telemetry add no duplicate observations. Inference adapters preserve confirmed upstream classifications. A generic domain `model_unavailable` or a 503 returned by Core itself is insufficient evidence.

- **Count** explicit upstream service errors (500, 502, 503) or rate-limit 429 responses known to apply to a shared deployment quota. Evaluate the two classes separately. Only a valid `Retry-After` known to apply to the shared dependency can extend cluster cooldown.
- **Exclude** individual user limits, authentication and configuration errors, oversized input, invalid JSON, incorrect vector dimensions, evidence conflicts, local concurrency limits, connection failures, timeouts, interrupted streams, cancellation and database errors. Keep their existing failure handling. Unknown outcomes cannot establish recovery.

In normal operation the first qualifying failure report starts a 60-second observation period. Failures of the same class across **three distinct Scopes** during that period trigger a pause. Repeated failures and different artifacts in one Scope contribute only one identity and cannot extend the period. A different class or an expired period starts a fresh observation with the current failure. Store only digests of the first two Scopes for deduplication. Clear them on pause or confirmed recovery. No per-Scope cooldown records are needed.

An ordinary call obtains the dependency epoch and database time at admission. Only a success that saw the current observation at admission can clear it. This prevents an earlier in-flight success from erasing a new fault. Apply ordinary reports in database lock order. Discard a report from another epoch or more than 60 seconds after admission. Concurrent calls already admitted may finish. The three-Scope threshold cannot bound the initial burst of in-flight requests.

## 3. Cooldown, trial and recovery

| Dependency state | New calls | Transition |
| --- | --- | --- |
| Normal or under observation | Admit | At the threshold, change epoch, clear samples and start a 30-second cooldown |
| Cooling down | Defer | Wait until database time reaches `retry_at` |
| Cooldown elapsed | One call obtains a unique token in a short transaction. Other calls defer | Bind the token to the current epoch. Its lease covers the execution deadline through the call plus 60 seconds for reporting. One new call may take over after expiry |
| Trial completes | A valid success restores normal concurrency | Change epoch and retain the previous delay for 10 seconds. The first confirmed shared failure during this period pauses the dependency again immediately. After a quiet period, use normal thresholds again |
| Trial confirms a shared failure | Pause again | Double the cooldown |
| Inconclusive trial | Remain paused | If nothing was sent, release the slot. For an unattributable outcome after dispatch, wait 30 seconds without doubling. If the process disappears without reporting, wait for lease expiry |

For a confirmed shared failure, start at decision time and use the longer of the cooldown and the remaining shared `Retry-After`, capped at 1,800 seconds. Repeated pauses double the previous effective cooldown. The 10-second observation period accelerates a renewed pause without limiting concurrency. Use common built-in constants without adding deployment settings or a global policy lease.

A trial report takes effect only with a matching epoch and token before lease expiry. Takeover guarantees a single valid holder. It cannot retract a request already sent. Never replay a call with an indeterminate outcome. Trial success establishes dependency availability only. Publication still checks execution rights, evidence and versions.

## 4. Integrating with existing processors

The leader continues to discover work using `next_attempt_at`. Execution nodes filter tasks known to require a paused dependency before starting a Worker. For dependencies discovered during execution, a bounded local cache may associate previously deferred work with the dependency. Skip startup only if binding, Scope, work type, request generation and dependency configuration still match and the dependency is still paused. Hints are disposable and have no separate retry deadline. Check shared state at the actual call to cover old queue messages, reused Workers and synchronous calls.

A Worker yielding to a pause returns an internal `DEFERRED` outcome. After confirming exit, the parent uses the original `claim_token` to call `release(report=None)`. It leaves completion unacknowledged, preserves `last_report` and `report_generation`, and skips the immediate dispatch wake-up. Regular discovery picks the work up again. Holding a shared claim for the entire cooldown would also delay other work on that binding and nodes using a healthy deployment.

Actual failed calls settle once through the original path, including the one triggering the pause. Existing commits stand. Deferral itself never advances a cursor, clears an earlier failure or creates a domain block. Recovery requires no sweep or mass wake-up of Scopes.

### Topic Memory with one attempt left

Two windows each need generation followed by the same embedding deployment E. E has just become eligible for a trial. If both windows charge their last attempt and generate before competing for E, the loser consumes its remaining allowance without reaching E.

1. Retain execution-right and budget checks from [RFC 2018](2018-topic-memory-recovery.md). Move the read-only projection needed to determine model use ahead of `TopicMemoryWorkBudget.begin()`. Keep accounting and blocking for deterministic local rejections. Empty projections still pass the original commit checks.
2. On a real downstream call failure or a pause encountered partway through, retain spent attempts and reservations and settle the attempt under its existing execution rights. Use the existing `last_error_code` to distinguish generation, query embedding and document embedding. At the same cursor, recheck the deployment currently used by that stage. A switch to full-text search can still require document embeddings for indexing.
3. Before `begin()`, check the first call and any known downstream dependencies still required. Defer if any is cooling down or has an active trial. When trials are needed, take all due slots in one short transaction ordered by dependency key or take none. Only a task holding all required slots may begin spending. Cover preceding work in the lease duration and promptly release unused slots.
4. Revalidate claim and cursor when beginning the attempt and at publication. Check admission before each stage's `reserve()`. Validate existing trial tokens without competing twice. A dependency discovered only after generation or a new pause during processing may still incur earlier costs. Keep those charges and preserve the failed input.

Topic Memory keeps its limits of three attempts, 512 reserved requests and 64,000,000 token capacity units. Exhaustion, administrator retry receipts and head conflicts retain their semantics. Other artifacts keep their own accounting outside the Topic Memory budget table. Atomic Memory window reduction, Experience candidate commits and Profile review rules remain unchanged.

## 5. Storage, compatibility and operations

Add one Core-managed table, `pc_cluster_dependency_backoff`. Its primary key identifies only the dependency. For 100,000 Scopes using the same generation and embedding deployments, those two dependencies occupy at most two rows.

| Fields | Purpose |
| --- | --- |
| `dependency_key`, `epoch` | Dependency digest primary key and a non-reused state epoch. An absent row represents the initial epoch |
| `observations` | Bounded failure class, start time, at most two Scope digests and a shared wait deadline |
| `retry_at`, `cooldown_seconds` | Earliest trial time and previous delay. Clear the deadline on success |
| `probe_token`, `probe_until` | Random trial token and expiry |
| `updated_at` | Database UTC time of the last state change. After a successful trial this anchors the 10-second observation period |

- The healthy path reads the primary key and database time in one query. Success without an observed fault needs no write. Concurrent first failures create the row under its unique key and retain the initial epoch to admit concurrent observations. Change epoch on observation replacement or reset. Mutations lock only the relevant rows in a short transaction, reread database time and verify the epoch. SQLite takes a write lock first. MySQL-compatible backends use `FOR UPDATE`. No database transaction or row lock spans network I/O.
- Retain the recovered epoch to reject late reports. Cleanup handles only rows idle for over 24 hours that are back to normal with expired observations. Recheck under lock before deleting. Keep cleanup scans off the call path. Store no inputs, model outputs, credentials, cursors, artifact names or window budgets.
- If coordination reads fail, defer the managed call and check again at the normal scheduling cadence. A report failure after dispatch leaves the business outcome intact and never triggers replay. Record bounded diagnostics for pauses, trials, recovery and coordination failures with dependency type, reason and wait duration. Follow the [observability guide](../development/observability.md). Keep Scopes and dependency fingerprints out of metric labels.
- Existing tables, queue protocols, OpenAPI, public SDK signatures and CLI remain unchanged. At implementation, follow the [migration guide](../docs/operate/database-migrations.md) to include the table in cumulative Server revision `000` and synchronize SQLite, seekdb and OceanBase layouts. Stop writers, back up, upgrade, verify and start compatible instances together. Older nodes can bypass admission, so mixed deployments cannot guarantee a single trial.

## 6. Acceptance

| Scenario | Observable result |
| --- | --- |
| Eight sequential synchronous Scope flushes, three HTTP requests per final 503 | Nine outbound requests during the outage, no cursor movement. On recovery, retry through another instance, advance each cursor once and verify zero outbound calls on repeat |
| Multiple artifacts in one Scope, intervening success, alternating failure classes, invalid output, different models or accounts | Healthy dependencies stay available. One shared wait hint cannot make a single Scope reach the threshold |
| Concurrent first failures, trial contention, process loss, late reports and leader change during cooldown | One row per dependency, one valid token at a time, successful takeover and no stale success clearing a newer pause. Verify doubling, ceiling and relapse |
| Background queues and synchronous entry points, including lost or duplicate messages and stale claims | Cover memory, database and Redis queues. Repeated scans avoid repeatedly launching Workers known to defer. No false completion or added failure. Waits survive restart and eligible work resumes automatically |
| Two Topic Memory windows each have one attempt left and compete for a known required embedding trial | Only the winner begins generation. The other window retains its attempt, request and token counts. Verify mode changes, administrator retries, repeated receipts and commits without model calls |
| Upgrade from released versions, healthy traffic and concentrated failures | Verify upgrades and repeated checks on all three backends. Measure database round trips, writes, lock waits, idle Worker churn, outbound requests, recovery time and duplicate publications separately |

### Prototype evidence

On the [master baseline](https://github.com/oceanbase/powercontext/commit/018351200f1a13291c3662cd6b0486fb31d8b81c), two Core instances in one process shared SQLite and called `POST /v1/memory/flush` sequentially for eight Scopes. A local HTTP model returned 503 throughout the outage. Temporarily connecting the admission prototype reduced requests from 24 to nine. All eight cursors stayed at zero. After 31 seconds, manual retries through the other instance advanced each cursor to one. Repeating the flush sent no requests.

A separate coordination prototype ran on both SQLite and OceanBase CE 4.3.5.6. Eight processes on one host competed for an eligible dependency. One obtained the trial token. Shortened leases exercised takeover and stale report isolation. These controlled failures leave automatic background recovery, multi-host throughput and real model acceptance unverified.

# Drawbacks

Each managed logical call adds a database read. Simultaneous failures contend on the same row. Deployments with fewer than three active Scopes may rely entirely on existing scheduling. Endpoint aliases and credential rotation split observations. Restoring concurrency after trial success can overload an upstream service again under a large backlog. Recovery cannot replenish spent Topic Memory capacity.

# Rationale and alternatives

Temporary load shedding in one scheduling leader needs no table. A leadership change loses its state, and independent scheduling groups, dispatched Workers and synchronous entry points can each run their own trial. Redis is optional and the queue permits loss. Processing intents clear reports on Scope completion and scheduling leases renew independently. Those records lack a dependency identity and lifetime shared by all entry points. A dedicated table trades one migration for coordination without scanning Scopes or maintaining another retry policy for each artifact.

# Prior art

[Recovery discussion #3424](https://github.com/oceanbase/powercontext/pull/3424), [distributed processing RFC 3175](3175-distributed-artifact-processing.md), [Topic Memory recovery RFC 2018](2018-topic-memory-recovery.md) and [inference budget RFC 2127](2127_inference_budget_contract.md) cover shared failures, execution rights, window allowances and per-request limits respectively. This proposal covers only shared dependency failures in [#2128](https://github.com/oceanbase/powercontext/issues/2128).

# Unresolved questions

How often do the three-Scope threshold and the 10-second observation period after recovery lead to false pauses, missed incidents or repeated pauses under heavy backlog and low traffic?

# Future possibilities

If sustained congestion follows recovery in measured workloads, consider gradual traffic restoration per dependency. Explicit shared quota mapping, Gateway route failures, oversized inputs and cross-artifact window budgets can be evaluated independently.
