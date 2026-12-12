# OceanBase Atomic Memory write recheck

The repeated measurements support interpreting the original 9% decrease as single-round variability rather than a stable Rust-induced regression in this workload. Eight warmed pairs show +4.9% throughput at concurrency 1 and +8.5% at concurrency 8; the two fresh-start pairs show +11.6% and +7.8%. No production optimization was made because the suspected regression was not reproduced.

The fixed comparison is master `5364e994e03530ae2121a18087dc7203165e5cdc` versus PR `a7454424c6b0ecb06f0588cfb16e6952e431d0e0`. Production code is unchanged from the first comparison. The experiment uses real loopback HTTP and real isolated OceanBase databases, with the same approximately 512-character Chinese payload and disabled model inference.

[Reproduction script](../scripts/repeat_oceanbase_writes.py) · [All measurements](oceanbase-write-recheck-2026-12-12.json) · [Original measurement](branch-comparison-2026-12-12.md)

## Paired repeated writes

Eight pairs use two independently initialized Servers/databases, equal accumulated record counts, and a new Scope per workload. Each Server receives 32 untimed warm-up writes. Each batch then uses the original one untimed Scope write followed by 128 timed writes. Only one branch is loaded at a time. Pair order is AB, BA, BA, AB, AB, BA, BA, AB. Concurrency 1 preserves the original workload; concurrency 8 adds concurrent-write coverage. Every timed write is read back by exact identity, revision and supplied content fields; eight per batch also undergo exact-marker search. Readback is outside timing.

| Concurrency | Paired throughput ratio Rust/master | 95% paired bootstrap interval | Rust faster pairs | Master/Rust median p95 ms | Master/Rust median Server CPU s per 128 writes |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 1.049× | 1.019–1.081 | 6/8 | 119.5 / 113.2 | 4.64 / 4.28 |
| 8 | 1.085× | 1.038–1.141 | 8/8 | 627.1 / 567.6 | 4.55 / 4.26 |

Ratios are the geometric mean of within-pair throughput ratios, not the quotient of separately aggregated throughput values. The percentile bootstrap resamples the eight pairs 10,000 times with seed 2735; requests are not treated as independent replications. These empirical intervals describe this sample, not a production SLA.

| Pair | First side | c1 ratio | c8 ratio |
| --- | --- | ---: | ---: |
| 1 | master | 1.061 | 1.158 |
| 2 | rust | 1.055 | 1.062 |
| 3 | rust | 1.031 | 1.243 |
| 4 | master | 0.989 | 1.009 |
| 5 | master | 0.989 | 1.061 |
| 6 | rust | 1.137 | 1.124 |
| 7 | rust | 1.054 | 1.022 |
| 8 | master | 1.085 | 1.022 |

## Fresh Server and database confirmation

Two additional pairs recreate both the Server and database for each side, reverse execution order between pairs, and use only the original single untimed Scope write before timing 128 writes. There is no 32-write global warm-up. These four runs check the startup-adjacent condition; two pairs are insufficient for a strong statistical claim.

| Pair | First side | Master req/s | Rust req/s | Ratio | Master/Rust p95 ms |
| --- | --- | ---: | ---: | ---: | ---: |
| 1 | master | 12.75 | 14.22 | 1.116× | 116.1 / 104.6 |
| 2 | rust | 12.22 | 13.18 | 1.078× | 129.3 / 109.9 |

## Interpretation

The original single round reported 13.23 versus 12.03 req/s. Its median latency differed by approximately 2 ms (66.66 versus 68.70 ms), while p95 differed more (110.21 versus 154.61 ms). Server CPU per write was nearly unchanged (34.61 versus 34.45 ms). That observation alone did not establish a Rust regression.

The repeated paired data must be interpreted alongside the fresh-start results above. The Atomic Memory persistence write module has no diff between these code revisions; the relevant production substitution is lexical analysis. Static similarity alone is not proof of performance equivalence. The host and database instance remain shared, and waiting, scheduling and database activity were not isolated enough to attribute individual slow requests to a particular external cause.

4,608 measured writes succeeded and all were read back correctly; zero measured write errors. No model service was mocked or called. Client and Server affinity remains CPUs 4–7; CPython is 3.12.13. This is a bounded small-record experiment, not evidence for every text size, index size, deployment or tail-latency percentile.

Not every tail metric improved: concurrency-1 median p99 was 125.6 ms for master and 127.5 ms for Rust. Pair 5 at concurrency 8 had Rust p95 1122.8 ms versus master 603.7 ms despite higher Rust throughput. These observations preclude a blanket tail-latency improvement claim.

## Reproduction

```bash
candidate/.venv/bin/python candidate/evaluation/performance/lexical/scripts/repeat_oceanbase_writes.py \
  --baseline /absolute/master --candidate /absolute/candidate \
  --database-env-file /private/config.env --output /absolute/paired-results \
  --rounds 8 --count 128 --concurrency 1 8

# Separate run after the paired experiment; each side receives a fresh Server/database.
candidate/.venv/bin/python candidate/evaluation/performance/lexical/scripts/repeat_oceanbase_writes.py \
  --baseline /absolute/master --candidate /absolute/candidate \
  --database-env-file /private/config.env --output /absolute/fresh-results \
  --rounds 2 --count 128 --concurrency 1 --fresh
```

The config supplies `POWERCONTEXT_SERVER_DATABASE_URL`. The script creates and drops only its generated temporary databases. Keep output outside the source checkout and run the two experiments sequentially.
