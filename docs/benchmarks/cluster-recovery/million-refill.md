# Queue refill and recovery with one million pending Scopes

[中文](million-refill_CN.md) · [Measurements by run](million-refill-results.json) · [Restarts and repeat dispatches](million.md) · [RFC 3481](https://github.com/oceanbase/powercontext/pull/3481)

**2026-12-26**. The first 1,100 of one million pending Topic Scopes deferred on the same dependency. After release, processing 2,400 requests took 26 ordinary scheduling pages, down from about 1,300. Without a restart, recovery SQL fell **8.8% with the in-memory queue and 18.5% with the database queue**. Real Core recovered more slowly in two loopback HTTP pairs and faster in one. These runs show no consistent end-to-end speedup.

## Why the extra queries appeared

In the [restart test](million.md), filtering deferred requests prevented repeat dispatches after a restart during the outage. Without a restart, SQL for 160 ordinary requests rose 7.7% and 11.1%. The in-memory queue added 161 checks before enqueue. The database queue also added 160 checks before claim and 11 depth queries.

With one worker slot, taking a message from a full 100-entry queue leaves 99. Fetching a page for every vacancy turns page reads and deferred checks into per-message queries. During an unfinished ordinary scan, if there is enough work for a full round of workers, the producer waits for vacancies to reach the smaller of the page size and half the queue capacity. With 100 entries per page, this usually means refilling 50 slots at once. The first scan, a short queue and a capacity of one can still progress immediately.

- Cached depth can only delay a refill. The producer checks actual depth before refilling. The cache lasts for the shorter of the scan and consumer polling intervals. While it is active, a short pop or low stock wakes the producer to recheck. Leadership changes reset the deadline.
- Source journal reconciliation follows the regular poll while the queue has enough work. In a separate slow-worker test, batching alone raised parent SELECTs over about 10.4 seconds from 35 to 948. With early wakes aligned to the refill condition, the first measured pair recorded 35 → 33.
- The database queue retains the check before claim. When only this node is blocked, a batch removes at most one stale ordinary copy per free slot. If a peer has already taken one, this batch stops that cleanup and keeps looking for runnable work. During a shared outage it still drains stale copies blocking the head.
- The deferred path, claim tokens, Scope retry timing and counts, request limits and token budgets are unchanged. Refill adds no tables, indexes, configuration or per-Scope state writes.

## Experiment

Arrows compare PR #3485 at [d3960fde9](https://github.com/oceanbase/powercontext/commit/d3960fde9619d59636abc9e506a58db03807752f) with that baseline plus the five-file patch in [6de781e8d](https://github.com/oceanbase/powercontext/commit/6de781e8da20a60be472e657102d7beac2965d8f). The experiment predates the master merge. Both runtime files match the SHA-256 digests recorded during the experiment. Run this command from the repository root to check the patch against `candidate_patch_sha256` in the data file.

```bash
perf=6de781e8da20a60be472e657102d7beac2965d8f
git diff --binary --abbrev=9 --no-color "$perf^" "$perf" | sha256sum
```

An SDK-created template was expanded in SQLite. A join verified one million distinct non-default Scopes with Sources and pending requests. The database also contained one default Scope. The seed was 1,852,370,944 bytes. The production supervisor scheduled, claimed, deferred, reported and acknowledged work. A controlled worker deferred at generation/probe and the harness released the dependency. This fixed window made no model calls and did not drain the entire backlog.

- One worker slot, queue capacity and page size of 100, scan and consumer polling intervals of 50 ms. Each run persisted 1,100 deferred requests, completed 160 ordinary requests while paused and completed 1,100 deferred and 1,300 ordinary requests after release.
- The no-restart runs continued in the same process. Restart runs restarted only the application. Both variants used copies of the same baseline snapshot with 99 ordinary entries for the database queue. Each combination had one pair. Phase starts differed by at most 10.01 ms. Timing excludes barrier waits.
- Shared Linux host, 16 logical CPUs, Python 3.14.6, SQLite 3.53.1, SQLAlchemy 2.0.58 and aiosqlite 0.22.1. One-minute load at phase boundaries ranged from 135.3 to 256.1. SQLAlchemy counted SELECT, INSERT, UPDATE and DELETE, including SQLite locking updates. Batches counted once. Transaction control, seeding, snapshot copies and offline checks were excluded.

## During the outage, 160 ordinary acknowledgements

| Application and queue | SQL statements | Ordinary pages | Depth queries | CPU (s) | Elapsed (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| No restart · memory | 2,243 → 1,771 (-21.0%) | 161 → 3 | 0 → 0 | 3.35 → 2.76 (-17.6%) | 13.56 → 11.27 |
| No restart · database | 3,340 → 2,433 (-27.2%) | 160 → 3 | 454 → 175 | 5.62 → 4.20 (-25.3%) | 19.60 → 16.94 |
| Restart · memory | 2,291 → 1,820 (-20.6%) | 172 → 15 | 0 → 0 | 3.99 → 3.23 (-19.1%) | 22.20 → 16.18 |
| Restart · database | 3,424 → 2,541 (-25.8%) | 175 → 15 | 475 → 236 | 6.19 → 4.66 (-24.7%) | 32.92 → 26.08 |

Without a restart, checks before enqueue fell from 161 and 160 to three each. The database queue kept all 160 checks before claim. None of the eight runs dispatched the 1,100 deferred requests again during the pause or rewrote their claims or deferred records.

## After release, 2,400 acknowledgements

| Application and queue | SQL statements | Ordinary pages | Depth queries | CPU (s) | Elapsed (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| No restart · memory | 29,073 → 26,525 (-8.8%) | 1,299 → 26 | 0 → 0 | 48.53 → 43.97 (-9.4%) | 298.48 → 273.75 |
| No restart · database | 37,798 → 30,816 (-18.5%) | 1,300 → 26 | 4,800 → 1,645 | 59.78 → 47.41 (-20.7%) | 163.56 → 138.64 |
| Restart · memory | 29,073 → 26,525 (-8.8%) | 1,300 → 26 | 0 → 0 | 47.18 → 43.41 (-8.0%) | 276.58 → 250.71 |
| Restart · database | 39,008 → 32,182 (-17.5%) | 1,300 → 26 | 5,948 → 2,964 | 68.40 → 55.61 (-18.7%) | 411.62 → 327.47 |

Without a restart the database queue issued 6,982 fewer statements. Depth queries fell by 3,155, ordinary page reads by 1,274 and ordinary enqueue statements by 1,274. Every run still issued 12,000 intent updates, 37 deferred page reads and 18 batch cleanups. This single-process scheduling window had no Lease operations.

| Application and queue | First deferred (ms) | Last deferred (s) | Waiting for dispatch (s) | Dispatch to acknowledgement (s) |
| --- | ---: | ---: | ---: | ---: |
| No restart · memory | 139.67 → 48.75 | 274.69 → 244.69 | 145.30 → 138.42 | 153.17 → 135.30 |
| No restart · database | 100.92 → 85.19 | 148.91 → 130.16 | 102.98 → 80.66 | 60.56 → 57.98 |
| Restart · memory | 31.57 → 32.36 | 242.39 → 224.08 | 134.08 → 125.19 | 142.49 → 125.51 |
| Restart · database | 88.27 → 457.91 | 363.58 → 289.22 | 241.89 → 184.65 | 169.67 → 142.81 |

Each run had 2,560 distinct successful acknowledgements and no deferred rows left. Ordinary work stayed FIFO. The first Scopes to finish after release were `1`, `1261`, `2` and `1262`. Deferred requests occupied positions 1, 3, …, 2,199. The existing scheduler still checks a Scope's own retry deadline. Unique acknowledgements cannot guarantee exactly-once external HTTP delivery.

Finishing first does not guarantee lower latency. With a database queue restart the first deferred acknowledgement rose from 88.27 to 457.91 ms, while the last fell from 363.58 to 289.22 seconds. Time waiting for dispatch begins at release or the preceding acknowledgement. Linux thread scheduling waits can overlap. They cannot be interpreted as database lock waits or added to elapsed time.

## Real Core, Topic subprocess and loopback HTTP

Each variant started one Core against a copy of the million-Scope backlog with an in-memory queue, one Topic worker slot, the OpenAI SDK and no restart. A controlled local endpoint returned 503 for Scopes 1, 2 and 1, then switched to 200. Timings start at the end of the third 503 response and include a 30-second node cooldown. Parent SQL covers collector attachment through the start of shutdown, including background Lease operations and excluding subprocess connections.

| Pair | Parent SQL | First request returning 200 (s) | Scopes 1 and 2 acknowledged (s) | All 8 acknowledged (s) | Gaps until Scopes 1 and 2 finished (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 657 → 620 | 36.23 → 39.10 | 46.05 → 50.67 | 54.90 → 61.55 | 0.56 → 0.51 |
| 2 | 770 → 759 | 34.11 → 51.34 | 46.49 → 63.42 | 59.88 → 73.83 | 0.41 → 0.47 |
| 3 | 629 → 614 | 30.70 → 31.20 | 41.70 → 38.28 | 51.86 → 47.28 | 0.36 → 0.30 |

Every run received three 503s and eight 200s with zero SDK retries, eight distinct successful requests and 999,992 requests remaining. Scopes 1 and 2, which received the 503s, both advanced their cursors automatically. Median time to acknowledge both rose from 46.05 to 50.67 seconds.

Time between workers excludes the intervals from worker launch to completion callback until both affected Scopes were acknowledged. In pair two, the variants read a healthy Lease at 31.45 and 30.36 seconds, yet the first successful requests went out at 34.11 and 51.34 seconds. Subprocess startup, admission and execution can all contribute. The samples do not isolate their individual costs.

## SeekDB contention between two nodes

A separate experiment used SeekDB 1.4.0.0, three isolated databases, two four-slot processes per database and controlled workers. Each database started with 128 deferred requests. Only the leader was locally blocked for 90 seconds. All three groups started together. Each healthy peer completed all requests before release, with no duplicate acknowledgements or residual work. These three intermediate implementations have separate file hashes in the data file.

| Metric | Baseline | Batching | Batching and bounded cleanup |
| --- | ---: | ---: | ---: |
| SQL statements | 3,785 | 4,025 | 3,742 |
| Ordinary DELETE attempts | 656 | 884 | 559 |
| Rows affected | 540 | 692 | 446 |
| Messages both nodes tried to delete | 116 | 192 | 113 |
| Deferred marker reads | 77 | 97 | 114 |
| Ordinary queue reads | 1,210 | 1,211 | 1,260 |
| Time to 128 acknowledgements (s) | 39.35 | 41.02 | 39.44 |

Batching alone increased delete contention. With bounded local cleanup, delete attempts fell by 97 versus baseline, while marker queries increased by 37 and ordinary queue reads by 50. Completion times were similar. Scope and enqueue time identified messages that both nodes tried to delete. The experiment did not measure lock wait directly.

## Validation limits

The [measurements](million-refill-results.json) cover four scheduler pairs, three HTTP pairs and the separate SeekDB experiment. One no-restart database pair and one pair in HTTP round three were interrupted and rerun in full on fresh copies. The primary comparisons exclude interrupted samples, earlier diagnostic timeouts and intermediate builds. Single pairs on a shared host cannot predict production throughput or time to drain the full backlog.
