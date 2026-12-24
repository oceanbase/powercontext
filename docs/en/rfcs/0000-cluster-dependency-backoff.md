---
title: "RFC 0000: Cluster backoff and recovery for shared model dependencies"
description: "Scheduling leases and dependency recovery records share a table with independent leadership and model trial lifecycles. Existing Scope scheduling, budgets and commit rules remain in force."
---

- Proposal Name: `cluster_dependency_backoff`
- Start Date: 2026-12-24
- RFC PR: Pending
- Tracking Issue: [#2128](https://github.com/oceanbase/powercontext/issues/2128)

# Summary

**The Scope scheduler decides when work is due. The cluster only decides whether this model call can proceed.** Pause immediately on confirmed deployment unavailability or a shared rate limit. For ordinary upstream 500, 502 and 503 errors, pause after three consecutive failures, counting each logical call once. The same rules apply with a single Scope.

Core adds one nullable field, `recovery_state`, to `pc_artifact_processing_leases`. Instances sharing a database use one separate row per failing dependency and verify recovery with one real call after cooldown. Scheduling leases and dependency recovery records have their own keys, holders, generations and expiry rules. No new table or historical backfill is needed.

# Motivation

Suppose eight Scopes each have one new record and use the same generation model. After the first Scope receives a 503, its background task waits, but the other seven Scopes can still call the model. If the SDK sends three HTTP requests per logical call, one pass produces 24 failed requests. Adding Workers concentrates this traffic into a shorter interval.

[Existing scheduling](3175-distributed-artifact-processing.md) already records failures for each `(binding_name, scope_id)` in `pc_artifact_processing_intents.last_report`. The leader uses `next_attempt_at` to determine when work is due. Failures use exponential backoff starting at 30 seconds with deterministic jitter and a 30-minute ceiling. Domain blocks normally get a check every five minutes. Leadership changes, restarts and additional ordinary requests preserve the basis for the delay.

Even in a single Scope, a delay for Atomic Memory leaves Experience processing and synchronous flushes free to call the same deployment. All callers need to know when that dependency becomes unavailable. Multiple independent scheduling groups can share the deployment. Keeping the pause in the scheduling leader's memory would let a leadership change end the cooldown early.

# Guide-level explanation

The cluster has a single Scope. Two Servers share a database and generation deployment G. Embedding deployment E is healthy. Suppose existing scheduling gives Atomic Memory three attempts at the following database times. The scheduler determines the actual intervals.

| Time | Event | Result |
| --- | --- | --- |
| Second 0 | Atomic Memory calls G. The SDK sends three HTTP requests and ends with an ordinary 503 | G records one failure. Atomic Memory backs off as usual |
| Second 30 | The next logical call ends with a 502 | G has two consecutive failures |
| Second 90 | Another call ends with a 500 | The third consecutive failure pauses G until second 120. Suppose Atomic Memory is next due at second 210 |
| Second 100 | Experience work is due and needs G | Defer with no outbound call and no new failure. Work using only E and reviews requiring no model proceed |
| Second 110 | The scheduling leader changes | G's deadline stays at second 120 |
| Second 120 | The two Servers have eligible Experience and Profile work that needs G | Only one can run the trial. Success at second 121 restores G. Atomic Memory still waits until second 210 |

If the trial returns another ordinary 503 at second 121, the next opportunity for G is at second 181 or later. Without eligible work the cluster waits without sending a synthetic probe. If the very first call instead confirms a shared rate limit on G with a valid `Retry-After` of 120 seconds, G pauses at second 0 until second 120.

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

`recovery_state` stores version `v=1`, the current `phase` and last change time `updated_at`. Only `observing` stores `consecutive_failures`, either 1 or 2. Cooldown and trial retain the last delay in `cooldown_seconds`. After a successful trial, briefly retain that delay and the success time `recovered_at` to detect a relapse. The table columns are the sole source for holder, generation and lease deadline. Exclude Scope identifiers and digests, plaintext credentials, inputs, model outputs, cursors and window budgets.

### Independent lifecycles

The persistence layer exposes separate scheduling and recovery operations. They may share database clock and locking primitives. Recovery must never call scheduling election, renewal or revocation methods. Enforce each write condition in the database to guard against concurrent changes after a read.

- **Scheduling** accepts only valid scheduling groups with `recovery_state IS NULL`. Single-process startup, election, renewal, term checks, leadership loss and shutdown revocation target the specific group and retain existing holder and term checks. Scheduling heartbeats cannot renew trials. Leadership changes cannot clear a pause.
- **Recovery** accesses only the exact dependency key with `recovery_state IS NOT NULL`. Core instances using that dependency compete for a trial, including API instances without a Supervisor. Trials have no heartbeat. After process exit, another caller can take over at expiry. Recovery cannot elect a leader, extend a term or revoke scheduling authority.
- **Invalid rows** require checking the key and field together after lookup. On a mismatch, unknown version, corrupt payload or inconsistent phase and deadline, reject the operation for that key and record a diagnostic. Never treat the row as absent, overwrite it, fall back to a scheduling lease or clean it up automatically. Other keys continue operating.

For example, while G's trial holder has a generation 8 token, `global` changes from term 12 to 13. The trial holder may still report G's outcome before expiry. If it loses the Scope's `claim_token`, it cannot publish that Scope's artifact. Conversely, an expired trial token invalidates the late health report. Business commits still require independent claim, evidence and version checks.

## 3. Detection and recovery

The inference adapter classifies **the final outcome of one logical call** in the following order. Only the caller reports it, once. SDK retries, structured corrections, embedding batches and parent-process telemetry add no extra reports. Two 503s followed by a valid result within one call settle as one success.

| Final outcome | Effect of an ordinary call on this dependency |
| --- | --- |
| The upstream explicitly reports deployment unavailability or a rate-limit 429 confirmed to apply to the deployment's shared quota | Enter cooldown immediately, regardless of the current count |
| An ordinary upstream 500, 502 or 503 with no confirmation of deployment-wide impact | Count these codes together. Enter cooldown on the third consecutive failure |
| A model result that satisfies the contract | Reset the consecutive failure count |
| A per-user or unattributed 429, authentication or configuration error, oversized input, invalid JSON, incorrect vector dimensions, connection failure, timeout, interrupted stream or cancellation | Preserve existing error handling and leave the count unchanged |

An immediate pause requires trusted provider error codes or quota metadata identifying the affected deployment or shared limit. A 503, a 429 or a `Retry-After` header alone cannot establish that scope. The adapter must preserve the necessary upstream classification before normalizing errors. A generic `PROVIDER_UNAVAILABLE`, a domain `model_unavailable` or a 503 from Core itself cannot be counted on its own. Work without an outbound call, evidence conflicts, local limits and database errors generate no dependency reports.

**Consecutive outcomes follow the database settlement order of valid reports for the same dependency.** Later calls scheduled for the same Scope and artifact count, as do independent calls by other artifacts. There is no short aggregation window or active Scope count lookup. For example, 500, success, 502 and 503 leave a count of two. Each dependency is independent. To discard stale evidence after prolonged inactivity, the count expires 24 hours after its last increment, even if cleanup has not run.

### State transitions

| Phase | Admission and transition |
| --- | --- |
| Absent or `healthy` | Admit. A confirmed shared fault goes directly to `cooldown`. The first ordinary upstream error enters `observing` with a count of one. Healthy calls create no row |
| `observing` | Continue admitting. Success restores `healthy`. A confirmed shared fault or the third consecutive ordinary upstream error enters `cooldown`. Clear the count on leaving this phase |
| `cooldown` | Defer until the deadline. One eligible operation then changes the row to `trial` in a short transaction and obtains the exclusive trial token |
| `trial` | Defer other calls. Valid success restores `healthy` and normal concurrency. A confirmed shared fault or one ordinary upstream 500, 502 or 503 restarts cooldown with twice the delay. After expiry one new holder can take over |
| Inconclusive trial | If nothing was sent, return to `cooldown` with the current time as the deadline for immediate competition. For an unattributable outcome after dispatch, wait 30 seconds without doubling. If the process disappears without reporting, wait for token expiry |

Initial cooldown lasts 30 seconds. During the 10 seconds after trial success, ordinary calls still follow the classification and thresholds above. If they trigger another pause, double the previous effective delay. Measure the interval from `recovered_at`. Changes to the count cannot extend it. Later pauses start at 30 seconds.

When starting or doubling cooldown, take the longer of the calculated delay and the remaining time in a valid shared `Retry-After` on that outcome, capped at 1,800 seconds. Only a hint confirmed to apply to the shared dependency can extend cooldown. Use common built-in constants without adding deployment settings or a global policy lease.

### Concurrency and late reports

1. At admission, look up the row identity, generation and database time by primary key. Recheck the current row at settlement. For an existing row require the same UUID and generation. Concurrent calls admitted without a row may increment the count or reset it on success in the first generation 1 `observing` row. Even a success admitted before the first failure must check the current count at settlement. Ordinary reports cannot clear a pause once cooldown starts.
2. SQLite acquires a write lock first. MySQL-compatible backends use `FOR UPDATE`. On a concurrent first-insert conflict, reread under lock. Read database UTC time after taking the lock and round deadlines up to the column's precision. Keep the generation and UUID when starting or incrementing a failure count. Resetting the count on success, pausing, acquiring, releasing, taking over or settling a trial increments the generation and replaces the UUID. Discard reports from earlier generations. Hold no transaction or row lock during network I/O.
3. Ordinary report validity and trial leases cover the call's execution deadline plus 60 seconds for reporting. This allowance applies only to an individual report. Discard expired reports and never replay a report whose commit outcome is unknown. In the trial settlement transaction verify the full key, `trial` phase, holder, generation and unexpired deadline. Reject old tokens after takeover and accept a repeated report at most once. Pausing and takeover cannot retract in-flight requests. Never replay a call with an indeterminate outcome.

## 4. Existing Scope scheduling

The leader discovers work at its existing scan interval using `last_report` and `next_attempt_at`. Only final outcomes of real calls feed the dependency count. It never reads or aggregates Scope failure reports. Execution nodes retain the order of request-generation, claim, domain block and authorization checks. For a known required dependency, a read-only check before Worker startup may avoid a launch without taking a trial slot. Recheck shared state at the actual call to cover old messages, reused Workers and synchronous entry points. Add no per-Scope delay, retry counter, queue message or scheduling cache.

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
| Cleanup | Scan by recovery key prefix in batches. Delete only `healthy` rows unchanged for at least 24 hours or `observing` rows with expired counts. Recheck key, phase, generation, holder and time under lock. Expired cooldowns and trials permit competition or takeover only. Keep scheduling rows untouched and table scans off the call path |

If coordination reads fail, defer the managed call and recheck at the existing scheduling cadence. Report failures after dispatch leave the business result intact without replay. Follow the [observability guide](../development/observability.md) to distinguish pauses, trials, recovery and coordination failures by dependency type, reason and wait duration. Keep Scopes and dependency fingerprints out of metric labels. Queue protocols, OpenAPI, public SDK signatures and CLI remain unchanged.

## 6. Acceptance

| Scenario | Observable result |
| --- | --- |
| Column addition, repeated upgrade, leader change, renewal, shutdown, mode switch and both memory maintenance paths | Adding the column preserves all prior scheduling values. Revocation during cooldown and trial leaves recovery rows byte-for-byte unchanged. Recovery and cleanup leave scheduling terms and deadlines intact |
| Mismatched key and field, unknown version, incorrect nulls, recreation after cleanup, late reports | Invalid rows cannot be taken over, overwritten or deleted. Old tokens cannot affect new rows. Other groups and dependencies remain unaffected |
| One Scope and artifact receive ordinary 503, 502 and 500 responses at seconds 0, 30 and 90, with three HTTP requests in the first call | Counts of one and two, then cooldown until second 120. Verify the same result across artifacts sharing the deployment in one Scope. Preserve the artifact's own delay |
| First result is confirmed deployment unavailability, a shared rate-limit 429 or an unattributed 429 | The first two pause immediately. Check shared `Retry-After`, invalid hints and the cap. An unattributed or per-user 429 leaves the count unchanged |
| Two ordinary failures followed separately by success, invalid output, success on another dependency or 24 hours of inactivity | Success resets the count. Invalid results and other dependencies leave it unchanged. After expiry the next failure starts at one. Include final SDK retry success and a successful call admitted concurrently that breaks the streak |
| Eight sequential synchronous Scope flushes, three HTTP requests per ordinary final 503 | Nine outbound requests during the outage, no cursor movement. On recovery, retry through another instance, advance each cursor once and verify zero outbound calls on repeat |
| Concurrent first failures, trial contention, process loss, late reports and leader change during cooldown | One row per dependency, one valid token at a time, successful takeover and no stale success clearing a newer pause. One ordinary 503 fails a trial. After trial success one ordinary 503 counts once, while three consecutive failures within 10 seconds double the delay |
| Background queues and synchronous entry points, including lost or duplicate messages and stale claims | Cover memory, database and Redis queues. Avoid repeated Worker startup when a required dependency is known to be paused. Compare request counts, raw reports, generations, cursors and next attempt times across deferral. Waits survive restart and eligible work resumes automatically |
| Two Topic Memory windows each have one attempt left and compete for a known required embedding trial | Only the winner begins generation. The other window retains its attempt, request and token counts. Verify mode changes, administrator retries, repeated receipts and commits without model calls |
| Upgrade from released versions, healthy traffic and concentrated failures | Verify upgrades and repeated checks on all three backends. Measure database round trips, writes, lock waits, idle Worker churn, outbound requests, recovery time and duplicate publications separately |

### Evidence and limits

On the [master baseline](https://github.com/oceanbase/powercontext/commit/018351200f1a13291c3662cd6b0486fb31d8b81c), an ordinary leadership change preserved a cooldown record inserted after adding the column in an isolated SQLite database. Switching from global to dedicated scheduling with the existing migration changed its recovery generation from 7 to 8 and brought the deadline forward. The existing standalone Topic maintenance validator also rejected the five-column layout. Both paths require adaptation.

Separate SQL experiments ran on SQLite and OceanBase CE 4.3.5.6. Adding the column preserved the original values of `global` and `artifact:memory` and both new fields read `NULL`. Restricting revocation to scheduling keys and null payloads preserved cooldown and trial rows and two controls with mismatched keys and fields. Of eight concurrent connections on one host, none obtained a token during cooldown, one succeeded at the deadline and one took over after expiry. Expired, superseded and duplicate success reports had no effect.

In an isolated SQLite example, a single Scope received simulated ordinary 503, 502 and 500 outcomes at seconds 0, 30 and 90. The count went from one to two, then cooldown lasted until second 120. The example also verified accumulation across artifacts, reset on success, immediate pause on a shared rate limit, expiry and dependency isolation. It supplied call outcomes directly without running an SDK or scheduler.

A separate admission experiment used two Core instances in one process, SQLite and a controlled HTTP model. For eight Scopes calling `POST /v1/memory/flush` sequentially, outbound model requests during the outage fell from 24 to nine. After 31 seconds, manual retries through the other instance advanced all eight cursors from zero to one. With eight initial calls admitted concurrently, that first batch still sent 24 requests. During cooldown the second batch dropped from 24 to zero. This experiment tested only call suppression and recovery across multiple Scopes. The full migration chain, automatic background recovery, multi-host throughput and live model services remain unverified.

# Drawbacks

Sharing the table requires every maintenance path to recognize both row types. Retired deployments that never recover can leave records behind. Managed calls read dependency state at admission and check for concurrent failures when settling a success. Simultaneous failures contend on the same row. If a provider repeatedly returns an ordinary 500 for one particular input, three independent failures from one caller could pause a healthy shared deployment. Endpoint aliases and credential rotation split observations. Restoring concurrency immediately after trial success can overload the upstream again under a large backlog.

# Rationale and alternatives

An outage affects calls to a deployment. The number of Scopes using it depends on the workload. Counting independent calls per dependency detects sustained failures even in a single Scope. Requiring three consecutive ordinary upstream failures protects other callers from an isolated error. Pausing immediately on a confirmed shared fault avoids calls already expected to fail.

The lease table already has a unique key, holder, generation and deadline for coordinating a single trial. One nullable field lets instances combine distributed failure evidence and retain cooldown progress. A dedicated table simplifies maintenance isolation but requires another schema to manage. In-process counts miss distributed failures, state attached to a scheduling group depends on leadership or mode changes, and Scope failure reports clear on successful acknowledgement. A separate dependency key lets each kind of state follow its own lifecycle.

# Prior art

[Recovery discussion #3424](https://github.com/oceanbase/powercontext/pull/3424), [distributed processing RFC 3175](3175-distributed-artifact-processing.md), [Topic Memory recovery RFC 2018](2018-topic-memory-recovery.md) and [inference budget RFC 2127](2127_inference_budget_contract.md) cover shared failures, execution rights, window allowances and per-request limits respectively. This proposal covers only shared dependency failures in [#2128](https://github.com/oceanbase/powercontext/issues/2128).

# Unresolved questions

Under low traffic and heavy concurrent backlog, how often do the three-failure threshold, 24-hour idle expiry and doubled delay for a relapse within 10 seconds cause false pauses, missed incidents or repeated pauses?

# Future possibilities

If sustained congestion follows recovery in measured workloads, consider gradual traffic restoration per dependency. Explicit shared quota mapping, Gateway route failures, oversized inputs and cross-artifact window budgets can be evaluated independently.
