# Restart and recovery with one million pending Scopes

[中文](million_CN.md) · [Measurements by run](million-results.json) · [100,000 Scopes and fault injection](README.md) · [RFC 3481](https://github.com/oceanbase/powercontext/pull/3481) · [Million-Scope queue refill](million-refill.md)

2026-12-25. The first 1,100 of one million pending Topic requests had deferred on the same dependency. After an application restart during the outage, **repeat dispatches of these requests fell from 1,100 to zero** with both queues. After recovery, deferred work alternated with ordinary work. The last deferred request finished at acknowledgement 2,199. The full recovery window took longer in both restart runs with the change.

## Versions and scheduling rules

Arrows compare [3373706fd](https://github.com/oceanbase/powercontext/commit/3373706fd6203b109f7070bfa363ad9b39f62dfa) with [bbe3c1d94](https://github.com/oceanbase/powercontext/commit/bbe3c1d94ea55ff0f5b38ad48e9f7cef664ba354). Both versions belong to [PR #3485](https://github.com/oceanbase/powercontext/pull/3485). Each wrote its own deferred records in a separate database. This comparison measures the combined restart changes. The [100,000-Scope report](README.md) covers the comparison with master.

- **Recovery in both versions.** Releasing a claim saves a deferred copy in the existing `pc_artifact_processing_queue` in the same transaction, even with an in-memory queue. The leader fetches up to 64 copies per page and alternates with the ordinary queue when one slot is available. It can find request 1,001 and later requests without waiting for the ordinary scan to wrap. Existing claim, business backoff and budget rules still apply.
- **Restart filtering.** Startup reads dependency Leases in a batch and checks database time without granting a trial. While paused, the scheduler checks each page against the binding, Scope, dependency stage, request generation and report generation. The database queue also checks residual messages before claiming. A new request or report invalidates the old copy. A healthy peer can still take work from the shared queue if only one node is affected.
- **Limits.** A restarting reporter can reuse only the time left in an open observation window. A different node identity, an expired observation or a failure without a shared record leaves no way to reconstruct the local counter and delay from that record. A worker may still start to identify a required dependency. Claim tokens protect result commits. They cannot guarantee exactly-once delivery of external HTTP requests.

## Scheduling experiment with one million pending Scopes

Shared Linux host, Python 3.14.6, SQLite 3.53.1, SQLAlchemy 2.0.58 and aiosqlite 0.22.1. One million measures persisted backlog. The database stayed online while the application restarted. Each combination ran once.

1. Seed via the SDK, expand the same layout in bulk and cross-check six tables for one Source and one pending Topic intent per distinct Scope. Start with `topic-memory-source-window`, request generation 1, an empty queue and Scope numbers in pending order.
2. Use the production Supervisor with one slot, queue capacity and page size 100, and 50 ms scan and consumption polls. Start at the head without moving the cursor. After a real claim, a controlled launcher returns `DEFERRED` for requests 1 through 1,100 at the generation probe stage. Other requests follow the normal claim and durable acknowledgement path. This experiment spawns no worker subprocess and sends no model requests.
3. Take an online SQLite backup after release of claim 1,100. Continue the original process and start a separate Python process on the snapshot. Verify that all requests are still pending and the first 1,100 have deferred copies with no outstanding claims or failure reports. Both database queue snapshots contained 99 ordinary messages.
4. Hold the shared outage until 160 ordinary acknowledgements, exceeding the pre-existing queue capacity. Release the dependency without an extra wakeup and observe another 2,400 acknowledgements. Two versions, two queues and two process lifecycles yield eight runs.

### Restart during the outage

| From scheduler restart through ordinary acknowledgement 160 | In-memory queue | Database queue |
| --- | ---: | ---: |
| Repeat dispatches of deferred requests | 1,100 → 0 | 1,100 → 0 |
| First ordinary acknowledgement, s | 43.379 → 0.804 | 0.393 → 0.336 |
| Ordinary acknowledgement 160, s | 50.496 → 6.752 | 64.947 → 12.508 |
| Process CPU, s | 20.631 → 3.296 | 31.427 → 5.500 |
| SQL statements | 13,719 → 2,288 | 19,745 → 3,373 |
| UPDATEs on deferred intents | 4,400 → 0 | 4,400 → 0 |
| Deferred marker writes | 2,200 → 0 | 2,200 → 0 |

The database queue first consumed existing messages. The gap between acknowledgements 99 and 100 fell from 54.312 s to 0.046 s. Each changed run checked the first 1,100 Scopes in 11 batch reads. At equal ordinary progress, SQL counts fell by 83.3% and 82.9%. SQLAlchemy counts include SELECT, INSERT, UPDATE, DELETE and SQLite same-value locking updates. They exclude transaction control, snapshots and offline audits. Restart measurements exclude initial deferrals, initial database checks and connection setup.

**Continuing the original process costs additional reads.** A single slot can require a marker check for just one vacancy. The database queue also checks on dequeue. During the pause, SQL for 160 ordinary acknowledgements rose from 2,082 to 2,243 (+7.7%) and from 2,998 to 3,330 (+11.1%). Both checks stop when the pause ends.

### After release

All eight runs completed 1,100 deferred and 1,300 ordinary requests. Deferred acknowledgements occupied odd positions from 1 to 2,199. There were no duplicate acknowledgements, remaining claims, failure reports or remaining deferred markers. Times below start at release.

| Restart runs | In-memory queue | Database queue |
| --- | ---: | ---: |
| First deferred acknowledgement, ms | 34.87 → 22.01 | 55.67 → 46.86 |
| Total for 2,400 acknowledgements, s | 74.20 → 84.79 | 88.12 → 107.77 |

Deferred work rejoined scheduling promptly. The experiment did not drain the full million. Timings on a shared host cannot establish production throughput.

## Worker dispatch and actual HTTP traffic

A separate experiment used independent million-Scope copies, real Core, a single Topic subprocess slot and the OpenAI SDK. A controlled loopback endpoint returned 503 or a valid 200. SDK retries were zero. Before restart, the three requests came from Scopes 1, 2 and 1. The shared case injected a second node's matching failure through the production reporting interface and restarted after observation ended. The local case used only the original reporter and restarted during observation. Each ran one actual node. The endpoint switched to 200 at the 503 response that triggered the next cooldown or at the corresponding cooldown notification.

| Observations after restart | Confirmed shared outage | Same reporter only |
| --- | ---: | ---: |
| Dispatches of Scopes 1 and 2 before the original deadline | 2 → 0 | 1 → 0 |
| HTTP arrivals before the original deadline | 0 → 0 | 1 → 0 |
| 503s through the next cooldown | 1 → 1 | 3 → 1 |
| Of those, 503s for Scopes 1 and 2 | 0 → 0 | 3 → 0 |
| Time from switch to 200 until Scopes 1 and 2 both succeeded, s | 40.211 → 41.945 | 42.193 → 66.648 |

In the changed local run, Scope 5 received another 503 on its trial at expiry. Existing exponential backoff extended the wait to 60 s. The baseline lost its history on restart and waited 30 s after three fresh failures. Both recovered automatically. Committed request and token reservations still counted against the budget. They do not measure actual charges. The switch depended on the cooldown event, so outage lengths differed and whole-run HTTP totals are not comparable.

## Two processes on SeekDB and database contention

A separate SeekDB 1.4.0.0 experiment used 128 deferred Scopes, real schedulers, a database queue and four slots per process. Controlled dependency state and worker outcomes generated no model traffic. The pause lasted 18 s followed by 13 s of observation. Counts below cover the pause.

| Scenario | Blocked dispatches | Locking intent reads | Intent updates | Deferred reads |
| --- | ---: | ---: | ---: | ---: |
| Baseline first | 200 → 0 | 400 → 0 | 400 → 0 | 5 → 8 |
| Change first | 196 → 0 | 392 → 0 | 392 → 0 | 5 → 8 |
| 64 additional residual ordinary messages | 200 → 0 | 400 → 0 | 400 → 0 | 5 → 18 |

In the run with 196 dispatches, the leader claimed all 128 requests. For 68 of them, the standby had already claimed and released the same request. Each run ultimately acknowledged 128 distinct Scopes exactly once. With a leader-only outage, the healthy standby completed all 128 before release. Blocked leader dispatches fell from 52 to zero, ordinary queue delete attempts rose from 431 to 529, and deferred reads rose from 5 to 56. SQL counts do not measure lock wait time.

A separate plan check used 10,000 deferred rows. At eight dependency stages and 64 Scopes the unsplit query switched from primary-key point reads to a range scan. Limiting batches to 400 key pairs kept 8×100 and 11×100 to two and three point-read statements respectively. For 8×100 the median across ten page measurements rose from 15.71 to 18.83 ms. Batching bounded the access range at the cost of extra round trips.

## Healthy path

Two independent processes started scanning together without faults and reversed launch order in the second pair. The in-memory queue drained immediately, with no inter-page delay or worker starts. All four runs validated 10,000 pages and one million Scopes, with identical order checksums and no repeated reads.

| Launch order | Process CPU, s | Wall time, s | SELECTs |
| --- | ---: | ---: | ---: |
| Baseline first | 56.243 → 56.332 | 83.868 → 83.267 | 20,012 → 20,014 |
| Change first | 56.685 → 57.160 | 87.269 → 86.908 | 20,012 → 20,014 |

SQL counts include the startup Lease batch read and database time query. Timing begins after warmup. CPU changed by +0.16% and +0.84%. The two additional reads occurred once at startup.

## Behavior regression tests

The following command covers recovery, scheduling and claim rules. The load tests follow the separate protocols above.

```bash
uv run --locked pytest -q tests/builtin/runtime/test_cluster_recovery.py \
  tests/builtin/runtime/test_processing_dependency_recovery.py \
  tests/builtin/runtime/test_processing_discovery.py
```
