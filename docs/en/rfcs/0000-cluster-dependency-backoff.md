---
title: "RFC 0000: Node and cluster backoff and automatic recovery for artifact processing"
description: "Node and shared model failures preserve request and token costs without spending Scope retries, starting with the first failure. Eligible background work resumes automatically."
---

- Proposal Name: `cluster_dependency_backoff`
- Start Date: 2026-12-24
- RFC PR: Pending
- Tracking Issue: [#2128](https://github.com/oceanbase/powercontext/issues/2128)

# Summary

**Starting with the first node or shared dependency failure, affected background work stays pending without spending a Scope attempt or triggering Scope backoff.** Retain all incurred request and token costs and committed reservations. Nodes recover database and local network access. The cluster coordinates cooldown and trials for shared models. Failures in the Scope's own work follow existing scheduling rules.

Only shared model failures require cluster coordination of cooldown and trials. Core adds one nullable field, `recovery_state`, to `pc_artifact_processing_leases`. Each failing shared model dependency has a separate record whose lifecycle is independent of scheduling leases. Node state stays in memory. No new table or historical backfill is needed.

# Motivation

When node A loses database access, it cannot persist a shared failure record and needs a local timer to reconnect. If only A cannot resolve the model hostname, node B can still call the model. A cluster pause would unnecessarily stop B.

[Existing scheduling](3175-distributed-artifact-processing.md) already records failures for each `(binding_name, scope_id)` in `pc_artifact_processing_intents.last_report`. The leader uses `next_attempt_at` to determine when work is due. Failures use exponential backoff starting at 30 seconds with deterministic jitter and a 30-minute ceiling. Domain blocks normally get a check every five minutes. Leadership changes, restarts and additional ordinary requests preserve the basis for the delay.

A Topic Memory window has at most three business attempts. Counting three consecutive upstream 503s against the window could exhaust the only candidate for a trial just as the cluster pauses. Work would then stay blocked after the model recovers. Separate the cause of interruption, the next opportunity to use the dependency and the cost of the work already done.

Multiple artifacts, synchronous entry points and independent scheduling groups can share a deployment. Keeping recovery state on a scheduling leader would let a leadership change end cooldown early.

When 100,000 Scopes share a model, even one recovery row can become a hotspot. Locking it on every healthy call makes independent tasks wait for one another. During cooldown, enqueueing, claiming and releasing tasks individually can saturate the queue and database connections even with no model traffic. Ordinary calls, scheduling checks and trial contention each need their own bounds.

# Guide-level explanation

## Two nodes during an outage

Suppose A is the scheduling leader and B can also run Workers. They share OceanBase and use a database queue in this example. Each row describes a separate scenario.

| Failure | What pauses | How work resumes |
| --- | --- | --- |
| A loses database access | A stops new dispatch, message retrieval and claims. B can still consume queued messages | A gives up its term on renewal failure. B replenishes the queue after acquiring a valid lease. A resumes according to its current authority after reconnecting |
| Both nodes lose database access | Both stop new work that requires the database | Each backs off locally. The first node back checks durable state and follows normal election rules without waiting for the other |
| Only A gets a connection refusal from G | A yields on the first refusal and backs off locally. Retain any reservations without charging a business attempt | B can process the same task on normal redelivery. A checks connectivity on a later eligible call |
| G explicitly reports deployment unavailability | All nodes pause calls to G | After cooldown, the cluster admits one valid trial at a time |

## One Topic window receives repeated 503s

The cluster has one Scope. Its only pending Topic Memory window needs generation deployment G. Assume three business attempts remain and the window has enough request and token capacity. Times are illustrative. Count only the final result of each logical call. Committed request and token reservations accumulate across all rounds.

| Time | Event | State of G | Business attempts left in the window |
| --- | --- | --- | --- |
| Second 0 | The SDK sends three requests and ends with an ordinary 503 | Observing, count one | 3 |
| Second 3 | The same window receives another ordinary 503 | Observing, count two | 3 |
| Second 6 | The third logical call also ends with an ordinary 503 | Cooldown for 30 seconds, first trial possible at second 36 | 3 |
| Second 20 | Leadership changes and a duplicate message arrives | Same deadline, no outbound call or new reservation | 3 |
| Second 36 | The window wins the only trial and receives another 503 | Cooldown for 60 seconds, next trial possible at second 96 | 3 |
| Second 96 | The window succeeds on its next trial and publishes the artifact | Normal concurrency restored | Cursor advances once and the window completes |

No other Scope, manual flush or administrator retry is needed. If the window already had two failures of its own and its original delay had expired, it would retain one attempt throughout the first five rows. If G recovers after the first 503, the next eligible call can complete without waiting for a third failure.

Work using only healthy embedding deployment E and reviews requiring no model continue during cooldown. If the first call confirms a shared rate limit on G with a valid `Retry-After` of 120 seconds, cooldown starts immediately and lasts until second 120. No synthetic probe runs without eligible work.

# Reference-level explanation

## 1. Node backoff and automatic recovery

A node is one Core runtime instance and its spawned Workers. Independent instances in a multi-process deployment keep separate timers. These rules cover artifact scheduling, execution and managed model calls. Database initialization, migration checks, business APIs and readiness checks retain their timeout and error contracts.

### Local timers and retries

- The runtime keeps consecutive connection failures, the next allowed attempt time and the current probe owner in memory for each database pool and model network path. Keep state only for configured targets and discard it on removal or restart. Local records contain no Scope. These connectivity failures create no `dep:v1:` rows.
- After a retryable connection failure, the affected operation waits locally for 1, 2, 4, 8, 16 and then 30 seconds, capped at 30 seconds thereafter. Randomize each wait between 80% and 100% of its step. Use a monotonic clock only for the next local attempt. Leases, claims, cluster cooldown and Scope eligibility still use database time.
- Once due, allow one time-bounded attempt per local target. Success for that operation resets the count. Only another failure advances the delay. Concurrent failures advance a round once and late results cannot end a newer wait. Reclaim the slot on confirmed non-execution, cancellation or owner exit without declaring recovery.
- Check deadlines both when calculating the next wake-up and before doing the work. Scan notifications, queued messages and Worker exits only mark work pending. Prevent expired scan timers from causing a busy loop. Keep other targets, required renewals, shutdown, process reaping and bounded settlement of existing work running while an operation waits.
- The parent runtime owns local admission. Both new and reused Workers request slots and report outcomes through internal interprocess communication, independently of optional telemetry or private memory copies. Defer affected new calls if that channel fails. Synchronous entry points return promptly through existing errors without waiting through cooldown or adding implicit retries.

### Database connectivity and leadership

1. On disconnection, connection establishment failure or temporary pool exhaustion, pause new scans, puts, pops, claims and Worker launches using that pool. Withhold new managed model calls when coordination records cannot be checked. Starting local backoff requires no persisted failure marker or claim release. Keep the transaction policy for lock contention. Surface permission, configuration and schema errors through existing paths without indefinitely treating them as transient disconnects.
2. In OceanBase mode, stop dispatch under the old term immediately on renewal failure. Attempt revocation only with a verifiable holder and term. If the outcome is unknown, the database lease determines takeover eligibility. Test connectivity and the necessary scheduling state in a short, time-bounded transaction. Then acquire or validate the term under existing rules. Writes still require authority checks inside their transactions. Single-process mode keeps its own term rules. API-only instances never run for leadership.
3. Queue scheduling and takeover follow [RFC 3175](3175-distributed-artifact-processing.md). Only the local leader consumes from the default in-memory queue. A different process taking over clears old claims for its group. Consecutive terms in the same process preserve them. With a database queue, non-leaders that can reach the database may still consume, existing claims survive leadership changes and queue operations share database connection backoff.
4. After losing a database commit reply, reconnect and check `handled_generation`, cursors, versions, `claim_token` and settlement of any related attempt. Preserve committed progress. A confirmed disconnect adds no Scope failure. If the pending write records an independent Scope failure, retry its settlement under existing rules. Never clear just the claim.
5. Start local timing without relying on a database write. The Worker returns the failure classification and any existing `attempt_id` through the parent control channel. Use the Supervisor's `unreleased` cleanup mechanism to distinguish a cost-free release from an interruption needing settlement. Once the invocation has stopped, prioritize bounded reconciliation, settlement and release under section 5 on the first cycle after reconnecting. Back off with the pool on another disconnect. Process exit and loss of authority retain the takeover rules. Expiry only permits takeover. A replaced holder cannot write.

### Network access to models

Distinguish paths by the trusted model target and local egress configuration. Transient DNS failures, connection refusals, connect timeouts and confirmed transport interruptions affect only the corresponding path on this node. A generation timeout, cancellation, certificate or authentication configuration error alone cannot establish a link outage. If several nodes lose connectivity, each backs off independently. Network error counts cannot trigger a cluster pause.

Check local connectivity first, then the cluster model state. Only send a real call if both permit it. If either declines, promptly return unused slots on the other side without waiting under a lock. A trusted upstream HTTP response establishes connectivity. A 503 still follows the model failure rules. Return the shared trial slot if the entire logical call was definitely unsent. Treat an uncertain outcome after dispatch as an inconclusive trial without automatic replay.

When a consumer finds that a task requires a locally unreachable model, yield under section 5 and continue with the rest of the batch. The leader can still enqueue work for healthy nodes. Use normal scans for redelivery and avoid immediate redispatch loops.

- **Database queue.** For a known required dependency, from local path failure until verified recovery, inspect the candidate's `put_at` before conditionally deleting the message. Give other nodes one full normal pop interval from actual enqueue time. Local timer expiry, a node's own put, wake-ups and Worker exits cannot bypass this interval. If nobody takes the message, the node can pop it normally and compete for a probe if eligible, or yield and free queue capacity. Check dependencies known only at execution at the call site. Keep consuming other work on the binding.
- **Default in-memory queue.** A local model disconnect does not trigger an election. The current leader rescans pending requests when a local probe is possible or leadership changes under existing rules. Work that does not need the model continues.

## 2. Model calls subject to cluster backoff

The cluster boundary is a shared Server database. A versioned digest identifies the capability (generation or embedding), provider, normalized endpoint, model deployment and effective account or credential identity. Different artifacts using the same deployment share a key. Different credentials, deployments and capabilities recover separately. Loopback endpoints also distinguish hosts. Derive identity only from trusted configuration. If stable identification is impossible, avoid merging unknown services or creating a shared row. Confirmed dependency failures still follow section 5. Pace background retries locally by configured target.

| Entry point | Handling |
| --- | --- |
| Built-in Source processing for Atomic Memory, Topic Memory, Experience and Profile | Check the managed generation or embedding calls actually used. Spawned Workers use their own database connections without routing calls through the leader |
| Synchronous Memory / Profile flush and Experience incubate | Use the same call check as background processing. Return the existing model-unavailable error during a pause without creating an implicit retry task |
| Topic Memory flush | Continue to accept asynchronous requests. Check the dependency at execution. Acceptance cannot clear a pause |
| Reads and retrieval, readiness checks, explicit generation, Dream, plugins and the optional Gateway prefix route | Retain their own execution contracts outside counting and trials in this phase. A fallback to managed ordinary extraction checks its own deployment |

The processor checks authorization, selects the kind of work and determines whether it needs a model. Check generation and embedding separately. Cache hits, empty windows and pending reviews with no outbound call consume no trial. A valid model response counts as a dependency success even when the business decision is to skip a write, request review or reject publication on conflict. Keep dispatch available for the rest of a family or binding, including Dream work on the same binding.

## 3. Two kinds of rows in one table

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

`recovery_state` stores version `v=1`, the current `phase` and last change time `updated_at`. Only `observing` stores `consecutive_failures`, either 1 or 2. Cooldown and trial retain the last delay in `cooldown_seconds`. After a successful trial, briefly retain that delay and the success time `recovered_at` to detect a relapse. The table columns are the sole source for holder, generation and lease deadline. Exclude Scope identifiers and digests, plaintext credentials, inputs, model outputs, cursors and window budgets.

### Independent lifecycles

The persistence layer exposes separate scheduling and recovery operations. They may share database clock and locking primitives. Recovery must never call scheduling election, renewal or revocation methods. Enforce each write condition in the database to guard against concurrent changes after a read.

- **Scheduling** accepts only valid scheduling groups with `recovery_state IS NULL`. Single-process startup, election, renewal, term checks, leadership loss and shutdown revocation target the specific group and retain existing holder and term checks. Scheduling heartbeats cannot renew trials. Leadership changes cannot clear a pause.
- **Recovery** accesses only the exact dependency key with `recovery_state IS NOT NULL`. Core instances using that dependency compete for a trial, including API instances without a Supervisor. Trials have no heartbeat. After process exit, another caller can take over at expiry. Recovery cannot elect a leader, extend a term or revoke scheduling authority.
- **Invalid rows** require checking the key and field together after lookup. On a mismatch, unknown version, corrupt payload or inconsistent phase and deadline, reject the operation for that key and record a diagnostic. Never treat the row as absent, overwrite it, fall back to a scheduling lease or clean it up automatically. Other keys continue operating.

For example, while G's trial holder has a generation 8 token, `global` changes from term 12 to 13. The trial holder may still report G's outcome before expiry. If it loses the Scope's `claim_token`, it cannot publish that Scope's artifact. Conversely, an expired trial token invalidates the late health report. Business commits still require independent claim, evidence and version checks.

## 4. Cluster detection and recovery for model failures

The inference adapter classifies **the final outcome of one logical call** in the following order. Only the caller reports it, once. SDK retries, structured corrections, embedding batches and parent-process telemetry add no extra reports. Two 503s followed by a valid result within one call settle as one success.

| Final outcome | Effect of an ordinary call on this dependency |
| --- | --- |
| The upstream explicitly reports deployment unavailability or a rate-limit 429 confirmed to apply to the deployment's shared quota | Enter cooldown immediately, regardless of the current count |
| An ordinary upstream 500, 502 or 503 with no confirmation of deployment-wide impact | Count these codes together. Enter cooldown on the third consecutive failure |
| A model result that satisfies the contract | Reset the consecutive failure count |
| A per-user or unattributed 429, authentication or configuration error, oversized input, invalid JSON, incorrect vector dimensions, connection failure, timeout, interrupted stream or cancellation | Keep the cluster count unchanged. Handle confirmed network failures locally under section 1 |

The adapter retains a controlled failure classification before normalizing errors. Ordinary upstream 500, 502 and 503 responses qualify as dependency failures from the first occurrence. **Three consecutive failures determine only when to pause the shared dependency.** Immediate suspension requires trusted deployment error codes or shared quota metadata. A 429 or `Retry-After` alone cannot establish the affected quota. Generic `PROVIDER_UNAVAILABLE`, domain `model_unavailable`, a 503 from Core itself or missing usage alone cannot exempt an attempt. Unsent work, evidence conflicts, local limits and database errors produce no model failure report.

Carry the classification back to the Supervisor with the processing result. Decide whether to accept a cluster report independently of why work stopped. A fourth concurrent 503 can arrive after cooldown has begun. Discard the stale report while settling the affected work as a dependency interruption. A subsequent success or count expiry never retroactively charges earlier interruptions.

**Consecutive outcomes follow the database settlement order of valid reports for the same dependency.** Later calls scheduled for the same Scope and artifact count, as do independent calls by other artifacts. There is no short aggregation window or active Scope count lookup. For example, 500, success, 502 and 503 leave a count of two. Each dependency is independent. To discard stale evidence after prolonged inactivity, the count expires 24 hours after its last increment, even if cleanup has not run.

### State transitions

| Phase | Admission and transition |
| --- | --- |
| Absent or `healthy` | Admit. A confirmed shared fault goes directly to `cooldown`. The first ordinary upstream error enters `observing` with a count of one. Healthy calls create no row |
| `observing` | Continue admitting calls. The reporting node paces background retries as described below. Success restores `healthy`. A confirmed shared fault or the third consecutive ordinary upstream error enters `cooldown`. Clear the count on leaving this phase |
| `cooldown` | Defer until the deadline. One eligible operation then changes the row to `trial` in a short transaction and obtains the exclusive trial token |
| `trial` | Defer other calls. Valid success restores `healthy` and normal concurrency. A confirmed shared fault or one ordinary upstream 500, 502 or 503 restarts cooldown with twice the delay. After expiry one new holder can take over |
| Inconclusive trial | If definitely unsent or a confirmed local link failure follows dispatch, return the token to `cooldown` with the deadline set to now. Other eligible independent work can compete. The affected node follows section 1. Never replay the original call if its outcome is unknown. For other unattributable results after dispatch wait 30 seconds without doubling. If the holder disappears and dispatch is uncertain, wait for token expiry |

For the first two ordinary failures, the reporting node paces automatic background retries by dependency key. Wait at least one normal scan interval before another attempt, using the local monotonic clock. Concurrent errors do not stack delays and wake-ups cannot bypass the interval. Other nodes, synchronous callers and other dependencies continue normally. Discard the interval on recovery, cooldown or observation expiry. No per-Scope retry time is needed.

Initial cooldown lasts 30 seconds. During the 10 seconds after trial success, ordinary calls still follow the classification and thresholds above. If they trigger another pause, double the previous effective delay. Measure the interval from `recovered_at`. Changes to the count cannot extend it. Later pauses start at 30 seconds.

When starting or doubling cooldown, take the longer of the calculated delay and the remaining time in a valid shared `Retry-After` on that outcome, capped at 1,800 seconds. Only a hint confirmed to apply to the shared dependency can extend cooldown. Use common built-in constants without adding deployment settings or a global policy lease.

### Read and write limits on the healthy path

If all dependencies remain absent or `healthy` from admission through successful settlement, **each logical call uses at most one dependency query at admission and one at settlement, with no recovery writes or exclusive locks on the recovery row**. Use full primary keys and return database time in the same query. Do not create a healthy row or refresh `updated_at`. SDK retries and embedding batches do not repeat these checks. Reuse the parent control channel and request local slots together for all targets in one admission. Unrelated targets can proceed independently.

1. **Admission.** After any required authorization and claim checks, read the required dependencies together in one statement. Use the latest committed state visible to that statement on the authoritative database. An earlier transaction snapshot, a lagging replica or a previous healthy result cannot authorize dispatch. When trial slots are needed, lock the rows to change in key order in a short transaction, then recheck all prerequisites. Yield the entire operation on denial. An ordinary call that passed the final check before cooldown counts as in flight. Any reservation transaction must still commit before dispatch.
2. **Settlement.** Always settle a trial in a transaction with its token. On ordinary success, read the current state again. If there is no count to reset, this read determines settlement order and finishes the check. When a reset is needed, recheck under lock and use the order of the locked transition. For example, A starts while healthy, B and C settle 503s, A succeeds and a new call D then returns 503. The count is one. Skipping A's check would trigger a false cooldown.
3. **Writes.** Enter a recovery write transaction only for a possible change to the count, phase or trial ownership. Each node allows only one ordinary report at a time to enter a write transaction for a given dependency. Other reports wait in arrival order outside transactions, subject to the original reporting deadline. Never merge valid reports. Discard reports whose generation is known to be stale to avoid queuing for a lock after cooldown begins. Settle interrupted work independently under section 5.

### Concurrency and late reports

1. At admission, look up the row identity, generation and database time by primary key. Recheck the current row at settlement. For an existing row require the same UUID and generation. Concurrent calls admitted without a row may increment the count or reset it on success in the first generation 1 `observing` row. Even a success admitted before the first failure must check the current count at settlement. Ordinary reports cannot clear a pause once cooldown starts.
2. For recovery state changes, SQLite acquires a write lock first and MySQL-compatible backends use `FOR UPDATE`. Recheck identity, phase, count and deadline under lock. On a concurrent first-insert conflict, reread under lock. Read database UTC time after taking the lock and round deadlines up to the column's precision. Keep the generation and UUID when starting or incrementing a failure count. Resetting the count on success, pausing, acquiring, releasing, taking over or settling a trial increments the generation and replaces the UUID. Discard reports from earlier generations. Hold no transaction or row lock during network I/O.
3. Ordinary report validity and trial leases cover one logical call's execution deadline plus 60 seconds for reporting. Use the whole generation call or the sum of timeouts for planned embedding batches, bounded by the remaining task budget. Include necessary preceding work for a downstream slot acquired early. Never restart the full Worker timeout for each stage. If the batch count is unknown during preceding work, bound execution by the remaining task deadline. Recheck token validity and remaining time before use. Never spend reporting grace on execution. Promptly return unused slots with the original token when no longer needed, on early completion or when the parent confirms no dispatch.
4. Discard expired reports and never replay a report whose commit outcome is unknown. For release, takeover or settlement, verify the full key, `trial` phase, holder, generation and deadline in the same transaction. Takeover requires expiry. Release and settlement require an unexpired token. Reject old tokens and apply duplicate reports at most once. Pausing and takeover cannot retract in-flight requests. Never replay a call with an indeterminate outcome.

## 5. Existing Scope scheduling

The leader scans each `(binding_name, scope_id)` at the original interval and derives `next_attempt_at` from `last_report`. Execution nodes retain the order of request-generation, claim, domain block and authorization checks. Scheduling checks can skip work known to be unable to proceed. They cannot grant admission or a trial slot. Section 4 still applies at the call site, covering old messages, reused Workers and synchronous entry points.

### Controlling hotspots during cooldown and recovery

- **Combine checks by dependency.** When work is available, each node deduplicates known required keys and reads them in batches. Include a key in at most one scheduling check per regular scan interval. Pages, duplicate messages and Worker exits share the result. Healthy results only select candidates and never authorize calls.
- **Bound local denials.** For confirmed `cooldown`, add the remaining time returned by the database to the monotonic time at query start. A `trial` can end early. Defer background work only until the next regular scan or token expiry, whichever comes first. Apply new state immediately. Once the hint expires, let candidates proceed to admission without waiting for another scheduling check. A stale trial record cannot deny synchronous calls.
- **Filter before enqueue and claim.** Leave the intent pending and skip enqueueing work known to require a dependency in cooldown. Remove existing messages under the queue's usual rules to free capacity and skip the claim and Worker launch. Determine necessity from existing information or a bounded query for the page. Never add a query per Scope. Dream work on the same binding, work with a fallback and work with unknown requirements follow their existing paths. Local network failures still yield under section 1 so healthy nodes can take the work.
- **Reach later work.** When filtering with queue space available, read up to the normal scan page size and enqueue only as many items as fit. Advance the scan cursor past skipped rows. Stop at the last examined row when the queue fills. Preserve the round's upper bound, page delay and rotation across artifacts. Suppose one slot remains, the first 10,000 tasks require G during cooldown and task 10,001 can run without G. Pages of 100 reach that task on page 101. The next page starts at the first unexamined item.
- **Limit trial contention.** When a trial is known to be due, each node sends at most one eligible contender per dependency to the database at a time. Other calls yield promptly without holding business locks or competing in a loop. On losing the race, reuse the pause state returned by the database. Free the local slot when contention ends, including cancellation or exit. Only the database grants the unique cluster trial. After success, resume in normal scan order within existing queue capacity and Worker concurrency, without rewriting or waking all Scopes at once.

### Classifying and settling an interruption

Identify why the current work stopped, then account for costs already incurred. Only the failure that interrupted this work determines its Scope outcome.

| Outcome | Scope scheduling and business attempts | Requests and tokens |
| --- | --- | --- |
| Node backoff, cluster cooldown or loss of a trial race before admission | Yield without charging an attempt or recording a failure or block | No new reservation |
| Database disconnect, temporary pool exhaustion or local network failure on the model path | Yield on the first interruption, before or after reservation. Spend no business attempt and start no Scope delay | Retain committed reservations and recorded usage |
| Ordinary upstream 500, 502 or 503, confirmed deployment unavailability or shared rate-limit 429 | The dependency handles the first failed logical call and every failed trial. Leave the window pending without charging a business attempt | Retain costs of this and earlier stages |
| An earlier stage succeeded and a dependency pause prevents a later stage from running | Yield, preserving the business attempt and committed progress without skipping unfinished input | Retain earlier costs and add no reservation for the denied stage |
| The Scope's own input, output validation or artifact processing fails | Settle once under existing rules for window reduction, retry, blocking or review | Apply existing accounting rules |

For example, a successful full-text fallback after an optional embedding failure can still lead to normal publication. A subsequent independent business error still belongs to the Scope. An unrelated dependency outage cannot exempt a business failure. Per-user rate limits, authentication or configuration errors, unattributed timeouts and generic Worker exceptions keep their existing handling.

When a node or shared dependency failure interrupts work, the Worker returns a distinct internal `DEFERRED` result carrying the confirmed interruption reason and any identities needed for settlement. Do this before generic exception mapping, window reduction or domain block observation. The Supervisor treats this outcome as a yield even without a completion acknowledgement and avoids immediate redispatch. Synchronous callers retain their error contracts without writing background failure reports or automatically replaying requests.

Without a claim, leave the intent untouched. With a claim, the Supervisor confirms the invocation has stopped. In one transaction it settles any budget as described below and calls `release(report=None)` with the original `claim_token`. Preserve pending work, concurrent requests, `last_report`, `report_generation` and the original `next_attempt_at`. Never acknowledge unfinished work, reset prior business failures, record a dependency pause as `blocked` or extend `claim_expires_at`. A former holder cannot modify its successor's records.

### When work resumes

Each layer tracks only its remaining wait. The Scope retains any existing business failure delay or domain restriction. Nodes and dependencies use the timers in sections 1 and 4. For a candidate node, convert deadlines on their respective clocks to remaining durations. Take the **maximum** of the waits for the original Scope due time, takeover of an outstanding claim, local connectivity and admission or trial of the required shared dependencies. Recovery at one layer never restarts another timer.

For a due, unblocked request with an available claim, sufficient allowance and execution capacity, the leader enqueues work normally on the next regular scan. The only pending task can run the trial itself. Use a successful trial result directly in that task without an extra call to verify recovery. Other work continues in normal scan order. No new request, manual flush, restart or mass wake-up is needed. Add no Scope timers, retry counters or scheduling caches.

### Preserving Topic attempts and costs

Retain the window authorization, budget table and administrator retry receipts from [RFC 2018](2018-topic-memory-recovery.md). Check the three business attempts separately from the reservation limits of 512 requests and 64,000,000 tokens. Accumulate requests and tokens under existing reservation rules. Record actual usage separately under its existing contract. Missing usage cannot establish zero cost. Recovery never refunds reservations.

1. **Before the call.** Perform a read-only projection before `TopicMemoryWorkBudget.begin()` to determine the first call and known required downstream dependencies. Distinguish query and document embeddings. Full-text search can still require vector indexing. Preserve commit validation for empty projections and existing treatment of deterministic local rejections.
2. **Admission and reservation.** Acquire local slots in a stable order outside the transaction. In one short transaction, lock the Source head, cursor, intent and budget in order, revalidate the claim, cursor and allowance, then check dependencies and acquire necessary trial slots under section 4. If the need to compete first becomes apparent inside the transaction, roll back, obtain the local contention slot outside the transaction, then reenter at most once and revalidate. Reuse these locks and checks for `begin()` and the first `reserve()`. Dependency denial rolls everything back and returns slots without creating or changing budget rows or diagnostics. Dispatch the first call only after commit. Ordinary calls need no repeat lookup of just-verified healthy dependencies. Trials still require a token and remaining time check before dispatch. Later stages recheck dependencies and held tokens before reserving more. Never hold locks while waiting for interprocess communication or model calls.
3. **Dependency interruption.** For a started attempt, use the existing `pc_topic_memory_work_budgets` row. Before generic failure handling, verify the original `claim_token`, window cursor, `holder_id` and `attempt_id` in a transaction. Only for a matching unsettled attempt, set `finished_at` and a dedicated `last_error_code` such as `dependency_interrupted`. Where stage identification is needed, use controlled codes distinguishing generation, query embedding and document embedding. Recheck that stage against current configuration on reentry. Leave `failure_code`, `requests` and `tokens` unchanged. Release the claim without a report in the same transaction. Duplicate settlements have no effect. Late results cannot overwrite completed attempts, block snapshots or a new holder.
4. **Remaining attempts.** Reuse the single-attempt adjustment already used by `head_conflict`. If the current attempt settled as a dependency interruption, effective attempts spent equal `attempts - 1`. Apply at most one adjustment across both reasons and retain the positive stored count constraint. The next `begin()` writes effective attempts spent plus one to `attempts`, assigns a new `attempt_id` and clears the marker. Repeated interruptions keep reusing the same opportunity. For example, after two prior business failures the row stores 3 during the next attempt. An interruption leaves the effective count at 2 and the next invocation still uses attempt 3.
5. **Resumption or blocking.** Worker preflight, attempt start, scheduling, status reads, block observation and administrator retries use the same effective count to check exhaustion. The stored count alone cannot establish a block while the final attempt is running. An interrupted window with remaining allowance stays `pending` without a block snapshot. Exhausted business attempts still produce `window_attempt_limit`. Reaching either request or token reservation ceiling still blocks with `window_provider_budget_exceeded` and requires administrator authorization. Retain the original counts in snapshots and existing receipts. Never retroactively classify historical `model_unavailable` errors or old blocks as dependency interruptions.

If settlement loses database connectivity, reconcile and finish settlement on reconnect under section 1 before releasing the claim. Read back after a lost commit reply to prevent duplicate adjustments. Never automatically replay an external call with an unknown outcome. Process loss or lease expiry alone cannot establish attribution. Without reliable interruption evidence, existing takeover and budget protections apply. Publication still requires a valid claim, cursor and version checks. A trial token cannot authorize publication. Other artifacts stay outside the Topic budget table.

## 6. Maintenance, cleanup and upgrades

Scheduling mode changes, Atomic Memory maintenance and Topic Memory maintenance can all revoke old scheduling leases in bulk. On the extended layout, every revocation statement must restrict writes to **scheduling keys** with **`recovery_state IS NULL`** and preserve its existing conditions. Include groups from before the switch, even for retired artifacts. Expiry or nullability alone cannot identify the row type.

| Operation | Requirement |
| --- | --- |
| Initialization and startup | Verify the layout and completed Processing bootstrap before creating any recovery row. Readiness must reject startup if the new column is missing. The Processing marker alone cannot establish the layout |
| Existing database upgrade | Register the DDL in cumulative Server revision `000` together with SQLite and MySQL-compatible snapshots, native recovery layouts and all sources and profiles. Existing scheduling rows read `NULL`. Adding the column leaves holders, terms and deadlines intact and requires no business data transfer or backfill |
| Historical migrations and standalone maintenance | Register the exact four-column and five-column layouts. Historical steps run on the old layout without referencing a missing column or changing frozen scripts. Standalone Topic maintenance must recognize `leases_v0` and the extended layout and select the appropriate revocation statement. Reject unknown layouts and reserved-key conflicts before writing |
| Deployment | Follow the [migration guide](../docs/operate/database-migrations.md) to stop writers, back up, plan, apply, verify and start compatible instances together. Older nodes can bypass admission and old maintenance tools can overwrite recovery records. Mixed versions and direct downgrade are unsupported |
| Cleanup | Scan by recovery key prefix in batches. Delete only `healthy` rows unchanged for at least 24 hours or `observing` rows with expired counts. Recheck key, phase, generation, holder and time under lock. Expired cooldowns and trials permit competition or takeover only. Keep scheduling rows untouched and table scans off the call path |

If coordination reads fail, defer the managed call and handle connectivity under section 1. Failure to persist a health report after dispatch leaves the business result intact without replay. Follow the [observability guide](../development/observability.md) to distinguish node backoff, cluster cooldown, trials and recovery. Record dependency type, failure stage, reason and delay. Exclude credentials, connection addresses and business content. Keep Scopes, execution identities and dependency fingerprints out of metric labels. Queue protocols, OpenAPI, public SDK signatures and CLI remain unchanged.

## 7. Acceptance

| Scenario | Observable result |
| --- | --- |
| Concurrent connection errors, scan notifications, child exits and late results | Advance once per round. Verify jitter bounds, the 30-second cap and a single probe. No busy loop during a wait. Other targets, required renewals and reaping continue |
| One or all nodes lose database access, pool exhaustion, failed renewal and lost commit replies | No new calls without verification. After reconnecting, old terms cannot dispatch, replaced holders cannot commit and acknowledged generations stay complete. Lock contention and access denial do not count as disconnects |
| A disconnect interrupts release of a pure deferral or settlement after reservation | On the first cycle after reconnection, reconcile, settle and release. Keep reservations without writing a Scope failure. Cover lost commit replies, duplicate settlement, loss of authority and takeover. No double adjustment, unintended claim release or lost business failure |
| Database queue capacity one, both nodes online, A's first connection is refused, B has spare capacity and polls normally | Cover refusal before and after reservation. A backs off locally and returns an unused trial. Preserve the old report, due time and effective count. A cannot reclaim the message on its own put or wake-up. B handles the sole request after redelivery. With no healthy node verify no busy loop or obstruction of unrelated work |
| Synchronous calls and spawned Workers share a failing path and receive a 503 on reconnection | Enforce the same local probe limit. The 503 confirms connectivity and counts once under the model rules. Background work spends no business attempt. Never replay synchronous calls automatically |
| Trial interruption, slow generation holding a downstream embedding slot and multiple embedding batches | Return definitely unused slots. After a local disconnect following dispatch, admit independent competition without replaying the original call. With no outcome after holder loss, verify expiry, takeover and rejection of late reports. Check preceding work, per-batch timeouts and remaining execution time |
| Column addition, repeated upgrade, leader change, renewal, shutdown, mode switch and both memory maintenance paths | Adding the column preserves all prior scheduling values. Revocation during cooldown and trial leaves recovery rows byte-for-byte unchanged. Recovery and cleanup leave scheduling terms and deadlines intact |
| Mismatched key and field, unknown version, incorrect nulls, recreation after cleanup, late reports | Invalid rows cannot be taken over, overwritten or deleted. Old tokens cannot affect new rows. Other groups and dependencies remain unaffected |
| Ordinary 503, 502 and 500 failures on one dependency come from one Scope or different artifacts, with three HTTP requests in the first call | Counts one and two, then cooldown only on the third. Verify local background pacing despite wake-ups. None of the three adds Scope backoff or spends a business attempt. A late fourth concurrent 503 also spends no attempt |
| The same task has 120 seconds of Scope delay, four seconds of local path delay and 30 seconds of cluster cooldown remaining, with no other contention or block | Eligible to compete at second 120 without another 34 seconds. Separately, work already due and deferred solely by a pause can be enqueued on the next scan after recovery without manual intervention. Time trial eligibility, restored health, claim, first outbound call and cursor advancement separately |
| First result is confirmed deployment unavailability, a shared rate-limit 429 or an unattributed 429 | The first two pause immediately. Check shared `Retry-After`, invalid hints and the cap. An unattributed or per-user 429 leaves the count unchanged |
| Two ordinary failures followed separately by success, invalid output, success on another dependency or 24 hours of inactivity | Success resets the count. Invalid results and other dependencies leave it unchanged. After expiry the next failure starts at one. Include final SDK retry success and a successful call admitted concurrently that breaks the streak |
| Eight sequential synchronous Scope flushes, three HTTP requests per ordinary final 503 | Nine outbound requests during the outage, no cursor movement. On recovery, retry through another instance, advance each cursor once and verify zero outbound calls on repeat |
| Concurrent first failures, trial contention, process loss, late reports and leader change during cooldown | One row per dependency, one valid token at a time, successful takeover and no stale success clearing a newer pause. One ordinary 503 fails a trial. After trial success one ordinary 503 counts once, while three consecutive failures within 10 seconds double the delay |
| Background queues and synchronous entry points, including lost or duplicate messages and stale claims | Cover the default in-memory queue and the database queue. Avoid repeated Worker startup when a required dependency is known to be paused. Compare request counts, raw reports, generations, cursors and next attempt times across deferral. Scope delays and cluster cooldowns survive restart and eligible work resumes automatically |
| Two Topic Memory windows each have one attempt left and compete for a known required embedding trial | Only the winner begins generation. The other window retains its attempt, request and token counts. Verify mode changes, administrator retries, repeated receipts and commits without model calls |
| Topic has one attempt left and another caller triggers cooldown after healthy preflight | Cooldown before first admission means no dispatch or charge and intact budgets and diagnostics. After admission retain committed reservations. Denial of a later embedding stage leaves one attempt without adding an embedding reservation |
| The only Topic window receives three ordinary 503s and one failed trial, then succeeds | Run once with three attempts left and once with just one. After every interruption, verify `pending`, unchanged remaining attempts, report generation and due time, and growing reservations. Cover restart and leadership change. A successful automatic trial advances the cursor exactly once without administrator retry |
| Dependency interruptions alternate with window errors, including successful optional embedding fallback, invalid output, head conflicts and historical errors | Business failures still count and back off. Three retryable business failures can still trigger `window_attempt_limit`. No double adjustment or overwriting of existing diagnostics, blocks or receipts |
| Reach request and token reservation limits separately | Even with zero effective attempts spent, `window_provider_budget_exceeded` still blocks. Preflight, status and administrator retry checks agree. Model recovery cannot bypass authorization |
| Upgrade from released versions and send healthy traffic to one shared dependency or separate dependencies | Verify upgrades and repeated checks on all three backends. For both absent and healthy rows, verify at most two dependency queries per successful call, zero recovery writes and no exclusive recovery locks. Concurrent success still resets the count. Topic avoids duplicate locks and reservations |
| 10,000 requests known to be paused precede eligible work on the same binding with one queue slot free | Verify both queues advance by page and reach later work. Count scheduling checks by node, dependency and scan interval. During known cooldown, these requests cause no new enqueues, claims, Worker starts or reservations. Old messages cannot fill the queue indefinitely |
| Multiple nodes report ordinary 503s concurrently, followed by trial success, failure or process exit after cooldown | Allow one concurrent ordinary report write transaction per dependency per node. Late ordinary reports cause no further writes after cooldown starts. At most one concurrent trial contender per node and one valid cluster trial per dependency. Cover expiry between scans, first noticing expiry inside a transaction, early recovery and continued progress of unrelated dependencies and scheduling renewals |

Compare master and the candidate with identical inputs, model latency, node counts and concurrency. Alternate the order across repeated runs for healthy traffic, concentrated failures and backlog recovery. Measure throughput, end-to-end P95 and P99, database round trips, writes, lock waits, interprocess communication, queue reads and writes, idle Worker churn, peak outbound traffic, recovery time and duplicate publications. Report wait time for unaffected work separately.

### Evidence and limits

On one host, eight processes each used one connection. Each pair of short transactions read an existing healthy row to represent admission and successful settlement. Alternating write locks and ordinary reads over four runs gave the following medians. On OceanBase CE 4.3.5.6 each process ran 120 pairs per run. With one shared key, P95 per pair was 40.07 and 6.31 ms respectively. With eight distinct keys it was 9.77 and 5.55 ms. On SQLite WAL each process ran 2,000 pairs per run. For one shared key, throughput was about 24,900 and 92,700 pairs per second respectively, with P95 of 0.050 and 0.090 ms. Both backends exercised a concurrent success resetting the count, eight ordinary failures producing only three effective updates and a stale success unable to end cooldown. These isolated SQL experiments excluded the model, interprocess admission and full budget transaction.

On SQLite, the existing `scan_schedule()` read from 10,002 pending requests with the first 10,000 designated as paused and one selection allowed at a time. Page sizes of 1 and 100 took 10,001 and 101 pages respectively to find the first eligible item. Both scans resumed at the next item and selected the first item after recovery on a new pass. This exercise covered pagination and cursor progress only. It did not run dependency identification, queue delivery or Workers.

Two Supervisors in one process used OceanBase CE 4.3.5.6, a database queue, separate local forwarders and a three-second scheduling lease. Test Workers only verified claims and acknowledged requests. After A lost connectivity, B took over in term 2 and acknowledged a request. With both paths down for four seconds, a control request inserted through an independent connection remained pending without a claim or failure report. After reconnecting, A acknowledged it in term 3. Each request started one test Worker. This experiment verified the existing scheduler's recovery from disconnects. It did not simulate a database process crash or exercise the proposed local retry timing.

With the existing scheduler, two Supervisors in one process used controlled TCP Workers and an OceanBase database queue of capacity one. A recorded a connection refusal as a real failure and stopped. B processed another Scope about 0.90 seconds after the refusal, but started the original task only after 32.94 seconds. This demonstrates the effect of a Scope failure report on a healthy successor. It did not test sustained competition between live nodes.

Separate single-Scope Atomic Memory and Topic Memory runs used the existing scheduler, SQLite, spawned Workers and a controlled HTTP model. The model recovered immediately after the third failure settled. Atomic Memory had a 106.41-second delay and sent its next request 122.09 seconds after recovery. Topic Memory exhausted its attempts. About 102 seconds of delay remained after administrator authorization, and the cursor advanced 112.90 seconds after acceptance. These measurements show the impact of charging model failures to the Scope in the existing processing path.

A separate SQLite prototype extended effective attempt counting in an isolated copy. It supplied three 503s, a failed trial and a success directly. After four interruptions, the window that began with three attempts still had three, and the window that began with one still had one. Report generations stayed unchanged. Each window reserved an additional eight requests and 4,000 tokens. Simulated success advanced both cursors from zero to one. Reaching either request or token limits still blocked processing. This exercise covered budgets, status, claims and cursor writes without running classification, timers, automatic scheduling or full artifact publication.

On the [master baseline](https://github.com/oceanbase/powercontext/commit/018351200f1a13291c3662cd6b0486fb31d8b81c), an ordinary leadership change preserved a cooldown record inserted after adding the column in an isolated SQLite database. Switching from global to dedicated scheduling with the existing migration changed its recovery generation from 7 to 8 and brought the deadline forward. The existing standalone Topic maintenance validator also rejected the five-column layout. Both paths require adaptation.

Separate SQL experiments ran on SQLite and OceanBase CE 4.3.5.6. Adding the column preserved the original values of `global` and `artifact:memory` and both new fields read `NULL`. Restricting revocation to scheduling keys and null payloads preserved cooldown and trial rows and two controls with mismatched keys and fields. Of eight concurrent connections on one host, none obtained a token during cooldown, one succeeded at the deadline and one took over after expiry. Expired, superseded and duplicate success reports had no effect.

In an isolated SQLite example, a single Scope received simulated ordinary 503, 502 and 500 outcomes at seconds 0, 30 and 90. The count went from one to two, then cooldown lasted until second 120. The example also verified accumulation across artifacts, reset on success, immediate pause on a shared rate limit, expiry and dependency isolation. It supplied call outcomes directly without running an SDK or scheduler.

A separate admission experiment used two Core instances in one process, SQLite and a controlled HTTP model. For eight Scopes calling `POST /v1/memory/flush` sequentially, outbound model requests during the outage fell from 24 to nine. After 31 seconds, manual retries through the other instance advanced all eight cursors from zero to one. With eight initial calls admitted concurrently, that first batch still sent 24 requests. During cooldown the second batch dropped from 24 to zero. This experiment tested only call suppression and recovery across multiple Scopes. The full migration chain, automatic background recovery under the proposed backoff rules, multi-host throughput and live model services remain unverified.

# Drawbacks

A restart loses local backoff progress and pending release records. Outstanding claims still follow existing takeover rules. Simultaneous restarts may cause an initial connection spike. The database queue gives other consumers time to act without guaranteeing a particular winner. If only the affected node is available, path verification may take one extra pop interval. A Scope business failure can still cause up to 30 minutes of backoff per round. A prolonged dependency outage can exhaust the request or token allowance and require human authorization. A successor may repeat an external call sent during a failure. Business commit checks cannot eliminate duplicate billing risk.

Sharing the table requires every maintenance path to recognize both row types. Retired deployments that never recover can leave records behind. Managed calls read dependency state at admission and check for concurrent failures when settling a success. Simultaneous failures contend on the same row. If a provider repeatedly returns an ordinary 500 for one particular input, three independent failures from one caller could pause a healthy shared deployment. Endpoint aliases and credential rotation split observations. Restoring concurrency immediately after trial success can overload the upstream again under a large backlog.

# Rationale and alternatives

Nodes cannot reliably update shared state while disconnected from the database. A model network failure may affect just one path. Local backoff lets healthy nodes keep working. Recovery uses durable intents and committed progress without an additional retry list.

Business attempts bound repeated processing of the same input. Request and token limits bound external costs. Separate accounting lets a window with one remaining attempt resume after recovery while limiting total cost during a prolonged outage. Waiting until the third failure to exempt an attempt can already exhaust the window. Resetting all counts on recovery would erase prior business failures. Counting consecutive outcomes per dependency requires neither an active Scope count nor retroactive changes to other windows.

The lease table already has a unique key, holder, generation and deadline for coordinating a single trial. One nullable field lets instances combine distributed failure evidence and retain cooldown progress. A dedicated table simplifies maintenance isolation but requires another schema to manage. In-process counts miss distributed failures, state attached to a scheduling group depends on leadership or mode changes, and Scope failure reports clear on successful acknowledgement. A separate dependency key lets each kind of state follow its own lifecycle.

# Prior art

[Recovery discussion #3424](https://github.com/oceanbase/powercontext/pull/3424) and [#2128](https://github.com/oceanbase/powercontext/issues/2128) discuss shared model failures. [Distributed processing RFC 3175](3175-distributed-artifact-processing.md) and [Supervisor RFC 1515](1515_artifact_processing_supervisor.md) define queues, scheduling leases, claims and commits. [Topic Memory recovery RFC 2018](2018-topic-memory-recovery.md) and [inference budget RFC 2127](2127_inference_budget_contract.md) constrain window authorization and per-request costs respectively.

# Unresolved questions

How do the local retry cap and jitter affect recovery latency and peak reconnections across cluster sizes and outage durations? Under low traffic and heavy concurrent backlog, how often do the three-failure threshold, 24-hour idle expiry and doubled delay for a relapse within 10 seconds cause false pauses, missed incidents or repeated pauses?

# Future possibilities

If sustained congestion follows recovery in measured workloads, consider gradual traffic restoration per dependency. Explicit shared quota mapping, Gateway route failures, oversized inputs and cross-artifact window budgets can be evaluated independently.
