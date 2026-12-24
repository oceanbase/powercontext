---
title: "RFC 0000: Node and cluster backoff and automatic recovery for artifact processing"
description: "Three consecutive ordinary 5xx failures pause only the affected node. Only confirmed shared faults trigger cluster cooldown. Scope attempts are preserved and costs still accrue."
---

- Proposal Name: `cluster_dependency_backoff`
- Start Date: 2026-12-24
- RFC PR: Pending
- Tracking Issue: [#2128](https://github.com/oceanbase/powercontext/issues/2128)

# Summary

**Starting with the first node or shared dependency failure, affected background work stays pending without spending a Scope attempt or triggering Scope backoff.** Retain incurred request and token costs and committed reservations. Scope failures follow existing scheduling rules. Automatic resumption requires verifiable attribution, successful settlement and remaining allowance.

**Three consecutive ordinary upstream 5xx failures trigger backoff only on the affected node. Only a confirmed shared fault triggers cluster cooldown.** Each node counts failures per dependency. Topic also limits retries per processing stage. On a healthy cache hit, ordinary admission, success, failure and local trials require no per-call Lease reads or writes.

Nodes refresh active dependencies in batches about once a second. A cluster pause can take one to two seconds to propagate. The parent instance controls local trials. Only the database can grant and settle the exclusive cluster trial. Core adds one nullable field, `recovery_state`, to `pc_artifact_processing_leases`. Scheduling leases and recovery records have independent lifecycles. No new table or historical backfill is needed.

# Motivation

When node A loses database access, it cannot persist a shared failure record and needs a local timer to reconnect. Even with the same model endpoint and credentials, A and B may reach different backends through different network paths. An upstream 503 establishes that the request on A failed. A cluster pause would also stop B even if its calls still succeed.

[Existing scheduling](3175-distributed-artifact-processing.md) already records failures for each `(binding_name, scope_id)` in `pc_artifact_processing_intents.last_report`. The leader uses `next_attempt_at` to determine when work is due. Failures use exponential backoff starting at 30 seconds with deterministic jitter and a 30-minute ceiling. Domain blocks normally get a check every five minutes. Leadership changes, restarts and additional ordinary requests preserve the basis for the delay.

A Topic Memory window has at most three business attempts. Charging three upstream 503s to the window could exhaust the only candidate for a trial just as local backoff starts. Even with attempts preserved, repeated processing can exhaust request and token limits if an earlier call succeeds every round and clears failures at a later stage.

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
| Only A receives three consecutive ordinary 503s from G | A pauses its own calls to G. B continues and the Lease stays unchanged | A tests with one real task when due. B can succeed before A recovers |
| G explicitly reports that the entire deployment is unavailable | The reporting node pauses immediately. Peers stop admitting work when they learn of the pause or their local permission expires | After cooldown, the cluster admits one valid trial at a time |

## One Topic window receives repeated 503s

The only Scope has one pending Topic Memory window whose first stage needs generation deployment G. Node A runs the work. The window has three business attempts left and enough request and token capacity. Committed reservations accumulate across rounds. Timing examples omit call duration and timer jitter.

| Time | Event | State of G | Business attempts left in the window |
| --- | --- | --- | --- |
| Second 0 | A first calls G and receives an ordinary 503 | A counts one locally, no Lease write | 3 |
| Second 3 | A receives another ordinary 503 | A counts two locally, no Lease write | 3 |
| Second 6 | A receives a third ordinary 503 | Only A cools down for 30 seconds. No Lease write | 3 |
| Second 20 | A receives a duplicate message | Same local wait, no outbound call or new reservation | 3 |
| Second 36 | The window wins the local trial and receives another 503 | Only A waits another 60 seconds. Its next trial is due at second 96 | 3 |
| Second 96 | The window succeeds on its next trial and publishes the artifact | A restores normal concurrency | Cursor advances once and the window completes |

No other Scope, manual flush or administrator retry is needed. If the window already had two failures of its own and its original delay had expired, it would retain one attempt throughout the first five rows. If G recovers after the first 503, the next eligible call can complete without waiting for a third failure.

Work using only healthy embedding deployment E and reviews requiring no model continue during cooldown. If the first call confirms a shared rate limit on G with a valid `Retry-After` of 120 seconds, cooldown starts immediately and lasts until second 120. No synthetic probe runs without eligible work.

## Two nodes share one model

A and B each fail twice on G. B then succeeds and A receives another ordinary 503. B resets its count and A reaches three. Only A pauses calls to G. With a database queue, B can complete the work A yielded after normal redelivery. Even as leader, A keeps enqueueing work for B. If the work is complete by the time A recovers, A sends no further request for it.

If the first result confirms a shared fault, cluster cooldown starts at second 0. A acquires the cluster trial token at second 30 and receives an ordinary 503 at second 31. A backs off locally and returns the token. B can compete immediately and restore cluster health with a successful trial at second 32. A still waits locally until second 61. If A is the only node, it applies to the database again at second 61. One Scope is sufficient for recovery.

## An earlier Topic stage succeeds while a later one keeps failing

Each round uses G for `probe` and then `global` in the same window. The first succeeds and the second returns an ordinary 503. The local streak for G ends each round at one, but `global` has failed three times in a row. Only the `global` stage on G pauses on this node. Before retrying the window, check the stage where it stopped. While that stage must wait, yield without repeating `probe` or reserving its budget. Other work needing only `probe` can still run.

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

Check local connectivity, the model dependency and applicable stages before verifying cluster state. Send only when all permit it. Return unused slots promptly on denial without waiting under a lock. A trusted upstream HTTP response establishes connectivity. A 503 still follows section 4 independently and cannot establish model recovery.

### Yielding when the local node cannot run the work

When a path is unreachable or a local dependency or stage is waiting under section 4, the consumer yields the affected work under section 5 and continues with the rest of the batch. Use normal scans for redelivery and avoid immediate redispatch loops.

- **Database queue.** Even during local backoff the leader keeps enqueueing work for healthy nodes. For a known required dependency or restricted stage, from local restriction until verified recovery, check `put_at` before conditionally deleting the candidate message. Give other nodes one full normal pop interval from actual enqueue time. Timer expiry, the node's own put, wake-ups and Worker exits cannot bypass this interval. If nobody takes the message, the node can pop it normally and compete for a trial if eligible, or yield and free capacity. Check requirements known only at execution at the call site. Keep consuming other work on the binding.
- **Default in-memory queue.** Local model failures do not trigger an election. Only the leader can consume its queue. Keep intents for known restricted work pending without enqueueing it. The current leader rescans when the local wait ends or leadership changes under existing rules. Work that needs neither the model nor the restricted stage continues.

## 2. Managed model calls and dependency scope

The cluster boundary is a shared Server database. A versioned digest identifies the capability (generation or embedding), provider, normalized endpoint, model deployment and effective account or credential identity. Different artifacts using the same deployment share a key. Different credentials, deployments and capabilities recover separately. Loopback endpoints also distinguish hosts. Derive identity only from trusted configuration. If stable identification is impossible, avoid merging unknown services or creating a shared row. Confirmed dependency failures still follow section 5. Pace background retries locally by configured target.

| Entry point | Handling |
| --- | --- |
| Built-in Source processing for Atomic Memory, Topic Memory, Experience and Profile | Check managed generation and embedding calls through the parent instance when needed. Workers keep their own business database connections without forwarding calls through the scheduling leader |
| Synchronous Memory / Profile flush and Experience incubate | Use the same call check as background processing. Return the existing model-unavailable error during a pause without creating an implicit retry task |
| Topic Memory flush | Continue to accept asynchronous requests. Check the dependency at execution. Acceptance cannot clear a pause |
| Reads and retrieval, readiness checks, explicit generation, Dream, plugins and the optional Gateway prefix route | Retain their own execution contracts outside counting and trials in this phase. A fallback to managed ordinary extraction checks its own deployment |

The processor checks authorization, selects the kind of work and determines whether it needs a model. Check generation and embedding separately. Cache hits, empty windows and pending reviews with no outbound call consume no trial. A valid model response counts as a dependency success even when the business decision is to skip a write, request review or reject publication on conflict. Keep dispatch available for the rest of a family or binding, including Dream work on the same binding.

## 3. Two kinds of rows in one table

The schema requires a single change.

```sql
ALTER TABLE pc_artifact_processing_leases ADD COLUMN recovery_state BLOB NULL;
```

Each scheduling group occupies one row. Each dependency that has triggered cluster cooldown occupies a separate row. For 100,000 Scopes using the same generation and embedding deployments, those two dependencies add at most two rows. Keep recovery state off the `global` and per-artifact scheduling rows.

| Field | Scheduling lease | Dependency recovery record |
| --- | --- | --- |
| `supervisor_group` | `global` or `artifact:<family>` | `dep:v1:<digest>`, one key per dependency |
| `holder_id` | Scheduling leader identifier | A fresh UUID for each trial. In other phases a random UUID grants no authority |
| `supervisor_generation` | Term of this scheduling group | Independent generation of this dependency, starting at 1 |
| `lease_expires_at` | Existing single-process or distributed lease rules | Earliest trial time during cooldown, token expiry during a trial, otherwise `NULL` |
| `recovery_state` | Always SQL `NULL` | Non-null, versioned UTF-8 JSON bytes |

Encode the SHA-256 digest of the normalized dependency identity using lowercase Base32 without padding. Its 52 characters plus `dep:v1:` total 59, within the existing 64-character key limit. The key excludes Scope, artifact, binding and scheduling group. The same deployment still resolves to the same row after a switch from global to dedicated scheduling.

`recovery_state` stores version `v=1`, the current `phase` and last change time `updated_at`. The only phases are `healthy`, `cooldown` and `trial`. Cooldown and trial retain the effective delay `cooldown_seconds`. After trial success retain the delay and `recovered_at` to detect relapse within ten seconds. Read holder, generation and deadline only from table columns. Never store node counters, ordinary call results, Scope identities or digests, plaintext credentials, input, model output, cursors or window budgets.

### Independent lifecycles

The persistence layer exposes separate scheduling and recovery operations. They may share database clock and locking primitives. Recovery must never call scheduling election, renewal or revocation methods. Enforce each write condition in the database to guard against concurrent changes after a read.

- **Scheduling** accepts only valid scheduling groups with `recovery_state IS NULL`. Single-process startup, election, renewal, term checks, leadership loss and shutdown revocation target the specific group and retain existing holder and term checks. Scheduling heartbeats cannot renew trials. Leadership changes cannot clear a pause.
- **Recovery** accesses only the exact dependency key with `recovery_state IS NOT NULL`. Core instances using that dependency compete for a trial, including API instances without a Supervisor. Trials have no heartbeat. After process exit, another caller can take over at expiry. Recovery cannot elect a leader, extend a term or revoke scheduling authority.
- **Invalid rows** require checking the key and field together after lookup. On a mismatch, unknown version, corrupt payload or inconsistent phase and deadline, reject the operation for that key and record a diagnostic. Never treat the row as absent, overwrite it, fall back to a scheduling lease or clean it up automatically. Other keys continue operating.

For example, while G's trial holder has a generation 8 token, `global` changes from term 12 to 13. The trial holder may still report G's outcome before expiry. If it loses the Scope's `claim_token`, it cannot publish that Scope's artifact. Conversely, an expired trial token invalidates the late health report. Business commits still require independent claim, evidence and version checks.

## 4. Local backoff and coordination of confirmed shared faults

### Classification and consecutive failures

Each Core instance keeps local state per full dependency key. Synchronous entry points, scheduling groups and both new and reused Workers share that state. The parent receives outcomes over the section 1 control channel and processes them in arrival order per dependency. Different Scopes and artifacts can contribute on the same node. One Scope can trigger local backoff on its own. Nodes neither aggregate failures nor exchange ordinary successes.

Count only the inference adapter's **final outcome for a logical call**, once per call. SDK retries, structured corrections and batches within one embedding call do not count separately. If the first two HTTP attempts return 503 and the final result is valid, reset the count once for success.

| Final outcome of an ordinary call | Scope of action |
| --- | --- |
| A trusted upstream explicitly reports unavailability of the entire deployment or a rate-limit 429 confirmed to apply to shared quota | Compete to write cluster cooldown on the first confirmation |
| Ordinary upstream 5xx, counting 500, 502 and 503 together in this phase | Pace the first two failures locally. The third consecutive failure starts only local cooldown. No number of these failures or affected nodes triggers a cluster cooldown write |
| A model result that satisfies the contract | Clear this node's ordinary dependency count. Handle Topic stages separately as described below |
| Per-user or unattributed 429, authentication or configuration error, oversized input, invalid JSON, incorrect vector dimensions, connection failure, timeout, interrupted stream or cancellation | Leave counts unchanged. Handle confirmed connectivity failures under section 1 |

Before normalizing errors, the adapter must verify provider-defined structured codes and their scope. Starting or extending cluster cooldown requires evidence covering the deployment or shared quota for this dependency key. Free text, an HTTP status alone, `Retry-After`, generic `PROVIDER_UNAVAILABLE`, domain `model_unavailable`, a 503 from Core itself or missing usage cannot establish a shared fault. An upstream 503 of unknown scope counts as an ordinary 5xx. A 504 retains its timeout semantics. Other unlisted status codes keep their existing handling. Unsent calls, local limits and database errors do not contribute to model counts.

### Local backoff for dependencies and Topic stages

- **Local counts.** Three consecutive ordinary 5xx failures pause ordinary calls to that dependency on this node. Topic also keeps a bounded set of local counts by dependency and existing operation stage, such as `probe`, `global`, `planner`, query embedding and document embedding. Three consecutive interruptions of a stage due to ordinary 5xx failures pause only that stage on this node for this dependency. Neither counter uses a Scope, window, batch or input key. Pausing all managed entry points on this node requires three consecutive failures of the dependency itself.
- **Stage outcomes.** Count an interruption of the same stage at most once per round. In a multi-batch stage, early successes cannot clear the previous round's failure. Clear that stage only after all its required calls succeed. Success elsewhere, including on another node, or a stage never reached cannot reset it. A denial, skipped stage or bypass through fallback adds no failure. Settle each dispatched logical call independently for the dependency.
- **First two failures.** Wait at least one normal scan interval before another automatic background attempt on the affected local target. Pace Topic by stage and other work by dependency. Synchronous entry points bypass this short delay but respect local cooldown. Use a monotonic clock and prevent wake-ups from bypassing the delay. A count below threshold expires 24 hours after its last increment. Restart or configuration removal discards the relevant local state. A Worker exit or leadership change alone does not reset it.
- **Cooldown and trial.** Start with 30 seconds. When due, admit one eligible task to test that local target. A dependency trial covers one logical call. A stage trial covers one execution of that stage. Success clears the corresponding wait. Another ordinary 5xx during a trial doubles that target's delay from the failure time, capped at 1,800 seconds. Background contenders may stagger by up to one second after each deadline, without resampling on every scan. Send no synthetic probe without eligible work.
- **Concurrency.** The parent verifies the round, holder and execution deadline for each local target. After cooldown starts or the trial holder changes, earlier results cannot reset, extend or advance the new round. Return an unused slot promptly on confirmed non-dispatch or when no longer needed. An inconclusive result cannot establish recovery. Allow new independent work to try only after confirmed completion or slot expiry, with at least one scan interval between background attempts. Never replay an original call whose outcome is unknown.

**The threshold governs subsequent admission only.** Settle the first interruption under section 5. A count below threshold, a lost write race or an expired result cannot change why work stopped.

### Node cache and periodic refresh

- **Read.** Stagger Core instances, including API-only instances. About once a second, batch full primary-key reads of the latest committed state, identity, deadline and database time from the authoritative database for recently used dependencies and those with pending work or calls in flight. Stop polling idle keys and avoid table scans. On first use or expiry, concurrent requests for a key share a time-bounded refresh. Workers do not poll independently. Scheduling renewals never refresh dependencies.
- **Admit.** A confirmed absence or `healthy` row on the authoritative database grants local permission for at most two seconds from query start on a monotonic clock. After authorization, connectivity and local pacing checks, verify permission before dispatch. Ordinary outcomes cannot extend validity. On refresh failure, corrupt data or control channel loss, invalidate affected permissions immediately and yield until verified. A cooldown trigger, trial transition or newer refresh invalidates older reads in flight.
- **Isolation.** Permission expiry, refresh, a cluster generation change and a successful trial on another node cannot clear local waits or counts. Shared reports must match the shared identity at admission. Check the local round independently for local outcomes. A healthy cache cannot bypass a local wait. Local success cannot bypass a cluster pause.
- **Propagate.** Allow one to two seconds from committed cooldown until peers stop admitting calls under old permissions. Stop ordinary admission as soon as the node learns of cooldown. Reservations and dispatch can still occur during propagation. Previously admitted calls may finish.

### Cluster cooldown and exclusive trial

| Phase or trial outcome | Admission and transition |
| --- | --- |
| Absent or `healthy` | Admit under local rules. Compete to write `cooldown` only on a confirmed shared fault |
| `cooldown` | Defer until due. One locally eligible task then changes the row to `trial` in a short transaction and obtains the exclusive cluster token |
| `trial` | Defer other calls. Only the holder can settle before expiry. After expiry one new holder can take over |
| Successful trial | Commit `healthy`. Each node resumes concurrency subject to its own restrictions |
| Trial confirms a shared fault | Restart cluster cooldown with twice the delay |
| Ordinary 5xx during a trial | First pause this dependency on the trial node, then return the valid token. Set the shared row to `cooldown` due at database time now, retaining the previous shared delay. Other eligible work can compete immediately without another full wait |
| Confirmed non-dispatch or only a local link failure | Also return to an already due `cooldown`. Back off locally under section 1 for a connectivity failure. Never replay an uncertain call after dispatch |
| Dispatched without a conclusion | If execution has ended without establishing health, return to a due `cooldown` and settle the business outcome under existing rules. If completion is uncertain or the holder is lost, wait for token expiry. Neither case extends cluster cooldown or replays an uncertain request |

Ordinary calls require three consecutive failures for local cooldown. **A cluster trial is already a limited recovery attempt.** One ordinary 5xx during that trial makes the node wait locally for 30 seconds. If it was also a local dependency trial, double the local delay just once. Returning a token still requires a new database grant before a trial can run. Ordinary calls remain paused. A sole node can compete again when its own wait ends without another node or Scope.

When local and cluster trials are both due, the same real call needs all applicable slots. Check and acquire local slots through the parent before competing for the database token. If any grant fails, return other unused slots. Success settles only targets actually tested. If a local trial confirms a shared fault, trigger cluster cooldown immediately, release the local slot and leave verification pending without adding another local wait. When holding a cluster token, settle through that token alone without a second trigger.

Initial cluster cooldown lasts 30 seconds. Only a **newly confirmed shared fault** within 10 seconds after trial success doubles the previous effective shared delay, measured from `recovered_at`. Later shared faults start at 30 seconds. An ordinary 5xx cannot trigger shared relapse or extend the 10 seconds.

When starting or doubling cluster cooldown, take the longer of the calculated delay and the remaining time in a valid shared `Retry-After`, capped at 1,800 seconds. Accept only hints confirmed to apply to the shared dependency. Use built-in constants without adding deployment settings or a global policy lease.

### Concurrent triggers and trials

1. **Cluster trigger.** As soon as this node confirms a shared fault, stop ordinary admission for this dependency and allow only one local writer. Until the outcome is known, late ordinary results and healthy refreshes cannot reopen admission. If admission saw no row, insert generation 1 in cooldown only if the row is still absent. An existing row must still be `healthy` with its original UUID and generation. On insert conflict or a failed condition, read and adopt current state. Never extend an existing cooldown, displace a trial or use a stale trigger to pause a recovered dependency.
2. **Transaction.** Acquire the SQLite write lock first or use `FOR UPDATE` on MySQL-compatible backends. After locking, read database UTC and verify the full key, identity, phase and deadline. Round deadlines up to column precision. On an existing row, increment the generation and replace the UUID on entering cooldown or acquiring, returning, taking over or settling a trial. Hold no transaction or row lock during network I/O.
3. **Unknown write outcome.** Pause admission locally, reconnect under section 1 and check the authoritative row. Only committed cluster cooldown affects peers. Adopt any new generation. If the original healthy identity or absence remains, admit subject to local conditions without replaying the old trigger. If return or settlement is uncertain and the original trial remains, continue enforcing the token. Never reopen the cluster unilaterally or clear local backoff.
4. **Time limits.** Ordinary result validity, dependency trial slots and cluster trial leases cover one logical call's execution deadline plus 60 seconds for reporting. A local stage trial slot must cover all required batches and preceding work with a single reporting allowance. Use the whole generation call or the sum of timeouts for planned embedding batches, bounded by the remaining task budget. Include necessary preceding work for a downstream slot acquired early. Never restart the full Worker timeout for each stage. If the batch count is unknown during preceding work, bound execution by the remaining task deadline. Recheck token validity and remaining time before use. Never spend reporting grace on execution. Promptly return unused slots with the original token when no longer needed, on early completion or when the parent confirms no dispatch.
5. **Cluster tokens.** Discard expired results and never replay a report whose commit outcome is unknown. For release, takeover or settlement, verify the full key, `trial` phase, holder, generation and deadline in the same transaction. Takeover requires expiry. Release and settlement require an unexpired token. Reject old tokens and apply duplicate reports at most once. Pausing and takeover cannot retract in-flight requests. Never replay a call with an indeterminate outcome.

## 5. Existing Scope scheduling

The leader scans each `(binding_name, scope_id)` at the original interval and derives `next_attempt_at` from `last_report`. Execution nodes retain the order of request-generation, claim, domain block and authorization checks. Scheduling checks can skip work known to be unable to proceed. They cannot grant admission or a trial slot. Section 4 still applies at the call site, covering old messages, reused Workers and synchronous entry points.

### Controlling hotspots during cooldown and recovery

- **Share refresh results.** Scheduling and admission share the node cache in section 4. Pages, duplicate messages and Worker exits add no polling. Candidates must still check connectivity, current permission and validity at the call site.
- **Bound local denials.** A cluster `trial` can end early. With pending work recheck on the next refresh or token deadline, whichever comes first. For a confirmed cluster `cooldown`, add the database-reported remaining duration to monotonic time at query start to deny locally. Expiry only permits applying to the database for a trial. If the shared deadline has passed but the node remains restricted, wait for local eligibility before competing to prevent a busy loop.
- **Separate enqueueing from consumption.** For a known required dependency in cluster cooldown before its deadline or with a valid trial holder, keep the intent pending and skip enqueueing. Remove existing messages under the queue's rules to free capacity and skip claims and Worker starts. For a local dependency or stage restriction, yield under section 1 and keep enqueueing work that peers can consume. Use only existing information or a bounded query per page. Never add a query per Scope. Dream work on the same binding, work with a fallback and work of unknown requirements retain their usual paths.
- **Reach later work.** When filtering with queue space available, read up to the normal scan page size and enqueue only as many items as fit. Advance the scan cursor past skipped rows. Stop at the last examined row when the queue fills. Preserve the round's upper bound, page delay and rotation across artifacts. Suppose one slot remains, the first 10,000 tasks require G during cooldown and task 10,001 can run without G. Pages of 100 reach that task on page 101. The next page starts at the first unexamined item.
- **Limit trial contention.** With valid permission, local trials need no additional recovery row operation. When a cluster trial is due, each node sends at most one locally eligible contender per dependency to the database at a time. Other calls yield promptly without holding business locks or repeatedly competing. On losing the race reuse the returned state. Release the contention slot when contention ends. Keep granted trial slots until settlement, return or expiry. Cluster trial acquisition, takeover, return and settlement require transactions on the authoritative database. After a successful commit update the local cache immediately. Peers resume under local conditions after refresh or revalidation. Use normal scan order, queue capacity and Worker concurrency without rewriting or waking all Scopes at once.

### Classifying and settling an interruption

Identify why the current work stopped, then account for costs already incurred. Only the failure that interrupted this work determines its Scope outcome.

| Outcome | Scope scheduling and business attempts | Requests and tokens |
| --- | --- | --- |
| Node backoff, cooldown, invalid permission or loss of a trial race known before reservation | Yield without charging an attempt or recording a failure or block | No new reservation |
| Database disconnect, temporary pool exhaustion or local network failure on the model path | Yield on the first interruption, before or after reservation. Spend no business attempt and start no Scope delay | Retain committed reservations and recorded usage |
| Ordinary upstream 500, 502 or 503, confirmed deployment unavailability or shared rate-limit 429 | The dependency handles the first failed logical call and every failed trial. Leave the window pending without charging a business attempt | Retain costs of this and earlier stages |
| An earlier stage succeeded and a dependency pause prevents a later stage from running | Yield, preserving the business attempt and committed progress without skipping unfinished input | Retain earlier costs and add no reservation for the denied stage |
| The Scope's own input, output validation or artifact processing fails | Settle once under existing rules for window reduction, retry, blocking or review | Apply existing accounting rules |

For example, a successful full-text fallback after an optional embedding failure can still lead to normal publication. A subsequent independent business error still belongs to the Scope. An unrelated dependency outage cannot exempt a business failure. Per-user rate limits, authentication or configuration errors, unattributed timeouts and generic Worker exceptions keep their existing handling.

When a node or shared dependency failure interrupts work, the Worker returns a distinct internal `DEFERRED` result carrying the confirmed interruption reason and any identities needed for settlement. Do this before generic exception mapping, window reduction or domain block observation. The Supervisor treats this outcome as a yield even without a completion acknowledgement and avoids immediate redispatch. Synchronous callers retain their error contracts without writing background failure reports or automatically replaying requests.

Without a claim, leave the intent untouched. With a claim, the Supervisor confirms the invocation has stopped. In one transaction it settles any budget as described below and calls `release(report=None)` with the original `claim_token`. Preserve pending work, concurrent requests, `last_report`, `report_generation` and the original `next_attempt_at`. Never acknowledge unfinished work, reset prior business failures, record a dependency pause as `blocked` or extend `claim_expires_at`. A former holder cannot modify its successor's records.

### When work resumes

Each layer tracks only its remaining wait. The Scope retains any existing business failure delay or domain restriction. Nodes and dependencies use the timers in sections 1 and 4. For a candidate node, convert deadlines on their respective clocks to remaining durations. Take the **maximum** of the waits for the original Scope due time, takeover of an outstanding claim, local connectivity, local dependency and stage eligibility, and shared admission or trial. Recovery at one layer never restarts another timer.

For a due, unblocked request with an available claim, sufficient allowance and execution capacity, the leader enqueues work on the next regular scan once enqueue conditions are met. The only pending task can run the trial itself. Use a successful trial result directly in that task without an extra call to verify recovery. Other work continues in normal scan order. No new request, manual flush, restart or mass wake-up is needed. Add no Scope timers, retry counters or scheduling caches.

### Preserving Topic attempts and costs

Retain the window authorization, budget table and administrator retry receipts from [RFC 2018](2018-topic-memory-recovery.md). Check the three business attempts separately from the reservation limits of 512 requests and 64,000,000 tokens. Accumulate requests and tokens under existing reservation rules. Record actual usage separately under its existing contract. Missing usage cannot establish zero cost. Recovery never refunds reservations.

1. **Check stages before the first reservation.** Before `TopicMemoryWorkBudget.begin()`, use a read-only projection to determine the first call and known required downstream dependencies and stages. Distinguish query and document embeddings. Full-text search can still require vector indexing. Preserve commit validation for empty projections and existing handling of deterministic local rejections.
   - Reuse the existing budget read. Before `begin()` clears the marker, verify `(scope_id, binding_name, source_after)`, the last attempt's actual endpoint `attempt_source_through` and the settled interruption stage. The historical maximum `source_through` cannot substitute for that endpoint. Resolve the dependency from current configuration. Check the local path, dependency and stage restrictions, cluster cooldown and any active cluster trial holder.
   - For a retry of the same window, check its last interrupted stage even when the branch depends on earlier calls. If any check denies admission, yield without starting an attempt or adding reservations. The marker itself grants no authority and imposes no delay. While the branch is uncertain, the hint cannot justify acquiring a cluster token early. Other nodes, other windows on this node and changed windows check their own requirements. Ignore the hint for an empty projection, an unnecessary stage or an available direct bypass. Some Topic work never needs `global`.
   - When local stage cooldown ends, only one candidate may hold that stage trial slot before doing earlier work. Return it immediately if the stage is never reached, without declaring recovery. For a stage first discovered at execution, check before reserving for it. On denial, retain earlier costs and record the interrupted stage under step 3 so subsequent retries can yield earlier.
2. **Admission and reservation.** Obtain local permissions and required local trial slots in stable order outside the transaction. In a short transaction lock the Source head, cursor, intent and budget in order and revalidate the claim, cursor, stage hint and allowance. Reuse the checks for `begin()` and the first `reserve()`. A healthy cache hit needs no recovery lookup even for a local trial. Only for cluster trials, lock and verify required recovery rows in key order, acquire cluster tokens in the same transaction and commit them with the first reservation. Acquire tokens in advance only for known required dependencies, once per dependency. On denial or expiry before reservation roll back the whole transaction and return unused slots without changing budgets or diagnostics. If a refresh or slot adjustment is needed, roll back first, obtain it outside the locks and reenter at most once with full revalidation. Never hold locks while waiting for interprocess communication or model calls.
   Recheck local permission after commit before dispatch and repeat admission on invalidation without a second reservation. If an ordinary permission expires and a trial is now required, yield as a dependency interruption without upgrading it directly. Cluster trials require database verification of the original token and remaining time. Recheck each subsequent stage before new reservations. Settle a dependency trial token after its first actual call. Never reuse it across stages. An earlier success cannot substitute for a later stage trial. Stop new calls upon learning of a pause. Retain reservations committed during propagation.
3. **Dependency interruption.** For a started attempt use the existing `pc_topic_memory_work_budgets` row. Before generic failure handling, verify the original `claim_token`, window cursor, `holder_id` and `attempt_id` in a transaction. Only for a matching unsettled attempt, set `finished_at` and a controlled `last_error_code`. Use `dependency_interrupted` without a specific stage or a stage code such as `dependency_interrupted_global` when known. Apply the same adjustment to all these codes. Store no node, count or retry time in the marker. Leave `failure_code`, `requests` and `tokens` unchanged. Release the claim without a report in the same transaction. Duplicate settlements have no effect. Late results cannot overwrite completed attempts, block snapshots or a new holder.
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
| Cleanup | Scan by recovery key prefix in batches. Delete only `healthy` rows unchanged for at least 24 hours. Recheck key, phase, generation, holder and time under lock. Never delete cooldown or trial records. Keep scheduling rows untouched and table scans off the call path |

If coordination reads fail, defer the managed call and handle connectivity under section 1. Failure to persist cooldown or settle a trial leaves the business result intact without replay. Follow the [observability guide](../development/observability.md) to distinguish node backoff, cluster cooldown, trials and recovery. Record dependency type, failure stage, reason and delay. Exclude credentials, connection addresses and business content. Keep Scopes, execution identities and dependency fingerprints out of metric labels. Queue protocols, OpenAPI, public SDK signatures and CLI remain unchanged.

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
| One node receives ordinary 503, 502 and 500 for one dependency, with three HTTP requests in the first call | Cover one Scope and different artifacts. Count and pace locally for the first two. Only this node cools down on the third. None of the three or a late fourth adds Scope backoff or spends an attempt. Late success cannot bypass the local trial |
| API instance A gets three consecutive ordinary 503s just after leader B succeeds | With identical configuration B can process the same and other Scopes. Swap leadership and verify A still enqueues and yields with a database queue. For the default in-memory queue verify leader A recovers locally when due without forcing an election |
| Workers and synchronous entry points arrive together when local cooldown ends | One valid trial per restricted target. Repeated ordinary 5xx failures increase the delay from 30 to 60 to 120 seconds up to 1,800. Check non-dispatch, timeout, exit, stale results and a new count after success. No recovery write without a shared fault |
| The same task has 120 seconds of Scope delay, four seconds of local path delay and 30 seconds of cluster cooldown remaining, with no other contention or block | Eligible to compete at second 120 without another 34 seconds. Separately, work already due and deferred solely by a pause can be enqueued on the next scan after recovery without manual intervention. Time trial eligibility, restored health, claim, first outbound call and cursor advancement separately |
| Confirmed deployment outage, shared rate-limit 429, unattributed 429, ordinary 503 or only a generic error classification | Only the first two trigger immediate cluster cooldown. Verify structured provider evidence, dependency scope, shared `Retry-After` and the cap. An unattributed or per-user 429 leaves counts unchanged |
| Starting with two local failures, separately test local success, peer success, invalid output, success on another dependency, 24 hours of inactivity and restart | After local success for that dependency, count expiry or instance restart, the next failure starts at one. Other cases retain two. Include final SDK retry success, Worker replacement and synchronous calls sharing the counter |
| Eight sequential synchronous Scope flushes on one instance, three HTTP requests per ordinary final 503 | Nine outbound requests during the outage, no cursor movement. On recovery, retry through another instance, advance each cursor once and verify zero outbound calls on repeat |
| Ten nodes take turns serially calling one deployment, all receive ordinary 503s and no cooldown expires during the sequence | Call 21 pauses the first node alone. By call 30 every node is locally paused. Neither an absent nor a healthy row receives any write. Nodes run independent trials |
| Refresh or reread after two local failures or during local cooldown | Absence, the same healthy generation, a new cluster generation and peer success preserve local state. Late results from old rounds cannot affect a new local round or shared identity |
| A receives an ordinary 503 during the cluster trial and B can reach the model | A backs off locally immediately and returns the valid token. B can compete without another 30 seconds of waiting. Its success preserves A's local restriction. A sole node can compete again when due. Test lost return replies and rejection of repeated returns with an old token |
| Local and cluster trials are due together or a local trial confirms a shared fault | The same call acquires all required slots. Return unused slots on contention without waiting under locks. An ordinary 503 advances only the local delay once. A confirmed shared fault writes cluster cooldown once. Cover expired cluster token takeover |
| Relapse within 10 seconds of cluster trial success | Only a confirmed shared fault doubles cluster cooldown. Three more consecutive ordinary 503s on A pause only A. B continues. Peers still waiting locally cannot resume early |
| Background queues and synchronous entry points, including lost or duplicate messages and stale claims | Cover the default in-memory queue and the database queue. Avoid repeated Worker startup when a required dependency is known to be paused. Compare request counts, raw reports, generations, cursors and next attempt times across deferral. Scope delays and cluster cooldowns survive restart and eligible work resumes automatically |
| Two Topic Memory windows each have one attempt left and compete for a known required embedding trial | Only the winner begins generation. The other window retains its attempt, request and token counts. Verify mode changes, administrator retries, repeated receipts and commits without model calls |
| Topic has one attempt left and another node confirms a shared fault and triggers cluster cooldown after healthy preflight | A known pause before reservation means no dispatch or reservation and intact budgets and diagnostics. Cover valid permission during propagation, expiry inside the transaction and invalidation after commit before dispatch. Keep committed reservations, preserve the last attempt on dependency interruption and add no embedding reservation for a denied later stage |
| The only Topic window receives three ordinary 503s on one node and one failed local trial, then succeeds | Start with three attempts left and again with just one. After each interruption verify `pending`, unchanged remaining attempts, report generation and due time, and growing reservations. A successful automatic trial advances the cursor exactly once. Separately verify restart discards local waits and leadership changes preserve committed settlements |
| On one model `probe` succeeds and `global` receives an ordinary 503 every round. Another task needs only the former | The dependency streak ends at one. The third failure of the latter restricts only that stage locally. A retry of the same window adds no earlier reservations while waiting. Unrelated work and healthy nodes are unaffected by that stage restriction. Only one contender starts preceding work when due. Success allows normal publication |
| First denial on a dynamic branch, changed window, skipped stage and multiple batches within a stage | Retain earlier reservations and record the interrupted stage on first denial. Recheck actual window and configuration on reentry. Cover downstream embedding path failure, dependency restrictions and cluster pauses with no new earlier reservations while waiting. Return an unused slot without declaring recovery. Early batch success cannot clear consecutive failures in later batches. Count a stage interruption once |
| Topic has one attempt left and a disconnect and leadership change follow a committed reservation | Reconcile once with evidence and a valid claim. With a replaced claim or no reliable evidence, expiry alone grants no adjustment. Keep takeover and budget protections |
| Dependency interruptions alternate with window errors, including successful optional embedding fallback, invalid output, head conflicts and historical errors | Business failures still count and back off. Three retryable business failures can still trigger `window_attempt_limit`. No double adjustment or overwriting of existing diagnostics, blocks or receipts |
| Reach request and token reservation limits separately | Even with zero effective attempts spent, `window_provider_budget_exceeded` still blocks. Preflight, status and administrator retry checks agree. Model recovery cannot bypass authorization |
| Upgrade from released versions and send healthy traffic to one shared dependency or separate dependencies | Verify upgrades and repeated checks on all three backends. Cached absent and healthy rows require zero per-call Lease queries or writes at admission, on success, for all ordinary failures and for purely local trials. Increase calls at fixed node and dependency counts. Periodic queries scale with nodes and batches. Topic avoids duplicate locks and reservations |
| API instances, scheduling groups and spawned Workers access keys concurrently through cold starts, stalls, timeouts, disconnects and late responses | Share refreshes per key within an instance. No admission before initial verification, after invalidation or during disconnects. A stale read from the same generation cannot override a known failure. Verify the two-second cap from query start, measure extra reservations and calls during propagation and resume on normal scans after recovery |
| 10,000 requests known to be paused precede eligible work on the same binding with one queue slot free | Verify both queues advance by page and reach later work. Count scheduling checks by node, dependency and scan interval. During known cluster cooldown, these requests cause no new enqueues, claims, Worker starts or reservations. Old messages cannot fill the queue indefinitely |
| Nodes confirm the same shared fault together, including first insert, healthy row update, lost reply and delayed trigger | One writer per node and one committed cooldown for the cluster with no deadline extension. Read back unknown outcomes, testing both committed and absent writes. Stale triggers cannot reopen cooldown. Allow one concurrent trial contender per node and one valid trial across the cluster without blocking other dependencies or scheduling renewals |

Compare master and the candidate with identical inputs, model latency, node counts and concurrency. Alternate the order across repeated runs for healthy traffic, concentrated failures and backlog recovery. Measure throughput, end-to-end P95 and P99, database round trips, batch refreshes, cache age, lock waits, interprocess communication, queue reads and writes and idle Worker churn. Report time from first ordinary failure to local pacing and cooldown, repeated reservations before stage deferral, elapsed time from committed cluster cooldown to the last ordinary admission per node, extra requests and tokens, false pauses, peak outbound traffic, wait time for unaffected work, recovery latency and duplicate publications separately.

### Evidence and limits

Two independent Core processes shared SQLite, a model endpoint, a model and test credentials. A controlled HTTP service returned ordinary 503s or valid results based on the local forwarder's source address. A called `POST /v1/memory/flush` three times for the same Scope. Nine upstream 503s left the cursor at zero. B successfully processed two other Scopes between those calls. A manual request on B for A's Scope then advanced its cursor to one with a single outbound call. Repeating it sent nothing. This control used the current Core to verify that results can differ across paths. Background takeover was disabled.

In a simplified SQLite WAL lease experiment, A received ordinary 500, 502 and 503 at seconds 0, 3 and 6 while B remained eligible. Ordinary outcome handling and local trials executed no SQL. Eight threads contended per round and only one obtained the local slot. In another run a confirmed shared fault at second 0 led to A winning a cluster trial at second 30. A received an ordinary 503 and returned the token at second 31. B acquired it that same second and restored health at second 32. A still waited locally until second 61. With only A, it reacquired the token at second 61 and succeeded at second 62. Among eight independent connections competing to trigger, acquire, return, take over and settle, one transition succeeded per round. The exercise used logical time, a fixed 90-second trial lease and supplied outcomes without Core, interprocess communication or a real network.

Using current Core, SQLite and a spawned Topic Worker against a controlled HTTP model, both observed rounds had a successful `probe` and an ordinary 503 from `global`. Each round sent two calls and reserved four requests and 500,000 tokens. A serial replay scanned once per second with zero duration and jitter, assumed the downstream stage was known to be required before retry and each interruption was credited, and supplied success at second 92. Dependency counting alone produced 92 failed rounds reserving 368 requests and 46,000,000 tokens. With stage pacing only seconds 0, 1, 2 and 32 failed. The other 88 scans yielded before earlier work. Outage reservations totaled 16 requests and 2,000,000 tokens. Both retained the last business attempt. The replay excluded costs of the successful round and did not exercise actual scheduling, concurrency or budget transactions.

In a separate in-memory SQLite exercise, ten logical nodes each read two keys in one batch per second (one healthy row and one absent). Over 60 simulated seconds, 60,000 healthy calls incurred 600 batch queries with no per-call SQL or recovery writes.

To measure the cost of per-call reads as a baseline, eight processes on one host each used one connection. Each pair of short transactions read an existing healthy row. Alternating write locks and ordinary reads over four runs gave the following medians. On OceanBase CE 4.3.5.6 each process ran 120 pairs per run. With one shared key, P95 per pair was 40.07 and 6.31 ms respectively. With eight distinct keys it was 9.77 and 5.55 ms. On SQLite WAL each process ran 2,000 pairs per run. For one shared key, throughput was about 24,900 and 92,700 pairs per second respectively, with P95 of 0.050 and 0.090 ms. These isolated SQL experiments excluded the model, interprocess admission and full budget transaction.

On SQLite, the existing `scan_schedule()` read from 10,002 pending requests with the first 10,000 designated as paused and one selection allowed at a time. Page sizes of 1 and 100 took 10,001 and 101 pages respectively to find the first eligible item. Both scans resumed at the next item and selected the first item after recovery on a new pass. This exercise covered pagination and cursor progress only. It did not run dependency identification, queue delivery or Workers.

Two Supervisors in one process used OceanBase CE 4.3.5.6, a database queue, separate local forwarders and a three-second scheduling lease. Test Workers only verified claims and acknowledged requests. After A lost connectivity, B took over in term 2 and acknowledged a request. With both paths down for four seconds, a control request inserted through an independent connection remained pending without a claim or failure report. After reconnecting, A acknowledged it in term 3. Each request started one test Worker. This experiment verified the existing scheduler's recovery from disconnects. It did not simulate a database process crash or exercise the proposed local retry timing.

With the existing scheduler, two Supervisors in one process used controlled TCP Workers and an OceanBase database queue of capacity one. A recorded a connection refusal as a real failure and stopped. B processed another Scope about 0.90 seconds after the refusal, but started the original task only after 32.94 seconds. This demonstrates the effect of a Scope failure report on a healthy successor. It did not test sustained competition between live nodes.

Separate single-Scope Atomic Memory and Topic Memory runs used the existing scheduler, SQLite, spawned Workers and a controlled HTTP model. The model recovered immediately after the third failure settled. Atomic Memory had a 106.41-second delay and sent its next request 122.09 seconds after recovery. Topic Memory exhausted its attempts. About 102 seconds of delay remained after administrator authorization, and the cursor advanced 112.90 seconds after acceptance. These measurements show the impact of charging model failures to the Scope in the existing processing path.

A separate SQLite prototype extended effective attempt counting in an isolated copy. It supplied three 503s, a failed trial and a success directly. After four interruptions, the window that began with three attempts still had three, and the window that began with one still had one. Report generations stayed unchanged. Each window reserved an additional eight requests and 4,000 tokens. Simulated success advanced both cursors from zero to one. Reaching either request or token limits still blocked processing. This exercise covered budgets, status, claims and cursor writes without running classification, timers, automatic scheduling or full artifact publication.

On the [master baseline](https://github.com/oceanbase/powercontext/commit/018351200f1a13291c3662cd6b0486fb31d8b81c), an ordinary leadership change preserved a cooldown record inserted after adding the column in an isolated SQLite database. Switching from global to dedicated scheduling with the existing migration changed its recovery generation from 7 to 8 and brought the deadline forward. The existing standalone Topic maintenance validator also rejected the five-column layout. Both paths require adaptation.

Separate SQL experiments ran on SQLite and OceanBase CE 4.3.5.6. Adding the column preserved the original values of `global` and `artifact:memory` and both new fields read `NULL`. Restricting revocation to scheduling keys and null payloads preserved cooldown and trial rows and two controls with mismatched keys and fields. Of eight concurrent connections on one host, none obtained a token during cooldown, one succeeded at the deadline and one took over after expiry. Expired, superseded and duplicate success reports had no effect.

These experiments have yet to cover the full migration chain, automatic background recovery under the proposed rules, multi-host throughput or live model services.

# Drawbacks

A restart loses local backoff progress and pending release records. Outstanding claims still follow existing takeover rules. Simultaneous restarts may cause an initial connection spike. The database queue gives other consumers time to act without guaranteeing a particular winner. If only the affected node is available, path verification may take one extra pop interval. A Scope business failure can still cause up to 30 minutes of backoff per round. A prolonged dependency outage can exhaust the request or token allowance and require human authorization. A successor may repeat an external call sent during a failure. Business commit checks cannot eliminate duplicate billing risk.

If an entire deployment returns only ordinary 503s, each node protects itself. With ten nodes in serial rotation and no early recovery, it takes 30 logical failures to pause all ten. Each node may send its own local trial on recovery. Actual cost also depends on in-flight concurrency, SDK retries, traffic distribution and restarts. The two-second permission bounds propagation of a committed cluster pause, without limiting total requests.

An input repeatedly causing ordinary 500s can pause other work on the same local dependency or stage. A downstream stage discovered only at execution can still incur earlier costs on first deferral. Yielding a retry of the same window based on its last interruption can delay a different branch until the local stage is due. Other nodes do not inherit that wait.

Sharing the table requires maintenance paths to recognize both row types. Retired deployments that never recover can leave rows behind. Confirmed shared faults can still contend on one row. Endpoint aliases and credential rotation split observations. Restoring concurrency immediately after trial success may overload the upstream again.

# Rationale and alternatives

Nodes cannot reliably update shared state while disconnected from the database. A model network failure may affect just one path. Local backoff lets healthy nodes keep working. Recovery uses durable intents and committed progress without an additional retry list.

Business attempts bound repeated processing of the same input. Request and token limits bound external costs. Separate accounting lets a window with one remaining attempt resume after recovery while limiting total cost during a prolonged outage. Waiting until the third failure to exempt an attempt can already exhaust the window. Resetting all counts on recovery would erase prior business failures. Counting consecutive outcomes per dependency requires neither an active Scope count nor retroactive changes to other windows.

Consecutive failures on one path justify reducing traffic from that node. Raising the threshold cannot establish whether other paths are affected. Local backoff keeps healthy peers working and lets a single node recover without confirmation from a peer. Stage counters reuse a finite set of operation names without additional per-Scope policy. Batch refresh makes healthy read volume depend primarily on node and active dependency counts. Only confirmed shared faults and their recovery require coordinated writes.

The lease table already provides a unique key, holder, generation and deadline to coordinate a single trial. One nullable field holds recovery state. An independent dependency key preserves cooldown across leadership changes and keeps Scope acknowledgements from removing recovery state.

# Prior art

[Recovery discussion #3424](https://github.com/oceanbase/powercontext/pull/3424) and [#2128](https://github.com/oceanbase/powercontext/issues/2128) discuss shared model failures. [Distributed processing RFC 3175](3175-distributed-artifact-processing.md) and [Supervisor RFC 1515](1515_artifact_processing_supervisor.md) define queues, scheduling leases, claims and commits. [Topic Memory recovery RFC 2018](2018-topic-memory-recovery.md) and [inference budget RFC 2127](2127_inference_budget_contract.md) constrain window authorization and per-request costs respectively.

# Unresolved questions

How do node count and traffic distribution affect extra costs and peak local trials during a deployment-wide outage returning only ordinary 503s? How many repeated reservations do stage checks prevent, and how often do branch changes introduce extra waiting? How do one-second refreshes and two-second validity affect read peaks, propagation costs and recovery time?

# Future possibilities

If sustained congestion follows recovery in measured workloads, consider gradual traffic restoration per dependency. Explicit shared quota mapping, Gateway route failures, oversized inputs and cross-artifact window budgets can be evaluated independently.
