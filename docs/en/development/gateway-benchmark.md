---
title: "Reproducing the local Gateway benchmark"
description: "Run matched-check direct and Gateway baselines against real Core/Gateway processes and a controlled local provider."
---

# Reproducing the local Gateway benchmark

This is the G8-A entry point for [#2467](https://github.com/oceanbase/powercontext/issues/2467). It runs **real Core and Rust Gateway listener processes** against a fixed-20-ms local provider fixture. It makes no paid model calls; actual token use, cost, provider cache behavior, and task quality remain unknown or not run. Install the Python `server` development dependencies and `psutil`, plus the Rust toolchain. CI runs a small-sample functional smoke test; the full benchmark is an explicit local command, not a CI gate.

## Delivery boundary

This command, workload, budgets, and report format are an **early G8-A delivery**. The evaluator consumes #2466's reusable `GatewayProcessFixture`. A formal baseline also requires a full run on pinned, clean commits, with archived results; the fixture owns the process lifecycle. Accurate replay (#2465), capacity/cancellation recovery (#2464), and real usage (#2463) belong to later G8-B work. A stage PR may merge without closing #2467. Keep failed budgets as evidence; do not bypass mandatory checks in the evaluator to improve the numbers.

## G8-A acceptance matrix

| Item | What this entry can verify | Still required for G8-A acceptance |
| --- | --- | --- |
| Preregistered budgets, S/L workloads, result format | Fixed; smoke runs verify outputs and missing-state reporting | Confirm machine, resource limits, pinned source commits and binary build records before the formal run |
| Matched-check direct / Gateway arms | Real-process small-sample probes and rejection gates | Consumes #2466's shared real-process fixture; full registered run remains |
| Measured baseline | Small samples are explicitly not evaluated | Archive raw samples and reproduction commands for all four concurrency groups, each with ≥200 warmups, ≥2,000 completions and 3 interleaved rounds |
| Later usage, accurate replay, capacity recovery | Not run or unknown | G8-B dependencies; synthetic measurements cannot substitute |

Smoke runs mark `g8a_acceptance=pending`; a full qualified run that misses the preregistered budget reports `g8a_acceptance=failed` and `basic_budget_pass=false`, not pending. Formal acceptance requires all four qualified groups, clean pinned sources, a release binary and a passing budget. The benchmark runs Gateway with `PC_GATEWAY_TARGET_BINDING=required`. Both arms therefore perform Core target resolution and `gateway.invoke` authorization for the same `bench` profile; the direct arm also verifies that the Core-approved endpoint and protocol identify the local provider before sending. The enforced-access Core uses a synthetic service credential and grants the runner the same Scope roles used by Gateway. Gateway gets a separate synthetic client key; provider credentials are sent on both arms but excluded from Core content checks. The shared fixture supplies the local provider target through its controlled test environment, and the Gateway path is exercised through the production listener. The evaluator only compares workload and measurement data; #2466 owns startup, readiness, grants, diagnostics and teardown.

## Register before measuring

Before the first formal run, record the budgets (S: ΔP99 ≤20 ms and throughput ≥90%; L: ΔP99 ≤50 ms and throughput ≥80%), machine and resource limits, workload, and **full Gateway/Core commit IDs for the measured baseline**. Do not change the commits or thresholds after seeing results. Record exact builds, Rust build profile and Python environments. Build each clean checkout separately; do not present uncommitted edits as a pinned baseline. The runner records the binary hash and source commits, but cannot prove the binary was built from the given sources: retain the build commands.

The small-sample smoke exercises all four groups and both strict rejection probes, but is not a performance result, a before/after comparison, or G8-A acceptance. Archive a full registered workload run on a clean pinned commit before publishing a measured baseline.

The preregistered Gateway/Core source reference for the first compatible baseline is upstream master `928b6986e9b02f379c14ae716888547855b3120b` (recorded 2026-12-06, before this benchmark is merged). This is a commit to measure, **not** a completed performance measurement or a claim that a later change improved it. The older historical anchor `69b2d7e2ac1aacc05f386d04d4616aa9254b3f5d` predates Core-authorized target resolution and is incompatible with this runner's mandatory check. Do not weaken the check to force a before/after comparison. To claim a gain from a later change, name that change and measure both pinned commits under the same compatible safety contract; otherwise mark the pair incomparable. Use the runner from **this benchmark checkout**; run the following from the root of a clean **measured checkout**, setting `RUNNER` to its absolute path:

```bash
cargo build --release --locked --manifest-path gateway/Cargo.toml -p pc-gateway-app --bin pc-gateway
uv sync --extra server
export PC_GATEWAY_BINARY="$PWD/gateway/target/release/pc-gateway"
RUNNER=/absolute/path/to/benchmark-checkout/tests/evaluation/gateway/benchmark.py
uv run python "$RUNNER" \
  --gateway-binary "$PC_GATEWAY_BINARY" \
  --gateway-source "$PWD" --core-source "$PWD" \
  --core-python "$PWD/.venv/bin/python" \
  --output /tmp/gateway-baseline-current
```

`PC_GATEWAY_BINARY` is the shared real-Gateway binary variable used by the
Gateway integration tests and the benchmark smoke test. The evaluator does not
use a benchmark-specific binary variable; pass the same path explicitly with
`--gateway-binary` for formal runs.

For a separately registered before/after experiment, run the same command in each pinned checkout with separate output directories. The runner script itself may come from the same benchmark checkout in both runs, but `--gateway-source`, `--core-source`, `--core-python`, and `--gateway-binary` must point to the checkout being measured. Do not silently substitute weaker safety semantics if the old contract is incompatible; mark it incompatible. Compare qualified runs with:

```bash
uv run python /absolute/path/to/benchmark-checkout/tests/evaluation/gateway/compare.py \
  /tmp/gateway-baseline-before/result.json \
  /tmp/gateway-baseline-after/result.json \
  --output /tmp/gateway-comparison.json
```

The runner records the SHA-256 of its Core launch script (`tests/e2e/gateway_core_process.py`) in `environment.core_process_sha256`. Comparison rejects missing or differing script digests even when both target checkouts are clean. Keep older results as historical evidence and rerun both targets with the same runner for a new comparison.

The comparison command verifies `samples.jsonl` against each result's recorded SHA-256 and record count, then recomputes raw arm/round outcomes, successful latency percentiles, throughput arithmetic, and derived budget/qualification verdicts; missing, modified, or mismatched samples invalidate the comparison. Throughput uses the reported per-arm elapsed window, which cannot be independently recovered from per-request samples. CPU/RSS measurements, environment provenance, negative probes, and budget thresholds likewise cannot be authenticated from the sample file; neither an adjacent SHA-256 nor this consistency check is a signature against coordinated edits. `result.json` records the runner's inherited OS soft/hard limits for address space, open files, and CPU time (or `unavailable` where unsupported); comparison rejects missing or different limits. This does not prove that external container quotas, affinity, or throttling match: preregister these separately for formal runs. Archive result files alongside their raw samples.

## Method and results

Each group alternates direct and Gateway on the same Core and local provider (3 rounds in AB/BA/AB order). S uses 8 KiB each of final input and output at concurrency 1 and 8; L uses 256 KiB each at concurrency 1 and 4. Each arm and round has at least 200 warmups, then aims for at least 2,000 **completed** samples, with a fixed cap of twice that many attempts. `--timeout` is one end-to-end deadline per sample for both arms, covering Core admission, provider request/response, and Core release. If the cap is reached first, the round is incomplete. Errors, rejects, and timeouts remain in the raw samples and measured throughput window, are excluded from successful latency percentiles, and prevent a passing budget verdict. A formal budget verdict also requires clean measured checkouts and a release Gateway binary. Smaller `--samples`, `--warmup`, or `--rounds` are smoke tests, reported as **not evaluated**. The manifest records the benchmark loop mode and queries the running Core process for its effective asyncio debug mode; a mismatch prevents the run, and comparison rejects runs with different modes. The direct arm performs real Core `before_send` target resolution on the same JSON workload, sends to the same provider, retains the full response, and performs Core `before_release`. The Gateway arm uses required Core target binding, so its measured admissions also resolve and authorize the same target. At preflight the provider checks each arm's observed byte count and semantic JSON content against the registered workload, ignoring JSON key order. During warmup and measurement it checks each arm's observed digest against that arm's validated preflight digest and checks the byte count; it does not parse JSON on every timed request. The fixture requires synthetic forbidden input to cause zero sends and forbidden output to cause zero client content release in both arms; the Gateway arm must return the body-free denial envelope. It neither reimplements privacy rules nor treats bare provider traffic as pure Gateway overhead.

`ΔP99 = P99(Gateway first content release) − P99(matched-check direct first content release)`. Throughput is completed requests per measured second for each arm. This is non-streaming Chat: first client response body, strict release, and complete client response are separately recorded. A local fixture cannot produce real model TTFT. CPU and sampled peak RSS cover Core and Gateway processes together; they are not retained logical bytes or exact per-stage costs, and short peaks may be missed.

The output directory contains `samples.jsonl` (including warmups and failures), `result.json` (environment, commits, workload, budgets, round results, and the raw sample file count/SHA-256), `report.md`, and process logs. The manifest records the selected Core interpreter as an absolute path without dereferencing virtual-environment symlinks. Startup/preflight failure produces `failure.json`; partial results are not a pass. These results apply only to the stated machine, commits, and workload. Cross-commit latency changes across different security semantics cannot be attributed solely to any one feature. Accurate replay, capacity/cancellation recovery, full-task token/cost accounting, and real-model quality require #2465, #2464, #2463, and separately authorized experiments respectively. This entry alone does not complete #2467.

## SQLite audit diagnostics

Add `--audit-timing` to the local benchmark command to investigate #3567. Repeat the same workload without the flag to check probe overhead. The disposable Core adds monotonic timestamps to its check events, without SQL, parameters or request content. Instrumented runs cannot qualify for G8-A or be loaded by `compare.py`.

For each arm and round, `result.json` reports `audit_timing` after warmup. It counts audit batches and executions longer than 10 ms and gives P50/P95/P99 in milliseconds for three SQLAlchemy intervals.

- `execute_ms` spans the before/after cursor execution events for the batched audit insert, including driver scheduling.
- `precommit_ms` runs from execution return to the start of commit.
- `commit_to_checkin_ms` includes commit, cleanup and return to the connection pool.

A failed measured request, unexpected check count (two per request), or missing or invalid batch timing (one batch per successful check) makes the arm incomplete. These intervals cannot isolate SQLite lock waits, worker queue time or event-loop resumption. Percentiles from separate intervals do not add up to end-to-end latency.
