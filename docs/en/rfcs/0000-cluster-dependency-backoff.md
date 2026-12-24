---
title: "RFC 0000: Node and cluster backoff and automatic recovery for artifact processing"
description: "Nodes recover independently from database disconnects and local network failures. The cluster coordinates shared model backoff and trials. Scope scheduling stays unchanged."
---

- Proposal Name: `cluster_dependency_backoff`
- Start Date: 2026-12-24
- RFC PR: Pending
- Tracking Issue: [#2128](https://github.com/oceanbase/powercontext/issues/2128)

# Summary

**Nodes check local connectivity, the cluster coordinates cooldown and trials for shared models, and existing Scope rules decide when work is due.** Each affected node backs off independently on database disconnects and local network failures. Yielding to a dependency pause preserves the request and its original due time without adding a Scope failure, block or retry charge. Once the dependency recovers and the claim is released, due work can reenter the queue on the next regular scan. Real call failures still settle once under the original rules.

Only shared model failures require cluster coordination of cooldown and trials. Core adds one nullable field, `recovery_state`, to `pc_artifact_processing_leases`. Each failing shared model dependency has a separate record whose lifecycle is independent of scheduling leases. Node state stays in memory. No new table or historical backfill is needed.

# Motivation

When node A loses database access, it cannot persist a shared failure record and needs a local timer to reconnect. If only A cannot resolve the model hostname, node B can still call the model. A cluster pause would unnecessarily stop B.

[Existing scheduling](3175-distributed-artifact-processing.md) already records failures for each `(binding_name, scope_id)` in `pc_artifact_processing_intents.last_report`. The leader uses `next_attempt_at` to determine when work is due. Failures use exponential backoff starting at 30 seconds with deterministic jitter and a 30-minute ceiling. Domain blocks normally get a check every five minutes. Leadership changes, restarts and additional ordinary requests preserve the basis for the delay.

Even in a single Scope, a delay for Atomic Memory leaves Experience processing and synchronous flushes free to call the same deployment. All callers need to know when that dependency becomes unavailable. Multiple independent scheduling groups can share the deployment. Keeping the pause in the scheduling leader's memory would let a leadership change end the cooldown early.

# Guide-level explanation

## Two nodes during an outage

Suppose A is the scheduling leader and B can also run Workers. They share OceanBase and use a database queue in this example. Each row describes a separate scenario.

| Failure | What pauses | How work resumes |
| --- | --- | --- |
| A loses database access | A stops new dispatch, message retrieval and claims. B can still consume queued messages | A gives up its term on renewal failure. B replenishes the queue after acquiring a valid lease. A resumes according to its current authority after reconnecting |
| Both nodes lose database access | Both stop new work that requires the database | Each backs off locally. The first node back checks durable state and follows normal election rules without waiting for the other |
| Only A gets a connection refusal on its first attempt to reach G | If the entire call was definitely unsent and incurred no reservation or other cost, A yields and backs off locally | B can process the same task on normal redelivery without a new Scope delay. A tests connectivity with a later eligible call |
| G explicitly reports deployment unavailability | All nodes pause calls to G | After cooldown, the cluster admits one valid trial at a time |

## A single Scope can trigger cluster backoff

The cluster has a single Scope. Two Servers share a database and generation deployment G. Embedding deployment E is healthy. Suppose existing scheduling gives Atomic Memory three attempts at the following database times. The scheduler determines the actual intervals.

| Time | Event | Result |
| --- | --- | --- |
| Second 0 | Atomic Memory calls G. The SDK sends three HTTP requests and ends with an ordinary 503 | G records one failure. Atomic Memory backs off as usual |
| Second 30 | The next logical call ends with a 502 | G has two consecutive failures |
| Second 90 | Another call ends with a 500 | The third consecutive failure pauses G until second 120. Suppose Atomic Memory is next due at second 210 |
| Second 100 | Experience work is due and needs G | Defer with no outbound call and no new failure. Work using only E and reviews requiring no model proceed |
| Second 110 | The scheduling leader changes | G's deadline stays at second 120 |
| Second 120 | The two Servers have eligible Experience and Profile work that needs G | Only one can run the trial. Success at second 121 restores G. Atomic Memory still waits until second 210 |

- If the trial succeeds at second 121 and the deferred Experience work is still pending, it can reenter the queue on the next scan. Yielding at second 100 added neither a 30-second delay nor a five-minute wait.
- If Atomic Memory is the only work, nothing can run a trial at second 120. It can compete as soon as it is due at second 210 without waiting another 30 seconds. No synthetic probe runs in the absence of eligible work.
- If the trial returns another ordinary 503 at second 121, the next opportunity for G is at second 181 or later. If the first call confirms a shared rate limit on G with a valid `Retry-After` of 120 seconds, G pauses at second 0 until second 120.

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
4. After losing a database commit reply, reconnect and check `handled_generation`, cursors, versions and `claim_token` first. Skip acknowledged work. Valid holders continue unfinished work under existing rules, or a successor takes over after expiry. Expiry only permits takeover. A replaced Worker cannot commit. If recording a real failure fails, retain the existing settlement retries and leave the claim for takeover if they fail. Never clear the claim on its own.
5. If the database is unwritable during a pure deferral, use the Supervisor's existing `unreleased` cleanup mechanism to retain only the local claim awaiting release. Require confirmation that the work never started or has ended and there are no unsettled writes or costs. For reused Workers check completion of that invocation. On the first cycle after reconnecting, prioritize a time-bounded release attempt. Check request progress and the original `claim_token` in the transaction and release under section 5 only if still held. Drop the local entry on release or takeover. Back off with the pool on another disconnect without delaying other work. Process loss, unconfirmed exit and unknown outcomes retain the existing takeover rules.

### Network access to models

Distinguish paths by the trusted model target and local egress configuration. Transient DNS failures, connection refusals, connect timeouts and confirmed transport interruptions affect only the corresponding path on this node. A generation timeout, cancellation, certificate or authentication configuration error alone cannot establish a link outage. If several nodes lose connectivity, each backs off independently. Network error counts cannot trigger a cluster pause.

Check local connectivity first, then the cluster model state. Only send a real call if both permit it. If either declines, promptly return unused slots on the other side without waiting under a lock. A trusted upstream HTTP response establishes connectivity. A 503 still follows the model failure rules. Return the shared trial slot if the entire logical call was definitely unsent. Treat an uncertain outcome after dispatch as an inconclusive trial without automatic replay.

When a consumer finds that a task requires a locally unreachable model, yield under section 5 and continue with the rest of the batch. The leader can still enqueue work for healthy nodes. Use normal scans for redelivery and avoid immediate redispatch loops.

- **Database queue.** For a known required dependency, from local path failure until verified recovery, inspect the candidate's `put_at` before conditionally deleting the message. Give other nodes one full normal pop interval from actual enqueue time. Local timer expiry, a node's own put, wake-ups and Worker exits cannot bypass this interval. If nobody takes the message, the node can pop it normally and compete for a probe if eligible, or yield and free queue capacity. Check dependencies known only at execution at the call site. Keep consuming other work on the binding.
- **Default in-memory queue.** A local model disconnect does not trigger an election. The current leader rescans pending requests when a local probe is possible or leadership changes under existing rules. Work that does not need the model continues.

## 2. Model calls subject to cluster backoff

The cluster boundary is a shared Server database. A versioned digest identifies the capability (generation or embedding), provider, normalized endpoint, model deployment and effective account or credential identity. Different artifacts using the same deployment share a key. Different credentials, deployments and capabilities recover separately. Loopback endpoints also distinguish hosts. Derive identity only from trusted configuration. If stable identification is impossible, keep existing behavior and avoid combining unknown services under a single key.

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

An immediate pause requires trusted provider error codes or quota metadata identifying the affected deployment or shared limit. A 503, a 429 or a `Retry-After` header alone cannot establish that scope. The adapter must preserve the necessary upstream classification before normalizing errors. A generic `PROVIDER_UNAVAILABLE`, a domain `model_unavailable` or a 503 from Core itself cannot be counted on its own. Work without an outbound call, evidence conflicts, local limits and database errors generate no dependency reports.

**Consecutive outcomes follow the database settlement order of valid reports for the same dependency.** Later calls scheduled for the same Scope and artifact count, as do independent calls by other artifacts. There is no short aggregation window or active Scope count lookup. For example, 500, success, 502 and 503 leave a count of two. Each dependency is independent. To discard stale evidence after prolonged inactivity, the count expires 24 hours after its last increment, even if cleanup has not run.

### State transitions

| Phase | Admission and transition |
| --- | --- |
| Absent or `healthy` | Admit. A confirmed shared fault goes directly to `cooldown`. The first ordinary upstream error enters `observing` with a count of one. Healthy calls create no row |
| `observing` | Continue admitting. Success restores `healthy`. A confirmed shared fault or the third consecutive ordinary upstream error enters `cooldown`. Clear the count on leaving this phase |
| `cooldown` | Defer until the deadline. One eligible operation then changes the row to `trial` in a short transaction and obtains the exclusive trial token |
| `trial` | Defer other calls. Valid success restores `healthy` and normal concurrency. A confirmed shared fault or one ordinary upstream 500, 502 or 503 restarts cooldown with twice the delay. After expiry one new holder can take over |
| Inconclusive trial | If definitely unsent or a confirmed local link failure follows dispatch, return the token to `cooldown` with the deadline set to now. Other eligible independent work can compete. The affected node follows section 1. Never replay the original call if its outcome is unknown. For other unattributable results after dispatch wait 30 seconds without doubling. If the holder disappears and dispatch is uncertain, wait for token expiry |

Initial cooldown lasts 30 seconds. During the 10 seconds after trial success, ordinary calls still follow the classification and thresholds above. If they trigger another pause, double the previous effective delay. Measure the interval from `recovered_at`. Changes to the count cannot extend it. Later pauses start at 30 seconds.

When starting or doubling cooldown, take the longer of the calculated delay and the remaining time in a valid shared `Retry-After` on that outcome, capped at 1,800 seconds. Only a hint confirmed to apply to the shared dependency can extend cooldown. Use common built-in constants without adding deployment settings or a global policy lease.

### Concurrency and late reports

1. At admission, look up the row identity, generation and database time by primary key. Recheck the current row at settlement. For an existing row require the same UUID and generation. Concurrent calls admitted without a row may increment the count or reset it on success in the first generation 1 `observing` row. Even a success admitted before the first failure must check the current count at settlement. Ordinary reports cannot clear a pause once cooldown starts.
2. SQLite acquires a write lock first. MySQL-compatible backends use `FOR UPDATE`. On a concurrent first-insert conflict, reread under lock. Read database UTC time after taking the lock and round deadlines up to the column's precision. Keep the generation and UUID when starting or incrementing a failure count. Resetting the count on success, pausing, acquiring, releasing, taking over or settling a trial increments the generation and replaces the UUID. Discard reports from earlier generations. Hold no transaction or row lock during network I/O.
3. Ordinary report validity and trial leases cover one logical call's execution deadline plus 60 seconds for reporting. Use the whole generation call or the sum of timeouts for planned embedding batches, bounded by the remaining task budget. Include necessary preceding work for a downstream slot acquired early. Never restart the full Worker timeout for each stage. If the batch count is unknown during preceding work, bound execution by the remaining task deadline. Recheck token validity and remaining time before use. Never spend reporting grace on execution. Promptly return unused slots with the original token when no longer needed, on early completion or when the parent confirms no dispatch.
4. Discard expired reports and never replay a report whose commit outcome is unknown. For release, takeover or settlement, verify the full key, `trial` phase, holder, generation and deadline in the same transaction. Takeover requires expiry. Release and settlement require an unexpired token. Reject old tokens and apply duplicate reports at most once. Pausing and takeover cannot retract in-flight requests. Never replay a call with an indeterminate outcome.

## 5. Existing Scope scheduling

The leader scans each `(binding_name, scope_id)` at the original interval and derives `next_attempt_at` from `last_report`. Execution nodes retain the order of request-generation, claim, domain block and authorization checks. A read-only check for known required dependencies before Worker startup takes no trial slot. Check node and cluster state at the call site as well, covering old messages, reused Workers and synchronous entry points. Only final outcomes of real calls feed cluster counts. Never aggregate Scope failure reports.

### Settling an execution

| Scenario | Scope handling |
| --- | --- |
| Database or model path unavailable, shared cooldown, or a lost local probe or cluster trial race before any cost | Return the internal outcome `DEFERRED` for a pure deferral. Charge no attempt, reserve no requests or tokens, and trigger no window reduction, failure backoff or domain block |
| First detection of a local fault such as transient DNS failure or connection refusal | Also treat as a pure deferral if the entire logical call including all internal retries was definitely unsent and this attempt has no committed charge, reservation or earlier cost. The last exception or missing usage alone cannot establish non-dispatch |
| A local refusal leaves the entire call definitely unsent after a reservation, or a dependency pause interrupts a later stage after earlier costs | End the attempt under its existing execution rights and retain charged attempts, reservations, committed cursors and artifacts. Leave unfinished work pending. Yielding adds no failure, attempt or reservation |
| A real call fails, including an upstream error that triggers shared cooldown | Settle once through the existing failure path. Node backoff, cluster counting, a failed trial and internal SDK retries add no extra Scope failure or attempt. For uncertain dispatch or commit outcomes, reconcile under section 1 before proceeding. These cannot qualify as pure deferrals |

Background Workers report a yield as a distinct control outcome. The Supervisor must neither turn a missing completion acknowledgement into a failure for that outcome nor immediately redispatch on Worker cleanup. Synchronous entry points retain their error contracts without writing background failure reports or replaying requests automatically.

When yielding without a claim, leave the intent untouched. With a claim, verify that the invocation never started or has finished and can no longer commit, and that all charges have settled. Then call `release(report=None)` with the original `claim_token`. Preserve pending requests, `last_report`, `report_generation` and the original due time. Never acknowledge completion, overwrite concurrent requests or release a successor's claim. Recording a pause as `blocked` would introduce a five-minute recheck wait. Extending `claim_expires_at` would also delay Dream on the same binding. Neither is allowed.

### When work resumes

Each layer keeps its own clock. Convert deadlines to remaining durations on their respective clocks. Take the **maximum** of the waits for Scope eligibility, takeover of an outstanding claim, local database and network probes, and trials of all required shared dependencies. Recovery at one layer never restarts another timer. This is the earliest opportunity to compete. Authority, domain budget and trial checks still apply.

For due, unblocked work with a claim available and spare queue and Worker capacity, the leader enqueues the request normally when it reaches it on the next regular scan after recovery. The request itself can compete for a trial when cooldown expires. No new request, manual flush or restart is required. Yielding does not trigger immediate redispatch. Recovery does not wake all Scopes, shorten existing delays or replenish budgets. Retain existing messages and scan progress without adding Scope timers, retry counters or scheduling caches.

### Topic Memory with one attempt left

Two windows each need generation followed by the same embedding deployment E. E has just become eligible for a trial. If both windows charge their last attempt and generate before competing for E, the loser consumes its remaining allowance without reaching E.

1. Retain execution-right and budget checks from [RFC 2018](2018-topic-memory-recovery.md). Complete the read-only projection needed to determine model use before `TopicMemoryWorkBudget.begin()`. Keep accounting and blocking for deterministic local rejections. Empty projections still pass the original commit checks. Recheck the stage identified by an existing `last_error_code`. Evaluate query and document embeddings separately. Full-text search can still require vector indexing.
2. For windows requiring a model, identify the first call and all known required downstream dependencies. Obtain local slots in a stable order outside the transaction. In **one short transaction**, lock the Source head, cursor, intent and budget in existing order, revalidate the claim, cursor and allowance, then recheck cluster admission and take all due trial tokens in dependency key order. Complete `begin()` and the first `reserve()` in that transaction. Never wait for interprocess communication or call the model while holding locks.
3. If another caller has triggered a pause since preflight or any slot is unavailable, roll back the entire operation and return unused slots. Pure deferral creates no budget row and leaves attempts, request and token reservations, prior diagnostics and `head_conflict` intact. Commit admits the first call. A later cooldown applies only to new admissions. If the commit reply is lost, check the attempt identity and durable state before proceeding. Never charge twice or send blindly.
4. Check admission before new reservations at each later stage. Revalidate held tokens without competing again. Check expiry before using trial slots and return unused slots promptly. A dependency discovered only after generation or a pause partway through can still incur earlier costs. Keep those costs and yield without skipping the input. Recheck the claim and cursor before publication. A trial token cannot replace the work claim stored in the budget row's `holder_id`.

Topic Memory keeps its limits of three attempts, 512 reserved requests and 64,000,000 token capacity units. If three real 503 failures for one window exhaust its allowance and trigger cluster cooldown together, the window still requires an administrator-authorized retry after model recovery. Ordinary flushes and periodic rechecks grant no allowance. After authorization, any remaining delay from the original failure report still applies. If this is the only work, the trial must also wait for eligible work. Administrator retry receipts and head conflicts retain their semantics. Other artifacts keep their own accounting outside this budget table. Atomic Memory window reduction, Experience candidate commits and Profile review rules remain unchanged.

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
| A disconnect prevents claim release during pure deferral | Release with the original token on the first cycle after reconnecting. Due work need not wait for natural expiry. Exercise takeover, process loss, uncertain commits and failure to store a real failure report without incorrectly clearing a claim |
| Database queue capacity one, both nodes online, A's first connection is refused without cost, B has spare capacity and polls normally | A backs off locally and returns the trial. The original report and due time stay intact. A cannot reclaim the message on its own put or wake-up. B handles the sole request after redelivery. With no healthy node verify no busy loop or obstruction of unrelated work |
| Synchronous calls and spawned Workers share a failing path and receive a 503 on reconnection | Enforce the same local probe limit. The 503 confirms connectivity and counts once under the model rules. Never replay synchronous calls automatically or charge another attempt for a local refusal after a committed reservation |
| Trial interruption, slow generation holding a downstream embedding slot and multiple embedding batches | Return definitely unused slots. After a local disconnect following dispatch, admit independent competition without replaying the original call. With no outcome after holder loss, verify expiry, takeover and rejection of late reports. Check preceding work, per-batch timeouts and remaining execution time |
| Column addition, repeated upgrade, leader change, renewal, shutdown, mode switch and both memory maintenance paths | Adding the column preserves all prior scheduling values. Revocation during cooldown and trial leaves recovery rows byte-for-byte unchanged. Recovery and cleanup leave scheduling terms and deadlines intact |
| Mismatched key and field, unknown version, incorrect nulls, recreation after cleanup, late reports | Invalid rows cannot be taken over, overwritten or deleted. Old tokens cannot affect new rows. Other groups and dependencies remain unaffected |
| One Scope and artifact receive ordinary 503, 502 and 500 responses at seconds 0, 30 and 90, with three HTTP requests in the first call | Counts of one and two, then cooldown until second 120. Verify the same result across artifacts sharing the deployment in one Scope. Preserve the artifact's own delay |
| The same task has 120 seconds of Scope delay, four seconds of local path delay and 30 seconds of cluster cooldown remaining, with no other contention or block | Eligible to compete at second 120 without another 34 seconds. Separately, work already due and deferred solely by a pause can be enqueued on the next scan after recovery without manual intervention. Time trial eligibility, restored health, claim, first outbound call and cursor advancement separately |
| First result is confirmed deployment unavailability, a shared rate-limit 429 or an unattributed 429 | The first two pause immediately. Check shared `Retry-After`, invalid hints and the cap. An unattributed or per-user 429 leaves the count unchanged |
| Two ordinary failures followed separately by success, invalid output, success on another dependency or 24 hours of inactivity | Success resets the count. Invalid results and other dependencies leave it unchanged. After expiry the next failure starts at one. Include final SDK retry success and a successful call admitted concurrently that breaks the streak |
| Eight sequential synchronous Scope flushes, three HTTP requests per ordinary final 503 | Nine outbound requests during the outage, no cursor movement. On recovery, retry through another instance, advance each cursor once and verify zero outbound calls on repeat |
| Concurrent first failures, trial contention, process loss, late reports and leader change during cooldown | One row per dependency, one valid token at a time, successful takeover and no stale success clearing a newer pause. One ordinary 503 fails a trial. After trial success one ordinary 503 counts once, while three consecutive failures within 10 seconds double the delay |
| Background queues and synchronous entry points, including lost or duplicate messages and stale claims | Cover the default in-memory queue and the database queue. Avoid repeated Worker startup when a required dependency is known to be paused. Compare request counts, raw reports, generations, cursors and next attempt times across deferral. Scope delays and cluster cooldowns survive restart and eligible work resumes automatically |
| Two Topic Memory windows each have one attempt left and compete for a known required embedding trial | Only the winner begins generation. The other window retains its attempt, request and token counts. Verify mode changes, administrator retries, repeated receipts and commits without model calls |
| Topic has one attempt left and another caller triggers cooldown after healthy preflight | Exercise cooldown before and after first admission. In the first case there is no dispatch or charge, all budget and diagnostic values stay intact and work can run on recovery. In the second case charge the first call once. Denial at a later stage adds no reservation |
| The only Topic window receives three consecutive real 503 failures | Cooldown expiry, ordinary flushes and periodic rechecks cannot lift `window_attempt_limit`. After administrator retry acceptance, preserve the original remaining delay. Once due the window can run a trial and advance the cursor |
| Upgrade from released versions, healthy traffic and concentrated failures | Verify upgrades and repeated checks on all three backends. Measure database round trips, writes, lock waits, idle Worker churn, outbound requests, recovery time and duplicate publications separately |

### Evidence and limits

Two Supervisors in one process used OceanBase CE 4.3.5.6, a database queue, separate local forwarders and a three-second scheduling lease. Test Workers only verified claims and acknowledged requests. After A lost connectivity, B took over in term 2 and acknowledged a request. With both paths down for four seconds, a control request inserted through an independent connection remained pending without a claim or failure report. After reconnecting, A acknowledged it in term 3. Each request started one test Worker. This experiment verified the existing scheduler's recovery from disconnects. It did not simulate a database process crash or exercise the proposed local retry timing.

With the existing scheduler, two Supervisors in one process used controlled TCP Workers and an OceanBase database queue of capacity one. A recorded a connection refusal as a real failure and stopped. B processed another Scope about 0.90 seconds after the refusal, but started the original task only after 32.94 seconds. This demonstrates the effect of a Scope failure report on a healthy successor. It did not test sustained competition between live nodes.

Separate single-Scope Atomic Memory and Topic Memory runs used SQLite, spawned Workers and a controlled HTTP model. The model recovered immediately after the third failure settled. Atomic Memory had a 106.41-second delay under existing rules and sent its next request 122.09 seconds after recovery. Topic Memory exhausted its allowance. About 102 seconds of the original delay remained after administrator authorization, and the cursor advanced 112.90 seconds after acceptance. These observations cover existing scheduling and budgets only. They do not measure recovery with the proposed admission rules.

On the [master baseline](https://github.com/oceanbase/powercontext/commit/018351200f1a13291c3662cd6b0486fb31d8b81c), an ordinary leadership change preserved a cooldown record inserted after adding the column in an isolated SQLite database. Switching from global to dedicated scheduling with the existing migration changed its recovery generation from 7 to 8 and brought the deadline forward. The existing standalone Topic maintenance validator also rejected the five-column layout. Both paths require adaptation.

Separate SQL experiments ran on SQLite and OceanBase CE 4.3.5.6. Adding the column preserved the original values of `global` and `artifact:memory` and both new fields read `NULL`. Restricting revocation to scheduling keys and null payloads preserved cooldown and trial rows and two controls with mismatched keys and fields. Of eight concurrent connections on one host, none obtained a token during cooldown, one succeeded at the deadline and one took over after expiry. Expired, superseded and duplicate success reports had no effect.

In an isolated SQLite example, a single Scope received simulated ordinary 503, 502 and 500 outcomes at seconds 0, 30 and 90. The count went from one to two, then cooldown lasted until second 120. The example also verified accumulation across artifacts, reset on success, immediate pause on a shared rate limit, expiry and dependency isolation. It supplied call outcomes directly without running an SDK or scheduler.

A separate admission experiment used two Core instances in one process, SQLite and a controlled HTTP model. For eight Scopes calling `POST /v1/memory/flush` sequentially, outbound model requests during the outage fell from 24 to nine. After 31 seconds, manual retries through the other instance advanced all eight cursors from zero to one. With eight initial calls admitted concurrently, that first batch still sent 24 requests. During cooldown the second batch dropped from 24 to zero. This experiment tested only call suppression and recovery across multiple Scopes. The full migration chain, automatic background recovery under the proposed backoff rules, multi-host throughput and live model services remain unverified.

# Drawbacks

A restart loses local backoff progress and pending release records. Outstanding claims still follow existing takeover rules. Simultaneous restarts may cause an initial connection spike. The database queue gives other consumers time to act without guaranteeing a particular winner. If only the affected node is available, path verification may take one extra pop interval. Real failures can still delay a Scope for up to 30 minutes, and exhausted windows may require human authorization. A successor may repeat an external call sent during a failure. Business commit checks cannot eliminate duplicate billing risk.

Sharing the table requires every maintenance path to recognize both row types. Retired deployments that never recover can leave records behind. Managed calls read dependency state at admission and check for concurrent failures when settling a success. Simultaneous failures contend on the same row. If a provider repeatedly returns an ordinary 500 for one particular input, three independent failures from one caller could pause a healthy shared deployment. Endpoint aliases and credential rotation split observations. Restoring concurrency immediately after trial success can overload the upstream again under a large backlog.

# Rationale and alternatives

Nodes cannot reliably update shared state while disconnected from the database. A model network failure may affect just one path. Local backoff lets healthy nodes keep working. Recovery uses durable intents and committed progress without an additional retry list.

A model outage affects calls to a deployment. Counting independent calls per dependency detects sustained failures even in a single Scope. Requiring three consecutive ordinary upstream failures protects other callers from an isolated error. Pausing immediately on a confirmed shared fault avoids calls already expected to fail.

The lease table already has a unique key, holder, generation and deadline for coordinating a single trial. One nullable field lets instances combine distributed failure evidence and retain cooldown progress. A dedicated table simplifies maintenance isolation but requires another schema to manage. In-process counts miss distributed failures, state attached to a scheduling group depends on leadership or mode changes, and Scope failure reports clear on successful acknowledgement. A separate dependency key lets each kind of state follow its own lifecycle.

# Prior art

[Recovery discussion #3424](https://github.com/oceanbase/powercontext/pull/3424) and [#2128](https://github.com/oceanbase/powercontext/issues/2128) discuss shared model failures. [Distributed processing RFC 3175](3175-distributed-artifact-processing.md) and [Supervisor RFC 1515](1515_artifact_processing_supervisor.md) define queues, scheduling leases, claims and commits. [Topic Memory recovery RFC 2018](2018-topic-memory-recovery.md) and [inference budget RFC 2127](2127_inference_budget_contract.md) constrain window authorization and per-request costs respectively.

# Unresolved questions

How do the local retry cap and jitter affect recovery latency and peak reconnections across cluster sizes and outage durations? Under low traffic and heavy concurrent backlog, how often do the three-failure threshold, 24-hour idle expiry and doubled delay for a relapse within 10 seconds cause false pauses, missed incidents or repeated pauses?

# Future possibilities

If sustained congestion follows recovery in measured workloads, consider gradual traffic restoration per dependency. Explicit shared quota mapping, Gateway route failures, oversized inputs and cross-artifact window budgets can be evaluated independently.
