---
title: "RFC 3175: Multi-node Consumption for Artifact Background Processing"
description: Let several nodes process different Scopes of the same artifact type concurrently. The master node puts pending Scopes into a lossy queue; worker nodes pop them, register a claim in the database, and commit their own work.
---

- Proposal Name: `distributed_artifact_processing`
- Start Date: 2026-12-07
- Status: Proposed
- Supersedes: [RFC 1515: Artifact Processing Supervisor](1515_artifact_processing_supervisor.md). Only the passages of
  RFC 1515 that this RFC cites by section remain in effect.
- RFC PR: [oceanbase/powercontext#3175](https://github.com/oceanbase/powercontext/pull/3175)
- Tracking Issue: [#3013](https://github.com/oceanbase/powercontext/issues/3013)

# Summary

The Supervisor of RFC 1515 dispatches and executes only on the node that holds the Lease. Adding background replicas
provides failover only; it does not let several nodes share the Scopes of one artifact type.

This RFC splits the Supervisor into two roles connected by a queue:

- **master node**: the node that holds the Lease. It scans for pending Scopes and puts them into the queue.
- **worker node**: a node that runs Worker processes. It pops Scopes from the queue, registers a claim in the database,
  executes, and commits its own work.

The queue is an abstract class with three methods: put, pop, and size. It may lose and duplicate messages. Correctness
comes from the database: which Scopes are pending, who is entitled to commit, and how many times a Scope has failed
are all recorded on the rows of `pc_artifact_processing_intents`. Three implementations ship first: in-process memory,
a database table, and Redis. With the database table, a deployment consists of the database alone and needs no
middleware.

Single-node and multi-node deployments run the same code. They differ only in the queue implementation.

This RFC also fixes the scale problem of the discovery query. It adds two indexable marker columns to the intents table
so that the cost of a scan depends only on the number of pending Scopes, not on the total number of Scopes.

# Motivation

## Execution is concentrated on one node

`global` mode elects one Supervisor Leader; `dedicated` mode elects one per artifact type. Worker processes are child
processes on the Leader's host, and the ready, running, and backoff queues live in that process's memory. As the number
of Scopes grows, all execution for an artifact type stays on one machine.

Letting several nodes share execution requires answers to three questions:

1. How does work reach the other nodes?
2. How is it guaranteed that only one node processes a given Scope, and how is a node that lost that right prevented
   from committing?
3. Who is responsible for backoff and recovery after a node fails?

## Correctness is not delegated to message middleware

A common approach introduces message middleware and relies on its durability, acknowledgement, and redelivery. That has
two problems:

- Users must deploy and operate one more service to use the capability.
- Business commits happen in the database, and the middleware cannot take part in the same transaction. "Who is
  entitled to commit" must still be decided by the database in the end.

This RFC starts from not assuming a reliable queue. The queue's content can be rebuilt from the database at any time,
so anything that supports put and pop can serve as the queue, including the database the deployment already has.

## The discovery query slows down with the total number of Scopes

At every scan interval, the master node queries "which Scopes have unfinished processing requests". The existing query
filters on `requested_generation > handled_generation`. That predicate cannot use an index, so the database reads every
intent row of the artifact type.

Measured on a single-node OceanBase CE 4.3.5.6 against an intents table of 10 million rows (the time of one query when
no Scope is pending):

| Intent rows | Existing query |
|---|---|
| 1 million | 4.2 s |
| 3 million | 18 s |
| 10 million | 25 to 54 s |

The discovery timeout in the existing code is 2 seconds. The master node's scan is a single point; if it times out at
around a million Scopes, no number of worker nodes helps. Indexable marker columns are therefore a precondition for the
multi-node design, and this RFC solves them together with the queue.

# Guide-level explanation

## Terms

| Term | Meaning |
|---|---|
| master node | The node that holds the Supervisor Lease. It scans, decides backoff, and puts into the queue. It is also a worker node |
| worker node | A node that runs Worker processes, that is, a node whose role is `all` or `background` |
| Worker process | The child process that executes one Scope invocation in RFC 1515. Its meaning is unchanged |
| queue | The channel between the master node and worker nodes. It may lose and duplicate messages |
| claim | The record a worker node writes on the intent row to state "this Scope is being processed by me" |
| failure report | The facts of the most recent failure, written on the intent row by a worker node |
| scan interval | The time between two scans by the master node. The existing implementation fixes it at 1 second; this RFC makes it configurable, with a default of 1 second |
| pop interval | The time between two pops from the queue by an idle worker node |
| schedule interval | The automatic check period configured for each artifact type (interval or cron). Its meaning is unchanged |

## Existing models used by this RFC

**The intents table (`pc_artifact_processing_intents`).** The scheduling intent defined in Section 3 of RFC 1515. It
has one row for each Scope of each artifact type, and the row is kept after processing completes. It records "whether
this Scope has been asked to be processed", not business progress. Relevant fields:

| Field | Meaning |
|---|---|
| `binding_name`, `scope_id` | Primary key. `binding_name` identifies the processor of one artifact type |
| `pending_sequence` | A globally increasing sequence number assigned when the row is created. Scans paginate by it |
| `dirty_generation` / `clean_generation` | Every write of new content to the Scope increments dirty; the processor brings clean level with it after processing. Dirty greater than clean means new content has not been processed |
| `requested_generation` / `handled_generation` | Every accepted processing request increments requested; completion brings handled level with it. Requested greater than handled means a processing request has not completed |

**Two kinds of scans.** The master node runs two scans for each artifact type:

- Request scan: once per scan interval. It finds Scopes whose requested is greater than handled. They are the work to
  execute.
- Automatic scan: once per schedule interval. It finds Scopes whose dirty is greater than clean and accepts one
  processing request for each (requested plus one). The request scan discovers them afterwards.

**Lease and leadership term.** `pc_artifact_processing_leases` has one row per logical Supervisor, and the holder
renews it periodically. Today every business write transaction of a Worker process locks and validates this row to
prevent a process that lost its term from committing.

**Backoff.** After a Scope fails, the Supervisor keeps the failure count and next retry time in memory and retries with
exponential intervals that start at 30 seconds and cap at 30 minutes. This state is lost on leadership change and
restart.

## One invocation

```mermaid
sequenceDiagram
    participant I as intents table
    participant M as master node
    participant Q as queue
    participant W as worker node
    participant P as Worker process

    M->>I: scan for Scopes with unfinished requests
    Note over M: skip claimed, backing-off, and blocked Scopes
    M->>Q: put(Scope)
    W->>Q: pop(free slots)
    W->>I: claim (drop if already claimed or the message is stale)
    W->>P: start
    P->>I: business commits, each validating the claim
    P->>I: complete: acknowledge handled, clear the claim and the failure report
    Note over W,I: on failure the worker node clears the claim and writes a failure report
```

## Loss and duplication need no special handling

| Situation | Result |
|---|---|
| The queue loses a message, or the queue is emptied | The Scope is still pending and unclaimed; the master node puts it again in a later scan |
| The queue delivers a duplicate | The second worker node finds the Scope already claimed when it tries to claim, and drops the message |
| A worker node crashes after popping | Same as loss |
| A worker node crashes during execution | After the claim expires, the master node puts the Scope again and another node takes over |
| An old Worker process resumes after a takeover | Its claim has been overwritten; all its later commits fail |

Background work can tolerate being processed one scan interval later. This RFC adds no mechanism to shorten these
windows.

## Deployment

| Queue implementation | Use | Extra deployment |
|---|---|---|
| Memory (default) | Execution happens only in the master node's process; behavior matches today's | None |
| Database table | Several worker nodes share execution | None |
| Redis | Several worker nodes share execution and Redis is already available | Redis |

Existing roles are kept: `api` nodes serve the API only; `all` and `background` nodes are worker nodes and compete
together for the master node. With the database table or Redis queue, adding `background` nodes adds execution
capacity.

# Reference-level explanation

## 1. New columns on the intents table

| Column | Type | Meaning |
|---|---|---|
| `is_requested` | Boolean, not null, default 0 | Equivalent to `requested_generation > handled_generation` |
| `is_dirty` | Boolean, not null, default 0 | Equivalent to `dirty_generation > clean_generation` |
| `claim_token` | String, nullable | The identity of the claim. It is the `worker_id` of the invocation |
| `claim_expires_at` | Time, nullable | When the claim expires |
| `last_report` | Canonical JSON, nullable | The most recent unresolved failure or block; null when there is none |
| `report_generation` | Integer, not null, default 0 | The version of `last_report`. Every assignment to `last_report` (write or clear) increments it; it is never reset |

Two indexes are added: `(binding_name, is_requested, pending_sequence)` and `(binding_name, is_dirty,
pending_sequence)`. The request scan and the automatic scan filter on `is_requested = 1` and `is_dirty = 1`
respectively.

The two marker columns are maintained by the same statement that modifies the corresponding counters, and they cause
an index change only when their value changes. The counters remain authoritative; the marker columns are their
indexable projection.

Every time in this RFC is database time, including claim expiry, failure time, and the master node's backoff decision.
Node-local clocks take no part in any decision.

## 2. The queue

The queue is an abstract class with one implementation per backend:

```text
put(binding_name, [(scope_id, report_generation)], put_at)
pop(binding_name, limit) -> [(scope_id, report_generation, put_at)]
size(binding_name) -> int
```

- Only the master node calls `put`. The contract requires that a Scope already in the queue is not put again.
  Deduplication is the implementation's responsibility and is best effort.
- Worker nodes call `pop`. A popped message is removed from the queue; `pop` returns several messages in the order they
  were put.
- `size` returns the number of messages currently queued for the artifact type. The master node uses it to bound the
  queue and to scan only as many rows as fit.
- The queue may lose messages and deliver duplicates, and it needs to keep order only as a best effort. An
  implementation does not need to provide durability, acknowledgement, redelivery, visibility timeouts, or delayed
  delivery.
- A message contains only `binding_name`, `scope_id`, the put time, and the `report_generation` of the intent row at
  put time. It contains no business input, Source range, Prompt, model result, or request generation. After popping, a
  worker node reads the current state from the intent row.
- `put` does not overwrite a message that is already in the queue. The version a message carries is compared only when
  claiming (Section 4).
- Processors do not touch the queue and do not depend on any queue SDK.

| Implementation | Deduplication in `put` | Notes |
|---|---|---|
| Memory | Keys of an ordered dictionary | Not shared across processes. Imports no external dependency |
| Database table | Primary key `(binding_name, scope_id)` | Table `pc_artifact_processing_queue`; `pop` reads the oldest rows and deletes them one by one, and the side whose delete succeeds gets the message |
| Redis | Member uniqueness of a sorted set | One sorted set per artifact type; a member consists of the version and `scope_id`, and the score is the put time. Installed as an optional dependency |

The queue length of each artifact type is bounded. The bound is configurable and defaults to 100. When it is reached,
the master node pauses putting for that artifact type and continues with the others.

## 3. Master node: production

```mermaid
flowchart TD
    A[Scan starts] --> B{Queue not full?}
    B -- No --> Z[Do not scan this artifact type in this round]
    B -- Yes --> C[Read one page of rows with is_requested = 1<br/>no more than the remaining queue capacity]
    C --> D{Unexpired claim?}
    D -- Yes --> S[Skip]
    D -- No --> E{Failure report still within backoff?}
    E -- Yes --> S
    E -- No --> F{Block report not yet due for recheck?}
    F -- Yes --> S
    F -- No --> P[put]
```

What each condition reads and what it guarantees:

| Check | Reads | Guarantees |
|---|---|---|
| Queue not full | `size` | The queue is bounded; the master node does no useless scans when consumption falls behind |
| Unexpired claim | `claim_token` and `claim_expires_at` on the row | A Scope being processed is not put again |
| Backoff | `last_report` on the row | A repeatedly failing Scope is retried at intervals and does not occupy Worker budget |
| Domain block | `last_report` on the row (`category = blocked`) | A Scope confirmed as blocked does not enter the queue before its recheck time |

Whether a Scope is "already in the queue but not yet popped" is not decided by the master node; the deduplication in
`put` handles it. The master node keeps no record of "recently put" Scopes.

The automatic scan keeps these rules of Section 4 of RFC 1515: the check state on
`pc_artifact_processing_binding_states`, interval and cron timing with coalesced fires, the short transaction that
starts a scan and records its upper pending sequence, pagination within that bound, the per-scan admission marker, the
reuse of an existing unacknowledged request, and completion without waiting for any Worker. Only the query switches to
`is_dirty`. Worker capacity is not a condition for running a scan: capacity belongs to worker nodes and is applied when
they pop. The automatic scan's transaction validates the term and locks the scheduling state, and it does not run
with every scan. The master node keeps the next schedule time of each artifact type in memory and enters the
transaction only in the following cases, the same on every backend:

- The first time after a term starts.
- The in-memory next schedule time arrives.
- An automatic scan is paginating.
- The previous entry into the transaction failed.
- The artifact type's configuration is replaced.

Whether a scan is due is still decided inside the transaction from database time.

Scans are triggered the same way on every backend: once per scan interval, and immediately, without waiting for the
interval, when this process accepts an explicit request or a local Worker process ends. Backoff expiry, claim expiry,
and block rechecks are all found by the next scan; the master node keeps no timers for them.

This amends Section 8 of RFC 1515 and its existing implementation in two places:

- A single-process backend does no idle polling today and is woken by notifications and various expiry times. Once
  backoff is stored on the row, memory no longer holds retry expiry times. Rather than computing a separate wake-up
  time for single-process backends, they use the same loop as multi-process backends.
- The existing implementation for multi-process backends runs the automatic scan's transaction once per scan interval
  for each artifact type and validates the term in the request scan. In this RFC the request scan does not validate
  the term, and the automatic scan's transaction runs only in the cases above, which is what single-process backends
  do today.

The second amendment changes one behavior. The existing implementation validates the term at every scan interval, so
a master node that lost its term notices within one scan interval at most. In this RFC it notices when its next Lease
renewal fails, at most one renewal period later (one third of the Lease duration, 5 seconds by default). Renewal
itself is unchanged. Extra messages that the old master node puts during this time are corrected by queue
deduplication and claims.

Only the request scan and the queue length query run at every scan interval. The request scan is read-only. It does
not validate the Lease term and does not rely on transactional consistency. When a scan reads stale data, or an old master node that lost its term keeps putting, the only
consequence is a few extra or missing messages. Queue deduplication, claims, and the version comparison correct that,
exactly as they correct duplicates produced by the queue itself.

The master node does not call the block check registered by an artifact type (Section 7 of RFC 1515); it only reads
block reports already confirmed on the row. A block check may save domain records, and it assumes that the Scope has
no executor at that moment. After the master node reads "no claim", another node may already have claimed the Scope
and started executing, so the state read by a scan cannot establish that assumption. The check is run by the worker
node that holds the claim; see Section 4.

## 4. Worker node: consumption

```mermaid
flowchart TD
    A[Free Worker budget] --> B[pop as many as are free]
    B --> C[Lock the intent row in a transaction]
    C --> D{requested greater than handled?}
    D -- No --> X[Drop the message]
    D -- Yes --> E{Unexpired claim?}
    E -- Yes --> X
    E -- No --> V{Message version equals report_generation on the row?}
    V -- No --> X
    V -- Yes --> F{Invocation admission filter passes?}
    F -- No --> X
    F -- Yes --> G[Write the claim and commit]
    G --> K{Block check reports a block?}
    K -- Yes --> R[Write a blocked report and clear the claim]
    K -- No --> H[Start the Worker process]
```

When the artifact type registers a block check, the worker node runs it after the claim commits and before it starts
the Worker process. The check and the claim validation share one transaction: the check first takes the locks it
needs in the artifact type's own order, and the transaction then locks the intent row and confirms that the claim
still belongs to this invocation; if it does not, the whole transaction rolls back. Holding the claim guarantees that
no other valid executor exists, which is what allows the check to save a condition such as an exhausted budget as a
block record. When the check reports a block, the same transaction writes a report with `category = blocked` and
clears the claim, and no Worker process starts. An artifact type without a block check starts right after the claim.

What a claim writes: `claim_token` is the newly generated `worker_id` of this invocation; `claim_expires_at` is the
current database time plus the artifact type's Worker timeout and a 60-second margin. The `requested_generation` at
that moment is noted as the generation this invocation will acknowledge.

- The first claim holds. While a claim is unexpired, a later arrival can only drop its message; it cannot overwrite.
- The version comparison guarantees that a message is valid only if "`last_report` has not changed since it was put".
  If another invocation failed, was blocked, or completed while the message was queued, the message is dropped and the
  master node decides when to put the Scope again from the state at that time. A worker node only compares; it does
  not evaluate backoff.
- An expired claim may be overwritten by a new claim.
- The first version does not renew claims: the Worker timeout (600 seconds by default) already bounds the longest
  invocation, and the margin covers the termination wait after a timeout.
- When the claim transaction fails, the message is dropped and the master node puts the Scope again later.

Worker budget is node-local. `<artifact>_max_workers` is the number of Worker processes of that artifact type running
at the same time on **one node**; the total concurrency of a deployment is the sum over its worker nodes. Adding nodes
raises concurrent calls to the model service and database load in proportion. This RFC provides no deployment-wide
cap; when the model service is rate limited, this setting must be scaled by the number of nodes.

## 5. Commit validation

Every business write transaction of a processor locks the intent row and validates that `claim_token` equals its own
`worker_id`. When they differ, the transaction fails and the processor stops the invocation.

- Validation and the business write must be in the same transaction. Checking in a separate transaction before
  writing is not protection.
- Validation compares `claim_token` only, not time. While a claim has expired but has not been overwritten, the
  original executor's commits remain valid; once it is overwritten, all its commits fail.
- Validation follows the existing lock order of each transaction. If a transaction locks other rows before the intent
  row, the validation stays where the transaction already locks the intent row and must not be moved earlier.

Commits of Worker processes no longer validate the master node's Lease term. With the database table or Redis queue, a
change of master node does not affect running invocations; for the memory queue see Section 9. Writes by the master
node that modify scheduling state (starting and finishing an automatic scan, automatic admission, reconciliation at
the start of a term, and clearing claims under the memory queue) still validate the term in a transaction as in
Section 8 of RFC 1515.

The generation rules of Section 5 of RFC 1515 are unchanged: an invocation acknowledges only the generation noted when
it claimed; new requests that arrive while it runs remain unfinished.

## 6. Completion and failure

**Success.** In the same transaction that acknowledges `handled_generation`, the processor clears `claim_token`,
`claim_expires_at`, and `last_report`, increments `report_generation`, and updates the two marker columns. There is no
intermediate state of "committed but claim not released". After the Worker process exits, the worker node still checks
the durable acknowledgement as in Section 6 of RFC 1515; a missing acknowledgement is treated as a failure.

**Failure.** After confirming that the Worker process has exited, the worker node clears the claim and writes
`last_report` in one short transaction that validates `claim_token`, and increments `report_generation`. If the claim
no longer belongs to it, it writes nothing.

- A failure-settlement callback registered by the artifact type (for example, Topic Memory recording the end time and
  error code of an attempt) runs inside this transaction under the same claim validation: the callback first takes
  its locks in the artifact type's own order and writes, and the transaction then locks the intent row and validates
  the claim. If the claim does not belong to this invocation, the callback's writes roll back with everything else.
  The callback never writes after the claim is released, so it cannot modify a new attempt that a successor has
  already started.
- When this transaction itself fails, the worker node retries; if it still fails, the claim is kept until it expires
  and is not cleared on its own. Clearing the claim without writing the report would let a failed Scope bypass
  backoff.
- A Worker process that exits normally without a durable acknowledgement in the database is also treated as a failure,
  so that a defective processor does not spin once per scan interval.

**Progress conflicts.** When a processor finds that the artifact revision or consumption progress it is about to
modify has been changed by another operation (the existing `CURSOR_CONFLICT` and `HEAD_CONFLICT` outcomes), it abandons the
result. The worker node only clears the claim and leaves `last_report` untouched; the master node puts the Scope again
in the next scan. A conflict does not mean recovery from an earlier failure, so the existing failure information is
kept.

**Worker process exit cannot be confirmed.** The claim is kept until it expires, no report is written, and the local
budget stays occupied.

**Graceful shutdown.** The worker node stops popping, terminates its Worker processes within a bounded time, and
clears its own claims without writing reports. While a node is shutting down, every Worker result is handled as a
graceful shutdown regardless of what the Worker process returns.

`last_report` is a JSON object, and each category of report has its own structure. Every report carries two fields:

| Field | Meaning |
|---|---|
| `category` | The category of the report, which determines the other fields |
| `version` | The version of that category's structure, starting at 1 |

The category defines the other fields. This RFC defines two categories.

`failure`: an actual failure, including timeouts and a missing durable acknowledgement.

| Field | Meaning |
|---|---|
| `failures` | Number of consecutive actual failures, this one included |
| `failed_at` | Database time of the failure |
| `request_generation` | The request generation acknowledged by the invocation that wrote the report |
| `error_code`, `stage` | The existing stable error vocabulary |
| `worker_id`, `trace_id` | Identity of the failed invocation |

`blocked`: a domain block found by the block check before starting or by the processor while running.

| Field | Meaning |
|---|---|
| `blocked_at` | Database time at which the block was last confirmed |
| `request_generation` | The request generation acknowledged by the invocation that wrote the report |
| `block_code`, `stage` | The existing stable block vocabulary |
| `failure` | Nullable. The unresolved `failure` report that this block replaced, kept as it was. The failure stays visible while the Scope is blocked, and a failure after the block continues from its `failures` |

The structure evolves by these rules and needs no migration of existing rows:

- A new kind of report uses a new `category` with its own fields.
- A category adds a field that readers may ignore without changing `version`; readers ignore fields they do not know.
- A category increments `version` when it changes the meaning of an existing field or adds a field that readers must
  understand.
- A reader that meets a `category` or `version` it does not know treats the row as having no report: the Scope has no
  backoff, and one unreadable report does not stop a scan.

A report contains no exception text, content, Prompt, model response, or credentials.

A worker node records only what happened. It does not compute backoff or decide whether to retry.

## 7. Backoff and blocking

The backoff policy exists only on the master node, which computes it from `last_report` during a scan:

| `category` | Handling by the master node |
|---|---|
| `failure` | Exponential backoff by `failures` from `failed_at`: starting at 30 seconds, capped at 30 minutes, with jitter derived deterministically from the Scope and the failure count |
| `blocked` | Not put until 5 minutes after `blocked_at`; a new request does not shorten the wait. Then the Scope is put again, so that the worker node holding the claim runs the block check again |

- The failure count and failure time are stored on the row, so backoff stays in effect across leadership changes and
  restarts.
- Retries have no count limit and failed input is not skipped automatically.
- A block is stored in one place only: `last_report` on the row. A worker node writes it, either from the block check
  before starting (Section 4) or from what the processor finds while running. The master node keeps no block records
  of its own, and nothing needs rechecking after a leadership change.
- A Scope whose recheck time has arrived enters the queue again. The worker node that claims it runs the block check
  again; if the Scope is still blocked, the report is rewritten and no Worker process starts. Only two operations
  lift a block before then: a manual disposition defined by the artifact type (for example, the administrator retry
  of Topic Memory), and the acceptance of a Dream request for the Scope. A Dream has its own evidence and budget, so a
  block of the Source window must not hold it until the recheck time; the block check lets a Scope with a pending
  Dream through, and a later block check finds the Source window block again. Either operation, in its own
  transaction, replaces `last_report` with the unresolved failure the block carried, or clears it when the block
  carried none, and advances `report_generation`, so the next scan puts the Scope once that failure's backoff has
  passed. A failure report is not lifted and keeps its backoff, and so does the failure a block carried.

## 8. Topic Memory

The Topic Memory processor validates the Supervisor term directly and stores the term identity on its work-budget
records. This RFC makes the minimum replacement:

- Its 7 term validations become claim validations, placed according to the lock order of Section 5. The existing term
  validations sit at the start of their transactions, and some of those transactions then lock the Source head before
  the intent row. A claim validation locks the intent row, so it goes after the locks the transaction already takes
  and does not keep the position of the term validation. The intent row lock is held until commit, so the second
  validation at the end of a transaction is no longer needed.
- The schema of the work-budget table (`pc_topic_memory_work_budgets`) is unchanged. When an attempt starts, the
  `holder_id` column, which used to hold the term holder, holds the claim token instead, and the other two term
  columns are left null.
- The two places that read these columns (the processing-status query and block recovery) used to compare them with
  the Lease row. They compare with the claim on the intent row instead: `holder_id` equal to `claim_token` means the
  attempt is still in progress. The comparison looks at the token only, not at whether the claim has expired, in line
  with Section 5: an executor whose claim has expired but has not been overwritten may still commit, so it still
  counts as in progress.
- Its registered block check is run by the worker node holding the claim, as in Section 4, and its failure-settlement
  callback runs in the claim-validating transaction, as in Section 6.

Without these changes a worker node has no term to write, and the recovery logic would judge a running attempt as
interrupted and create a block record.

The meaning of `blocked` is unchanged: the attempt has ended, and its late result cannot be published. A block record
is saved in two cases only, and in both the commits of the earlier executor are certain to fail:

| Saved by | Condition | Why the earlier executor cannot publish |
|---|---|---|
| The worker node holding the claim (block check before starting) | It holds the claim | Its claim was overwritten by this claim |
| The status query and block recovery | `holder_id` on the budget row differs from `claim_token` on the intent row, or the row has no claim | Its claim was released or overwritten |

While a claim has expired but has not been overwritten, the Scope shows as pending rather than blocked. The master
node puts a Scope with an expired claim again in its next scan, and the worker node that takes over overwrites the
claim and runs the block check, so this period is bounded.

Its work budget, blocking, and administrator retry (RFC 2018) are domain rules unique to this artifact type and are
not changed here. Migrating it to the invocation helper shared by other processors is separate follow-up work.

## 9. The memory queue and single-process deployments

The memory queue is not shared across processes. With it, only the master node's process can pop work, so execution
happens where it does today. Changes relative to RFC 1515:

- The execution right is validated by the claim, no longer by the Supervisor term.
- The failure count and failure time are stored in `last_report`. Backoff survives restarts and leadership changes
  instead of retrying immediately.
- Every invocation adds one claim write, and every failure adds one report write.
- Single-process backends also scan periodically at the scan interval and are no longer completely quiet when idle
  (Section 3). The idle periodic scan only reads.
- The automatic scan's transaction runs once per schedule interval for each artifact type. That matches today's
  single-process backends; multi-process backends run it once per scan interval today (Section 3).
- On multi-process backends, a master node that lost its term notices after at most one renewal period; today it
  notices after at most one scan interval (Section 3).

With the memory queue, a change of master node is handled by these rules:

- **A new term clears claims.** When its term starts, the master node clears all claims of the artifact types it is
  responsible for, so interrupted invocations can be put again immediately.
- **A process that succeeds itself does not clear.** When a node loses the term and takes it back with no other node
  holding it in between, the claims on the rows usually belong to its own Worker processes that are still running,
  and they are not cleared. A few may belong to invocations that an earlier master node started before it noticed
  losing its term; those claims are valid too, and if that node has crashed they wait for expiry. The decision is
  based on the Lease row read when the term is acquired: its holder and generation are still the values this process
  left from its previous term. The holder identity is regenerated every time the process starts, so a restarted
  process always clears.
- **A node that lost the term only drains its local queue.** It stops scanning and putting, pops the messages in its
  local queue and drops them, and neither cancels Worker processes nor releases claims.

Worker processes on a node that lost the term end in one of two ways. Those started before the new term began have
had their claims cleared; they fail validation at their next business commit and exit. Those started after the new
term began but before this node noticed the loss hold valid claims; they execute and commit normally, and the new
master node skips the Scope when it sees the claim.

This changes the behavior of RFC 1515, where a node that loses the term cancels all its Worker processes
immediately. In this RFC a Worker process whose claim was cleared exits only at its next business commit. Until then
it may repeat model calls that the new master node makes for the same Scope, for at most the Worker timeout; it
cannot advance progress, publish, or acknowledge. Until the old node notices the loss, two processes execute at the
same time, and the concurrency of the artifact type may briefly reach the sum of the two nodes' `max_workers`.

A node gives up its term after a single failed renewal, and the same node often takes it back. Not clearing on
succession leaves running invocations unaffected in that case.

The queue implementation and the database backend are independent; any combination can be configured. With an
implementation other than the memory queue, this clearing is not performed, and interrupted invocations wait for claim
expiry as described in Section 10.

## 10. Failures and recovery

| Situation | Result |
|---|---|
| The queue loses messages or is emptied entirely | The master node puts the Scopes again in later scans |
| The queue delivers a duplicate | The later arrival fails to claim and drops the message |
| A worker node crashes during execution | After the claim expires another node takes over and continues from the progress the processor committed |
| The business completion is committed and the Worker process crashes afterwards | The claim was cleared in the same transaction; no recovery is needed |
| An old Worker process resumes after a takeover | Commit validation fails; it cannot advance progress, publish, or acknowledge |
| The master node changes | No new work is put until a new master node is elected. With the database table or Redis queue, running invocations are unaffected; with the memory queue, Section 9 applies: the new term clears claims and puts the work again, and Worker processes on the old node whose claims were cleared exit at their next commit |
| The queue is temporarily unavailable | Put and pop fail and resume after recovery; accepted work is not lost |
| A Scope fails repeatedly | It is retried at backoff intervals, occupies no Worker budget in between, and does not affect other Scopes |

Model calls and other external calls are at-least-once: an invocation that is taken over during execution is executed
again and may incur duplicate service cost. Processors must protect repeated invocations with atomic progress, version
conditions, or idempotency keys as required by Section 6 of RFC 1515.

## 11. Configuration and upgrade

| Setting | Default | Meaning |
|---|---|---|
| `runtime.artifact_processing_queue` | `memory` | Queue implementation: `memory`, `database`, or `redis` |
| `runtime.artifact_processing_queue_redis_url` | None | Required when `redis` is selected |
| `runtime.artifact_processing_queue_limit` | `100` | Queue length bound per artifact type |
| `runtime.artifact_processing_scan_interval_seconds` | `1` | Scan interval |
| `runtime.artifact_processing_pop_interval_seconds` | `1` | Pop interval. When a local Worker process ends, the worker node pops immediately without waiting for this interval |

All `all` and `background` nodes of one deployment must use the same queue configuration. When nothing is configured,
startup and processing match today's behavior and no queue dependency is imported.

The persistence changes are six columns and two indexes on the intents table and one queue table. The migration
backfills the two marker columns for existing rows. Switching the queue implementation needs no data migration: the
master node rebuilds the queue's content from intents.

Upgrading to the version of this RFC, and switching the queue implementation, both use a coordinated stop: stop all
background nodes and their Worker processes, then start with the new version or the new configuration. Running
background nodes of the old and new versions at the same time is not supported, because the old version neither
claims nor validates claims.

## 12. Observability

| Data | Origin | Where |
|---|---|---|
| State of one Scope | The claim and failure report on the intent row | The status API and the Dashboard pages that read it, and the per-Scope processing observations of `POST /v1/stats`; any node that runs background processing can answer |
| Number of Scopes with unfinished requests, number of Scopes with unprocessed content | Counted on the two new indexes at the existing 30-second observation cadence, with a cap on the count | `/metrics` of the master node |
| Queue length | `size` | `/metrics` of the master node |
| Number of Scopes in progress, in backoff, and blocked | Observations from the master node's scans; not guaranteed to be complete | `/metrics` of the master node |
| Running Worker processes and budget; cumulative completions, failures, and timeouts | Local to each worker node | `/metrics` of each node, summed by the collector |
| Queue wait time | Computed by the worker node from the message's put time when it claims | `/metrics` of each node |

The Dashboard does not show deployment-wide counts; they are exposed through `/metrics` only. The Dashboard's
extraction diagnostics read this node's most recent success and failure times; with several worker nodes they reflect
the invocations executed by the node serving the page, not the whole deployment.

The state of one Scope is decided by its own intent row alone, and the per-Scope processing observations returned by
`POST /v1/stats` use the same rules as the status API. Two externally visible behaviors change; the fields and enums
of both APIs stay the same:

- The reason `waiting_capacity` is no longer produced. Capacity belongs to the artifact type, not to one Scope; to
  see whether processing is falling behind, read the queue length and each node's Worker usage. A queued Scope always
  returns `waiting_dispatch`.
- For a Scope with unprocessed content and no request, `executor.state` in the status API changes from `idle` to
  `dirty`; its reason stays `idle`.

Deployment-wide counts are emitted by the master node only and are not counted once per replica. New fields follow
the existing observability conventions, and execution identities do not enter metric labels.

## 13. Scale

Measured on a single-node OceanBase CE 4.3.5.6 with an intents table of 10 million rows:

- With the marker-column index, one scan takes 0.3 ms when no Scope is pending and 0.8 ms to fetch 100 rows,
  independent of the number of rows in the table.
- After Scopes complete, the old entries left in the index slow scans down until the database compacts them, by about
  0.5 to 0.7 ms per 1,000 completions. At 300 completed Scopes per second with default settings, the scan time follows
  a sawtooth between 18 and 230 ms.
- With the database table queue putting and popping 100 messages per second, a pop takes between 2.5 and 18 ms.

The intents table keeps the default compaction setting; large deployments can tune it, and the operations
documentation provides tuning guidance. The database table queue uses a more aggressive compaction setting where the
database supports it and falls back to the default where it does not. Either way only speed is affected, not
correctness.

Not measured: behavior under a concurrent real workload, multiple nodes, and the write-path overhead of maintaining
the marker and claim columns.

## 14. Acceptance

- When no queue is configured, existing startup and processing are unchanged and no queue dependency is imported.
- Two independent nodes on the same database process different Scopes of the same artifact type concurrently.
- When two nodes pop the same Scope at the same time, only one executes it.
- An old Worker process that resumes after a takeover cannot advance progress, publish, or acknowledge.
- After terminating a worker node during execution, emptying the queue, or interrupting the queue connection,
  accepted work eventually completes, completed state is not repeated, and other Scopes keep advancing.
- With the memory queue: a node that loses the term does not cancel its Worker processes; those whose claims the new
  term cleared cannot advance progress, publish, or acknowledge, and those whose claims are still valid complete
  normally. When the same process loses the term and takes it back with no other node holding it in between, running
  invocations complete normally. After a process restart, or when another node held the term in between, the claims
  of the previous term are cleared.
- While the last attempt within the Topic Memory budget is executing on another node, neither the master node's scan
  nor the status query nor block recovery saves it as a block; the same holds while its claim has expired but has not
  been overwritten. After the attempt is taken over, the earlier executor cannot publish, and the failure-settlement
  callback does not modify the successor's attempt record.
- While idle with no artifact type at its schedule time, the master node executes no write transaction; once a
  schedule time arrives, the automatic scan starts within one scan interval.
- The three queue implementations pass the same contract tests. Results of real multi-node acceptance and of
  in-process doubles are reported separately.
- A reproducible multi-Scope workload runs with one and with several worker nodes and reports work distribution,
  throughput, queue wait, and database overhead, including the write overhead of maintaining the marker columns.
- The queue table is actually created on every database version the project supports, verifying that the compaction
  setting is accepted or correctly falls back.

# Drawbacks

- With the database table or Redis queue, a Scope being processed by a worker node that crashes is taken over only
  after its claim expires, which is at most about the Worker timeout plus the margin. In RFC 1515 it can be dispatched
  again immediately after a leadership change.
- No new work is put while the master node changes, for at most about one Lease duration.
- On multi-process backends, a master node that lost its term stops scanning and putting after at most one renewal
  period; in the implementation of RFC 1515 it stops after at most one scan interval.
- Every invocation adds one claim write, and every counter flip adds index maintenance. Single-node deployments bear
  this overhead too.
- The change lands on the execution path every deployment uses, not on a new side path.
- Single-process backends access the database at the scan interval even when idle; in RFC 1515 they are entirely
  event-driven.
- With the memory queue, a node that loses the term no longer cancels its Worker processes. A Worker process whose
  claim was cleared keeps running until its next business commit and may repeat model calls made by the new master
  node.
- Worker budget becomes node-local, and adding nodes raises total concurrency against the model service.
- The intents table used to store scheduling intent only; this RFC adds execution claims and failure reports to it.
- In-process observations such as the most recent success and failure become node-local. With several worker nodes,
  the Dashboard's extraction diagnostics reflect only the node serving the page.

# Rationale and alternatives

- **Do not depend on queue reliability.** Business commits are in the database, and only the database can decide the
  execution right in the same transaction. Demoting the queue to a rebuildable channel leaves a three-method contract,
  and a database table can serve as the queue directly.
- **No outbox.** Intents has exactly one row per Scope, and requested greater than handled is already a durable
  to-be-delivered record. The master node's periodic scan itself closes the "accepted but not put" gap.
- **The claim lives on the intent row, not in a new table or in the queue.** Processor commits already lock this row,
  so validation adds no lock. In the queue it could not be in the same transaction as the business commit.
- **Claims replace term validation.** Today the business transactions of all Worker processes lock the same Lease row.
  When each locks its own intent row instead, commits for different Scopes no longer wait for each other.
- **The first claim holds, rather than the last one overwriting.** A duplicate message is simply dropped on arrival
  and does not interrupt an invocation already in progress.
- **Deduplication belongs to the queue implementation, not to master-node memory or an extra query method.** Every
  backend has a natural means of deduplication (a set, a primary key, sorted-set members). The master node needs no
  extra state, and nothing has to be rebuilt after a leadership change.
- **Messages carry a version, rather than worker nodes evaluating backoff.** A duplicate or lingering message may be
  popped after the Scope has failed. Comparing `report_generation` invalidates such messages while the backoff rules
  stay implemented in one place, the master node. The version is a separate integer column rather than a reuse of the
  claim expiry time or a time inside the report: each column has one meaning, a claim is released in one way, and the
  comparison is between integers.
- **Worker nodes record facts; the master node decides policy.** The backoff rules have one implementation that is the
  same for single-node and multi-node deployments, and no reverse communication from worker nodes to the master node
  is needed.
- **Worker nodes commit, rather than handing results back to the master node.** Processors decide their own
  transaction boundaries and progress conditions. Handing results back would pass business results through the queue
  and make the master node a bottleneck again.
- **Worker nodes do not scan intents directly.** Scans from every node would multiply database reads, contend on the
  same rows, and leave no place to plug in other queue backends.
- **Separate marker columns, rather than expression indexes or generated columns.** Index behavior for equality
  predicates is the most predictable across backends. Migration and index support for generated columns on the three
  backends would need separate verification; they can replace the marker columns later.
- **Single-node and multi-node deployments share code.** Claims and commit validation are exercised continuously in
  everyday use instead of running only in the few multi-node deployments.
- **Single-process backends scan periodically too, rather than staying event-driven.** Staying event-driven would
  require deriving the next wake-up time from the scan, a mechanism that would run only on single-process backends and
  whose omissions would leave failed Scopes without retries. With a uniform periodic scan there is one loop and a
  retry is at most one scan interval late. Notifications inside the process still trigger a scan immediately, so the
  response to explicit requests is unchanged.

# Unresolved questions

- Topic Memory is not migrated to the invocation helper shared by other processors. This RFC only replaces its term
  validations with claim validations one by one; whether the migration happens, and who does it, is undecided.
- The write-path overhead of maintaining the marker and claim columns has not been measured.

# Future possibilities

- Claim renewal, to shorten the takeover time after a worker node crashes.
- A deployment-wide concurrency cap.
- Lengthening the scan interval automatically when idle.
- Migrating Topic Memory to the shared invocation helper.
