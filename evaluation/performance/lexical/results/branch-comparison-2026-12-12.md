# Master versus Rust: real HTTP load comparison

Follow-up: the original single-round Atomic Memory write result is re-examined in the [repeated OceanBase write report](oceanbase-write-recheck-2026-12-12.md). The original measurements below are preserved.

The strongest measured end-to-end gain is broad Chinese Topic Memory retrieval: 4.77× throughput on SQLite. Atomic Memory writes measure 1.05× and Topic Memory writes 1.44×. The benefit is workload-dependent; the analyzer ratio is not a whole-Server speedup. The single OceanBase round records 0.91× Atomic Memory write throughput and 0.99× mixed throughput, so improvement is not universal.

Master: `5364e994e03530ae2121a18087dc7203165e5cdc`. Candidate runtime and driver: `e8d003782` (includes merge `06a8af813`).

Both checkouts use CPython 3.12.13 and identical runtime dependency versions. The native extension was compiled in release mode through the project build hook with Rust 1.97.1. Intel Xeon Platinum 8369B @ 2.90GHz, Linux x86_64, glibc 2.32; one Server process; client and Server affinity: CPUs 4–7. The host and OceanBase instance are shared; other workloads and OS page caches were not controlled.

These are real loopback HTTP requests against actual Core and databases, using deterministic synthetic Chinese text. No database, analyzer, HTTP transport or model response is mocked. Automatic processing and inference are disabled because the target is the lexical path. No LLM, Gateway or host integration performance claim is made.

[Scenario design and reproduction](../BRANCH-COMPARISON.md) · [All samples and metadata](branch-comparison-2026-12-12.json)

## Analyzer

Three sequential SQLite comparison rounds, alternating master/Rust order. Each analyzer workload has seven warm samples per round. The table uses the median of the three round medians. The 4K-character analyzer batches contain 32 calls, the 64K batch two calls, the query batch 1,000 calls and the span batch 16 calls. Every output digest matches across branches for this corpus; the native Unicode 16 contract remains intentionally different for other inputs.

Chinese batch round medians range from 475.6 to 1234.8 ms on master and 66.4 to 132.4 ms on Rust. This variability limits claims about precise speedup or statistical significance.

| Workload | Master ms | Rust ms | Speedup |
| --- | ---: | ---: | ---: |
| zh_4k | 495.281 | 86.203 | 5.75× |
| en_4k | 30.770 | 8.989 | 3.42× |
| mixed_4k | 79.438 | 33.903 | 2.34× |
| zh_64k | 534.941 | 83.220 | 6.43× |
| query | 47.766 | 9.599 | 4.98× |
| spans_4k | 72.827 | 29.355 | 2.48× |

## SQLite HTTP

3 round(s), 128 measured writes per family plus one untimed warm-up record, 240 requests per read or mixed stage. Each fresh database receives the same corpus. Values are medians across three rounds; no maximum-capacity claim is made.

| Scenario | Master req/s | Rust req/s | Throughput ratio | Master p95 ms | Rust p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| atomic-memory_write | 13.6 | 14.3 | 1.05× | 116.9 | 106.4 |
| topic-memory_write | 8.3 | 11.9 | 1.44× | 174.7 | 133.7 |
| atomic-memory_search_c1 | 26.5 | 29.5 | 1.12× | 71.7 | 66.2 |
| atomic-memory_search_c8 | 50.9 | 57.9 | 1.14× | 220.1 | 191.7 |
| atomic-memory_search_c32 | 57.6 | 72.0 | 1.25× | 751.6 | 613.7 |
| topic-memory_search_c1 | 14.2 | 19.7 | 1.39× | 112.9 | 91.6 |
| topic-memory_search_c8 | 21.3 | 40.1 | 1.88× | 515.7 | 273.4 |
| topic-memory_search_c32 | 23.5 | 40.2 | 1.71× | 1853.4 | 1077.4 |
| atomic-memory_broad_chinese_c8 | 19.6 | 46.0 | 2.35× | 557.8 | 247.3 |
| topic-memory_broad_chinese_c8 | 1.0 | 4.8 | 4.77× | 12166.3 | 2452.7 |
| atomic_mixed_80read_20write_c8 | 38.6 | 40.7 | 1.05× | 793.8 | 728.1 |

14,496 timed requests; 0 errors. Every exact-marker search returned its stored identity; broad Chinese searches checked result count, uniqueness and membership.
master: maximum sampled Server RSS 380.0 MiB; total measured Server CPU 681.14 s over 3 round(s).
rust: maximum sampled Server RSS 351.0 MiB; total measured Server CPU 239.65 s over 3 round(s).

## OceanBase HTTP

1 round(s), 128 measured writes per family plus one untimed warm-up record, 240 requests per read or mixed stage. Each fresh database receives the same corpus. This single round is supporting backend evidence, not a statistically established improvement. OceanBase CE 4.3.5.4 is shared with other work.

| Scenario | Master req/s | Rust req/s | Throughput ratio | Master p95 ms | Rust p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| atomic-memory_write | 13.2 | 12.0 | 0.91× | 110.2 | 154.6 |
| topic-memory_write | 7.7 | 9.4 | 1.23× | 188.6 | 153.5 |
| atomic-memory_search_c1 | 25.7 | 25.8 | 1.00× | 69.2 | 72.9 |
| atomic-memory_search_c8 | 53.4 | 59.4 | 1.11× | 291.0 | 316.2 |
| atomic-memory_search_c32 | 48.3 | 60.8 | 1.26× | 920.2 | 796.7 |
| topic-memory_search_c1 | 10.6 | 14.5 | 1.36× | 145.6 | 111.9 |
| topic-memory_search_c8 | 15.5 | 23.2 | 1.49× | 978.8 | 645.3 |
| topic-memory_search_c32 | 18.9 | 24.0 | 1.26× | 2371.7 | 2080.8 |
| atomic-memory_broad_chinese_c8 | 17.4 | 39.9 | 2.28× | 791.5 | 339.6 |
| topic-memory_broad_chinese_c8 | 0.9 | 3.5 | 4.04× | 13691.5 | 4198.6 |
| atomic_mixed_80read_20write_c8 | 32.8 | 32.3 | 0.99× | 839.1 | 850.6 |

4,832 timed requests; 0 errors. Every exact-marker search returned its stored identity; broad Chinese searches checked result count, uniqueness and membership.
master: maximum sampled Server RSS 389.4 MiB; total measured Server CPU 230.55 s over 1 round(s).
rust: maximum sampled Server RSS 367.7 MiB; total measured Server CPU 83.97 s over 1 round(s).

## Compatibility and checks

- Real master HTTP writes → registered SQLite `v1_6_0` → `000` reprojection → verify → Server restart → exact HTTP recall passed. Ten authoritative revisions were byte-identical, eight stored identities were recalled, and repeat apply was a no-op. This was a separate upgrade probe; the load results use fresh databases.
- Focused native/migration/HTTP/producer tests: 141 passed, 10 skipped. CI and release contract tests: 468 passed, 1 skipped. Rust: 5 tests passed; fmt and locked clippy with warnings denied passed.
- Full `prek` checks passed. Registered migration-chain and frozen-history checks passed against the listed master SHA. Runner policy and 469 pinned action references passed.
- Native OceanBase startup, writes and searches are exercised above. Existing-data OceanBase upgrades, macOS/Windows wheels, Docker and full GitHub CI are not established by these local measurements.

## Interpretation limits

The analyzer and HTTP ratios measure different boundaries. SQL work, transactions, projection publication, result construction and transport remain in the end-to-end path. Higher concurrency may increase queueing without increasing throughput. This bounded closed-loop experiment uses a small index and does not establish long-duration stability, open-loop overload behavior, production-sized index scalability or universal speedup. Raw per-round samples and errors are retained so variability and regressions remain visible.
