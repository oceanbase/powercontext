# Artifact processing recovery with 100,000 Scopes

[中文](README_CN.md) · [Run data](results.jsonl) · [RFC 3481](https://github.com/oceanbase/powercontext/pull/3481) · [1,000,000-Scope restart test](million.md) · [Million-Scope queue refill](million-refill.md)

2026-12-25, Linux, Python 3.14.6. The baseline was [master 8ce80944](https://github.com/oceanbase/powercontext/commit/8ce80944f27e3622f902bb17ce3a024eaa5969c8). Runtime benchmarks used an isolated OceanBase CE 4.3.5.6 instance and synthetic data. Each run used 100,000 distinct Scope IDs with one persisted pending intent per ID. Model throughput and 100,000 concurrent workers were outside the test.

Topic resumed its last business attempt automatically after three 503 responses. Committed request and token reservations continued to accumulate. Scanning 100,000 intents known to require the same unavailable model took **21.854 seconds** during cooldown with **zero outbound calls**. Warm admission and success added no per-call SQL. Latency varied substantially on the shared host. These measurements cannot establish a throughput guarantee or rule out a regression.

## Faults and consistency

| Scenario | Procedure and observation |
| --- | --- |
| Real model recovery | Inserted one synthetic Source through the Server ASGI test client on SQLite with a spawned Topic worker. An HTTP proxy injected 503 for the first three processing requests and then forwarded to the configured live generation model. After failure three at 39.53 s, effective attempts were zero, with three requests and 356,250 tokens reserved. The next reservation occurred at 78.76 s. Two upstream 200 responses reported 2,031 and 2,314 tokens. At 122.66 s both cursor and handled generation were 1 without manual retry. The proxy handled readiness separately |
| Atomic Memory and SDK retries | With a spawned SQLite worker and a controlled HTTP endpoint, three 503s in one SDK operation counted as one logical failure. In a separate run, nine 503s in three operations started observation at 60.54 s. No Scope failure report was added. The next worker claimed at 90.63 s and reached HTTP at 106.78 s. A 200 response advanced the cursor once by 106.93 s. The 46.34 s gap from the ninth 503 includes cooldown and worker startup |
| One attempt remaining | Directly exercised the Topic processor and claim-fenced settlement on SQLite 3.53.1, embedded SeekDB 1.4.0.0 and OceanBase. Started with two business attempts, four requests and 1,000 tokens spent. After each of three HTTP fixture 503s the stored attempt count was 3 and the effective count was 2. Reservations reached 10 requests and 751,000 tokens. Immediate retry produced no send or charge. First sends resumed after 30.304, 30.352 and 30.341 s respectively. On OceanBase, dropping SQL during publication retained 12 requests and 1,001,000 tokens. Execution resumed after reconnect and advanced the cursor once |
| Stages and budgets | Spawned workers received three consecutive 503s at probe or global. The runs sent four and eight requests respectively. No repeated probe ran while global was paused. On all three stores a request for three more reservations at 510 persisted `window_provider_budget_exceeded`, with 510 requests and 1,000 tokens unchanged and no outbound request |
| Committed trial | Injected a shared outage into the SQLite observation and waited for cooldown. On HTTP receipt, a separate read-only connection saw trial generation 3 alongside 12 requests, 1,001,000 tokens and stored attempt 3. The successful response restored healthy generation 4 and advanced the cursor to 1 |
| Confirmation and counterevidence | Three Linux processes with separate UTS hostnames on one physical host shared OceanBase and called controlled HTTP endpoints. A and B each received three consecutive 429s on one model and honored one second of Retry-After. A successful call by C after learning the observation restored cluster health. Stopping another listener caused a genuine connection refusal and only a local pause. Calls succeeded after restart |
| Lost trial owner | A and B each received three 503s on another model. No counterevidence arrived and cooldown started. C acquired the trial and exited before sending. Takeover was denied two seconds later. After another 70 seconds A and B raced for the expired token. One request reached the endpoint and both could call after success. Separately, a SQLite trigger rejected trial settlement. The generated result was returned and the unexpired token continued to block replay |
| Lost database connection | A TCP proxy cut OceanBase connections for 3.363 s across renewal. A real Supervisor with controlled workers saw 301 wakes and zero extra scans. The term changed from 1 to 2 on reconnect. Acknowledgement followed 3.117 s after restoration. A separate business failure was recorded once |

## Scheduling 100,000 pending intents

[scheduler.py](scheduler.py) exercises the production Supervisor and database queue with one acknowledgement-only worker. The first 99,999 intents have valid claims. Only the last is runnable. Page size was 100, inter-page delay 10 ms, scan and pop intervals one second each. We timed startup to first dispatch with a 1,000-page cutoff. The two versions started together on separate databases at queue capacity 100.

| Pair | master s | Candidate s | Change | SELECTs, master / candidate |
| --- | ---: | ---: | ---: | ---: |
| 1 | 45.723 | 45.452 | −0.59% | 3,078 / 3,078 |
| 2 | 40.799 | 40.651 | −0.36% | 3,072 / 3,072 |
| 3 | 42.393 | 43.309 | +2.16% | 3,073 / 3,074 |

Both dispatched only the last intent. Pooled across pairs, renewal P95 was 27.00 / 34.59 ms (25 samples each). `FOR UPDATE` statement P95 was 22.07 / 25.89 ms (43 samples each, nearest rank). Four additional sequential runs per version had medians of 37.853 / 47.447 s. Other jobs ran concurrently on the host. The sequential gap warrants a dedicated-host tail latency check.

With **one queue slot**, master inspected 1,000 rows in 39.005 s and made no dispatch before the 1,000-page cutoff. The candidate inspected 100,000 in 38.212 s and dispatched the last. This reflects full-page reads past held work. It does not measure model throughput.

## Healthy calls and cluster cooldown

[run.py](run.py) uses three in-process controllers, one database pool, one generation model and fixed loopback HTTP responses. After warmup it scans pages of 100 back to back and then processes 128 serial samples through enqueue, dequeue, claim, PydanticAI generation and acknowledgement. Each renewal starts 200 ms after the previous one finishes. First send ends at HTTP receipt and end-to-end ends at acknowledgement commit. Both start at the beginning of each sample and exclude process startup and full artifact publication. P95 uses inclusive linear interpolation.

| Order | Scan s | Scan SQL / batch Lease reads | First send P95 ms | End-to-end P95 ms | Renewal P95 ms | Locking statement P95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| master | 13.434 | 2,240 / 0 | 150.968 | 208.061 | 69.914 | 8.841 |
| Candidate | 19.949 | 2,402 / 26 | 215.232 | 308.297 | 111.373 | 12.819 |
| Candidate | 20.120 | 2,398 / 26 | 144.759 | 186.109 | 110.349 | 11.253 |
| master | 31.018 | 2,448 / 0 | 234.664 | 338.847 | 121.365 | 15.981 |

- SQL totals include transaction starts, database time and renewals. Batch reads count only Lease primary key queries. Two separate loops of 10,000 warm admissions and success reports took 413.120 and 187.349 ms. Neither loop performed model I/O or yielded to the event loop. Both issued zero SQL. Normal workloads still incur periodic background refresh.
- Locking statement time includes network and execution. `GV$OB_SQL_AUDIT` covered 8,100 to 8,933 records per run. Read-lock time and concurrency wait fields were zero in all four runs. In the additional fault run, total wait time for statements with `lock` in the event name was 3,722 μs. This covers the entire test database including setup and cannot isolate Lease row contention.
- The fault run returned HTTP 503 with explicit deployment unavailability and a 60-second Retry-After. All three controllers paused within 203 ms of settlement. Scanning 100,000 known dependencies took 2,528 SQL statements including 64 batch reads. The first trial reached the endpoint 488 ms after cooldown expired. All controllers allowed calls after about 736 ms. Times are estimates from the database deadline and local sampling. The subsequent scan and 128 samples are in the run data.
- The fault run specifies a mandatory dependency at admission. The scheduler retains up to 1,000 recent interruption hints per family and checks request generations. Unknown dependencies, empty projections and fallback paths may still require worker inspection. We did not measure drain time for 100,000 unknown windows recovering at once.

## Offline upgrade

Three empty SQLite databases and three seeded directly with 100,000 `pc_scopes` rows were upgraded from master `v1_6_4` to `000`. Each populated database was 9,719,808 bytes before upgrade. Columns show independent medians in milliseconds.

| Scopes | Plan | Apply with automatic backup | Verify | Total |
| ---: | ---: | ---: | ---: | ---: |
| 0 | 90.14 | 579.18 | 98.51 | 756.44 |
| 100,000 | 124.19 | 1,569.00 | 198.10 | 1,969.65 |

Scope digests and both scheduling terms (9 and 17) were unchanged. The new `recovery_state TEXT` column held SQL `NULL`. Reapplying did nothing. Tracing writes to the two tables showed one Lease ALTER. Separate tests exercised leadership, maintenance, cleanup and malformed row isolation on all three stores. On both native engines, an injected interruption immediately after the Lease ALTER resumed from the recorded progress. The re-run preserved artifacts and maintenance evidence. The native tests used operator-confirmed backup references and did not restore a backup.

## Reproduction

Set `POWERCONTEXT_TEST_OCEANBASE_URL` to a dedicated disposable OceanBase MySQL tenant with database creation, deletion and SQL audit read privileges. Each script creates and drops a randomly named database. Three-store tests also require `POWERCONTEXT_TEST_MIGRATION_SEEKDB=1` and a dedicated `POWERCONTEXT_TEST_MIGRATION_OCEANBASE_URL`. Run from the repository root with `TMPDIR` set to a writable scratch directory.

```bash
uv sync --locked --extra seekdb
export OPENBLAS_NUM_THREADS=1
BASE=$(mktemp -d "${TMPDIR:?}/master.XXXXXXXX")
git archive 8ce80944f27e3622f902bb17ce3a024eaa5969c8 src | tar -x -C "$BASE"
BENCH=docs/benchmarks/cluster-recovery
for tree in "$BASE" "$PWD" "$PWD" "$BASE"; do
    PYTHONPATH="$tree/src" .venv/bin/python "$BENCH/run.py"
done
OUTAGE=1 PYTHONPATH="$PWD/src" .venv/bin/python "$BENCH/run.py"
for capacity in 100 100 100 1; do
    export PAIR_DIR=$(mktemp -d "$TMPDIR/pair.XXXXXXXX")
    CAPACITY=$capacity PYTHONPATH="$BASE/src" .venv/bin/python "$BENCH/scheduler.py" &
    baseline=$!
    CAPACITY=$capacity PYTHONPATH="$PWD/src" .venv/bin/python "$BENCH/scheduler.py"
    wait "$baseline"
done
uv run --locked --extra seekdb pytest -q tests/builtin/runtime/test_{cluster_recovery,processing_dependency_recovery,topic_memory_work_budget}.py \
    tests/e2e/test_processing_lease_isolation.py \
    tests/e2e/test_processing_nodes_oceanbase.py::test_dropped_database_connections_defer_and_resume_an_unfinished_claim \
    tests/e2e/test_topic_memory_terminal_frontier.py::test_spawned_topic_recovers_last_attempt_after_three_http_503s
uv run --locked --extra seekdb pytest -q tests/builtin/persistence/test_mysql_migration_runner.py -k lease-recovery
```

The paired scheduler captures reused seeded databases. The script seeds an expired scheduling term in each fresh database. Omit `PAIR_DIR` to run sequentially, including the one-slot comparison. The multi-process and live upstream checks above were additional manual experiments. The scripts use only local HTTP fixtures.
