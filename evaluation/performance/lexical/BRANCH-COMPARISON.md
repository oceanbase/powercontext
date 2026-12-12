# Master versus native lexical analysis

`compare_branches.py` compares two separately installed checkouts. It invokes each
checkout's production search functions and starts its real HTTP Server in a child
process. SQLite uses a separate on-disk database for every round. OceanBase uses
an independently named temporary database, explicit registered migration, and
cleanup after the Server exits. Automatic processing and model inference are
disabled: this experiment measures the lexical path, not model response latency.

## Run

Install both checkouts with the same CPython version and locked dependencies.
The candidate installation must build the native extension in release mode through
the normal project build hook. Run the driver with its own dependencies installed:

```bash
candidate/.venv/bin/python candidate/evaluation/performance/lexical/scripts/compare_branches.py \
  --baseline /absolute/path/to/master --candidate /absolute/path/to/candidate \
  --output /absolute/path/to/results --rounds 3 --documents 128 --requests 240
```

For the real OceanBase backend, additionally pass `--database-env-file` pointing
to a local configuration containing `POWERCONTEXT_SERVER_DATABASE_URL`. The
account must be allowed to create and drop disposable databases. Credentials are
passed to the child through its environment, never through command arguments or
measurement JSON. Only databases created by this run are dropped. SQLite databases,
raw per-request samples, identity checks, process logs and microbenchmarks are
retained under the output directory. Use a new output directory for each run.

## Workloads and gates

| Stage | Workload | Measurement and correctness gate |
| --- | --- | --- |
| Cold process | Import and first analyzer call in a new interpreter | Import time, first-call time, separate from warm measurements; maximum RSS is recorded over the full analyzer process |
| Warm analyzer | Chinese, English and mixed 4K-character text; 64K-character Chinese; 1,000 short queries; mixed-text spans | Seven samples per workload per round; exact output digest equality between branches |
| HTTP write | 128 Atomic Memories of approximately 512 characters; 128 Topic Memories of approximately 4K characters | One untimed initialization write per family, followed by sequential timed writes through the real API |
| HTTP read | Unique-marker retrieval from both families at concurrency 1, 8 and 32 | 240 requests per stage; every response must return the exact stored Artifact identity |
| Broad HTTP read | Chinese query matching the complete corpus, concurrency 8, limit 10 | 240 requests per family; verify count, uniqueness and membership in the stored identities |
| Mixed HTTP | 80% Atomic Memory searches and 20% writes, concurrency 8 | 240 requests; every search identity and every response status checked |

Branches run sequentially in alternating order: master/Rust, Rust/master,
master/Rust. Each stage reports successful requests/second, p50/p95/p99 request
latency, errors, Server CPU seconds and sampled Server RSS. The output includes
exact Git heads, working-diff hashes, corpus hash, Python runtime and CPU affinity.
All measured request latencies and analyzer samples remain available. Database
provisioning, readiness, first-use initialization, sampling shutdown and teardown
are outside the timed HTTP interval. Server RSS is sampled every 50 milliseconds;
it is not a kernel high-water mark. SQLite file size excludes any active WAL.

These are bounded closed-loop loads. They do not establish sustained capacity,
open-loop latency under overload, performance on a production-sized index, or
multi-host scalability. Operating-system page caches and other host workloads
remain uncontrolled. Do not generalize the analyzer speedup to HTTP throughput:
transactions, SQL, serialization and result materialization remain in that path.
OceanBase and SQLite results must be reported separately. Warm-up is explicit;
cold-start timings are not folded into steady-state throughput.

## Upgrade correctness

Performance does not establish compatibility. Separately write data through the
master HTTP API, stop its Server, preserve its maintenance evidence, run the
candidate's registered `db-migrate` plan/apply/verify path, and restart on the same
database. Compare authoritative revision bytes and exact search identities, and
verify that applying the completed migration again is a no-op. The native Unicode
16 analyzer intentionally has a different projection version; do not compare
unmigrated indexes or infer complete Unicode equivalence from the benchmark corpus.
