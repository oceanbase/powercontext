---
title: "RFC 0000: Node and cluster backoff and automatic recovery for artifact processing"
description: "Pause artifact processing according to the scope of a fault. Nodes recover connections independently, the cluster coordinates trials for shared models, and Scopes keep their scheduling rules and business attempts."
---

- Proposal Name: `cluster_dependency_backoff`
- Start Date: 2026-12-24
- RFC PR: Pending
- Tracking Issue: [#2128](https://github.com/oceanbase/powercontext/issues/2128)

# Summary

This proposal limits backoff to the artifact processing work affected by a fault. Nodes recover their own database connections and model access paths. When multiple nodes confirm the same model failure or the upstream explicitly reports a shared fault, the cluster pauses calls to that dependency. One real task tries it after cooldown. From the first confirmed interruption due to a node or dependency fault, the Scope keeps its pending work and business attempts. Request and token costs still accrue. The scheduler resumes work under its existing rules after recovery.

# Motivation

The [existing scheduler](3175-distributed-artifact-processing.md) records failures and calculates the next attempt time for each `(binding_name, scope_id)`. This works well for input that fails repeatedly. If a connection failure on node A counts against the Scope, node B must wait out the delay even when it can reach the model.

The consequences are greater for Topic Memory. A window has only 3 business attempts. If 3 calls in a row end in 503s, the window can exhaust those attempts, requiring administrator approval even after the service recovers.

A single model deployment often serves many Scopes. If every task retries independently, outage traffic grows with the backlog. The scheduler needs to distinguish local and shared faults so healthy nodes can keep working and one real task can verify a shared dependency before the cluster resumes concurrent calls.

# Guide-level explanation

Consider a single Scope with a Topic Memory window that has already failed twice for reasons specific to the window. Its previous delay has elapsed and **one business attempt remains**. The window needs generation model G and has enough request and token budget. The cluster uses a database queue. Nodes A, B and C can claim the window in turn. An ordinary 503 here means the upstream gives no indication of how widespread the failure is.

| Event | Scheduler behavior |
| --- | --- |
| A calls G and gets an ordinary 503 | A yields. The window retains its last attempt. Committed request and token reservations stay charged. Another node can pick it up through normal scheduling |
| A receives its third consecutive ordinary 503 from G | A pauses its own calls to G and reports the failure. The cluster starts observing G. B and C can still call G |
| Within 30 seconds of A's first report, B also gets three consecutive ordinary 503s from G | B pauses its own calls to G. The cluster waits another 3 seconds for nodes that can still reach G to report success |
| No node reports a qualifying success | The cluster pauses calls to G for 30 seconds. Work that uses only other models or needs no model continues |
| Cooldown expires and B wins the trial | B calls G for this window. It uses the successful result directly, publishes the artifact after validation and advances the cursor. No extra probe or manual retry is needed |

A **trial** lets one eligible task verify a dependency. If B gets another ordinary 503, B backs off locally. An eligible node can run the next cluster trial after at least 3 seconds. The window retains its last attempt.

There are two other ways the same window can recover.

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

A Core instance and its spawned Workers share state in the parent instance's memory. Synchronous entry points and scheduling groups use the same admission checks. Workers request slots and report results over an internal control channel. Losing that channel suspends new calls. Instance restart or configuration removal discards the corresponding state. Leader or Worker changes preserve it.

### Database and network connections

Track database pools and model access paths separately, distinguishing model targets and local egress. Starting with the first retryable connection failure, use delays of 1, 2, 4, 8, 16 and 30 seconds, capped at 30 seconds thereafter. Use a monotonic clock and randomly select 80% to 100% of each delay. Allow one time-bounded attempt per target when due. Success resets the delay. Concurrent failures advance it by one step. Reclaim slots for cancelled or unexecuted work. Other targets, required renewals and process cleanup continue.

- **Database.** Suspend new scans, enqueueing, dequeueing, claims and Worker starts on the affected pool. Stop new managed calls if coordination state cannot be verified. Backoff requires no database write. On OceanBase, stop dispatch under the old term immediately on renewal failure. Revoke only if holder and term can be verified. On reconnect use a short transaction to check connectivity and scheduling authority before resuming or running for leadership under existing rules. Single-process mode retains its term rules. API-only instances never run for leadership. Lock contention, permission and schema errors retain their existing handling.
- **Model network.** Temporary DNS failures, refused connections, connect timeouts and confirmed transport interruptions restrict only the affected path. Even several disconnected nodes cannot trigger a cluster pause on that basis. A trusted HTTP response confirms path recovery. A 503 response still counts as a model failure.

### Models and Topic stages

The parent processes results in arrival order, recording the current failure class and consecutive count per dependency. Switching classes starts at 1. A qualifying success resets the count. Other results leave it unchanged. Counts below the threshold expire 24 hours after the last increment. Scopes can share a counter within an instance. Instances never combine counts. Success on a peer, permission refresh and a new cluster generation leave local counts and waits intact.

- **First two failures.** Space background retries at least one scan cycle apart, per stage for Topic and per dependency elsewhere. Synchronous calls may skip this short delay for ordinary 5xx responses. An ordinary 429 restricts all relevant local entry points from the first occurrence. Use the longer of one scan cycle and the remaining time on a valid `Retry-After`. Keep the latest concurrent deadline. Success and wakeups cannot lift it early.
- **Third consecutive failure of the same class.** Start a 30-second local cooldown. When due, allow one logical call as a trial. Success clears the corresponding restriction. Another ordinary 429 or 5xx during the trial doubles the delay from the failure time. Use the longer of cooldown and rate limiting, capped at 1,800 seconds. Background work needing only a local trial can stagger by up to 1 second per round. If a cluster trial is also needed, use only the staggered refresh in section 4.
- **Concurrency.** Check the round, holder and deadline per target. Late results cannot change a newer round. After an inconclusive attempt, allow independent work to try only once execution has ended or the slot has expired. Background work waits at least one scan cycle.

Topic also applies these limits per dependency and existing stage, such as `probe`, `global`, `planner`, query embedding and document embedding. Count at most one interruption per stage per round. Only success of all required batches resets that stage. Skipped stages do not count. A stage trial covers one execution of the stage. **If only the stage reaches its threshold, pause that stage locally.** It supplies no cluster failure evidence.

For example, on the same model, `probe` succeeds and `global` returns 503 in every round. The model's consecutive failure count returns to 1 each time, but the instance pauses `global` after the third round. Tasks needing only `probe` continue.

## 3. How the cluster confirms and clears a fault

Instances sharing a Server database form a cluster. The **dependency key** comes from trusted configuration and covers capability (generation or embedding), provider, normalized address, deployment and effective account or credential identity. Loopback addresses also distinguish hosts. Artifacts using the same key share recovery state. On first observation or cooldown the cluster creates a separate dependency row in the existing Lease table. Section 7 defines its fields and maintenance rules. Without a stable key, skip shared storage, limit retries for the local configured target and settle according to the actual cause of interruption.

The cluster deduplicates reports by stable node identity. Trim and normalize the case of `socket.gethostname()` and hash it with the dependency key. Deployments must assign names that represent independent nodes and remain stable across rebuilds. Processes on the same host count as one node. Instances without a stable identity must still honor pauses and may report success and run trials. They cannot contribute independent failure evidence.

### Observation and confirmation

| Current state | Event | Transition |
| --- | --- | --- |
| No row or `healthy` | The first node reaches the consecutive failure threshold for a dependency | Write `observing` and collect reports of the same class for 30 seconds. Ordinary calls continue |
| `observing` | A second independent node reaches the threshold for the same dependency and class before collection closes | Keep the observation round and set the deadline to 3 seconds after the second registration |
| `observing` | A qualifying success commits first, or collection closes with only one reporting node | Return to `healthy` and clear the observation evidence |
| `observing` | Two nodes have confirmed the fault and the confirmation period ends without a qualifying success | Start `cooldown` at the confirmation deadline |
| No row, `healthy` or `observing` | Explicit shared fault | Start `cooldown` at database settlement |

The first report creates an `observation_id`. Once a node learns of the round it binds that identifier to newly admitted calls. An ordinary call or local trial can counter the failure reports only if it carries that identifier, reaches the same dependency and succeeds. The second registration preserves the round. A call admitted before synchronization settles only locally even if it succeeds later.

The parent coalesces reports for the round. Reports from the same node, different failure classes, duplicates and extra reports never extend observation. A new report requires a local trial that fails in the same class. Any active instance can settle after the deadline. If all exit, the next user of the dependency settles first. Success and expiry serialize on the same row. The first valid committed transition wins. Only a cluster trial can clear a committed cooldown.

### Cooldown and the exclusive trial

A new incident starts with a 30-second cluster cooldown. Late settlement does not restart the timer. Ordinary calls to that dependency pause. Once due, one eligible task obtains the exclusive token and enters `trial`. There are no synthetic probes when work is absent. The token has no heartbeat. If its holder disappears, another holder can take over at expiry.

| Trial result | Settlement by the holder |
| --- | --- |
| Success | Write `healthy` and clear the duration and deadline. Each node resumes concurrency subject to its own conditions |
| Ordinary 429 or 5xx | Return to `cooldown`. Allow another trial no earlier than 3 seconds after settlement, without another observation. The trial node starts a 30-second local cooldown or doubles its wait just once if this was also its local trial. Ordinary 429 hints apply only to that node |
| Explicit shared fault | Restart cooldown at twice the last full duration |
| Confirmed non-dispatch, or a local link interruption with confirmed end of execution | Return to an already due `cooldown`. Apply the local connection rules to the affected link |
| Dispatched but inconclusive | Return to an already due `cooldown` once execution is known to have ended. Otherwise wait for token expiry. Apply existing business settlement rules and never automatically replay a call with an unknown outcome |

On initial cooldown or recurrence of an explicit shared fault, store the longer of the calculated duration and remaining valid shared `Retry-After` in `cooldown_seconds`, capped at 1,800 seconds. The 3-second interval after an ordinary failure changes only the deadline. A local-only trial confirming a shared fault initiates cluster cooldown and releases its local slot, leaving verification pending without adding a local delay. A holder of a cluster token settles through that token alone.

## 4. Call admission and concurrency control

### Local cache during healthy operation

Each instance independently chooses a random time for its first refresh within the first second after startup. About once a second thereafter it reads the latest committed state, row identity, deadline and database time from the authoritative database in batches by full primary key. Ordinary reads take no write locks. Keys remain active for recent use, pending work, calls in flight or observations. Workers, pagination and scheduling renewals do not poll independently.

On first use or expiry of ordinary permission, concurrent requests for the same key share a time-bounded refresh. No row, `healthy` or `observing` permits ordinary calls. Permission lasts at most 2 seconds from query start on the monotonic clock. It cannot outlive the observation deadline, which requires verification and settlement. Failed refreshes, corrupt rows or a lost control channel disable permission. New reads and state transitions invalidate older results.

Check local path, dependency, stage and cluster permission before dispatch. On a healthy cache hit, ordinary admission, success and the first two ordinary failures add no per-call Lease reads or writes. Threshold crossings, success evidence and trial outcomes are reported proactively. A cluster pause can take 1 to 2 seconds to propagate. New reservations and outbound calls are possible during that interval.

### Staggered acquisition at expiry

1. **Wait for the regular refresh.** Acquisition or takeover requires a regular batch read whose database time has reached the cooldown or trial deadline. First-use reads, on-demand refreshes, wakeups, leader changes and local timer expiry do not trigger lock attempts. During a known pause, keep refreshing on schedule without per-task reads.
2. **Select a local candidate.** The parent uses only the latest valid regular refresh result, less than 2 seconds old from query start. When real work passes local checks, acquire local slots first, then atomically consume the opportunity for this refresh. Allow one attempt per instance, key and refresh, with at most one in flight across refreshes. Prechecks and enqueueing consume no opportunity. Handoff to the executor counts as an attempt. Even after rollback, wait for the next refresh, when the same generation is eligible again.
3. **Let the database grant the token.** In a short transaction reread the full key, phase, holder, generation and deadline. All must match the refresh and database time under lock must confirm expiry. Skip contention when a valid holder is visible. Losers reuse the returned state, release unused slots and yield. Never hold a business claim, Worker or connection while waiting for the next refresh.

Consider the window in the guide. B refreshes 50 ms after cooldown ends and commits its grant at 100 ms. When A refreshes at 180 ms, it sees B’s token and skips locking. If A also saw expiry before B committed, both could apply but only one token could take effect.

### Writes and deadlines

SQLite takes a write lock first. MySQL-compatible backends use `FOR UPDATE`. Read database UTC under lock and round deadlines up to column precision on write. Insert at generation 1 and reread on conflict. Transitions must match the version read under lock, increment the generation and replace the UUID. Reject duplicate, expired and mismatched reports without writing.

- **Reports.** Reports from healthy state must match the row identity at admission. When initial reports race, the later writer can use `base_identity` only to prove that its report came from the same healthy state and confirm as the second node. Verify observation reports by round. Ordinary reports cannot overwrite cooldown or a trial.
- **Trials.** Takeover, return and settlement must check key, `trial`, holder, generation and deadline in the same transaction. Takeover requires expiry. Return and settlement require a valid token. Recheck the token and remaining time against the authoritative database before use. Transactions never span model calls or waits for interprocess communication.
- **Time limits.** Ordinary result validity and trial leases cover the execution limit plus 60 seconds for reporting. Use the whole generation call or the sum of planned embedding batch timeouts. Stage trials and early grants also cover required preceding steps and share one reporting margin. Execution is bounded by remaining task time and cannot use the reporting margin. Return unused slots promptly.
- **Unknown commit outcome.** Suspend local calls and read the authoritative row on reconnect. Never replay old triggers. Continue honoring the original trial if still valid. Only outstanding and still valid success evidence for the same observation may be resubmitted.

## 5. How the scheduler preserves and resumes pending work

The scheduler scans processing requests (Intents) on its normal cadence and derives `next_attempt_at` from `last_report`. For each candidate node, compute the remaining waits for existing Scope backoff, claim takeover, local path, dependency and stage, and cluster admission. Take the **maximum**. For example, waits of 120, 4 and 30 seconds allow eligibility after 120 seconds at the earliest. The timers never restart one another.

### Enqueueing and consumption

Prechecks only skip work known to be blocked. While a known required dependency has an unexpired cluster cooldown or a valid trial token, keep the Intent and skip enqueueing. Remove old messages under queue rules to free capacity and skip claims and Worker starts. Work with unknown dependencies, a fallback or no need for that model continues. Advance the cursor even past skipped candidates, preserving page traversal, rotation and queue capacity without extra per-Scope queries.

- **Database queue.** A leader with local model restrictions still enqueues work for peers. When a consumer can predict a local restriction, check `put_at` before conditionally deleting a candidate. Give peers one normal dequeue cycle from enqueue time. If nobody takes it, dequeue normally, run or request a trial if eligible, and otherwise yield. Non-leaders with database access can still consume. Leader changes retain outstanding claims.
- **Default in-memory queue.** Only the leader consumes. Skip enqueueing work with known local restrictions and rescan when the local wait expires or leadership changes normally. Model failures do not trigger elections. A different process taking over clears the old claims it owns under existing rules. The same process holding consecutive terms keeps them.

Executors verify request generation, claim, domain blocks and authorization under existing rules. At the call site they use their own refresh results to decide admission. Once eligible, work proceeds under normal scans, queue capacity and Worker concurrency. There is no bulk rewrite or wakeup of Scopes.

### Interruption and takeover

Confirmed node or dependency interruptions return the internal outcome `DEFERRED` before generic error handling, window shrinking or recording a domain block. The Worker returns the cause and settlement identity. The Supervisor must not treat a missing completion acknowledgement as failure when the Worker yields. Without a claim, leave the Intent untouched. With a claim, the Supervisor confirms that execution has ended, settles any budget and calls `release(report=None)` with the original `claim_token` in the same transaction.

Release preserves pending work, concurrent requests, the prior failure report, `report_generation` and the original due time. It creates no new Scope backoff or block. Never acknowledge unfinished work, extend the claim or immediately redispatch. An executor that has lost the claim cannot settle or publish.

On disconnection, the Supervisor's `unreleased` mechanism retains unfinished settlement work. On the first pass after reconnect, verify `handled_generation`, cursor, versions, claim and attempt status. Do not repeat committed progress. While still holding the claim, settle according to the original cause before release, including any outstanding business failure. Process exit or claim expiry alone cannot prove a dependency interruption. Without reliable evidence, apply existing takeover and budget protections.

## 6. Topic Memory attempts and costs

Each window has separate limits of 3 business attempts, 512 reserved requests and 64,000,000 reserved tokens. A dependency interruption preserves the business attempt. Committed reservations remain charged. Record actual usage under the existing contract. Missing usage is no evidence of zero cost.

### Check stages before incurring costs

Before `TopicMemoryWorkBudget.begin()`, use a read-only projection to check the first call and known required downstream dependencies and stages. For the earlier window where `probe` succeeded and `global` failed, check `global` first on retry. If still restricted, yield before repeating `probe` with no new attempt or reservation.

Reuse the budget read to match `(scope_id, binding_name, source_after)` and the previous actual endpoint `attempt_source_through`. Using the furthest historical `source_through` could match a different window. The interrupted stage only prompts a check against current configuration. Ignore it for a changed window, empty projection or bypassed stage. For an undecided branch, a due local stage slot may be held, but the hint alone cannot justify an early cluster token. Return the slot if the stage is skipped.

### Reservations and dispatch

1. Obtain local permissions and required slots in stable order outside the transaction. Deduplicate and sort known required dependencies needing a cluster trial. The parent checks and consumes all opportunities atomically. If any is unavailable consume none and return unused slots.
2. In a short transaction lock the Source head, cursor, Intent and budget in order, then recheck claim, window, stages and allowance. Share validation between `begin()` and the first `reserve()`. Only for cluster trials lock recovery rows in key order and commit tokens with the first reservation. Roll back everything on denial or permission expiry. Before applying for a cluster token, if ordinary permissions or local slots need adjustment, roll back, handle it outside the locks and reenter at most once with full revalidation.
3. Recheck permission after commit and before dispatch. If expired, repeat admission without another reservation. If an ordinary call now needs a trial, yield instead of upgrading its permission. Recheck each later stage before reserving more. Settle each token after the first actual call to that dependency. Never reuse it across stages. If a pause becomes apparent only at a later stage, retain earlier costs and record the interrupted stage.

### Settlement and blocking

For an attempt already started, verify the original claim, window cursor and the `holder_id` and `attempt_id` in `pc_topic_memory_work_budgets` within the claim release transaction. Write `finished_at` and `last_error_code` only for a matching unsettled attempt. Use `dependency_interrupted` or a controlled stage-specific code such as `dependency_interrupted_global`. Leave `failure_code`, `requests` and `tokens` unchanged.

Reuse the single deduction rule for `head_conflict`. For a settled dependency interruption, effective attempts used equal `attempts - 1`. The two deductions cannot stack. The stored count remains positive. The next `begin()` writes the effective count plus one, assigns a new `attempt_id` and clears the marker. After each interruption in the example the stored count is 3 and the effective count is 2, so the third attempt remains available.

Scheduling, Worker prechecks, attempt creation, status queries, blocking and administrator retries all use the effective count. The window stays `pending` while its last attempt is running or if budget remains after an interruption. Report `window_attempt_limit` only on actual exhaustion of business attempts. Hitting a request or token reservation limit still blocks with `window_provider_budget_exceeded` and requires administrator authorization. Preserve historical block snapshots and retry receipts without retroactive deductions. Other artifacts do not use this budget table.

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
- Recovery operations use full dependency keys with `recovery_state IS NOT NULL`. Never reuse scheduling renewals or hold a scheduling row lock while waiting for a trial. Leader changes leave tokens intact. A successful trial gives no publication authority. Publication still requires claim, cursor and version checks.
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
| A single Scope with one attempt left recovers after consecutive 503s | The cursor advances exactly once without administrator action. Separately verify that business failure and request or token exhaustion still block under existing rules |
| Local fault, independent confirmation, healthy node success and late reports | Only qualifying success for the same round can cancel observation. Single nodes recover independently, healthy peers can take over and stale results cannot change newer state |
| Simultaneous expiry, trial holder exit and lost commit replies | At most one valid token per dependency. Takeover and repeated settlement do not duplicate publication |
| Database disconnection, queue backlog and persistent failure in a later Topic stage | Reconnect reconciles progress. Both queue types process unrelated work further down the queue. A known restriction prevents repeated reservations for earlier stages |
| Upgrade, scheduling mode change, leader change, maintenance and cleanup | Verify on SQLite, SeekDB and OceanBase that neither row type overwrites the other and malformed rows remain intact |
| Healthy traffic, widespread failure and backlog recovery | Hold instance and dependency counts fixed. Compare query counts, lock waits, renewal latency, time to first dispatch and end-to-end latency against the main branch. Healthy cache hits add no per-call SQL |

# Drawbacks

- Two nodes can share a failing egress path. A healthy node may lack enough traffic to report success in time. Traffic concentrated on one host or split across dependency identities can also prevent confirmation.
- Restart loses local state. Propagation delays and in-flight calls can still incur costs. Takeover cannot eliminate duplicate billing. A long outage may still exhaust request or token budgets.
- Under normal conditions a staggered refresh takes another 0 to about 1 second to detect expiry. Instances that read the expired row together can still contend. SQLite serializes writes within a database. Restoring full concurrency after success could overload the upstream again.

# Rationale and alternatives

**Retrying only per Scope** would spend each window's attempts on a common outage. Resetting counts on recovery would erase prior business failures. Separate interruption settlement preserves both facts.

**Local backoff alone** lets retry volume grow with the number of nodes during a deployment outage. A disconnected node cannot reliably update shared state. A model network failure may affect only one path. Letting one node pause the entire cluster would also stop healthy peers. For ordinary 429s and 503s, the proposal therefore requires independent reports and lets healthy peers cancel observation by reporting success.

**A dedicated table** would simplify maintenance isolation, but contenders would still compete for the same dependency's exclusive token. Separate rows in the Lease table reuse its key, holder, generation and deadline.

**Simultaneous lock attempts at expiry** can select a trial holder sooner at the cost of more locking transactions. In an isolated SQL comparison on OceanBase CE 4.3.5.6, 8 connections competed for one expired dependency over 24 alternating rounds per group. The synchronized group waited until all had read the expired row. The staggered group randomized the first read within 1 second. Both made 192 ordinary reads and granted one token per round. Staggering reduced locking transactions from 192 to 27 and raised P95 from the common start to the first commit acknowledgement from 76.70 ms to 323.93 ms. The experiment covered only the first refresh and cannot establish end-to-end scheduling latency.

# Prior art

[Issue #2128](https://github.com/oceanbase/powercontext/issues/2128) and [PR #3424](https://github.com/oceanbase/powercontext/pull/3424) discuss shared model failures. [RFC 1515](1515_artifact_processing_supervisor.md) and [RFC 3175](3175-distributed-artifact-processing.md) define the Supervisor, queue and claim protocols. [RFC 2018](2018-topic-memory-recovery.md) and [RFC 2127](2127_inference_budget_contract.md) define Topic Memory window authorization and inference budgets.

# Unresolved questions

- When multiple nodes share an egress path, how can we tell whether two failure reports are sufficiently independent?
- In low-traffic and large deployments, do the 30-second collection and 3-second confirmation periods balance false pauses against extra calls?

# Future possibilities

Persistent congestion after recovery could justify restoring concurrency gradually per dependency. Explicit mapping of shared quotas across deployments needs a separate design.
