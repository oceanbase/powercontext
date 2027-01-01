---
title: "RFC 3481: Node and cluster backoff and automatic recovery for artifact processing"
description: "Pause artifact processing according to the scope of a fault. Nodes recover connections independently, the cluster coordinates trials for shared models, and Scopes keep their scheduling rules and business attempts."
---

- Proposal Name: `cluster_dependency_backoff`
- Start Date: 2026-12-24
- RFC PR: [oceanbase/powercontext#3481](https://github.com/oceanbase/powercontext/pull/3481)
- Tracking Issue: [#2128](https://github.com/oceanbase/powercontext/issues/2128)

# Summary

Nodes recover database connections and model access paths independently. If multiple nodes confirm a model failure or the upstream explicitly reports a shared fault, the cluster pauses affected calls and admits one real task after cooldown. From the first confirmed node or dependency interruption, the Scope retains its pending work and business attempts. Request and token costs still accrue. Normal scheduling resumes after recovery.

# Motivation

The [scheduler](3175-distributed-artifact-processing.md) records failures by `(binding_name, scope_id)`. If a model connection failure on A triggers Scope backoff, B must wait even when its connection works.

A Topic Memory window has 3 business attempts. If 3 calls return consecutive 503s, the window can exhaust them and require administrator approval even after recovery.

When many Scopes share a model, independent retries amplify load. Healthy nodes should take over local failures while the cluster limits calls during a shared outage.

# Guide-level explanation

A Topic window in one Scope has failed twice for business reasons. Its delay has elapsed and **one business attempt remains**. Request and token budgets suffice. Nodes A, B and C can claim this window in turn through the database queue. They share generation model G. An ordinary 503 gives no failure scope.

| Event | Scheduler behavior |
| --- | --- |
| A calls G and gets an ordinary 503 | A yields. The window retains its last attempt. Committed request and token reservations stay charged. Another node can pick it up through normal scheduling |
| A receives its third consecutive ordinary 503 from G | A pauses its own calls to G and reports the failure. The cluster starts observing G. B and C can still call G |
| Within 30 seconds of A's first report, B also gets three consecutive ordinary 503s from G | B pauses its own calls to G. The cluster waits another 3 seconds for nodes that can still reach G to report success |
| No node reports a qualifying success | The cluster pauses calls to G for 30 seconds. Work that uses only other models or needs no model continues |
| Cooldown expires and B wins the trial | B calls G for this window. It uses the successful result directly, publishes the artifact after validation and advances the cursor. No extra probe or manual retry is needed |

If B gets another ordinary 503 during the trial, B backs off locally. The cluster can try again after at least 3 seconds. The window retains its last attempt.

Two cases need no cluster cooldown.

- **C can still reach G.** If C learns of this observation, starts a call and reports success in time, the cluster cancels the observation. C can complete the window directly. A and B retain their local waits.
- **A is the only node.** No second node can confirm ordinary 503s. The observation expires and A can try the same task when its local cooldown ends. No other Scope is needed.

# Reference-level explanation

## 1. Scope of the proposal and fault classification

This proposal covers built-in generation and embedding calls when Atomic Memory, Topic Memory, Experience and Profile consume Sources. Synchronous Memory / Profile flush and Experience incubate use the same admission checks and return promptly under their existing error contracts when restricted, without automatic retries. Topic Memory flush continues to accept only asynchronous requests.

Reads, retrieval, explicit generation, readiness checks, Dream, plugins and optional Gateway prefix routing retain their current behavior. Fallback to ordinary extraction checks only the managed calls it needs. Database initialization, migrations and business APIs retain their timeout contracts.

The processor verifies authorization and identifies required dependencies. The inference adapter classifies errors before normalization. It settles **one final result per logical call**. SDK retries, structural corrections and batches within one embedding call do not count separately.

| Result | Handling |
| --- | --- |
| Temporary database disconnection, temporary pool exhaustion or confirmed DNS or transport failure on a model path | Restrict only the affected pool or path on this instance |
| Ordinary upstream 429, or 500, 502 or 503 | Track consecutive failures locally in two classes, `429` and `5xx`. Report for observation at the threshold |
| A trusted upstream explicitly reports that the entire deployment is unavailable or confirms that a 429 reflects a shared rate limit for this dependency | Start cluster cooldown on the first confirmation |
| An actual model response satisfies the call contract | Count a dependency success even if business logic skips the write, requests review or encounters a publication conflict |
| Per-user rate limit, unpaid balance, hard quota exhaustion, authentication or configuration error, input or output validation failure, unattributed timeout, cancellation or other error | Keep existing error handling and leave the above counters unchanged |

Direct classification as a shared fault requires structured provider evidence. A status code alone, `Retry-After`, error text, `PROVIDER_UNAVAILABLE`, `model_unavailable` or a 503 from Core is insufficient. A 504 keeps its timeout semantics. Cache hits, empty windows and denials before dispatch do not establish model health.

**The cause that stopped the task determines settlement.** A task can still commit if optional embedding fails and fallback succeeds. A subsequent independent business error still counts against the Scope. Failure thresholds govern only admission of later calls.

## 2. Node backoff

The parent instance manages local state for synchronous calls, scheduling groups and spawned Workers. Workers request slots and report results over a control channel. Losing it suspends new calls. Instance restart or configuration removal clears the corresponding state. Leader or Worker changes preserve it.

### Database and network connections

Database pools and model access paths back off independently. Use a monotonic clock and delays of 1, 2, 4, 8, 16 and 30 seconds, capped at 30 seconds thereafter. Randomly take 80% to 100% of each delay. Allow one time-bounded attempt when due. Success resets the delay. Concurrent failures advance it by one step. Reclaim cancelled or unused slots.

The Supervisor checks backoff deadlines when computing the next wakeup and again before execution. During backoff, scan notifications, queue messages and Worker exits only flag pending work for the affected target. Overdue scan timers must not cause busy loops. Other targets, required renewals and process cleanup continue.

- **Database.** Suspend new scans, enqueueing, dequeueing, claims and Worker starts on the affected pool. Stop new managed calls if coordination state cannot be verified. Backoff requires no database write. On OceanBase, stop dispatch under the old term immediately on renewal failure. Revoke only if holder and term can be verified. On reconnect use a short transaction to check connectivity and scheduling authority before resuming or running for leadership under existing rules. Single-process mode retains its term rules. API-only instances never run for leadership. Lock contention, permission and schema errors retain their existing handling.
- **Model network.** Temporary DNS failures, refused connections, connect timeouts and confirmed transport interruptions restrict only the affected path. Even several disconnected nodes cannot trigger a cluster pause on that basis. A trusted HTTP response confirms path recovery. A 503 response still counts as a model failure.

### Models and Topic stages

The parent counts results in arrival order per dependency across Scopes within one instance. A new failure class starts at 1. Qualifying success resets the count. Other results leave it unchanged. Below-threshold counts expire 24 hours after the last increment. Peer success, refresh and cluster generation changes preserve local counts and waits.

- **First two failures.** Space background retries at least one scan cycle apart, per stage for Topic and per dependency elsewhere. Synchronous calls may skip the short delay for ordinary 5xx responses.
- **Ordinary 429.** Restrict all relevant local entry points from the first response. On a monotonic clock use the longer of one scan cycle and the remaining time on a valid `Retry-After`, capped at 1,800 seconds. Wait one cycle for a missing or invalid hint. Keep the latest concurrent deadline. Success and wakeups cannot lift it early.
- **Third consecutive failure of the same class.** After 30 seconds of local cooldown, allow one logical call as a trial. Success clears cooldown. Another ordinary 429 or 5xx doubles the delay from failure time. Take the longer of cooldown and rate limiting, capped at 1,800 seconds. Background trials can stagger by up to 1 second per round for local trials alone. When a cluster trial is also needed, use only the staggered refresh in section 4.
- **Concurrency.** Check the round, holder and deadline per target. Late results cannot change a newer round. After an inconclusive attempt, allow independent work to try only once execution has ended or the slot has expired. Background work waits at least one scan cycle.

Topic also limits calls per dependency and stage, including `probe`, `global`, `planner`, query and document embedding. Count at most one interruption per stage per round. Ignore skipped stages and reset only after all required batches succeed. A stage trial covers one execution. A stage threshold alone pauses that stage locally without a cluster report.

For example, if `probe` succeeds and `global` returns 503 on the same model each round, the model count returns to 1 each time. Only `global` pauses after the third round.

## 3. How the cluster confirms and clears a fault

Instances sharing a Server database form a cluster. Derive the **dependency key** from trusted configuration covering capability (generation or embedding), provider, normalized address, deployment and effective account or credential identity. Distinguish hosts for loopback addresses. Artifacts using the same key share the recovery row defined in section 7. Without a stable key, apply local limits only and settle by actual cause.

Hash the dependency key with the trimmed, case-normalized result of `socket.gethostname()`. Hostnames must identify independent nodes and survive rebuilds. Count each host once. Instances without stable identity cannot confirm a failure independently. They must honor pauses and may report success or run trials.

### Observation and confirmation

| Current state | Event | Transition |
| --- | --- | --- |
| No row or `healthy` | The first node reaches the consecutive failure threshold for a dependency | Write `observing` and collect reports of the same class for 30 seconds. Ordinary calls continue |
| `observing` | A second independent node reaches the threshold for the same dependency and class before collection closes | Keep the observation round and set the deadline to 3 seconds after the second registration |
| `observing` | A qualifying success commits first, or collection closes with only one reporting node | Return to `healthy` and clear the observation evidence |
| `observing` | Two nodes have confirmed the fault and the confirmation period ends without a qualifying success | Start `cooldown` at the confirmation deadline |
| No row, `healthy` or `observing` | Explicit shared fault | Start `cooldown` at database settlement |

The first report creates an `observation_id` and the second retains it. Only ordinary calls or local trials admitted with this identifier that actually reach the same dependency and succeed can counter the reports. Earlier admissions settle locally.

The parent coalesces reports by round. Same-node, different-class, duplicate or extra reports never extend it. A repeat report requires a fresh local trial failure of the same class. Any active instance or the next user settles expiry. Success and expiry serialize on one row. The first valid committed transition wins.

### Cooldown and the exclusive trial

New incidents start with a 30-second cooldown. Late settlement never restarts it. Pause ordinary calls to the dependency. Once due, one real task obtains the exclusive token and enters `trial`. Tokens have no heartbeat. Take over after expiry if the holder disappears. Only a successful trial restores health.

| Trial result | Settlement by the holder |
| --- | --- |
| Success | Write `healthy` and clear the duration and deadline. Each node resumes concurrency subject to its own conditions |
| Ordinary 429 or 5xx | Return to `cooldown` for 3 seconds without another observation. Apply section 2 locally, starting at 30 seconds or doubling once if this was also a local trial |
| Explicit shared fault | Restart cooldown at twice the last full duration |
| Confirmed non-dispatch, or a local link interruption with confirmed end of execution | Return to an already due `cooldown`. Apply the local connection rules to the affected link |
| Dispatched but inconclusive | Return to an already due `cooldown` once execution is known to have ended. Otherwise wait for token expiry. Apply existing business settlement rules and never automatically replay a call with an unknown outcome |

On initial cooldown or recurrence of an explicit shared fault, store the longer of the calculated duration and remaining valid shared `Retry-After` in `cooldown_seconds`, capped at 1,800 seconds. The 3-second interval after an ordinary failure changes only the deadline. A local-only trial confirming a shared fault initiates cluster cooldown and releases its local slot, leaving verification pending without adding a local delay. A holder of a cluster token settles through that token alone.

## 4. Call admission and concurrency control

### Local cache and periodic refresh

Each Core instance, including an API-only instance, independently chooses a refresh offset in its first second. About once a second it reads the latest committed state, row identity, deadline and database time from the authoritative database in batches by full primary key. Ordinary reads take no write locks. Workers, pagination and scheduling renewals do not poll independently.

Refresh recently used dependencies and those with pending work or calls in flight. **Keep refreshing known `observing`, `cooldown` and `trial` dependencies even when idle.** Keep the key after expiry or refresh failure. Stop polling once it is healthy and idle or its configuration is removed. Without work, only refresh state and settle expired observations. Send no probes.

On first use or expiry of ordinary permission, requests for the same key share a time-bounded refresh. No row, `healthy` or `observing` permits ordinary calls. Permission lasts at most 2 seconds from query start on the monotonic clock and cannot outlive the observation deadline. Verify and settle at expiry. Failed refreshes, corrupt records or loss of the control channel disable permission. Newer reads or transitions invalidate older results.

Check local path, dependency, stage and cluster permission before dispatch. On a healthy cache hit, ordinary admission, success and the first two ordinary failures add no per-call Lease reads or writes. Threshold crossings, success evidence and trial outcomes are reported proactively. A cluster pause can take 1 to 2 seconds to propagate. New reservations and outbound calls are possible during that interval.

### Staggered acquisition at expiry

1. **Wait for a regular refresh.** Acquisition or takeover requires a regular batch read whose database time has reached the cooldown or token deadline. First-use reads, on-demand refreshes, wakeups, leader changes and local timer expiry never trigger lock attempts. Avoid per-task reads during a known pause.
2. **Select a local candidate.** Real work obtains local slots first. The parent atomically allocates an attempt using the latest valid regular result, less than 2 seconds old from query start. Allow one attempt per instance, key and refresh, with at most one in flight across refreshes. Prechecks and enqueueing consume none. Handoff counts as an attempt. After rollback wait for the next refresh, when the same generation is eligible again.
3. **Obtain a database grant.** Skip contention on seeing a valid token. Otherwise reread the full key, phase, holder, generation and deadline in a short transaction. Commit the exclusive grant only if all match the refresh and database time under lock confirms expiry. Losers reuse the returned state and release unused slots. Never hold a business claim, Worker or connection while awaiting a refresh.

For example, an API-only instance that discovers an expired cooldown on the first synchronous flush returns the usual error and keeps refreshing. Even after a long idle interval, a later independent request can use a fresh regular result to apply for a trial. The original request is never replayed.

### Transactions and deadlines

SQLite takes a write lock first. MySQL-compatible backends use `FOR UPDATE`. Read database UTC under lock and round deadlines up to column precision. Insert at generation 1 and reread on conflict. Updates must match the locked version, increment the generation and replace the UUID. Never hold a transaction across a model call or an interprocess wait.

- **Fault reports.** Match the healthy row identity at admission. When initial reports race, the later writer may use `base_identity` only to confirm a second node reporting from the same healthy state. Verify observation reports by round. Reject duplicate, expired or mismatched reports. Ordinary reports cannot overwrite cooldown or a trial.
- **Trial tokens.** For takeover, return and settlement verify the key, `trial`, holder, generation and deadline in the transaction. Takeover requires expiry. Return and settlement require a valid token. Recheck the token and remaining time against the authoritative database before use. Return unused slots promptly.
- **Deadlines.** Ordinary result validity and trial leases cover the execution limit plus 60 seconds for reporting. Use the whole generation call or the sum of embedding batch timeouts. Include required preceding work for stage trials and early grants. Execution cannot exceed remaining task time or use the shared reporting margin.

A failed cooldown or trial write leaves the business result intact and must never trigger a model replay. Publication still requires claim, cursor and version checks. On an unknown commit outcome, suspend affected local calls and read back the authoritative row first. Honor any still-valid trial. Only outstanding valid success evidence for the same round may be resubmitted.

## 5. How the scheduler preserves and resumes pending work

The scheduler scans Scope processing requests (Intents) at the usual interval and derives `next_attempt_at` from `last_report`. For a candidate node take the **maximum** remaining wait across business backoff, claim takeover, local paths, dependencies, stages and cluster admission. The timers neither add up nor restart one another.

### Enqueueing and consumption

If a known required dependency has an unexpired cluster cooldown or a valid trial token, keep the Intent and skip enqueueing. Drain old messages without claiming or starting Workers. Enqueue trial candidates once a regular refresh confirms expiry, without waiting for `healthy`. Work with unknown requirements, a fallback or no such dependency continues.

**Read a normal page and enqueue only as many items as fit.** Advance the cursor past skipped items and stop at the last item checked when full. Keep the scan upper bound, page interval and artifact rotation. Avoid per-Scope lookups.

- **Database queue.** A locally restricted leader still enqueues for peers. A restricted consumer checks the actual enqueue time `put_at` before conditional deletion and gives peers one normal dequeue cycle. If unclaimed then, it may dequeue and run or request a trial if eligible, otherwise yield. Non-leaders can consume. Leader changes retain claims.
- **Default in-memory queue.** Only the leader consumes. Skip enqueueing work with known local restrictions and rescan when the local wait expires or leadership changes normally. Model failures do not trigger elections. A different process taking over clears the old claims it owns under existing rules. The same process holding consecutive terms keeps them.

Enqueueing and prechecks do not authorize calls. Executors verify request generation, claim, domain blocks and authorization as usual and use their own refresh results at the call site. Resume under normal scans, queue capacity and Worker concurrency without waking all Scopes at once.

### Interruption and takeover

For a confirmed node or dependency interruption, the Worker returns `DEFERRED` with cause and settlement identity before generic error handling, window shrinking or recording a block. The Supervisor must not infer failure from a missing completion acknowledgement.

Leave unclaimed Intents untouched. Once execution stops, the Supervisor settles any budget and calls `release(report=None)` with the original `claim_token` in one transaction. Preserve pending and concurrent requests, the report, `report_generation` and due time. Add no Scope backoff or block. Never acknowledge unfinished work, extend the claim or immediately redispatch. Losing the claim prevents settlement and publication.

On disconnection, `unreleased` retains the claim, cause and any `attempt_id`. On reconnect verify `handled_generation`, cursor, versions, claim and attempt status. Skip committed work. While still holding the claim, complete outstanding settlement for the original cause, including business failures, before release. Process exit or claim expiry alone cannot prove an interruption. Without evidence, keep existing takeover and budget protections.

## 6. Topic Memory attempts and costs

Each window allows 3 business attempts, 512 reserved requests and 64,000,000 reserved tokens. Interruptions caused by node or dependency faults preserve attempts and retain committed charges. Track actual usage separately. Missing usage does not imply zero cost.

### Check stages before incurring costs

Build a read-only projection before `begin()`. An **empty projection** advances the cursor after normal publication checks without model calls, reservations or trials. Persist **deterministic local rejections** such as excessive input complexity under existing business rules. They do not qualify for `DEFERRED`.

For work requiring a model, check the first call and known required later dependencies and stages. If the same window last stopped at `global`, check that stage first. Yield while restricted to avoid repeating `probe` or reserving more budget.

Match `(scope_id, binding_name, source_after)` and the last actual endpoint `attempt_source_through`. The historical maximum `source_through` cannot identify that window. Check the stage hint against current configuration. Ignore it for a changed window or bypassed stage. An undecided branch can hold a local stage slot, but its hint alone cannot justify an early cluster token. Return unused slots promptly.

### Reservations and dispatch

Obtain local permissions and slots in stable order outside the transaction. Deduplicate and sort required cluster trial keys. The parent checks and consumes all opportunities atomically. If any is unavailable, return unused slots without consuming an opportunity.

In a short transaction lock the Source head, cursor, Intent and budget in order. Recheck claim, window and stages. Share validation between `begin()` and the first `reserve()`. Check the budget before acquiring any new cluster tokens for each reservation.

- **Insufficient budget.** If existing reservations plus the request would exceed either hard limit, commit `failure_code=window_provider_budget_exceeded` before returning a block. Preserve request and token counts, grant no new tokens and release unused slots. Never roll back the block marker as a dependency interruption.
- **Sufficient budget.** Only for cluster trials lock recovery rows in key order. Commit tokens and reservation together. If dependency admission fails or permission expires, roll back the current transaction and return unused slots. Before applying for a token, adjust ordinary permissions or local slots outside locks and reenter at most once with full revalidation.

Recheck permission before dispatch. On expiry repeat admission without reserving twice. Yield if an ordinary call now needs a trial. Check each later stage. Settle each token after the first actual call to its dependency and never reuse it across stages. On discovering a pause then, retain earlier costs and record the interrupted stage.

### Settlement and blocking

If a node or dependency fault interrupts an active attempt, verify the original claim, window cursor and `holder_id` and `attempt_id` in `pc_topic_memory_work_budgets` in the claim release transaction. For a matching unsettled attempt set `finished_at` and `last_error_code` using `dependency_interrupted` or a controlled stage code such as `dependency_interrupted_global`. Leave `failure_code`, `requests` and `tokens` unchanged.

Reuse the single deduction rule for `head_conflict`. For a settled dependency interruption, effective attempts used equal `attempts - 1`. The two deductions cannot stack. The stored count remains positive. The next `begin()` writes the effective count plus one, assigns a new `attempt_id` and clears the marker. After each interruption in the example the stored count is 3 and the effective count is 2, so the third attempt remains available.

Scheduling, execution, status, blocking and administrator retries use the effective count. Keep `pending` during the last attempt or if budget remains after an interruption. Report `window_attempt_limit` for exhausted attempts and `window_provider_budget_exceeded` for exhausted reservations. Keep existing administrator authorization, snapshots and receipts without retroactive deductions. Other artifacts do not use this table.

## 7. Persistence and compatibility

The only schema change adds one nullable column to the existing Lease table.

```sql
ALTER TABLE pc_artifact_processing_leases ADD COLUMN recovery_state TEXT NULL;
```

| Column | Scheduling lease | Dependency recovery record |
| --- | --- | --- |
| `supervisor_group` | `global` or `artifact:<family>` | `dep:v1:<digest>`, one row per dependency entering observation or cooldown |
| `holder_id` | Scheduling leader | Trial holder UUID, otherwise a random UUID granting no authority |
| `supervisor_generation` | Scheduling group term | Independent dependency generation |
| `lease_expires_at` | Existing scheduling deadline | Observation deadline, earliest trial time or token expiry, `NULL` when healthy |
| `recovery_state` | SQL `NULL` | Versioned UTF-8 JSON text |

Hash the normalized dependency identity with SHA-256 and encode as unpadded lowercase Base32. The prefixed key has 59 characters. It excludes Scope, artifact and scheduling group. JSON contains only `v=1`, `phase`, `updated_at` and fields needed by the current phase. Observation stores `observation_id`, the originating healthy identity `base_identity` (absent row or prior UUID and generation), `kind`, the first node digest `first_node` and optionally the confirming node digest `second_node`. Cooldown and trial add only `cooldown_seconds`. Store no individual results, business content or plaintext credentials.

### Lifecycle isolation

- Scheduling startup, election, renewal, verification and revocation accept only valid scheduling keys with `recovery_state IS NULL`. Preserve existing holder and term conditions. Bulk revocation on mode changes and during Atomic Memory and Topic Memory maintenance must also restrict writes to the old scheduling groups, including retired groups. Never revoke the entire table.
- Recovery uses full dependency keys with `recovery_state IS NOT NULL`. Never reuse scheduling renewals or hold a scheduling lock while awaiting a trial. A leader change leaves tokens intact. Trial success grants no publication authority.
- On a key and field mismatch, unknown version, corrupt content or inconsistent deadline, reject operations on the affected key and record diagnostics. Clean up in batches by recovery key prefix. Recheck identity and time under lock and delete only healthy rows unchanged for at least 24 hours.

Operators can query current cluster state directly. This diagnostic query stays outside the call path and excludes local counters.

```sql
SELECT supervisor_group, supervisor_generation, lease_expires_at, recovery_state
FROM pc_artifact_processing_leases
WHERE supervisor_group LIKE 'dep:v1:%'
  AND recovery_state IS NOT NULL
ORDER BY supervisor_group;
```

### Upgrade and operations

Follow the [database migration guide](../docs/operate/database-migrations.md) to register DDL, snapshots, native recovery layouts and source profiles in cumulative Server revision `000`. Existing scheduling rows read `NULL` for the new column. No business data needs backfill or relocation. Historical steps keep the four-column layout. Standalone Topic Memory maintenance must distinguish `leases_v0` from the five-column layout. Reject unknown layouts and reserved-key conflicts before writing.

Stop writes, back up, migrate and verify before starting all instances on the new layout. Check the schema and Processing initialization at startup. Mixed versions and direct downgrade are unsupported. The queue protocol, OpenAPI, public SDK signatures and CLI remain unchanged.

Follow the [observability guide](../development/observability.md) to record dependency type, failure stage, reason and wait duration. Exclude credentials, connection addresses and business content from logs. Exclude Scope, execution identity and dependency fingerprints from metric labels.

## 8. Acceptance criteria

| Scenario | Required outcome |
| --- | --- |
| A single Scope with one attempt left recovers after consecutive 503s | Advance the cursor once without administrator action. Business failures still count and committed reservations remain charged |
| Empty Topic projection, local rejection or 3 more requests after 510 reserved | Verify cursor advancement without a call, durable business rejection and a readable budget block respectively. On overflow the count stays at 510 with no new token or outbound call |
| Infrequent synchronous calls without background work | Cover both cooldown and token expiry. No idle probes. A later independent request can apply using a valid regular refresh. Stop polling when healthy and idle |
| Ordinary 429, independent confirmation and success evidence | Test invalid hints and the maximum wait from the first response. Only qualifying success for the same round can cancel observation. Late results leave newer state intact |
| Distinct tasks contend for one dependency, a trial holder exits or a Lease write fails | At most one valid token per dependency. Allow takeover on expiry. Failed recovery writes neither change the business result nor trigger replay |
| Disconnection, one free queue slot and persistent failure in a later Topic stage | Avoid busy loops and reconcile progress on reconnect. Both queues skip blocked items at normal page size. Known stage restrictions prevent repeated earlier reservations |
| Upgrade, scheduling mode change, leader change, maintenance and cleanup | Verify on SQLite, SeekDB and OceanBase that neither row type overwrites the other and malformed rows remain intact |
| Healthy traffic, widespread failure and backlog recovery | Hold instance and dependency counts fixed. Compare query counts, lock waits, renewal latency, time to first dispatch and end-to-end latency against the main branch. Healthy cache hits add no per-call SQL |

# Drawbacks

- Two nodes can share a failing egress path. A healthy node may lack enough traffic to report success in time. Traffic concentrated on one host or split across dependency identities can also prevent confirmation.
- Restart loses local state. Propagation delays and in-flight calls can still incur costs. Takeover cannot eliminate duplicate billing. A long outage may still exhaust request or token budgets.
- Configured paused dependencies still occupy batch reads when idle. Staggered refreshes typically detect expiry in 0 to about 1 second and can still contend. SQLite serializes writes in one database. Full concurrency after a successful trial could overload the upstream again.

# Rationale and alternatives

**Per-Scope retries** charge every window for one outage. Resetting counts on recovery erases business failures. Settling by cause preserves that history.

**Local backoff alone** lets retries grow with node count during a shared outage. Network faults can affect a single path. To avoid pausing healthy peers, ordinary 429s and 503s require independent confirmation and allow evidence of success.

**A dedicated table** would simplify maintenance isolation, but contenders would still compete for the same dependency's exclusive token. Separate rows in the Lease table reuse its key, holder, generation and deadline.

**Staggered acquisition** reduced lock contention and delayed the first grant. In an isolated SQL comparison on OceanBase CE 4.3.5.6, 8 connections competed for one dependency over 24 rounds per group. Compared with simultaneous acquisition, locking transactions fell from 192 to 27 and P95 time to first commit acknowledgement rose from 76.70 ms to 323.93 ms. The measurement covers only the first refresh after expiry.

# Prior art

[Issue #2128](https://github.com/oceanbase/powercontext/issues/2128) and [PR #3424](https://github.com/oceanbase/powercontext/pull/3424) discuss shared model failures. [RFC 1515](1515_artifact_processing_supervisor.md) and [RFC 3175](3175-distributed-artifact-processing.md) define the Supervisor, queue and claim protocols. [RFC 2018](2018-topic-memory-recovery.md) and [RFC 2127](2127_inference_budget_contract.md) define Topic Memory window authorization and inference budgets.

# Unresolved questions

- When multiple nodes share an egress path, how can we tell whether two failure reports are sufficiently independent?
- In low-traffic and large deployments, do the 30-second collection and 3-second confirmation periods balance false pauses against extra calls?

# Future possibilities

Persistent congestion after recovery could justify restoring concurrency gradually per dependency. Explicit mapping of shared quotas across deployments needs a separate design.
